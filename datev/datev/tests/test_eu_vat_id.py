# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Customer VAT ID on EU Sales Invoice rows, Buchungsstapel field 40 (GitLab #101)."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from datev.datev.report.datev.datev import (
	EU_VAT_ID_COLUMN,
	get_sales_invoice_eu_vat_ids,
	normalize_eu_vat_id,
	set_eu_vat_id_on_invoice_rows,
)
from datev.datev.tests.test_datev_csv import booking, data_lines, render_transactions
from datev.utils.datev_constants import TRANSACTION_COLUMNS


DATEV = "datev.datev.report.datev.datev"


def row(voucher_no, voucher_type="Sales Invoice", **flags):
	values = {"Belegfeld 1": voucher_no, "Beleginfo - Art 1": voucher_type}
	values.update(flags)
	return values


class TestNormalizeEuVatId(TestCase):
	def test_spaces_dots_and_case_are_removed(self):
		self.assertEqual(normalize_eu_vat_id("atu 1234.5678"), "ATU12345678")

	def test_greece_is_written_as_el(self):
		self.assertEqual(normalize_eu_vat_id("GR123456789"), "EL123456789")

	def test_northern_ireland_counts(self):
		self.assertEqual(normalize_eu_vat_id("XI123456789"), "XI123456789")

	def test_german_non_eu_and_empty_give_nothing(self):
		for value in ("DE123456789", "CHE-123.456.789", "GB123456789", "", None, "12345"):
			self.assertIsNone(normalize_eu_vat_id(value), value)

	def test_cut_to_field_length(self):
		self.assertEqual(len(normalize_eu_vat_id("NL" + "1" * 20)), 15)

	def test_column_is_field_40(self):
		self.assertEqual(TRANSACTION_COLUMNS.index(EU_VAT_ID_COLUMN) + 1, 40)


class TestSetEuVatIdOnInvoiceRows(TestCase):
	def test_only_sales_invoice_item_rows_get_it(self):
		item = row("SINV-1", _datev_invoice_row=True)
		settlement = row("SINV-1", _datev_settlement_row=True)
		purchase = row("PINV-1", "Purchase Invoice", _datev_invoice_row=True)
		payment = row("PE-1", "Payment Entry")

		with patch(f"{DATEV}.get_sales_invoice_eu_vat_ids", return_value={"SINV-1": "ATU12345678"}) as get:
			set_eu_vat_id_on_invoice_rows([item, settlement, purchase, payment], {"ust_idnr_field": "tax_id"})

		get.assert_called_once_with({"SINV-1"}, "tax_id")
		self.assertEqual(item[EU_VAT_ID_COLUMN], "ATU12345678")
		for other in (settlement, purchase, payment):
			self.assertNotIn(EU_VAT_ID_COLUMN, other)

	def test_no_invoice_rows_no_query(self):
		with patch(f"{DATEV}.get_sales_invoice_eu_vat_ids") as get:
			set_eu_vat_id_on_invoice_rows([row("PE-1", "Payment Entry")], {})
		get.assert_not_called()


class TestGetSalesInvoiceEuVatIds(TestCase):
	def get_all(self, invoices, customers=()):
		def fake(doctype, **kwargs):
			return [frappe._dict(r) for r in (invoices if doctype == "Sales Invoice" else customers)]

		return fake

	def run_with(self, invoices, customers=(), field="custom_ust_idnr"):
		meta = MagicMock()
		meta.has_field.return_value = True
		with (
			patch(f"{DATEV}.frappe.get_all", side_effect=self.get_all(invoices, customers)),
			patch(f"{DATEV}.frappe.get_meta", return_value=meta),
		):
			return get_sales_invoice_eu_vat_ids({inv["name"] for inv in invoices}, field)

	def test_invoice_tax_id_beats_customer(self):
		result = self.run_with(
			[{"name": "SINV-1", "customer": "Wien GmbH", "tax_id": "ATU 1111 1111"}],
			[{"name": "Wien GmbH", "custom_ust_idnr": "ATU22222222"}],
		)
		self.assertEqual(result, {"SINV-1": "ATU11111111"})

	def test_customer_field_is_the_fallback(self):
		result = self.run_with(
			[{"name": "SINV-1", "customer": "Wien GmbH", "tax_id": ""}],
			[{"name": "Wien GmbH", "custom_ust_idnr": "ATU22222222"}],
		)
		self.assertEqual(result, {"SINV-1": "ATU22222222"})

	def test_german_customer_gets_nothing(self):
		result = self.run_with([{"name": "SINV-1", "customer": "Berlin GmbH", "tax_id": "DE123456789"}])
		self.assertEqual(result, {})


class TestEuVatIdInCsv(TestCase):
	def test_written_quoted_in_field_40(self):
		row = booking()
		row[EU_VAT_ID_COLUMN] = "ATU12345678"
		fields = data_lines(render_transactions([row]))[0]
		self.assertEqual(fields[39], '"ATU12345678"')
