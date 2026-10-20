import datetime
import re
import zipfile
from csv import QUOTE_NONNUMERIC
from decimal import Decimal
from io import BytesIO

import frappe
import pandas as pd
from frappe import _

from .datev_amount import to_datev_amount
from .datev_constants import DataCategory


UMSATZ_COLUMN = "Umsatz (ohne Soll/Haben-Kz)"
KONTO_COLUMN = "Konto"
GEGENKONTO_COLUMN = "Gegenkonto (ohne BU-Schlüssel)"
DATEV_ENCODING = "cp1252"


def clean_header_text(value, allowed, max_length):
	"""Keep only the characters a DATEV header text field allows, cut to ``max_length``.

	DATEV's ``\\w`` means ASCII letters, digits and underscore only, so umlauts are
	transliterated first (ä → ae) instead of being dropped.
	"""
	text = str(value or "")
	for umlaut, replacement in (
		("ä", "ae"),
		("ö", "oe"),
		("ü", "ue"),
		("Ä", "Ae"),
		("Ö", "Oe"),
		("Ü", "Ue"),
		("ß", "ss"),
	):
		text = text.replace(umlaut, replacement)
	return re.sub(f"[^{allowed}]", "", text, flags=re.ASCII)[:max_length]


def get_exported_by(user):
	"""Header field 9 "Exportiert von": ``\\w{0,25}``, so no e-mail address.

	Uses the part before "@" of the user ID, for example "buchhaltung" for
	buchhaltung@example.com, and keeps "Administrator" as it is.
	"""
	return clean_header_text(str(user or "").split("@", 1)[0], r"\w", 25)


class DatevDigits(Decimal):
	"""Digits that the CSV writes as they are and without quotes (Konto, TTMM dates).

	DATEV defines these fields as unquoted numbers, but they must keep leading zeros
	("0211" for 2 November), which an int would drop. Being a Decimal, csv.QUOTE_NONNUMERIC
	leaves it unquoted; ``__str__`` returns the original text.
	"""

	def __new__(cls, text):
		number = super().__new__(cls, text)
		number._text = text
		return number

	def __str__(self):
		return self._text

	__repr__ = __str__


def to_datev_digits(value):
	"""``DatevDigits`` for a value made of digits only; anything else is returned unchanged.

	A non-numeric account stays text, so it is written in quotes and the spec check
	(and DATEV) reports it instead of it being silently changed.
	"""
	if value is None or (isinstance(value, float) and value != value):
		return None
	text = str(value).strip()
	if text.isdigit() and text.isascii():
		return DatevDigits(text)
	return value


def clean_buchungstext(value):
	"""Buchungstext (field 14): no line breaks or tabs, at most 60 characters."""
	if value is None or (isinstance(value, float) and value != value):
		return value
	text = " ".join(str(value).replace("\t", " ").splitlines())
	return re.sub(" {2,}", " ", text).strip()[:60]


def clean_belegfeld(value):
	"""Belegfeld 1/2 (fields 11, 12): ASCII letters, digits and $ & % * + - / _, at most 36.

	Belegfeld 1 is the OPOS key. Invoice and payment numbers pass the same cleaning, so a
	payment still matches its invoice after other characters became "_".
	"""
	if value is None or (isinstance(value, float) and value != value):
		return value
	return re.sub(r"[^\w$&%*+\-/]", "_", str(value), flags=re.ASCII)[:36]


def cut_text(value, max_length):
	if value is None or (isinstance(value, float) and value != value):
		return value
	return str(value)[:max_length]


BELEGINFO_ART_COLUMNS = [f"Beleginfo - Art {number}" for number in range(1, 9)]


