"""Payment Entries that settle several invoices or credit notes (#19)."""

from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev import datev as report
from datev.utils.datev_amount import quantize_amount


UMSATZ = report.UMSATZ_COLUMN
KONTO = report.KONTO_COLUMN
GEGENKONTO = report.GEGENKONTO_COLUMN
PAYMENT = "PE-0001"


def gl_row(amount, indicator, konto, against=None, party_type="Customer"):
	return {
		# Like get_transactions: GL amounts are two-decimal Decimals
		UMSATZ: quantize_amount(amount),
		"Soll/Haben-Kennzeichen": indicator,
		KONTO: konto,
		GEGENKONTO: "9090",
		"BU-Schlüssel": "",
		"Belegdatum": "2026-11-15",
		"Belegfeld 1": PAYMENT,
		"Beleginfo - Art 1": "Payment Entry",
		"Beleginfo - Inhalt 1": PAYMENT,
		"Beleginfo - Art 2": "Sales Invoice" if against else None,
		"Beleginfo - Inhalt 2": against or (PAYMENT if party_type else None),
		"Beleginfo - Art 3": party_type,
	}


def payment_doc(payment_type="Receive"):
	accounts = ("1800", "10000") if payment_type == "Receive" else ("70000", "1800")
	return frappe._dict(
		name=PAYMENT,
		payment_type=payment_type,
		party_type="Customer" if payment_type == "Receive" else "Supplier",
		party="_Test Party",
		company="_Test GmbH",
		custom_datev_account_no=accounts[0],
		custom_datev_against_account_no=accounts[1],
		custom_bu_schlussel="80" if payment_type == "Receive" else "90",
		paid_amount=70,
	)


def receive_invoice_and_credit_note():
	"""Payment 70,00 for invoice SINV-0001 (100,00) and credit note SINV-0002 (-30,00)."""
	return [
		gl_row(70, "S", "1800", party_type=None),
		gl_row(30, "S", "10000", against="SINV-0002"),
		gl_row(100, "H", "10000", against="SINV-0001"),
	]


def summary(rows):
	return [
		(
			str(row[UMSATZ]),
			row["Soll/Haben-Kennzeichen"],
			row[KONTO],
			row[GEGENKONTO],
			row.get(report.PAYMENT_REFERENCE_KEY),
		)
		for row in rows
	]


class PaymentLinesTestCase(TestCase):
	def group(self, voucher_rows, payment_type="Receive", **filters):
		with patch.object(report, "load_voucher_doc", return_value=payment_doc(payment_type)):
			return report.get_grouped_payment_entry_rows(PAYMENT, voucher_rows, filters)


class TestPaymentLines(PaymentLinesTestCase):
	def test_per_invoice_exports_one_line_per_document(self):
		rows = self.group(receive_invoice_and_credit_note(), payment_line_mode="per_invoice")
		self.assertEqual(
			summary(rows),
			[("30.00", "H", "1800", "10000", "SINV-0002"), ("100.00", "S", "1800", "10000", "SINV-0001")],
		)
		self.assertTrue(all(row[report.ROW_KIND_KEY] == report.ROW_KIND_PAYMENT_LINE for row in rows))

	def test_per_invoice_is_the_default(self):
		self.assertEqual(len(self.group(receive_invoice_and_credit_note())), 2)

	def test_per_payment_exports_one_net_line(self):
		rows = self.group(receive_invoice_and_credit_note(), payment_line_mode="per_payment")
		self.assertEqual(summary(rows), [("70.00", "S", "1800", "10000", None)])
		self.assertIsNone(rows[0]["Beleginfo - Inhalt 2"])

	def test_two_invoices_and_an_unallocated_amount(self):
		rows = self.group(
			[
				gl_row(250, "S", "1800", party_type=None),
				gl_row(100, "H", "10000", against="SINV-0001"),
				gl_row(120, "H", "10000", against="SINV-0003"),
				gl_row(30, "H", "10000"),
			]
		)
		self.assertEqual(
			summary(rows),
			[
				("100.00", "S", "1800", "10000", "SINV-0001"),
				("120.00", "S", "1800", "10000", "SINV-0003"),
				("30.00", "S", "1800", "10000", None),
			],
		)

	def test_pay_with_debit_note_mirrors_receive(self):
		rows = self.group(
			[
				gl_row(80, "H", "1800", party_type=None),
				gl_row(100, "S", "70000", against="PINV-0001", party_type="Supplier"),
				gl_row(20, "H", "70000", against="PINV-0002", party_type="Supplier"),
			],
			payment_type="Pay",
		)
		self.assertEqual(
			summary(rows),
			[("100.00", "S", "70000", "1800", "PINV-0001"), ("20.00", "H", "70000", "1800", "PINV-0002")],
		)
		self.assertEqual(rows[0][report.PARTY_COLUMN_KEY], KONTO)

	def test_rows_that_do_not_net_to_the_bank_stay_raw(self):
		voucher_rows = receive_invoice_and_credit_note()
		voucher_rows[0][UMSATZ] = Decimal("60.00")
		self.assertEqual(self.group(voucher_rows), voucher_rows)

	def test_extra_non_party_row_stays_raw(self):
		"""A deduction (Skonto) adds a second non-party row; that case is #21."""
		voucher_rows = [
			gl_row(97, "S", "1800", party_type=None),
			gl_row(3, "S", "4730", party_type=None),
			gl_row(100, "H", "10000", against="SINV-0001"),
		]
		self.assertEqual(self.group(voucher_rows), voucher_rows)

	def test_single_invoice_payment_is_unchanged(self):
		rows = self.group(
			[gl_row(100, "S", "1800", party_type=None), gl_row(100, "H", "10000", against="SINV-0001")]
		)
		self.assertEqual(summary(rows), [("100.00", "S", "1800", "10000", "SINV-0001")])
		self.assertEqual(rows[0][report.ROW_KIND_KEY], report.ROW_KIND_PAYMENT)


