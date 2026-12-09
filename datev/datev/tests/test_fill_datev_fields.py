# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Fill DATEV fields on submitted records (GitLab #82)."""

import frappe
from frappe.utils import today

from datev.datev.fill_datev_fields import (
	Lookups,
	fill_datev_fields,
	get_changes,
	validate_entered_values,
)
from datev.datev.report.datev.test_datev import make_item
from datev.datev.tests.test_export_end_to_end import EndToEndCase, make_item_tax_template


class FillCase(EndToEndCase):
	def setUp(self):
		super().setUp()
		self.tax_account = frappe.db.get_value(
			"Account", {"account_number": "3806", "company": self.company.name}, "name"
		)
		self.template = make_item_tax_template("_Test USt 19", self.company, self.tax_account, 19)
		frappe.db.set_value("Item Tax Template", self.template, "custom_bu_schlussel", "3")

	def make_invoice(self):
		item = make_item("_Test Item 1", self.company)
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
						"item_code": item.name,
						"qty": 1,
						"rate": 100,
						"item_tax_template": self.template,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()
		return invoice

	def make_journal_entry(self, bu_schluessel=""):
		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company.name,
				"posting_date": today(),
				"accounts": [
					{
						"account": self.receivable,
						"party_type": "Customer",
						"party": self.customer.name,
						"debit_in_account_currency": 100,
					},
					{
						"account": self.income_account,
						"credit_in_account_currency": 100,
						"custom_bu_schlussel": bu_schluessel,
					},
				],
			}
		).insert()
		journal_entry.submit()
		return journal_entry

	def blank(self, doc, header_fields, child_table, child_fields):
		"""Make the record look as if it was submitted before the app was installed."""
		for fieldname in header_fields:
			frappe.db.set_value(doc.doctype, doc.name, fieldname, "", update_modified=False)
		for row in doc.get(child_table):
			for fieldname in child_fields:
				frappe.db.set_value(row.doctype, row.name, fieldname, "", update_modified=False)

	def fill(self, refresh=0, apply=1, **tables):
		return fill_datev_fields(self.company.name, from_date=today(), refresh=refresh, apply=apply, **tables)


class TestFillSalesInvoice(FillCase):
	def test_preview_changes_nothing_and_run_fills_without_touching_modified(self):
		invoice = self.make_invoice()
		self.blank(
			invoice, ["custom_datev_account_no"], "items", ["custom_datev_account_no", "custom_bu_schlussel"]
		)
		modified, grand_total = frappe.db.get_value(
			"Sales Invoice", invoice.name, ["modified", "grand_total"]
		)

		changes = get_changes(frappe.get_doc("Sales Invoice", invoice.name), Lookups(), refresh=0)
		self.assertEqual(
			sorted((change["fieldname"], change["new"]) for change in changes),
			[
				("custom_bu_schlussel", "3"),
				("custom_datev_account_no", "10001"),
				("custom_datev_account_no", "4200"),
			],
		)

		preview = self.fill(apply=0)
		self.assertGreaterEqual(preview["doctypes"]["Sales Invoice"]["records"], 1)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "custom_datev_account_no"), "")

		self.fill(apply=1)
		invoice.reload()
		self.assertEqual(invoice.custom_datev_account_no, "10001")
		self.assertEqual(invoice.items[0].custom_datev_account_no, "4200")
		self.assertEqual(invoice.items[0].custom_bu_schlussel, "3")
		self.assertEqual(invoice.modified, modified)
		self.assertEqual(invoice.grand_total, grand_total)

	def test_refresh_replaces_a_stale_value_only_when_asked(self):
		invoice = self.make_invoice()
		item_row = invoice.items[0]
		frappe.db.set_value(
			item_row.doctype, item_row.name, "custom_datev_account_no", "8400", update_modified=False
		)

		self.fill(refresh=0)
		self.assertEqual(
			frappe.db.get_value(item_row.doctype, item_row.name, "custom_datev_account_no"), "8400"
		)

		self.fill(refresh=1)
		self.assertEqual(
			frappe.db.get_value(item_row.doctype, item_row.name, "custom_datev_account_no"), "4200"
		)


class TestFillJournalEntry(FillCase):
	def test_fills_rows_and_header_but_keeps_a_typed_bu_schluessel(self):
		journal_entry = self.make_journal_entry(bu_schluessel="9")
		self.blank(journal_entry, ["custom_datev_account_no"], "accounts", ["custom_datev_account_no"])
		income_row = next(row for row in journal_entry.accounts if row.account == self.income_account)
		frappe.db.set_value(
			income_row.doctype,
			income_row.name,
			"custom_item_tax_template",
			self.template,
			update_modified=False,
		)

		self.fill(refresh=1)

		journal_entry.reload()
		numbers = {row.account: row.custom_datev_account_no for row in journal_entry.accounts}
		self.assertEqual(numbers, {self.receivable: "10001", self.income_account: "4200"})
		self.assertEqual(journal_entry.custom_datev_account_no, "10001")
		income_row.reload()
		self.assertEqual(income_row.custom_bu_schlussel, "9")
		self.assertEqual(len(journal_entry.accounts), 2)


