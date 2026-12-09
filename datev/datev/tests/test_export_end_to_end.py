# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Buchungsstapel rows from real documents, without patched seams."""

from decimal import Decimal
from unittest import TestCase

import frappe
from frappe.utils import today

from datev.datev.report.datev.datev import get_transactions, prepare_buchungsstapel_transactions
from datev.datev.report.datev.test_datev import (
	make_company,
	make_customer_with_account,
	make_datev_settings,
	make_item,
	setup_fiscal_year,
)
from datev.install import create_default_datev_mappings


UMSATZ = "Umsatz (ohne Soll/Haben-Kz)"
KONTO = "Konto"
GEGENKONTO = "Gegenkonto (ohne BU-Schlüssel)"


def export_filters(company, amount_basis="net"):
	return {
		"company": company,
		"from_date": today(),
		"to_date": today(),
		"against_account": "9999",
		"opening_account": "9998",
		"invoice_amount_basis": amount_basis,
		"payment_line_mode": "per_invoice",
		"payment_belegfeld_1": "payment_entry",
		"include_cancelled": 0,
		"storno_mode": "",
	}


def make_item_tax_template(title, company, tax_account, rate):
	name = f"{title} - {company.abbr}"
	if not frappe.db.exists("Item Tax Template", name):
		frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": title,
				"company": company.name,
				"taxes": [{"tax_type": tax_account, "tax_rate": rate}],
			}
		).insert()
	return name


class EndToEndCase(TestCase):
	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		self.customer = make_customer_with_account("_Test Kunde GmbH", self.company)
		make_datev_settings(self.company)
		create_default_datev_mappings()
		setup_fiscal_year()
		self.receivable = self.customer.accounts[0].account
		self.income_account = frappe.db.get_value(
			"Account", {"account_number": "4200", "company": self.company.name}, "name"
		)

	def rows_of(self, voucher_no, amount_basis="net"):
		rows = prepare_buchungsstapel_transactions(export_filters(self.company.name, amount_basis))
		return [row for row in rows if row.get("Beleginfo - Inhalt 1") == voucher_no]


class TestPartyJournalEntryExport(EndToEndCase):
	"""A two-row Journal Entry with a party exports one booking, not a Debitor against itself."""

	def test_two_row_journal_entry_exports_one_row(self):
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
					{"account": self.income_account, "credit_in_account_currency": 100},
				],
			}
		).insert()
		journal_entry.submit()

		rows = self.rows_of(journal_entry.name)

		self.assertEqual(len(rows), 1, rows)
		self.assertNotEqual(rows[0][KONTO], rows[0][GEGENKONTO])
		self.assertEqual(Decimal(str(rows[0][UMSATZ])), Decimal("100"))
		self.assertEqual({rows[0][KONTO], rows[0][GEGENKONTO]}, {"4200", "10001"})


class TestGrossInvoiceRounding(EndToEndCase):
	"""Gross Umsatz of a group is rounded once, so it matches the posted receivable."""

	def test_three_items_at_19_percent(self):
		# Three different items: ERPNext v16 refuses the same item twice in one invoice by default.
		items = [make_item(f"_Test Item {n}", self.company) for n in range(1, 4)]
		tax_account = frappe.db.get_value(
			"Account", {"account_number": "3806", "company": self.company.name}, "name"
		)
		# The gross basis takes the rate from the item's Item Tax Template
		template = make_item_tax_template("_Test USt 19", self.company, tax_account, 19)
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
						"rate": 33.33,
						"item_tax_template": template,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
					for item in items
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": tax_account,
						"description": "USt 19 %",
						"rate": 19,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()
		self.assertEqual(Decimal(str(invoice.base_grand_total)), Decimal("118.99"))

		rows = self.rows_of(invoice.name, amount_basis="gross")

		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(Decimal(str(rows[0][UMSATZ])), Decimal("118.99"))


class TestFallthroughPartyRowKonto(EndToEndCase):
	"""A raw party row books on the Personenkonto, not on the Sammelkonto (GitLab #72)."""

	def test_party_row_on_sammelkonto_uses_debitor_number(self):
		sammelkonto = frappe.db.get_value(
			"Account", {"account_number": "1200", "company": self.company.name}, "name"
		)
		customer_name = "_Test Kunde Sammelkonto"
		if not frappe.db.exists("Customer", customer_name):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": customer_name,
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"accounts": [
						{
							"company": self.company.name,
							"account": sammelkonto,
							"debtor_creditor_number": "10012",
						}
					],
				}
			).insert()

		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company.name,
				"posting_date": today(),
				"accounts": [
					{
						"account": sammelkonto,
						"party_type": "Customer",
						"party": customer_name,
						"debit_in_account_currency": 50,
					},
					{"account": self.income_account, "credit_in_account_currency": 50},
				],
			}
		).insert()
		journal_entry.submit()

		# The raw GL rows, before any grouping: what a voucher that cannot be grouped exports
		raw_rows = [
			row
			for row in get_transactions(export_filters(self.company.name))
			if row.get("Beleginfo - Inhalt 1") == journal_entry.name
		]

		konto_by_party = {row.get("Beleginfo - Inhalt 3") or "": row[KONTO] for row in raw_rows}
		self.assertEqual(konto_by_party, {customer_name: "10012", "": "4200"}, raw_rows)

		# After the Mapping the income row carries the booking against the Debitor;
		# the party row would book the Debitor against itself and is left out
		rows = self.rows_of(journal_entry.name)
		self.assertEqual([(row[KONTO], row[GEGENKONTO]) for row in rows], [("4200", "10012")], rows)


class TestPaymentEntryWithDeduction(EndToEndCase):
	"""A Payment Entry with a deduction keeps its raw GL rows, untouched by the Mapping (GitLab #74)."""

	def test_deduction_rows_keep_their_own_amounts(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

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
						"rate": 118.99,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()

		bank = frappe.db.get_value(
			"Account", {"account_number": "1800", "company": self.company.name}, "name"
		)
		charges = frappe.db.get_value(
			"Account", {"account_number": "6855", "company": self.company.name}, "name"
		)
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=bank)
		payment.posting_date = today()
		payment.reference_no = "_Test #74"
		payment.reference_date = today()
		payment.paid_amount = 118
		payment.received_amount = 118
		payment.append(
			"deductions", {"account": charges, "cost_center": self.company.cost_center, "amount": 0.99}
		)
		payment.insert()
		payment.submit()

		rows = self.rows_of(payment.name)

		booked = sorted(
			(row[KONTO], row["Soll/Haben-Kennzeichen"], Decimal(str(row[UMSATZ]))) for row in rows
		)
		self.assertEqual(
			booked,
			[
				("10001", "H", Decimal("118.99")),
				("1800", "S", Decimal("118")),
				("6855", "S", Decimal("0.99")),
			],
			rows,
		)
		# Ungrouped rows book against the temporary account, which nets to zero
		self.assertEqual({row[GEGENKONTO] for row in rows}, {"9999"}, rows)