def format_transaction_fields(result):
	"""Bring the Buchungsstapel columns into DATEV notation, right before writing.

	Done here and not in the pipeline, so the preview report keeps real dates and texts.
	"""
	result["Belegdatum"] = result["Belegdatum"].dt.strftime("%d%m").map(to_datev_digits).astype(object)
	result["Fälligkeit"] = result["Fälligkeit"].map(to_datev_digits).astype(object)
	for column in (KONTO_COLUMN, GEGENKONTO_COLUMN):
		result[column] = result[column].map(to_datev_digits).astype(object)
	result["Buchungstext"] = result["Buchungstext"].map(clean_buchungstext)
	for column in ("Belegfeld 1", "Belegfeld 2"):
		result[column] = result[column].map(clean_belegfeld)
	# Beleginfo - Art is at most 20 characters (^(["].{0,20}["])$)
	for column in BELEGINFO_ART_COLUMNS:
		result[column] = result[column].map(lambda value: cut_text(value, 20))
	return result


def get_datev_csv(data, filters, csv_class):
	"""
	Fill in missing columns and return a CSV in DATEV Format.

	For automatic processing, DATEV requires the first line of the CSV file to
	hold meta data such as the length of account numbers oder the category of
	the data.

	Arguments:
	data -- array of dictionaries
	filters -- dict
	csv_class -- defines DATA_CATEGORY, FORMAT_NAME and COLUMNS
	"""
	empty_df = pd.DataFrame(columns=csv_class.COLUMNS)
	data_df = pd.DataFrame.from_records(data)
	result = pd.concat([empty_df, data_df], ignore_index=True)

	if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS:
		result["Belegdatum"] = pd.to_datetime(result["Belegdatum"])

		result["Beleginfo - Inhalt 6"] = pd.to_datetime(result["Beleginfo - Inhalt 6"])
		result["Beleginfo - Inhalt 6"] = result["Beleginfo - Inhalt 6"].dt.strftime("%d%m%Y")

		result["Fälligkeit"] = pd.to_datetime(result["Fälligkeit"])
		result["Fälligkeit"] = result["Fälligkeit"].dt.strftime("%d%m%Y")

		result = result.sort_values(by="Belegdatum", kind="stable", ignore_index=True)

		# pandas applies `decimal` only to all-float columns. Umsatz arrives as Decimal,
		# float or str, so format it explicitly: 100,00, unquoted (DATEV field 1).
		result[UMSATZ_COLUMN] = result[UMSATZ_COLUMN].map(to_datev_amount).astype(object)
		result = format_transaction_fields(result)
	elif "Konto" in result.columns:
		# Master data: Konto (field 1) is an unquoted number, too
		result["Konto"] = result["Konto"].map(to_datev_digits).astype(object)

	if csv_class.DATA_CATEGORY == DataCategory.ACCOUNT_NAMES:
		result["Sprach-ID"] = "de-DE"

	data = result.to_csv(
		# Reason for str(';'): https://github.com/pandas-dev/pandas/issues/6035
		sep=";",
		# Decimal separator for Umsatz and other numeric columns (DATEV Settings)
		decimal=filters.get("umsatz_decimal_separator") or ",",
		# Windows "ANSI" encoding
		encoding="cp1252",
		# Windows line terminator
		lineterminator="\r\n",
		# Do not number rows
		index=False,
		# Use all columns defined above
		columns=csv_class.COLUMNS,
		# Quote most fields, even currency values with decimal separator
		quoting=QUOTE_NONNUMERIC,
	)

	# DATEV reads CodePage 1252. Unlike latin_1 it has the euro sign, German quotes and dashes;
	# anything else becomes "?"
	data = data.encode(DATEV_ENCODING, errors="replace")

	header = get_header(filters, csv_class)
	header = ";".join(header).encode(DATEV_ENCODING, errors="replace")

	# 1st Row: Header with meta data
	# 2nd Row: Data heading (Überschrift der Nutzdaten), included in `data` here.
	# 3rd - nth Row: Data (Nutzdaten)
	return header + b"\r\n" + data


