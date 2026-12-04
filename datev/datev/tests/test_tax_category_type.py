# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Tax Category Type (Sales / Purchase) and the picker filter (GitLab #110)."""

import frappe
from frappe.tests import IntegrationTestCase


SALES = "_Test TC Type Sales"
PURCHASE = "_Test TC Type Purchase"
BOTH = "_Test TC Type Both"


def make_tax_category(title, tax_category_type):
	if frappe.db.exists("Tax Category", title):
		frappe.delete_doc("Tax Category", title)
	frappe.get_doc(
		{"doctype": "Tax Category", "title": title, "custom_tax_category_type": tax_category_type}
	).insert()


def picker_titles(side):
	"""Same filter as public/js/tax_category_filter.js."""
	other_side = "Purchase" if side == "Sales" else "Sales"
	return set(
		frappe.get_all(
			"Tax Category",
			filters={"custom_tax_category_type": ["!=", other_side]},
			pluck="name",
		)
	)


class TestTaxCategoryType(IntegrationTestCase):
	def setUp(self):
		make_tax_category(SALES, "Sales")
		make_tax_category(PURCHASE, "Purchase")
		make_tax_category(BOTH, "")
		# A category created before the field existed has NULL, not "".
		frappe.db.sql("update `tabTax Category` set custom_tax_category_type = null where name = %s", BOTH)

	def test_field_options(self):
		field = frappe.get_meta("Tax Category").get_field("custom_tax_category_type")
		self.assertEqual(field.fieldtype, "Select")
		self.assertEqual(field.options.split("\n"), ["", "Sales", "Purchase"])
		self.assertFalse(field.reqd)

	def test_sales_picker_hides_purchase(self):
		titles = picker_titles("Sales")
		self.assertIn(SALES, titles)
		self.assertIn(BOTH, titles)
		self.assertNotIn(PURCHASE, titles)

	def test_purchase_picker_hides_sales(self):
		titles = picker_titles("Purchase")
		self.assertIn(PURCHASE, titles)
		self.assertIn(BOTH, titles)
		self.assertNotIn(SALES, titles)
