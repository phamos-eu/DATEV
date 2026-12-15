# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""KOST1/KOST2 from a booking dimension, e.g. the Sphäre (GitLab #83)."""

from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import today

from datev.datev.kost import (
	KOST_CODE_PATTERN,
	apply_kost_columns,
	get_kost_grouping_key,
	get_kost_query_fields,
	to_kost_code,
)
from datev.datev.report.datev.datev import merge_journal_entry_datev_rows
from datev.datev.tests.test_datev_csv import booking, data_lines, render_transactions
from datev.datev.tests.test_export_end_to_end import EndToEndCase
from datev.utils.datev_constants import TRANSACTION_COLUMNS


KOST1 = "KOST1 - Kostenstelle"
KOST2 = "KOST2 - Kostenstelle"
SPHERE_CONFIG = {KOST1: ("sphere", {"Zweckbetrieb": "3"})}


class KostConfigCase(TestCase):
	"""Runs with a fixed KOST config instead of DATEV Settings."""

	config = SPHERE_CONFIG

	def setUp(self):
		patcher = patch("datev.datev.kost.get_kost_config", return_value=self.config)
		patcher.start()
		self.addCleanup(patcher.stop)


FILTERS = {"company": "_Test GmbH"}


class TestKostCode(TestCase):
	def test_code_table_wins(self):
		self.assertEqual(to_kost_code("Zweckbetrieb", {"Zweckbetrieb": "3"}), "3")

	def test_name_made_datev_safe(self):
		self.assertEqual(to_kost_code("Haupt - ZAM", {}), "Haupt  ZAM")
		self.assertEqual(
			to_kost_code("Wirtschaftlicher Geschäftsbetrieb", {}), "Wirtschaftlicher Geschäftsbetrieb"
		)
		self.assertTrue(KOST_CODE_PATTERN.match(to_kost_code("x" * 50 + "/", {})))

	def test_empty_value_gives_empty_column(self):
		self.assertEqual(to_kost_code(None, {"Zweckbetrieb": "3"}), "")

	def test_columns_are_fields_37_and_38(self):
		self.assertEqual(TRANSACTION_COLUMNS.index(KOST1) + 1, 37)
		self.assertEqual(TRANSACTION_COLUMNS.index(KOST2) + 1, 38)


class TestApplyKostColumns(KostConfigCase):
	def test_rows_get_their_code(self):
		rows = [
			{"_datev_kost1": "Zweckbetrieb"},
			{"_datev_kost1": "Ideeller Bereich"},
			{"_datev_kost1": None},
		]
		apply_kost_columns(rows, FILTERS)
		self.assertEqual([row[KOST1] for row in rows], ["3", "Ideeller Bereich", ""])

	def test_off_by_default(self):
		rows = [{"_datev_kost1": "Zweckbetrieb"}]
		with patch("datev.datev.kost.get_kost_config", return_value={}):
			apply_kost_columns(rows, FILTERS)
			self.assertEqual(get_kost_query_fields(FILTERS), "")
		self.assertNotIn(KOST1, rows[0])

	def test_query_field_per_source(self):
		config = {KOST1: ("sphere", {}), KOST2: ("project", {})}
		with patch("datev.datev.kost.get_kost_config", return_value=config):
			fields = get_kost_query_fields(FILTERS)
		self.assertIn("gl.`sphere` as '_datev_kost1'", fields)
		self.assertIn("gl.`project` as '_datev_kost2'", fields)

	def test_written_in_field_37(self):
		row = booking()
		row["_datev_kost1"] = "Zweckbetrieb"
		apply_kost_columns([row], FILTERS)
		fields = data_lines(render_transactions([row]))[0]
		self.assertEqual(fields[36], '"3"')


class TestKostKeepsSpheresApart(KostConfigCase):
	def test_grouping_key_holds_the_sphere(self):
		self.assertNotEqual(
			get_kost_grouping_key({"sphere": "Zweckbetrieb"}, FILTERS),
			get_kost_grouping_key({"sphere": "Ideeller Bereich"}, FILTERS),
		)

	def test_journal_entry_rows_of_two_spheres_are_not_merged(self):
		def row(sphere, amount):
			return {
				"Konto": "43000",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "",
				"Soll/Haben-Kennzeichen": "H",
				"Umsatz (ohne Soll/Haben-Kz)": amount,
				"_datev_kost1": sphere,
			}

		merged = merge_journal_entry_datev_rows([row("Zweckbetrieb", 10), row("Ideeller Bereich", 5)])
		self.assertEqual(len(merged), 2)
		merged = merge_journal_entry_datev_rows([row("Zweckbetrieb", 10), row("Zweckbetrieb", 5)])
		self.assertEqual(len(merged), 1)


class TestKostFromCostCenterEndToEnd(EndToEndCase):
	"""Two items on two cost centers: two rows, each with its own KOST1."""

	def setUp(self):
		super().setUp()
		self.second_cost_center = self.make_cost_center("_Test Zweckbetrieb")
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.kost1_source = "cost_center"
		settings.set("kost_codes", [])
		settings.append(
			"kost_codes",
			{"link_doctype": "Cost Center", "link_name": self.second_cost_center, "kost_code": "3"},
		)
		settings.save()

	def tearDown(self):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.kost1_source = ""
		settings.set("kost_codes", [])
		settings.save()

	def make_cost_center(self, name):
		full_name = f"{name} - {self.company.abbr}"
		if not frappe.db.exists("Cost Center", full_name):
			frappe.get_doc(
				{
					"doctype": "Cost Center",
					"cost_center_name": name,
					"company": self.company.name,
					"parent_cost_center": frappe.db.get_value(
						"Cost Center", {"company": self.company.name, "is_group": 1}, "name"
					),
				}
			).insert()
		return full_name

	def test_sales_invoice_items_split_by_kost(self):
		from datev.datev.report.datev.test_datev import make_item

		items = [make_item(f"_Test KOST Item {n}", self.company) for n in (1, 2)]
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company.name,
				"customer": self.customer.name,
				"posting_date": today(),
				"due_date": today(),
				"debit_to": self.receivable,
				"currency": self.company.default_currency,
				"items": [
					{
						"item_code": items[0].name,
						"qty": 1,
						"rate": 10,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					},
					{
						"item_code": items[1].name,
						"qty": 1,
						"rate": 5,
						"income_account": self.income_account,
						"cost_center": self.second_cost_center,
					},
				],
			}
		).insert()
		invoice.submit()

		rows = self.rows_of(invoice.name)

		kost_by_amount = {float(row["Umsatz (ohne Soll/Haben-Kz)"]): row.get(KOST1) for row in rows}
		self.assertEqual(len(rows), 2, rows)
		self.assertEqual(kost_by_amount[5.0], "3")
		# No code row: the name, made DATEV-safe
		self.assertEqual(kost_by_amount[10.0], to_kost_code(self.company.cost_center, {}))

	def test_settings_refuse_an_unknown_source(self):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.kost2_source = "no_such_dimension"
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_settings_refuse_a_bad_code(self):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.kost_codes[0].kost_code = "3/4"
		self.assertRaises(frappe.ValidationError, settings.save)
