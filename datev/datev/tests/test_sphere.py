# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Sphären for SKR42 companies, exported to KOST1 (GitLab #83)."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.kost import get_kost_config, get_kost_numbers
from datev.datev.report.datev.test_datev import make_company, make_datev_settings
from datev.datev.sphere import (
	DEFAULT_SPHERE,
	STANDARD_SPHERES,
	create_standard_spheres,
	default_kost1_for_new_settings,
	setup_spheres_for_company,
)


SPHERE = "datev.datev.sphere"


class TestStandardSpheres(TestCase):
	def test_datev_kost_system_9(self):
		create_standard_spheres()
		numbers = dict(frappe.get_all("Sphere", fields=["sphere_name", "sphere_number"], as_list=True))
		for number, name in STANDARD_SPHERES:
			self.assertEqual(numbers.get(name), number)

	def test_existing_sphere_without_number_gets_it(self):
		# A sphere created before, e.g. by a customer app, keeps its name and gets DATEV's number
		frappe.db.set_value("Sphere", "Zweckbetrieb", "sphere_number", None)
		create_standard_spheres()
		self.assertEqual(frappe.db.get_value("Sphere", "Zweckbetrieb", "sphere_number"), "3")

	def test_numbers_are_the_kost_codes(self):
		create_standard_spheres()
		numbers = get_kost_numbers("Sphere")
		self.assertEqual(numbers["Zweckbetrieb"], "3")
		self.assertEqual(numbers[DEFAULT_SPHERE], "9")


class TestSetupSpheresForCompany(TestCase):
	"""Runs the real setup on _Test GmbH. The dimension adds columns, so it stays on the test site."""

	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		make_datev_settings(self.company)
		frappe.db.set_value("DATEV Settings", self.company.name, {"kost1_source": "", "kost2_source": ""})

	def tearDown(self):
		# Other tests export _Test GmbH without KOST
		frappe.db.set_value("DATEV Settings", self.company.name, {"kost1_source": "", "kost2_source": ""})
		frappe.db.commit()

	def test_dimension_default_and_kost1(self):
		setup_spheres_for_company(self.company.name)
		setup_spheres_for_company(self.company.name)  # idempotent

		dimension = frappe.get_doc("Accounting Dimension", {"document_type": "Sphere"})
		rows = [row for row in dimension.dimension_defaults if row.company == self.company.name]
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].default_dimension, DEFAULT_SPHERE)
		self.assertTrue(frappe.db.has_column("GL Entry", dimension.fieldname))

		self.assertEqual(
			frappe.db.get_value("DATEV Settings", self.company.name, "kost1_source"), dimension.fieldname
		)
		column, (fieldname, codes) = next(iter(get_kost_config(self.company.name).items()))
		self.assertEqual((column, fieldname), ("KOST1 - Kostenstelle", dimension.fieldname))
		self.assertEqual(codes["Zweckbetrieb"], "3")

	def test_a_kost_source_set_by_the_user_is_kept(self):
		frappe.db.set_value("DATEV Settings", self.company.name, "kost1_source", "cost_center")
		setup_spheres_for_company(self.company.name)
		self.assertEqual(
			frappe.db.get_value("DATEV Settings", self.company.name, "kost1_source"), "cost_center"
		)


class TestNewDatevSettingsOfSkr42Company(TestCase):
	def settings(self, **values):
		return frappe._dict({"client": "_Test SKR42 e.V.", "kost1_source": "", "kost2_source": "", **values})

	def test_kost1_defaults_to_the_sphere(self):
		settings = self.settings()
		with (
			patch(f"{SPHERE}.is_skr42_company", return_value=True),
			patch(f"{SPHERE}.get_sphere_fieldname", return_value="sphere"),
		):
			default_kost1_for_new_settings(settings)
		self.assertEqual(settings.kost1_source, "sphere")

	def test_other_charts_and_chosen_sources_are_left_alone(self):
		for is_skr42, settings in ((False, self.settings()), (True, self.settings(kost2_source="project"))):
			with (
				patch(f"{SPHERE}.is_skr42_company", return_value=is_skr42),
				patch(f"{SPHERE}.get_sphere_fieldname", return_value="sphere"),
			):
				default_kost1_for_new_settings(settings)
			self.assertEqual(settings.kost1_source, "")


class TestSphereExportEndToEnd(TestCase):
	"""An invoice with items in two spheres: two rows, KOST1 = DATEV sphere number."""

	def setUp(self):
		from datev.datev.tests.test_export_end_to_end import EndToEndCase

		self.case = EndToEndCase()
		self.case.setUp()
		setup_spheres_for_company(self.case.company.name)
		self.fieldname = frappe.db.get_value("Accounting Dimension", {"document_type": "Sphere"}, "fieldname")
		frappe.db.set_value("DATEV Settings", self.case.company.name, "kost1_source", self.fieldname)

	def tearDown(self):
		frappe.db.set_value(
			"DATEV Settings", self.case.company.name, {"kost1_source": "", "kost2_source": ""}
		)
		frappe.db.commit()

	def test_sales_invoice_items_in_two_spheres(self):
		from frappe.utils import today

		from datev.datev.report.datev.test_datev import make_item

		company = self.case.company
		items = [make_item(f"_Test Sphere Item {n}", company) for n in (1, 2)]
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": company.name,
				"customer": self.case.customer.name,
				"posting_date": today(),
				"due_date": today(),
				"debit_to": self.case.receivable,
				"currency": company.default_currency,
				"items": [
					{
						"item_code": items[0].name,
						"qty": 1,
						"rate": 10,
						"income_account": self.case.income_account,
						"cost_center": company.cost_center,
						self.fieldname: "Zweckbetrieb",
					},
					{
						"item_code": items[1].name,
						"qty": 1,
						"rate": 5,
						"income_account": self.case.income_account,
						"cost_center": company.cost_center,
						self.fieldname: "Ideeller Bereich",
					},
				],
			}
		).insert()
		invoice.submit()

		rows = self.case.rows_of(invoice.name)

		kost_by_amount = {
			float(row["Umsatz (ohne Soll/Haben-Kz)"]): row.get("KOST1 - Kostenstelle") for row in rows
		}
		self.assertEqual(kost_by_amount, {10.0: "3", 5.0: "1"}, rows)
