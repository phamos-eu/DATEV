# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Leistungsdatum (#115) and Datum Zuord. Steuerperiode (#116) from the invoice date (GitLab #105)."""

from unittest import TestCase
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from frappe.utils import add_days, getdate, today

from datev.datev.report.datev.datev import prepare_buchungsstapel_transactions
from datev.datev.report.datev.test_datev import (
	make_company,
	make_customer_with_account,
	make_datev_settings,
	make_item,
)
from datev.datev.tests.test_datev_csv import column, data_lines
from datev.install import create_default_datev_mappings
from datev.utils.datev_constants import Transactions
from datev.utils.datev_csv import get_datev_csv


LEISTUNGSDATUM = "Leistungsdatum"
STEUERPERIODE = "Datum Zuord. Steuerperiode"


def make_fiscal_year_for(date):
	"""Fiscal Year of the given date's calendar year, so back-dated invoices can be posted."""
	date = getdate(date)
	if not frappe.db.exists(
		"Fiscal Year", {"year_start_date": ("<=", date), "year_end_date": (">=", date), "disabled": 0}
	):
		year = str(date.year)
		frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": year,
				"year_start_date": f"{year}-01-01",
				"year_end_date": f"{year}-12-31",
			}
		).insert()


def make_supplier(supplier_name):
	if not frappe.db.exists("Supplier", supplier_name):
		frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": supplier_name,
				"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}, "name"),
			}
		).insert()
	return supplier_name


def make_service_item(item_code):
	if not frappe.db.exists("Item", item_code):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"item_group": "All Item Groups",
				"is_stock_item": 0,
				"is_purchase_item": 1,
				"is_sales_item": 1,
			}
		).insert()
	return item_code


def dates(row):
	return row.get(LEISTUNGSDATUM), row.get(STEUERPERIODE)