class TestFillJournalEntryGaps(FillCase):
	"""Values without a source: BU-Schlüssel per account combination, Account No per party."""

	def make_taxed_journal_entry(self):
		"""An entry whose income row lost its Item Tax Template, like data from before the app."""
		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company.name,
				"posting_date": today(),
				"accounts": [
					{
						"account": self.receivable,
						"party_type": "Customer",
						"party": self.customer.name,
						"debit_in_account_currency": 119,
					},
					{
						"account": self.income_account,
						"credit_in_account_currency": 100,
						"custom_item_tax_template": self.template,
					},
				],
			}
		).insert()
		journal_entry.submit()
		self.assertIn(self.tax_account, [row.account for row in journal_entry.accounts])
		self.blank(journal_entry, [], "accounts", ["custom_bu_schlussel"])
		for row in journal_entry.accounts:
			if row.account == self.income_account:
				frappe.db.set_value(
					row.doctype, row.name, "custom_item_tax_template", "", update_modified=False
				)
		return journal_entry

	def make_customer_without_number(self):
		"""A Customer with its own receivable account (10050) and no Debitor number."""
		name = "_Test Kunde ohne Nummer"
		account = frappe.db.get_value(
			"Account", {"account_number": "10050", "company": self.company.name}, "name"
		)
		if not account:
			account = (
				frappe.get_doc(
					{
						"doctype": "Account",
						"parent_account": frappe.db.get_value("Account", self.receivable, "parent_account"),
						"account_name": name,
						"account_number": "10050",
						"account_type": "Receivable",
						"company": self.company.name,
					}
				)
				.insert()
				.name
			)
		if not frappe.db.exists("Customer", name):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": name,
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"accounts": [{"company": self.company.name, "account": account}],
				}
			).insert()
		frappe.db.set_value(
			"Party Account", {"parent": name, "parenttype": "Customer"}, "debtor_creditor_number", ""
		)
		return name, account

	def income_row(self, journal_entry):
		row = next(row for row in journal_entry.accounts if row.account == self.income_account)
		return frappe.db.get_value(row.doctype, row.name, "custom_bu_schlussel")

	def combination(self, result):
		return next(
			row
			for row in result["bu_combinations"]
			if row["business_account"] == self.income_account and row["tax_accounts"] == self.tax_account
		)

	def test_first_preview_suggests_the_template_bu_and_the_table_value_wins(self):
		journal_entry = self.make_taxed_journal_entry()

		preview = self.fill(apply=0)
		combination = self.combination(preview)
		self.assertEqual(combination["bu_schlussel"], "3")
		self.assertGreaterEqual(combination["entries"], 1)
		self.assertEqual(self.income_row(journal_entry), "")

		combination["bu_schlussel"] = "5"
		self.fill(bu_combinations=[combination], header_parties=[])
		self.assertEqual(self.income_row(journal_entry), "5")
		tax_row = next(row for row in journal_entry.accounts if row.account == self.tax_account)
		self.assertEqual(frappe.db.get_value(tax_row.doctype, tax_row.name, "custom_bu_schlussel"), "")

	def test_an_empty_table_value_leaves_the_rows_without_bu(self):
		journal_entry = self.make_taxed_journal_entry()
		combination = self.combination(self.fill(apply=0))

		combination["bu_schlussel"] = ""
		result = self.fill(bu_combinations=[combination], header_parties=[])
		self.assertEqual(self.income_row(journal_entry), "")
		self.assertEqual(self.combination(result)["bu_schlussel"], "")

	def test_account_no_per_party_replaces_the_party_account_fallback(self):
		customer, account = self.make_customer_without_number()
		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company.name,
				"posting_date": today(),
				"accounts": [
					{
						"account": account,
						"party_type": "Customer",
						"party": customer,
						"debit_in_account_currency": 50,
					},
					{
						"account": self.income_account,
						"credit_in_account_currency": 50,
						"custom_bu_schlussel": "3",
					},
				],
			}
		).insert()
		journal_entry.submit()
		# The save falls back to the party account's number
		self.assertEqual(journal_entry.custom_datev_account_no, "10050")

		preview = self.fill(apply=0)
		party = {"party_type": "Customer", "party": customer}
		self.assertIn(
			{**party, "account_no": ""},
			[
				{key: row[key] for key in ("party_type", "party", "account_no")}
				for row in preview["header_parties"]
			],
		)
		self.assertNotIn(self.customer.name, [row["party"] for row in preview["header_parties"]])

		self.fill(header_parties=[{**party, "account_no": "12345"}])
		self.assertEqual(
			frappe.db.get_value("Journal Entry", journal_entry.name, "custom_datev_account_no"), "12345"
		)

	def test_entered_values_must_be_digits(self):
		with self.assertRaises(frappe.ValidationError):
			validate_entered_values([frappe._dict(bu_schlussel="3a", business_account="x")], None)
		with self.assertRaises(frappe.ValidationError):
			validate_entered_values(None, [frappe._dict(account_no="D-1", party="x")])
		validate_entered_values([frappe._dict(bu_schlussel="9")], [frappe._dict(account_no="10001")])


class TestFillPaymentEntry(FillCase):
	def test_fills_bank_and_debitor_numbers(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		invoice = self.make_invoice()
		bank = frappe.db.get_value(
			"Account", {"account_number": "1800", "company": self.company.name}, "name"
		)
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=bank)
		payment.posting_date = today()
		payment.reference_no = "_Test #82"
		payment.reference_date = today()
		payment.insert()
		payment.submit()
		self.blank(payment, ["custom_datev_account_no", "custom_datev_against_account_no"], "references", [])
		paid_amount = payment.paid_amount

		self.fill()

		payment.reload()
		self.assertEqual(payment.custom_datev_account_no, "1800")
		self.assertEqual(payment.custom_datev_against_account_no, "10001")
		self.assertEqual(payment.paid_amount, paid_amount)