def get_header(filters, csv_class):
	description = filters.get("voucher_type", csv_class.FORMAT_NAME)
	company = filters.get("company")
	datev_settings = frappe.get_doc("DATEV Settings", {"client": company})
	default_currency = frappe.get_value("Company", company, "default_currency")
	coa = frappe.get_value("Company", company, "chart_of_accounts")
	coa_short_code = "04" if "SKR04" in coa else ("03" if "SKR03" in coa else "")

	header = [
		# DATEV format
		# "DTVF" = created by DATEV software,
		# "EXTF" = created by other software
		'"EXTF"',
		# version of the DATEV format
		# 141 = 1.41,
		# 510 = 5.10,
		# 720 = 7.20
		"700",
		csv_class.DATA_CATEGORY,
		f'"{csv_class.FORMAT_NAME}"',
		# Format version (regarding format name)
		csv_class.FORMAT_VERSION,
		# Generated on
		datetime.datetime.now().strftime("%Y%m%d%H%M%S") + "000",
		# Imported on -- stays empty
		"",
		# Origin. Any two symbols, will be replaced by "SV" on import.
		'"EN"',
		# I = Exported by
		f'"{get_exported_by(frappe.session.user)}"',
		# J = Imported by -- stays empty
		"",
		# K = Tax consultant number (Beraternummer)
		datev_settings.get("consultant_number", "0000000"),
		# L = Tax client number (Mandantennummer)
		datev_settings.get("client_number", "00000"),
		# M = Start of the fiscal year (Wirtschaftsjahresbeginn)
		frappe.utils.formatdate(filters.get("fiscal_year_start"), "yyyyMMdd"),
		# N = Length of account numbers (Sachkontenlänge)
		str(filters.get("account_number_length", 4)),
		# O = Transaction batch start date (YYYYMMDD)
		frappe.utils.formatdate(filters.get("from_date"), "yyyyMMdd")
		if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS
		else "",
		# P = Transaction batch end date (YYYYMMDD)
		frappe.utils.formatdate(filters.get("to_date"), "yyyyMMdd")
		if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS
		else "",
		# Q = Description (for example, "Sales Invoice") Max. 30 chars
		'"{}"'.format(clean_header_text(_(description), r"\w.\-/ ", 30))
		if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS
		else "",
		# R = Diktatkürzel
		"",
		# S = Buchungstyp
		# 1 = Transaction batch (Finanzbuchführung),
		# 2 = Annual financial statement (Jahresabschluss)
		"1" if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS else "",
		# T = Rechnungslegungszweck
		# 0 oder leer = vom Rechnungslegungszweck unabhängig
		# 50 = Handelsrecht
		# 30 = Steuerrecht
		# 64 = IFRS
		# 40 = Kalkulatorik
		# 11 = Reserviert
		# 12 = Reserviert
		"0" if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS else "",
		# U = Festschreibung, only for Bewegungsdaten (stays empty for master data).
		# Always 0 until DATEV Settings get a Festschreibung option (#25)
		"0" if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS else "",
		# V = Default currency, for example, "EUR"
		f'"{default_currency}"' if csv_class.DATA_CATEGORY == DataCategory.TRANSACTIONS else "",
		# reserviert
		"",
		# Derivatskennzeichen
		"",
		# reserviert
		"",
		# reserviert
		"",
		# SKR
		f'"{coa_short_code}"',
		# Branchen-Lösungs-ID
		"",
		# reserviert
		"",
		# reserviert
		"",
		# Anwendungsinformation (Verarbeitungskennzeichen der abgebenden Anwendung)
		"",
	]
	return header


def zip_and_download(zip_filename, csv_files):
	"""
	Put CSV files in a zip archive and send that to the client.

	Params:
	zip_filename	Name of the zip file
	csv_files		list of dicts [{'file_name': 'my_file.csv', 'csv_data': 'comma,separated,values'}]
	"""
	frappe.response["filecontent"] = build_datev_zip_bytes(csv_files)
	frappe.response["filename"] = zip_filename
	frappe.response["type"] = "binary"


def build_datev_zip_bytes(csv_files):
	zip_buffer = BytesIO()

	zip_file = zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED)
	for csv_file in csv_files:
		zip_file.writestr(csv_file.get("file_name"), csv_file.get("csv_data"))

	zip_file.close()
	return zip_buffer.getvalue()
