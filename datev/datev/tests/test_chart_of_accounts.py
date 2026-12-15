from unittest import TestCase
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.account.chart_of_accounts import chart_of_accounts as erpnext_charts

from datev.datev.chart_of_accounts import get_chart, get_charts_for_country, install_chart_loader


SKR42 = "SKR42 mit Kontonummern"
COMPANY = "_Test SKR42 e.V."


class TestChartList(TestCase):
	def test_skr42_is_listed_for_germany_before_the_standard_charts(self):
		charts = get_charts_for_country("Germany", with_standard=True)
		self.assertIn(SKR42, charts)
		self.assertIn("SKR04 mit Kontonummern", charts)
		self.assertLess(charts.index(SKR42), charts.index("Standard"))

	def test_skr42_is_not_listed_for_other_countries(self):
		self.assertNotIn(SKR42, get_charts_for_country("Austria", with_standard=True))

	def test_get_chart_falls_back_to_the_app_chart(self):
		tree = get_chart(SKR42)
		self.assertEqual(tree["Aktiva"]["root_type"], "Asset")
		self.assertIsNone(get_chart("No such chart"))
		# ERPNext's own charts still come from ERPNext
		self.assertIn("Aktiva", get_chart("SKR04 mit Kontonummern"))


class TestCompanyWithSKR42(TestCase):
	"""Creates a company with the SKR42 chart; everything is rolled back in tearDown."""

	def setUp(self):
		frappe.db.rollback()
		# Creating the sphere dimension adds columns (DDL), which would commit the company;
		# the sphere setup has its own tests in test_sphere.py
		patcher = patch("datev.datev.sphere.setup_spheres_for_company")
		self.setup_spheres = patcher.start()
		self.addCleanup(patcher.stop)
		self.company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": "TS42",
				"country": "Germany",
				"default_currency": "EUR",
				"create_chart_of_accounts_based_on": "Standard Template",
				"chart_of_accounts": SKR42,
			}
		).insert()

	def tearDown(self):
		frappe.db.rollback()

	def account(self, number):
		return frappe.get_doc("Account", {"company": COMPANY, "account_number": number})

	def test_spheres_are_set_up_for_the_new_company(self):
		self.setup_spheres.assert_called_once_with(COMPANY)

	def test_validate_hook_installs_the_loader(self):
		self.assertIs(erpnext_charts.get_chart, get_chart)
		install_chart_loader()
		self.assertIs(erpnext_charts.get_chart, get_chart)

	def test_all_accounts_are_created(self):
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY, "is_group": 0}), 1218)
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY, "is_group": 1}), 137)

	def test_company_defaults_point_at_the_expected_accounts(self):
		self.company.reload()
		expected = {
			"default_receivable_account": "1200",
			"default_payable_account": "3300",
			"default_cash_account": "1600",
			"default_bank_account": "1800",
			"default_income_account": "4200",
			"default_expense_account": "6990",
			"depreciation_expense_account": "6220",
			"capital_work_in_progress_account": "0700",
		}
		for field, number in expected.items():
			with self.subTest(field=field):
				self.assertTrue(self.company.get(field).startswith(f"{number} - "), self.company.get(field))

	def test_key_accounts_have_type_root_and_group(self):
		cases = {
			"1200": ("Receivable", "Asset", "Forderungen aus Lieferungen und Leistungen - TS42"),
			"1406": ("Tax", "Asset", "Abziehbare Vorsteuer (Gruppe) - TS42"),
			"1800": ("Bank", "Asset", "Bank (Gruppe) - TS42"),
			"2500": ("Equity", "Equity", None),
			"3300": ("Payable", "Liability", "Verbindlichkeiten aus Lieferungen und Leistungen - TS42"),
			"3806": ("Tax", "Liability", "Umsatzsteuer (Gruppe) - TS42"),
			"4000": (
				"",
				"Income",
				"Erträge aus Mitgliedsbeiträgen, Aufnahmegebühren und Umlagen (nur Vereine) - TS42",
			),
			"4040": ("", "Income", "Erträge aus Spenden - TS42"),
			"4400": ("Income Account", "Income", "Umsatzerlöse - TS42"),
			"6300": ("", "Expense", "Sonstige betriebliche Aufwendungen - TS42"),
			"7760": ("", "Expense", "Ergebnisverwendung - Einstellungen in Rücklagen und Kapital - TS42"),
			"9000": ("Temporary", "Asset", "Vortragskonten - TS42"),
		}
		for number, (account_type, root_type, parent) in cases.items():
			with self.subTest(number=number):
				account = self.account(number)
				self.assertEqual(account.account_type or "", account_type)
				self.assertEqual(account.root_type, root_type)
				if parent:
					self.assertEqual(account.parent_account, parent)

	def test_tax_rates(self):
		self.assertEqual(self.account("1401").tax_rate, 7)
		self.assertEqual(self.account("3806").tax_rate, 19)

	def test_left_out_accounts(self):
		for number in ("0160", "2963", "9101", "9970"):
			with self.subTest(number=number):
				self.assertFalse(frappe.db.exists("Account", {"company": COMPANY, "account_number": number}))
