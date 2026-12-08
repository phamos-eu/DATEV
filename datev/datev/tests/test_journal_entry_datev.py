# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from datev.datev.journal_entry import (
	clear_datev_fields_on_tax_rows,
	get_item_tax_template_details,
	get_journal_entry_datev_preview,
	is_party_less_journal_entry,
	sync_datev_tax_lines,
	sync_journal_entry_header_datev_account_no,
)
from datev.datev.report.datev.datev import (
	get_business_row_bu_schluessel,
	get_grouped_journal_entry_rows,
	match_journal_entry_by_template,
)


class TestJournalEntryDatev(IntegrationTestCase):
	def test_get_item_tax_template_details_returns_single_tax_row(self):
		with (
			patch(
				"datev.datev.journal_entry.frappe.db.get_value",
				return_value=frappe._dict(
					name="DE 19 USt",
					company="My Company",
					custom_bu_schlussel="9",
				),
			),
			patch(
				"datev.datev.journal_entry.frappe.get_all",
				return_value=[frappe._dict(tax_type="VAT 19 - _C", tax_rate=19)],
			),
		):
			details = get_item_tax_template_details("DE 19 USt", "My Company")

		self.assertEqual(details["bu_schluessel"], "9")
		self.assertEqual(details["tax_account"], "VAT 19 - _C")
		self.assertEqual(details["tax_rate"], 19)
		self.assertEqual(details["tax_detail_count"], 1)

	def test_sync_bundles_same_template_into_one_tax_line(self):
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": "My Company",
				"accounts": [
					{
						"account": "Debtors - _C",
						"party_type": "Customer",
						"party": "Customer A",
						"debit_in_account_currency": 119,
						"credit_in_account_currency": 0,
					},
					{
						"account": "Sales - _C",
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 100,
						"custom_item_tax_template": "DE 19 USt",
						"custom_bu_schlussel": "9",
						"custom_datev_account_no": "8400",
					},
					{
						"account": "Sales Other - _C",
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 200,
						"custom_item_tax_template": "DE 19 USt",
						"custom_bu_schlussel": "9",
						"custom_datev_account_no": "8400",
					},
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Debtors - _C": "Receivable",
					"Sales - _C": "Income",
					"Sales Other - _C": "Income",
					"VAT 19 - _C": "Tax",
				}.get(account, ""),
			),
			patch(
				"datev.datev.journal_entry.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Debtors - _C": "Receivable",
					"Sales - _C": "Income",
					"Sales Other - _C": "Income",
					"VAT 19 - _C": "Tax",
				}.get(account, ""),
			),
			patch(
				"datev.datev.journal_entry.get_item_tax_template_details",
				return_value={
					"name": "DE 19 USt",
					"company": "My Company",
					"bu_schluessel": "9",
					"tax_detail_count": 1,
					"tax_account": "VAT 19 - _C",
					"tax_rate": 19,
				},
			),
		):
			sync_datev_tax_lines(doc)

		auto_tax_rows = [row for row in doc.accounts if row.custom_datev_auto_tax]
		self.assertEqual(len(auto_tax_rows), 1)
		self.assertEqual(auto_tax_rows[0].account, "VAT 19 - _C")
		self.assertEqual(float(auto_tax_rows[0].credit_in_account_currency), 57.0)
		self.assertEqual(auto_tax_rows[0].custom_bu_schlussel, "")

		party_row = doc.accounts[0]
		self.assertEqual(float(party_row.debit_in_account_currency), 357.0)

	def test_clear_bu_on_tax_account_rows(self):
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": "My Company",
				"accounts": [
					{
						"account": "VAT 19 - _C",
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 19,
						"custom_bu_schlussel": "9",
						"custom_item_tax_template": "DE 19 USt",
						"custom_datev_auto_tax": 0,
					}
				],
			}
		)

		with patch(
			"datev.datev.journal_entry.get_journal_entry_account_type",
			return_value="Tax",
		):
			clear_datev_fields_on_tax_rows(doc)

		self.assertEqual(doc.accounts[0].custom_bu_schlussel, "")
		self.assertEqual(doc.accounts[0].custom_item_tax_template, "")

	def test_export_uses_business_row_bu_and_template_grouping(self):
		business_a = frappe._dict(
			{
				"account": "Sales - _C",
				"credit_in_account_currency": 100,
				"debit_in_account_currency": 0,
				"custom_item_tax_template": "DE 19 USt",
				"custom_bu_schlussel": "9",
				"custom_datev_account_no": "8400",
			}
		)
		business_b = frappe._dict(
			{
				"account": "Sales Other - _C",
				"credit_in_account_currency": 200,
				"debit_in_account_currency": 0,
				"custom_item_tax_template": "DE 19 USt",
				"custom_bu_schlussel": "9",
				"custom_datev_account_no": "8300",
			}
		)
		tax_row = frappe._dict(
			{
				"account": "VAT 19 - _C",
				"credit_in_account_currency": 57,
				"debit_in_account_currency": 0,
				"custom_datev_auto_tax": 1,
				"custom_item_tax_template": "DE 19 USt",
				"custom_bu_schlussel": "",
			}
		)

		paired = match_journal_entry_by_template([business_a, business_b], [tax_row])
		self.assertEqual(len(paired), 2)
		self.assertEqual(get_business_row_bu_schluessel(business_a, tax_row), "9")
		self.assertEqual(get_business_row_bu_schluessel(business_b, tax_row), "9")

		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-ITT",
				"company": "My Company",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _C",
							"party_type": "Customer",
							"party": "Customer A",
							"debit_in_account_currency": 357,
							"credit_in_account_currency": 0,
						}
					),
					business_a,
					business_b,
					tax_row,
				],
			}
		)
		voucher_rows = [
			{
				"Belegdatum": "2026-01-15",
				"Belegfeld 1": "ACC-JV-2026-ITT",
				"Beleginfo - Art 1": "Journal Entry",
			}
		]

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Debtors - _C": "Receivable",
					"Sales - _C": "Income",
					"Sales Other - _C": "Income",
					"VAT 19 - _C": "Tax",
				}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10001",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT 19 - _C",
			),
		):
			grouped = get_grouped_journal_entry_rows(
				"ACC-JV-2026-ITT",
				voucher_rows,
				{"company": "My Company", "against_account": "9999"},
			)

		self.assertEqual(len(grouped), 2)
		self.assertEqual({row["Konto"] for row in grouped}, {"8400", "8300"})
		self.assertEqual({row["Gegenkonto (ohne BU-Schlüssel)"] for row in grouped}, {"10001"})
		self.assertEqual({row["BU-Schlüssel"] for row in grouped}, {"9"})
		self.assertEqual(sum(float(row["Umsatz (ohne Soll/Haben-Kz)"]) for row in grouped), 300.0)

	def test_export_merges_same_konto_and_bu(self):
		"""Two business lines with same Konto + BU collapse to one DATEV row (summed Umsatz)."""
		business_a = frappe._dict(
			{
				"account": "Purchase - _C",
				"debit_in_account_currency": 301,
				"credit_in_account_currency": 0,
				"custom_item_tax_template": "DE 7 VSt",
				"custom_bu_schlussel": "5",
				"custom_datev_account_no": "5300",
			}
		)
		business_b = frappe._dict(
			{
				"account": "Purchase - _C",
				"debit_in_account_currency": 301,
				"credit_in_account_currency": 0,
				"custom_item_tax_template": "DE 7 VSt",
				"custom_bu_schlussel": "5",
				"custom_datev_account_no": "5300",
			}
		)
		tax_row = frappe._dict(
			{
				"account": "VAT Input 7 - _C",
				"debit_in_account_currency": 42.14,
				"credit_in_account_currency": 0,
				"custom_datev_auto_tax": 1,
				"custom_item_tax_template": "DE 7 VSt",
				"custom_bu_schlussel": "",
			}
		)

		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-MERGE",
				"company": "My Company",
				"accounts": [
					frappe._dict(
						{
							"account": "Creditors - _C",
							"party_type": "Supplier",
							"party": "Supplier A",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 644.14,
						}
					),
					business_a,
					business_b,
					tax_row,
				],
			}
		)
		voucher_rows = [
			{
				"Belegdatum": "2026-01-15",
				"Belegfeld 1": "ACC-JV-2026-MERGE",
				"Beleginfo - Art 1": "Journal Entry",
			}
		]

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Creditors - _C": "Payable",
					"Purchase - _C": "Expense",
					"VAT Input 7 - _C": "Tax",
				}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70003",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT Input 7 - _C",
			),
		):
			grouped = get_grouped_journal_entry_rows(
				"ACC-JV-2026-MERGE",
				voucher_rows,
				{"company": "My Company", "against_account": "9999"},
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "5300")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "5")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")
		self.assertEqual(float(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 602.0)
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "70003")

	def test_export_uses_gross_amount_basis_from_item_tax_template(self):
		business = frappe._dict(
			{
				"account": "Purchase - _C",
				"debit_in_account_currency": 283.56,
				"credit_in_account_currency": 0,
				"custom_item_tax_template": "DE 7 VSt",
				"custom_bu_schlussel": "5",
				"custom_datev_account_no": "5300",
			}
		)
		tax_row = frappe._dict(
			{
				"account": "VAT Input 7 - _C",
				"debit_in_account_currency": 19.85,
				"credit_in_account_currency": 0,
				"custom_datev_auto_tax": 1,
				"custom_item_tax_template": "DE 7 VSt",
			}
		)
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-GROSS",
				"company": "My Company",
				"accounts": [
					frappe._dict(
						{
							"account": "Creditors - _C",
							"party_type": "Supplier",
							"party": "Supplier A",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 303.41,
						}
					),
					business,
					tax_row,
				],
			}
		)
		voucher_rows = [
			{
				"Belegdatum": "2026-01-15",
				"Belegfeld 1": "ACC-JV-2026-GROSS",
				"Beleginfo - Art 1": "Journal Entry",
			}
		]

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Creditors - _C": "Payable",
					"Purchase - _C": "Expense",
					"VAT Input 7 - _C": "Tax",
				}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70217",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT Input 7 - _C",
			),
			patch(
				"datev.datev.journal_entry.get_item_tax_template_details",
				return_value={"tax_rate": 7, "tax_account": "VAT Input 7 - _C", "bu_schluessel": "5"},
			),
		):
			gross_grouped = get_grouped_journal_entry_rows(
				"ACC-JV-2026-GROSS",
				voucher_rows,
				{
					"company": "My Company",
					"against_account": "9999",
					"invoice_amount_basis": "gross",
				},
			)
			net_grouped = get_grouped_journal_entry_rows(
				"ACC-JV-2026-GROSS",
				voucher_rows,
				{
					"company": "My Company",
					"against_account": "9999",
					"invoice_amount_basis": "net",
				},
			)

		self.assertEqual(len(gross_grouped), 1)
		self.assertEqual(float(gross_grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 303.41)
		self.assertEqual(float(net_grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 283.56)

	def test_sync_journal_entry_header_datev_account_no_from_party(self):
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": "My Company",
				"accounts": [
					{
						"account": "Debtors - _C",
						"party_type": "Customer",
						"party": "Customer A",
						"debit_in_account_currency": 119,
						"credit_in_account_currency": 0,
					},
					{
						"account": "Sales - _C",
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 100,
						"custom_item_tax_template": "DE 19 USt",
					},
				],
			}
		)

		with (
			patch(
				"datev.datev.journal_entry.frappe.db.get_value",
				side_effect=lambda doctype, filters, fieldname, *args, **kwargs: {
					("Party Account", "debtor_creditor_number"): "10111",
				}.get((doctype, fieldname)),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Debtors - _C": "Receivable",
					"Sales - _C": "Income",
				}.get(account, ""),
			),
			patch(
				"datev.datev.journal_entry.get_journal_entry_account_type",
				side_effect=lambda account: {
					"Debtors - _C": "Receivable",
					"Sales - _C": "Income",
				}.get(account, ""),
			),
		):
			sync_journal_entry_header_datev_account_no(doc)

		self.assertEqual(doc.custom_datev_account_no, "10111")

	def make_transfer_doc(self, haben_account="Cash - _C"):
		return frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": "My Company",
				"custom_datev_account_no": "stale",
				"custom_datev_against_account_no": "stale",
				"accounts": [
					# Haben row first: header Account No must still be the Soll side
					{
						"account": haben_account,
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 100,
					},
					{
						"account": "Bank - _C",
						"debit_in_account_currency": 100,
						"credit_in_account_currency": 0,
					},
				],
			}
		)

	def sync_transfer_header(self, doc, account_types=None):
		account_numbers = {"Bank - _C": "1800", "Cash - _C": "1600", "Sales - _C": "4400"}
		account_types = account_types or {}
		root_types = {"Bank - _C": "Asset", "Cash - _C": "Asset", "Sales - _C": "Income"}
		with (
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_root_type",
				side_effect=lambda account: root_types.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				return_value=False,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: account_types.get(account, ""),
			),
			patch(
				"datev.datev.journal_entry.get_journal_entry_export_account_number",
				side_effect=lambda row: account_numbers.get(row.account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_export_account_number",
				side_effect=lambda row: account_numbers.get(row.account, ""),
			),
		):
			sync_journal_entry_header_datev_account_no(doc)
			return get_journal_entry_datev_preview(doc)

	def test_sync_header_sets_soll_and_haben_account_for_party_less_transfer(self):
		doc = self.make_transfer_doc()

		preview = self.sync_transfer_header(doc)

		self.assertEqual(doc.custom_datev_account_no, "1800")
		self.assertEqual(doc.custom_datev_against_account_no, "1600")
		self.assertTrue(preview["grouped"])
		self.assertEqual(preview["rows"], 1)
		self.assertEqual(preview["party_account_type"], "Both")

	def test_sync_header_sets_accounts_for_party_less_cash_booking(self):
		# GitLab #86: Bank an Erlöse; same orientation as the export row
		doc = self.make_transfer_doc(haben_account="Sales - _C")

		preview = self.sync_transfer_header(
			doc, account_types={"Bank - _C": "Bank", "Sales - _C": "Income Account"}
		)

		self.assertEqual(doc.custom_datev_account_no, "1800")
		self.assertEqual(doc.custom_datev_against_account_no, "4400")
		self.assertTrue(preview["grouped"])

	def test_sync_header_ignores_party_type_without_party(self):
		# GitLab #86: a leftover Party Type with an empty Party is no party
		doc = self.make_transfer_doc()
		doc.accounts[0].party_type = "Customer"

		preview = self.sync_transfer_header(doc)

		self.assertEqual(doc.custom_datev_account_no, "1800")
		self.assertEqual(doc.custom_datev_against_account_no, "1600")
		self.assertTrue(preview["grouped"])
		self.assertTrue(is_party_less_journal_entry(doc))

	def sync_party_pair_header(self, counter_account, counter_root_type):
		# GitLab #87: opening entry, Kreditor against 9009 Saldenvorträge Kreditoren
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": "My Company",
				"custom_datev_account_no": "stale",
				"custom_datev_against_account_no": "stale",
				"accounts": [
					{
						"account": "Creditors - _C",
						"party_type": "Supplier",
						"party": "Gartenbau",
						"debit_in_account_currency": 0,
						"credit_in_account_currency": 100,
					},
					{
						"account": counter_account,
						"debit_in_account_currency": 100,
						"credit_in_account_currency": 0,
					},
				],
			}
		)
		account_numbers = {"Saldo Kreditoren - _C": "9009", "Sales - _C": "4400"}
		root_types = {"Creditors - _C": "Liability", counter_account: counter_root_type}
		with (
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_root_type",
				side_effect=lambda account: root_types.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				return_value=False,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Creditors - _C": "Payable"}.get(account, ""),
			),
			patch(
				"datev.datev.journal_entry.get_journal_entry_export_account_number",
				side_effect=lambda row: account_numbers.get(row.account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_export_account_number",
				side_effect=lambda row: account_numbers.get(row.account, ""),
			),
			patch(
				"datev.datev.journal_entry.frappe.db.get_value",
				return_value="70091",
			),
		):
			sync_journal_entry_header_datev_account_no(doc)
			return doc, get_journal_entry_datev_preview(doc)

	def test_sync_header_sets_counter_account_for_party_pair(self):
		doc, preview = self.sync_party_pair_header("Saldo Kreditoren - _C", "Equity")

		self.assertEqual(doc.custom_datev_account_no, "70091")
		self.assertEqual(doc.custom_datev_against_account_no, "9009")
		self.assertTrue(preview["grouped"])
		self.assertEqual(preview["rows"], 1)
		self.assertEqual(preview["party_account_type"], "Payable")

	def test_sync_header_party_against_income_keeps_against_empty(self):
		# No party pair: the party grouping with Item Tax Template applies as before
		doc, preview = self.sync_party_pair_header("Sales - _C", "Income")

		self.assertEqual(doc.custom_datev_account_no, "70091")
		self.assertEqual(doc.custom_datev_against_account_no, "")
		self.assertEqual(preview["rows"], 0)

	def test_sync_header_stays_empty_for_one_account_against_itself(self):
		# Header 1200/1200 would let the Journal Entry - Both mapping overwrite 9090
		doc = self.make_transfer_doc(haben_account="Bank - _C")

		preview = self.sync_transfer_header(doc)

		self.assertEqual(doc.custom_datev_account_no, "")
		self.assertEqual(doc.custom_datev_against_account_no, "")
		self.assertFalse(preview["grouped"])

	def test_sync_header_clears_against_account_for_non_transfer_shape(self):
		# Without a Cash/Bank account type the Bank row is a plain asset (#86 does not apply)
		doc = self.make_transfer_doc(haben_account="Sales - _C")

		preview = self.sync_transfer_header(doc)

		self.assertEqual(doc.custom_datev_account_no, "")
		self.assertEqual(doc.custom_datev_against_account_no, "")
		self.assertFalse(preview["grouped"])
		self.assertTrue(preview["party_less"])


class TestJournalEntryDatevAccess(IntegrationTestCase):
	def test_form_endpoints_require_journal_entry_access(self):
		from datev.datev.journal_entry import (
			get_item_tax_template_details_for_form,
			get_journal_entry_datev_preview,
			sync_journal_entry_datev_tax_lines,
		)

		with patch(
			"datev.datev.journal_entry.frappe.has_permission",
			side_effect=frappe.PermissionError,
		):
			with self.assertRaises(frappe.PermissionError):
				get_item_tax_template_details_for_form("DE 19 USt", "My Company")
			with self.assertRaises(frappe.PermissionError):
				sync_journal_entry_datev_tax_lines('{"doctype": "Journal Entry"}')
			with self.assertRaises(frappe.PermissionError):
				get_journal_entry_datev_preview('{"doctype": "Journal Entry"}')
