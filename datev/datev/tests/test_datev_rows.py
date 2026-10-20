"""Buchungsstapel rows follow the DATEV-Format field rules (#46)."""

import tempfile
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev import datev as report
from datev.datev.tests.extf_validator import split_fields, validate
from datev.datev.tests.test_datev_header import render
from datev.utils import datev_csv
from datev.utils.datev_constants import DebtorsCreditors


UMSATZ = report.UMSATZ_COLUMN


def booking(**values):
	row = {
		UMSATZ: Decimal("100.00"),
		"Soll/Haben-Kennzeichen": "H",
		"Konto": "8400",
		"Gegenkonto (ohne BU-Schlüssel)": "10000",
		"BU-Schlüssel": "",
		"Belegdatum": "2026-11-02",
		"Belegfeld 1": "SINV-0001",
		"Buchungstext": "Rechnung",
		"Beleginfo - Art 1": "Sales Invoice",
		"Beleginfo - Inhalt 1": "SINV-0001",
		"Fälligkeit": "2026-12-02",
	}
	row.update(values)
	return row


def data_rows(csv_data):
	return [split_fields(line) for line in csv_data.decode("cp1252").split("\r\n")[2:] if line]


class TestFieldHelpers(TestCase):
	def test_digits_keep_leading_zeros_and_stay_numbers(self):
		self.assertEqual(str(datev_csv.to_datev_digits("0211")), "0211")
		self.assertIsInstance(datev_csv.to_datev_digits(" 1800 "), Decimal)
		self.assertEqual(datev_csv.to_datev_digits("18A0"), "18A0")
		self.assertIsNone(datev_csv.to_datev_digits(None))

	def test_buchungstext_has_no_line_breaks_and_60_characters(self):
		self.assertEqual(datev_csv.clean_buchungstext("Zeile 1\r\nZeile 2\tEnde"), "Zeile 1 Zeile 2 Ende")
		self.assertEqual(datev_csv.clean_buchungstext("Zeile 1\rZeile 2"), "Zeile 1 Zeile 2")
		self.assertEqual(len(datev_csv.clean_buchungstext("x" * 80)), 60)

	def test_belegfeld_keeps_allowed_characters_only(self):
		self.assertEqual(datev_csv.clean_belegfeld("ACC-SINV-2026-00001"), "ACC-SINV-2026-00001")
		self.assertEqual(datev_csv.clean_belegfeld("RE 2026.001/ä"), "RE_2026_001/_")
		self.assertEqual(len(datev_csv.clean_belegfeld("R" * 50)), 36)


class TestRowFormat(TestCase):
	def test_numeric_fields_are_unquoted(self):
		fields = data_rows(render([booking()]))[0]
		self.assertEqual(fields[6:8], ["8400", "10000"])
		self.assertEqual(fields[9], "0211")
		self.assertEqual(fields[116], "02122026")

	def test_texts_are_cleaned_in_the_file(self):
		fields = data_rows(
			render(
				[
					booking(
						Buchungstext="Erste Zeile\r\nzweite Zeile",
						**{
							"Beleginfo - Art 5": "Lieferanten-Rechnungsnummer",
							"Belegfeld 1": "RE 2026.001",
						},
					)
				]
			)
		)[0]
		self.assertEqual(fields[13], '"Erste Zeile zweite Zeile"')
		self.assertEqual(fields[28], '"Lieferanten-Rechnung"')
		self.assertEqual(fields[10], '"RE_2026_001"')

	def test_master_data_konto_is_unquoted(self):
		csv_data = render(
			[{"Konto": "10000", "Name (Adressatentyp Unternehmen)": "Muster GmbH"}], DebtorsCreditors
		)
		self.assertEqual(data_rows(csv_data)[0][0], "10000")

	def test_mixed_sample_passes_the_spec_validator(self):
		rows = [
			booking(),
			booking(**{"Belegfeld 1": "SINV-0002", UMSATZ: 30.0, "Soll/Haben-Kennzeichen": "S"}),
			booking(
				**{
					"Belegfeld 1": "PINV-0001",
					"Konto": "3400",
					"Gegenkonto (ohne BU-Schlüssel)": "70000",
					"Soll/Haben-Kennzeichen": "S",
					"Beleginfo - Art 5": "Lief.-Rechnungsnr.",
					"Beleginfo - Inhalt 5": "LR-4711",
				}
			),
			booking(
				**{
					"Belegfeld 1": "PE-0001",
					UMSATZ: "119.0",
					"Konto": "1800",
					"Soll/Haben-Kennzeichen": "S",
					"BU-Schlüssel": "80",
					"Fälligkeit": None,
				}
			),
			booking(**{"Belegfeld 1": "JV-0001", "Konto": "1800", "Gegenkonto (ohne BU-Schlüssel)": "1600"}),
		]
		with tempfile.NamedTemporaryFile(suffix=".csv") as handle:
			handle.write(render(rows))
			handle.flush()
			errors, warnings = validate(handle.name)

		self.assertEqual(errors, [])
		# Short BU keys are a known quirk of the spec and only a warning
		self.assertTrue(all("field 9" in warning for warning in warnings))


class TestAccountNumberLengths(TestCase):
	def test_sachkonto_and_personenkonto_lengths_pass(self):
		report.validate_account_number_lengths([booking()], {"account_number_length": 4})
		# DATEV pads short Sachkonten with leading zeros: 420 is SKR03 0420
		report.validate_account_number_lengths(
			[booking(Konto="420"), booking(Konto="0420")], {"account_number_length": 4}
		)

	def test_wrong_lengths_are_refused_with_the_voucher(self):
		rows = [
			booking(Konto="84000"),
			booking(**{"Belegfeld 1": "SINV-0002", "Gegenkonto (ohne BU-Schlüssel)": "100000"}),
		]
		# Not a number (a typo in the account number)
		rows[0]["Gegenkonto (ohne BU-Schlüssel)"] = "84A0"
		with self.assertRaises(frappe.ValidationError) as raised:
			report.validate_account_number_lengths(rows, {"account_number_length": 4})

		message = str(raised.exception)
		self.assertIn("SINV-0001", message)
		self.assertIn("SINV-0002", message)
		self.assertNotIn("84000", message)  # five digits are a valid Personenkonto

	def test_missing_or_zero_account_is_refused(self):
		for konto in ("", "0000"):
			with self.subTest(konto=konto), self.assertRaises(frappe.ValidationError):
				report.validate_account_number_lengths([booking(Konto=konto)], {"account_number_length": 4})


class TestFileSplit(TestCase):
	def test_more_rows_than_the_limit_give_several_files(self):
		rows = [booking(**{"Belegfeld 1": f"SINV-{number}"}) for number in range(5)]
		with (
			patch.object(report, "MAX_ROWS_PER_BUCHUNGSSTAPEL", 2),
			patch.object(report, "get_datev_csv", side_effect=lambda chunk, filters, csv_class: len(chunk)),
		):
			files = report.get_buchungsstapel_csv_files(rows, {})

		self.assertEqual(
			[(file["file_name"], file["csv_data"]) for file in files],
			[
				("EXTF_Buchungsstapel.csv", 2),
				("EXTF_Buchungsstapel_2.csv", 2),
				("EXTF_Buchungsstapel_3.csv", 1),
			],
		)

	def test_empty_period_still_gives_one_file(self):
		with patch.object(report, "get_datev_csv", return_value=b""):
			self.assertEqual(len(report.get_buchungsstapel_csv_files([], {})), 1)
