"""DATEV header, encoding and Buchungsstapel layout follow the DATEV-Format spec (#28)."""

from datetime import date
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.tests.extf_validator import HEADER, split_fields, validate
from datev.utils import datev_csv
from datev.utils.datev_constants import AccountNames, DebtorsCreditors, Transactions


SETTINGS = frappe._dict(consultant_number="29098", client_number="55003")
FILTERS = {
	"company": "_Test GmbH",
	"from_date": "2026-11-01",
	"to_date": "2026-11-30",
	"fiscal_year_start": date(2026, 1, 1),
	"account_number_length": 4,
}


def company_value(doctype, name, field):
	return {"default_currency": "EUR", "chart_of_accounts": "SKR03 mit Kontonummern"}[field]


def render(rows, csv_class=Transactions, user="buchhaltung@example.com", filters=None):
	with (
		patch.object(datev_csv.frappe, "get_doc", return_value=SETTINGS),
		patch.object(datev_csv.frappe, "get_value", side_effect=company_value),
		patch.object(datev_csv.frappe, "session", frappe._dict(user=user)),
	):
		return datev_csv.get_datev_csv(rows, dict(filters or FILTERS), csv_class)


def booking(**values):
	row = {
		"Umsatz (ohne Soll/Haben-Kz)": "100.00",
		"Soll/Haben-Kennzeichen": "S",
		"Konto": "1800",
		"Gegenkonto (ohne BU-Schlüssel)": "10000",
		"Belegdatum": "2026-11-02",
		"Belegfeld 1": "PE-0001",
		"Buchungstext": "Zahlung",
	}
	row.update(values)
	return row


class TestHeader(TestCase):
	def header_fields(self, csv_class, **kwargs):
		data = render([], csv_class=csv_class, **kwargs)
		return split_fields(data.split(b"\r\n")[0].decode("cp1252"))

	def assert_header_valid(self, fields):
		self.assertEqual(len(fields), 31)
		for number, pattern in HEADER.items():
			with self.subTest(field=number, value=fields[number - 1]):
				self.assertRegex(fields[number - 1], pattern)

	def test_all_31_fields_follow_the_spec_for_each_file(self):
		for csv_class in (Transactions, DebtorsCreditors, AccountNames):
			with self.subTest(file=csv_class.FORMAT_NAME):
				self.assert_header_valid(self.header_fields(csv_class))

	def test_buchungsstapel_is_format_version_13(self):
		fields = self.header_fields(Transactions)
		self.assertEqual(fields[4], "13")
		self.assertEqual(len(Transactions.COLUMNS), 125)

	def test_exported_by_is_never_an_email_address(self):
		self.assertEqual(self.header_fields(Transactions)[8], '"buchhaltung"')
		self.assertEqual(self.header_fields(Transactions, user="Administrator")[8], '"Administrator"')
		self.assertEqual(
			datev_csv.get_exported_by("jürgen.müller-lüdenscheid@example.com"), "juergenmuellerluedenschei"
		)

	def test_bezeichnung_is_cleaned_and_cut_to_30(self):
		filters = dict(FILTERS, voucher_type="Eingangsrechnungen; Oktober & November 2026")
		self.assertEqual(
			self.header_fields(Transactions, filters=filters)[16], '"Eingangsrechnungen Oktober  No"'
		)

	def test_festschreibung_only_on_bewegungsdaten(self):
		self.assertEqual(self.header_fields(Transactions)[20], "0")
		self.assertEqual(self.header_fields(DebtorsCreditors)[20], "")
		self.assertEqual(self.header_fields(AccountNames)[20], "")


class TestEncodingAndLayout(TestCase):
	def test_euro_sign_and_quotes_survive_in_cp1252(self):
		data = render([booking(Buchungstext="Rabatt 5 € „Herbst“ – Kunde Ä")])
		text = data.decode("cp1252")
		self.assertIn('"Rabatt 5 € „Herbst“ – Kunde Ä"', text)

	def test_every_row_has_125_fields_and_the_header_validates(self):
		data = render([booking(), booking(**{"Belegfeld 1": "PE-0002"})])
		lines = data.decode("cp1252").split("\r\n")
		self.assertEqual(len(split_fields(lines[1])), 125)
		for line in lines[2:]:
			if line:
				self.assertEqual(len(split_fields(line)), 125)

	def test_validator_finds_no_header_or_amount_errors(self):
		import tempfile

		data = render([booking()])
		with tempfile.NamedTemporaryFile(suffix=".csv") as handle:
			handle.write(data)
			handle.flush()
			errors, _warnings = validate(handle.name)

		self.assertEqual(
			[error for error in errors if error.startswith("header") or " field 1:" in error], []
		)
