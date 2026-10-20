import csv
import io
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev import datev as report
from datev.utils.datev_amount import DatevAmount, is_zero_amount, quantize_amount, to_datev_amount
from datev.utils.datev_constants import Transactions
from datev.utils.datev_csv import get_datev_csv


UMSATZ = "Umsatz (ohne Soll/Haben-Kz)"


class TestQuantizeAmount(TestCase):
	def test_accepts_all_input_types(self):
		for value in (Decimal("100"), 100, 100.0, "100", "100.0", "100,00"):
			with self.subTest(value=value):
				self.assertEqual(quantize_amount(value), Decimal("100.00"))

	def test_rounds_half_up_to_two_decimals(self):
		self.assertEqual(quantize_amount("12.345"), Decimal("12.35"))
		self.assertEqual(quantize_amount(0.125), Decimal("0.13"))
		self.assertEqual(quantize_amount(Decimal("0.1")), Decimal("0.10"))

	def test_parses_german_and_english_thousands_separators(self):
		self.assertEqual(quantize_amount("1.234,56"), Decimal("1234.56"))
		self.assertEqual(quantize_amount("1,234.56"), Decimal("1234.56"))
		self.assertEqual(quantize_amount(" 47 104,00 "), Decimal("47104.00"))

	def test_empty_values_stay_empty(self):
		for value in (None, "", "  ", float("nan")):
			with self.subTest(value=value):
				self.assertIsNone(quantize_amount(value))

	def test_text_that_is_no_number_raises(self):
		with self.assertRaises(ValueError):
			quantize_amount("abc")

	def test_zero_detection(self):
		self.assertTrue(is_zero_amount(0))
		self.assertTrue(is_zero_amount("0,004"))
		self.assertFalse(is_zero_amount(None))
		self.assertFalse(is_zero_amount(""))
		self.assertFalse(is_zero_amount("0.01"))


class TestDatevAmount(TestCase):
	def test_renders_decimal_comma_without_thousands_separator(self):
		self.assertEqual(str(to_datev_amount("1234.5")), "1234,50")
		self.assertEqual(str(to_datev_amount(47104)), "47104,00")
		self.assertIsNone(to_datev_amount(""))

	def test_csv_writer_leaves_it_unquoted(self):
		buffer = io.StringIO()
		csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_NONNUMERIC).writerow([DatevAmount("100.00"), "S"])
		self.assertEqual(buffer.getvalue().strip(), '100,00;"S"')


class TestDatevCsvUmsatz(TestCase):
	"""Umsatz must be written as 100,00 whatever type the grouping or mapping step produced."""

	def render_umsatz(self, amounts):
		rows = [
			{
				UMSATZ: amount,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1800",
				"Gegenkonto (ohne BU-Schlüssel)": "10000",
				"Belegdatum": "2026-10-01",
				"Belegfeld 1": f"PE-{index}",
			}
			for index, amount in enumerate(amounts)
		]
		with patch("datev.utils.datev_csv.get_header", return_value=['"EXTF"']):
			csv_data = get_datev_csv(data=rows, filters={}, csv_class=Transactions)

		# Skip the meta header and the column headings
		return [line.split(";")[0] for line in csv_data.decode("cp1252").split("\r\n")[2:] if line]

	def test_mixed_types_in_one_batch(self):
		self.assertEqual(
			self.render_umsatz([Decimal("100.00"), 119.0, "30.0", 100]),
			["100,00", "119,00", "30,00", "100,00"],
		)

	def test_two_decimals_and_no_thousands_separator(self):
		self.assertEqual(
			self.render_umsatz([Decimal("1234.5"), 47104.0, "12.345", Decimal("0.1")]),
			["1234,50", "47104,00", "12,35", "0,10"],
		)

	def test_only_floats_still_use_comma(self):
		self.assertEqual(self.render_umsatz([119.0, 30.5]), ["119,00", "30,50"])

	def test_missing_umsatz_stays_empty(self):
		# Umsatz is mandatory and always set by the pipeline; an empty cell is written as ""
		self.assertEqual(self.render_umsatz([None, ""]), ['""', '""'])


class TestPipelineAmounts(TestCase):
	def test_mapped_umsatz_is_numeric(self):
		for value, expected in ((303.41, "303.41"), ("303.41", "303.41"), ("1.234,56", "1234.56")):
			with self.subTest(value=value):
				result = report.normalize_mapped_value(value, map_to_column=UMSATZ)
				self.assertIsInstance(result, Decimal)
				self.assertEqual(result, Decimal(expected))

	def test_other_mapped_columns_stay_text(self):
		self.assertEqual(report.normalize_mapped_value(70000, map_to_column="Beleginfo - Inhalt 5"), "70000")

	def test_empty_mapped_umsatz_keeps_the_row_amount(self):
		row = {
			"Beleginfo - Art 1": "Payment Entry",
			"Belegfeld 1": "PE-0001",
			UMSATZ: Decimal("70.00"),
		}
		mapping = {"map_to_field": "paid_amount", "map_to_column": UMSATZ}
		with (
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "load_voucher_doc", return_value=frappe._dict(payment_type="Receive")),
			patch.object(report, "get_voucher_party_account_type", return_value="Receivable"),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=[mapping]),
			patch.object(report, "should_preserve_existing_mapped_value", return_value=False),
			patch.object(report, "resolve_map_to_value", return_value=""),
		):
			report.apply_buchungsstapel_mapping([row], {"company": "_Test GmbH"})

		self.assertEqual(row[UMSATZ], Decimal("70.00"))

	def test_text_mapped_to_umsatz_gives_a_clear_message(self):
		row = {"Beleginfo - Art 1": "Payment Entry", "Belegfeld 1": "PE-0001", UMSATZ: Decimal("70.00")}
		mapping = {"map_to_field": "remarks", "map_to_column": UMSATZ}
		with (
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "load_voucher_doc", return_value=frappe._dict(payment_type="Receive")),
			patch.object(report, "get_voucher_party_account_type", return_value="Receivable"),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=[mapping]),
			patch.object(report, "should_preserve_existing_mapped_value", return_value=False),
			patch.object(report, "resolve_map_to_value", return_value="Zahlung Oktober"),
			self.assertRaises(frappe.ValidationError) as raised,
		):
			report.apply_buchungsstapel_mapping([row], {"company": "_Test GmbH"})

		self.assertIn("remarks", str(raised.exception))
		self.assertIn("PE-0001", str(raised.exception))

	def test_zero_rows_are_dropped(self):
		rows = [{UMSATZ: Decimal("0.00")}, {UMSATZ: Decimal("5.00")}, {UMSATZ: None}]
		self.assertEqual(report.drop_zero_amount_rows(rows), [{UMSATZ: Decimal("5.00")}, {UMSATZ: None}])

	def test_get_transactions_quantizes_gl_amounts(self):
		gl_rows = [frappe._dict({UMSATZ: 119.0, "Belegdatum": "2026-10-02"})]
		with (
			patch.object(
				report, "run_query", side_effect=lambda *args, **kwargs: [dict(row) for row in gl_rows]
			),
		):
			rows = report.get_transactions({"voucher_type": "Payment Entry"})

		self.assertEqual(rows[0][UMSATZ], Decimal("119.00"))
		self.assertIsInstance(rows[0][UMSATZ], Decimal)