class TestPaymentLineMapping(PaymentLinesTestCase):
	def map(self, rows):
		mappings = [
			{"map_to_field": "paid_amount", "map_to_column": UMSATZ},
			{"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"},
		]
		values = {"paid_amount": 70, "custom_bu_schlussel": "80"}
		with (
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "load_voucher_doc", return_value=payment_doc()),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=mappings),
			patch.object(
				report,
				"resolve_map_to_value",
				side_effect=lambda voucher_doc, map_to_field, **kw: values[map_to_field],
			),
		):
			return report.apply_buchungsstapel_mapping(rows, {"company": "_Test GmbH"})

	def test_mapping_keeps_allocated_amounts_and_sets_bu(self):
		rows = self.map(self.group(receive_invoice_and_credit_note()))
		self.assertEqual(
			[(str(row[UMSATZ]), row["BU-Schlüssel"]) for row in rows], [("30.00", "80"), ("100.00", "80")]
		)

	def test_belegfeld_1_setting(self):
		rows = self.group(receive_invoice_and_credit_note())
		self.assertEqual(
			[
				row["Belegfeld 1"]
				for row in report.apply_payment_entry_belegfeld_1(
					[dict(r) for r in rows], {"payment_belegfeld_1": "payment_entry"}
				)
			],
			[PAYMENT, PAYMENT],
		)
		switched = report.apply_payment_entry_belegfeld_1(rows, {"payment_belegfeld_1": "invoice"})
		self.assertEqual([row["Belegfeld 1"] for row in switched], ["SINV-0002", "SINV-0001"])
		self.assertEqual({row["Beleginfo - Inhalt 1"] for row in switched}, {PAYMENT})

	def test_pipeline_maps_before_switching_belegfeld_1(self):
		filters = {
			"company": "_Test GmbH",
			"against_account": "9090",
			"payment_line_mode": "per_invoice",
			"payment_belegfeld_1": "invoice",
		}
		mappings = [{"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"}]
		with (
			patch.object(report, "get_transactions", return_value=receive_invoice_and_credit_note()),
			# The mapping finds the voucher only by the Payment Entry number
			patch.object(
				report,
				"load_voucher_doc",
				side_effect=lambda dt, dn: payment_doc() if dn == PAYMENT else None,
			),
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=mappings),
			patch.object(report, "resolve_map_to_value", return_value="80"),
		):
			rows = report.prepare_buchungsstapel_transactions(filters)

		self.assertEqual(
			[
				(row["Belegfeld 1"], str(row[UMSATZ]), row["Soll/Haben-Kennzeichen"], row["BU-Schlüssel"])
				for row in rows
			],
			[("SINV-0002", "30.00", "H", "80"), ("SINV-0001", "100.00", "S", "80")],
		)


class TestPaymentLineSettings(TestCase):
	def test_defaults_and_pass_through(self):
		def values(settings):
			with patch.object(report.frappe, "get_cached_doc", return_value=frappe._dict(settings)):
				return report.get_datev_export_filter_values("_Test GmbH")

		blank = values({"temporary_against_account_number": "9090"})
		self.assertEqual(
			(blank["payment_line_mode"], blank["payment_belegfeld_1"]), ("per_invoice", "payment_entry")
		)
		chosen = values({"payment_line_mode": "per_payment", "payment_belegfeld_1": "invoice"})
		self.assertEqual(
			(chosen["payment_line_mode"], chosen["payment_belegfeld_1"]), ("per_payment", "invoice")
		)