class TestLeistungsdatum(TestCase):
	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		self.customer = make_customer_with_account("_Test Kunde GmbH", self.company)
		make_datev_settings(self.company)
		create_default_datev_mappings()
		self.invoice_date = getdate(add_days(today(), -20))
		self.payment_date = getdate(today())
		make_fiscal_year_for(self.invoice_date)
		make_fiscal_year_for(self.payment_date)
		self.receivable = self.customer.accounts[0].account
		self.income_account = self.account("4200")
		self.bank = self.account("1800")

	def account(self, number):
		return frappe.db.get_value(
			"Account", {"account_number": number, "company": self.company.name}, "name"
		)

	def export(self, **filters):
		return prepare_buchungsstapel_transactions(
			{
				"company": self.company.name,
				"from_date": self.invoice_date,
				"to_date": self.payment_date,
				"against_account": "9999",
				"opening_account": "9998",
				"invoice_amount_basis": "net",
				"payment_line_mode": "per_invoice",
				"payment_belegfeld_1": "payment_entry",
				"include_cancelled": 0,
				"storno_mode": "",
				**filters,
			}
		)

	def rows_of(self, voucher_no, **filters):
		rows = [row for row in self.export(**filters) if row.get("Beleginfo - Inhalt 1") == voucher_no]
		self.assertTrue(rows, voucher_no)
		return rows

	def make_sales_invoice(self, posting_date, rate=100):
		item = make_item("_Test Item", self.company)
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company.name,
				"customer": self.customer.name,
				"posting_date": posting_date,
				"set_posting_time": 1,
				"due_date": add_days(posting_date, 14),
				"debit_to": self.receivable,
				"currency": self.company.default_currency,
				"items": [
					{
						"item_code": item.name,
						"qty": 1,
						"rate": rate,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()
		return invoice

	def make_payment(self, invoice):
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=self.bank)
		payment.posting_date = self.payment_date
		payment.reference_no = "_Test #105"
		payment.reference_date = self.payment_date
		return payment

	def test_sales_invoice_rows_carry_the_invoice_date(self):
		invoice = self.make_sales_invoice(self.invoice_date)

		for row in self.rows_of(invoice.name):
			self.assertEqual(dates(row), (self.invoice_date, self.invoice_date), row)

	def test_mapping_on_leistungsdatum_still_wins(self):
		invoice = self.make_sales_invoice(self.invoice_date)
		mappings = {"Sales Invoice": [frappe._dict(map_to_field="due_date", map_to_column=LEISTUNGSDATUM)]}

		with patch("datev.datev.report.datev.datev.get_buchungsstapel_mappings", return_value=mappings):
			rows = self.rows_of(invoice.name)

		for row in rows:
			self.assertEqual(getdate(row[LEISTUNGSDATUM]), getdate(invoice.due_date), row)
			self.assertEqual(row[STEUERPERIODE], self.invoice_date, row)

	def test_sales_return_rows_carry_the_return_date(self):
		invoice = self.make_sales_invoice(self.invoice_date)
		credit_note = make_sales_return(invoice.name)
		credit_note.posting_date = self.payment_date
		credit_note.set_posting_time = 1
		credit_note.insert()
		credit_note.submit()

		for row in self.rows_of(credit_note.name):
			self.assertEqual(dates(row), (self.payment_date, self.payment_date), row)

	def test_purchase_invoice_rows_carry_the_invoice_date(self):
		invoice = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": self.company.name,
				"supplier": make_supplier("_Test Lieferant GmbH"),
				"posting_date": self.invoice_date,
				"set_posting_time": 1,
				"bill_no": "_Test ER-105",
				"bill_date": add_days(self.invoice_date, -3),
				"due_date": self.invoice_date,
				"currency": self.company.default_currency,
				"items": [
					{
						"item_code": make_service_item("_Test Leistung"),
						"qty": 1,
						"rate": 50,
						"expense_account": self.account("6855"),
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()

		for row in self.rows_of(invoice.name):
			# posting_date, not the supplier's bill_date
			self.assertEqual(dates(row), (self.invoice_date, self.invoice_date), row)

	def test_payment_row_takes_the_paid_invoice_date(self):
		invoice = self.make_sales_invoice(self.invoice_date)
		payment = self.make_payment(invoice)
		payment.insert()
		payment.submit()

		rows = self.rows_of(payment.name)

		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(dates(rows[0]), (self.invoice_date, self.invoice_date))

		# In the file: Belegdatum is the payment's own date, 115/116 the invoice's
		with patch("datev.utils.datev_csv.get_header", return_value=['"EXTF"']):
			csv_bytes = get_datev_csv(rows, {"umsatz_decimal_separator": ","}, Transactions)
		(fields,) = data_lines(csv_bytes)
		self.assertEqual(fields[column("Belegdatum")], self.payment_date.strftime("%d%m"))
		self.assertEqual(fields[column(LEISTUNGSDATUM)], self.invoice_date.strftime("%d%m%Y"))
		self.assertEqual(fields[column(STEUERPERIODE)], self.invoice_date.strftime("%d%m%Y"))

	def make_payment_of_two_invoices(self):
		first = self.make_sales_invoice(self.invoice_date, rate=100)
		second_date = getdate(add_days(self.invoice_date, 5))
		second = self.make_sales_invoice(second_date, rate=40)

		payment = self.make_payment(first)
		payment.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": second.name,
				"allocated_amount": 40,
			},
		)
		payment.paid_amount = payment.received_amount = 140
		payment.insert()
		payment.submit()
		return payment, {first.name: self.invoice_date, second.name: second_date}

	def test_payment_of_two_invoices_per_invoice_takes_each_date(self):
		payment, invoice_dates = self.make_payment_of_two_invoices()

		rows = self.rows_of(payment.name, payment_line_mode="per_invoice")

		self.assertEqual(
			{row["Beleginfo - Inhalt 2"]: dates(row) for row in rows},
			{name: (date, date) for name, date in invoice_dates.items()},
		)

	def test_payment_of_two_invoices_on_one_line_has_no_date(self):
		payment, _invoice_dates = self.make_payment_of_two_invoices()

		rows = self.rows_of(payment.name, payment_line_mode="per_payment")

		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(dates(rows[0]), (None, None))

	def test_payment_without_invoice_and_journal_entry_have_no_date(self):
		advance = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"company": self.company.name,
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": self.customer.name,
				"posting_date": self.payment_date,
				"paid_from": self.receivable,
				"paid_to": self.bank,
				"paid_amount": 30,
				"received_amount": 30,
				"reference_no": "_Test #105 advance",
				"reference_date": self.payment_date,
			}
		).insert()
		advance.submit()

		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company.name,
				"posting_date": self.payment_date,
				"accounts": [
					{"account": self.bank, "debit_in_account_currency": 10},
					{"account": self.income_account, "credit_in_account_currency": 10},
				],
			}
		).insert()
		journal_entry.submit()

		for voucher_no in (advance.name, journal_entry.name):
			for row in self.rows_of(voucher_no):
				self.assertFalse(any(dates(row)), row)
