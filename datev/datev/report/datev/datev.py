"""
Provide a report and downloadable CSV according to the German DATEV format.

- Query report showing only the columns that contain data, formatted nicely for
	dispay to the user.
- CSV download functionality `download_datev_csv` that provides a CSV file with
	all required columns. Used to import the data into the DATEV Software.
"""

import json
import re
from collections import Counter
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

import frappe
from erpnext.accounts.utils import get_fiscal_year
from erpnext.stock.get_item_details import NOT_APPLICABLE_TAX
from frappe import _
from frappe.utils import cint, cstr, escape_html, flt
from frappe.utils.caching import request_cache

from datev.datev.duo import enqueue_belege_package, link_belege, set_export_belege
from datev.datev.kost import (
	apply_kost_columns,
	get_kost_grouping_key,
	get_kost_query_fields,
	set_kost_values,
)
from datev.datev.master_data import is_party_tax_id_field
from datev.datev.payment_entry import get_settings_bu_schluessel
from datev.utils.datev_constants import (
	PERSONENKONTO_LABEL_MAX_LENGTH,
	AccountNames,
	DebtorsCreditors,
	Transactions,
)
from datev.utils.datev_csv import (
	build_datev_zip_bytes,
	cut_text,
	get_company_skr_code,
	get_datev_csv,
	zip_and_download,
)


BUCHUNGSSTAPEL_REPORT = "EXTF_Buchungsstapel.csv"
ACCOUNT_TAX_RATE_PATTERN = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")

ACCOUNT_MAP_COLUMNS = frozenset({"Konto", "Gegenkonto (ohne BU-Schlüssel)"})

# Party-less two-row Journal Entries on these root types export as one transfer row
TRANSFER_ROOT_TYPES = frozenset({"Asset", "Liability", "Equity"})
# Party-less cash booking: Kasse/Bank against one Erlös/Aufwand account (GitLab #86)
CASH_ACCOUNT_TYPES = frozenset({"Cash", "Bank"})
PROFIT_AND_LOSS_ROOT_TYPES = frozenset({"Income", "Expense"})
# Two-row Journal Entry of one party against a balance-sheet account (GitLab #87)
PARTY_ACCOUNT_TYPES = frozenset({"Receivable", "Payable"})
# Party-less multi-row Journal Entry: the other rows book against one of these (GitLab #108)
ANCHOR_ROOT_TYPES = frozenset({"Asset", "Liability"})

# Remarks ERPNext writes itself, in English or German (GitLab #116): the placeholder,
# the Payment Entry text ("Amount EUR 10.0 paid to …") and the Purchase Invoice bill text
ERPNEXT_PLACEHOLDER_REMARK = r"(?:No Remarks|Keine Anmerkungen)"
ERPNEXT_DEFAULT_REMARK_PATTERN = re.compile(
	r"^\s*(?:"
	rf"{ERPNEXT_PLACEHOLDER_REMARK}\s*$"
	r"|(?:Amount|Betrag) [A-Z]{3} -?\d"
	r"|(?:Against Supplier Invoice|Gegen Lieferantenrechnung) "
	r")",
	re.IGNORECASE,
)
ERPNEXT_PLACEHOLDER_REMARK_PATTERN = re.compile(rf"^\s*{ERPNEXT_PLACEHOLDER_REMARK}?\s*$", re.IGNORECASE)
BUCHUNGSTEXT_MAX_LENGTH = Transactions.MAX_LENGTHS["Buchungstext"]

EXPORT_MODE_CONSULTANT = "consultant_booking"

AMOUNT_BASIS_NET = "net"
AMOUNT_BASIS_GROSS = "gross"

# DATEV Settings "Lines per Payment" / "Belegfeld 1 on Payment Lines" (GitLab #104)
PAYMENT_LINES_PER_INVOICE = "per_invoice"
PAYMENT_LINES_PER_PAYMENT = "per_payment"
PAYMENT_BELEGFELD_PAYMENT_ENTRY = "payment_entry"
PAYMENT_BELEGFELD_INVOICE = "invoice"
# DATEV Settings "Belegfeld 1 on Credit Notes" (GitLab #113)
CREDIT_NOTE_BELEGFELD_CREDIT_NOTE = "credit_note"
CREDIT_NOTE_BELEGFELD_ORIGINAL_INVOICE = "original_invoice"
# Payment Entry references DATEV OPOS can match; others (orders) are advances (GitLab #113)
SPLIT_REFERENCE_DOCTYPES = frozenset({"Sales Invoice", "Purchase Invoice", "Journal Entry"})

# DATEV Settings "Include Cancelled Vouchers" / "Storno Rows" (GitLab #106)
STORNO_MODE_GENERALUMKEHR = "generalumkehr"
STORNO_MODE_SWAP_SOLL_HABEN = "swap_soll_haben"

# Internal keys of a Debitoren/Kreditoren row, resolved in Python and never written (GitLab #114):
# an Individual's full name, and the values of the DATEV Settings Steuernummer/USt-IdNr fields.
PERSON_NAME_KEY = "_person_name"
STEUERNUMMER_KEY = "_steuernummer"
UST_IDNR_KEY = "_ust_idnr"
# Remark ERPNext writes on the GL rows that reverse a voucher (make_reverse_gl_entries)
ERPNEXT_REVERSAL_REMARK = "On cancellation of "

# DATEV Settings "Opening Entries" (GitLab #114)
OPENING_ENTRIES_EXPORT = "export"
OPENING_ENTRIES_LEAVE_OUT = "leave_out"

# DATEV Settings "Disabled Customers/Suppliers" (GitLab #76)
DISABLED_PARTY_EXPORT = "export"
DISABLED_PARTY_EXPORT_INACTIVE = "export_inactive"
DISABLED_PARTY_LEAVE_OUT = "leave_out"

# S/H of the Personenkonto on an invoice, by party type. The other side is a
# Gutschrift or payment, where DATEV refuses a Fälligkeit (REW02890, GitLab #97)
INVOICE_SIDE_BY_PARTY_TYPE = {"Customer": "S", "Supplier": "H"}

UMSATZ_DECIMAL_COMMA = ","
UMSATZ_DECIMAL_DOT = "."

COLUMNS = [
	{
		"label": "Umsatz (ohne Soll/Haben-Kz)",
		"fieldname": "Umsatz (ohne Soll/Haben-Kz)",
		"fieldtype": "Currency",
		"width": 100,
	},
	{
		"label": "Soll/Haben-Kennzeichen",
		"fieldname": "Soll/Haben-Kennzeichen",
		"fieldtype": "Data",
		"width": 100,
	},
	{"label": "Konto", "fieldname": "Konto", "fieldtype": "Data", "width": 100},
	{
		"label": "Gegenkonto (ohne BU-Schlüssel)",
		"fieldname": "Gegenkonto (ohne BU-Schlüssel)",
		"fieldtype": "Data",
		"width": 100,
	},
	{
		"label": "BU-Schlüssel",
		"fieldname": "BU-Schlüssel",
		"fieldtype": "Data",
		"width": 100,
	},
	{
		"label": "Belegdatum",
		"fieldname": "Belegdatum",
		"fieldtype": "Date",
		"width": 100,
	},
	{
		"label": "Belegfeld 1",
		"fieldname": "Belegfeld 1",
		"fieldtype": "Data",
		"width": 150,
	},
	{
		"label": "Buchungstext",
		"fieldname": "Buchungstext",
		"fieldtype": "Text",
		"width": 300,
	},
	{
		"label": "Beleginfo - Art 1",
		"fieldname": "Beleginfo - Art 1",
		"fieldtype": "Link",
		"options": "DocType",
		"width": 100,
	},
	{
		"label": "Beleginfo - Inhalt 1",
		"fieldname": "Beleginfo - Inhalt 1",
		"fieldtype": "Dynamic Link",
		"options": "Beleginfo - Art 1",
		"width": 150,
	},
	{
		"label": "Beleginfo - Art 2",
		"fieldname": "Beleginfo - Art 2",
		"fieldtype": "Link",
		"options": "DocType",
		"width": 100,
	},
	{
		"label": "Beleginfo - Inhalt 2",
		"fieldname": "Beleginfo - Inhalt 2",
		"fieldtype": "Dynamic Link",
		"options": "Beleginfo - Art 2",
		"width": 150,
	},
	{
		"label": "Beleginfo - Art 3",
		"fieldname": "Beleginfo - Art 3",
		"fieldtype": "Link",
		"options": "DocType",
		"width": 100,
	},
	{
		"label": "Beleginfo - Inhalt 3",
		"fieldname": "Beleginfo - Inhalt 3",
		"fieldtype": "Dynamic Link",
		"options": "Beleginfo - Art 3",
		"width": 150,
	},
	{
		"label": "Beleginfo - Art 4",
		"fieldname": "Beleginfo - Art 4",
		"fieldtype": "Data",
		"width": 100,
	},
	{
		"label": "Beleginfo - Inhalt 4",
		"fieldname": "Beleginfo - Inhalt 4",
		"fieldtype": "Data",
		"width": 150,
	},
	{
		"label": "Beleginfo - Art 5",
		"fieldname": "Beleginfo - Art 5",
		"fieldtype": "Data",
		"width": 150,
	},
	{
		"label": "Beleginfo - Inhalt 5",
		"fieldname": "Beleginfo - Inhalt 5",
		"fieldtype": "Data",
		"width": 100,
	},
	{
		"label": "Beleginfo - Art 6",
		"fieldname": "Beleginfo - Art 6",
		"fieldtype": "Data",
		"width": 150,
	},
	{
		"label": "Beleginfo - Inhalt 6",
		"fieldname": "Beleginfo - Inhalt 6",
		"fieldtype": "Date",
		"width": 100,
	},
	{
		"label": "Fälligkeit",
		"fieldname": "Fälligkeit",
		"fieldtype": "Date",
		"width": 100,
	},
	{
		"label": "Leistungsdatum",
		"fieldname": "Leistungsdatum",
		"fieldtype": "Date",
		"width": 100,
	},
	{
		"label": "Datum Zuord. Steuerperiode",
		"fieldname": "Datum Zuord. Steuerperiode",
		"fieldtype": "Date",
		"width": 100,
	},
]


def execute(filters=None):
	"""Entry point for frappe."""
	data = []
	message = None
	if filters and validate(filters):
		filters.update(get_datev_export_filter_values(filters.get("company")))
		transactions = prepare_buchungsstapel_transactions(filters)
		length = filters.get("account_number_length")
		wrong = get_account_numbers_with_wrong_length(transactions, length)
		if wrong:
			message = '<div class="alert alert-warning">{}</div>'.format(
				get_wrong_length_message(wrong, length)
			)
		data = [[row.get(column.get("fieldname")) for column in COLUMNS] for row in transactions]

	return COLUMNS, data, message


def get_account_numbers_with_wrong_length(transactions, account_number_length):
	"""
	Konto / Gegenkonto numbers DATEV can't place (GitLab #95).

	With Sachkontenlänge L, a Sachkonto has L digits and a Personenkonto L + 1.
	Any other length makes the batch inconsistent: DATEV reads the number as
	the wrong kind of account, or refuses it.
	"""
	length = cint(account_number_length) or 4
	allowed = {length, length + 1}
	numbers = set()
	for row in transactions:
		for column in ACCOUNT_MAP_COLUMNS:
			number = cstr(row.get(column)).strip()
			if number and len(number) not in allowed:
				numbers.add(number)
	return sorted(numbers)


def get_wrong_length_message(numbers, account_number_length):
	length = cint(account_number_length) or 4
	return _(
		"These account numbers have neither {0} digits (Sachkonto) nor {1} (Personenkonto), "
		"as the Account Number Length {0} requires: {2}"
	).format(length, length + 1, ", ".join(escape_html(n) for n in numbers))


def assert_account_number_lengths(transactions, filters):
	"""Stop an export whose Konto / Gegenkonto numbers don't fit the Account Number Length (GitLab #95)."""
	length = filters.get("account_number_length")
	wrong = get_account_numbers_with_wrong_length(transactions, length)
	if wrong:
		frappe.throw(get_wrong_length_message(wrong, length), title=_("Account numbers don't fit"))


def get_datev_export_filter_values(company):
	settings = frappe.get_cached_doc("DATEV Settings", company)
	against_account = settings.temporary_against_account_number
	opening_account = settings.opening_against_account_number or settings.temporary_against_account_number
	amount_basis = settings.get("invoice_amount_basis") or AMOUNT_BASIS_NET

	return {
		"against_account": against_account,
		"opening_account": opening_account or against_account,
		"invoice_amount_basis": amount_basis,
		"umsatz_decimal_separator": UMSATZ_DECIMAL_COMMA,
		"payment_line_mode": settings.get("payment_line_mode") or PAYMENT_LINES_PER_INVOICE,
		"payment_belegfeld_1": settings.get("payment_belegfeld_1") or PAYMENT_BELEGFELD_PAYMENT_ENTRY,
		"opening_entries": settings.get("opening_entries") or OPENING_ENTRIES_EXPORT,
		"credit_note_belegfeld_1": settings.get("credit_note_belegfeld_1")
		or CREDIT_NOTE_BELEGFELD_CREDIT_NOTE,
		"include_cancelled": cint(settings.get("include_cancelled")),
		"storno_mode": settings.get("storno_mode") or STORNO_MODE_GENERALUMKEHR,
		"steuernummer_field": settings.get("steuernummer_field"),
		"ust_idnr_field": settings.get("ust_idnr_field"),
		"disabled_party_mode": settings.get("disabled_party_mode") or DISABLED_PARTY_EXPORT,
		# Tells Personenkonten from Sachkonten, also in the report preview (GitLab #112)
		"account_number_length": cint(settings.get("account_number_length")) or 4,
	}


def ensure_datev_query_filter_defaults(filters):
	"""Fill against/opening account keys so run_query never KeyErrors."""
	if not filters:
		return filters

	against = filters.get("against_account") or filters.get("temporary_against_account_number")
	if against and not filters.get("against_account"):
		filters["against_account"] = against
	if against and not filters.get("opening_account"):
		filters["opening_account"] = against
	if not filters.get("umsatz_decimal_separator"):
		filters["umsatz_decimal_separator"] = UMSATZ_DECIMAL_COMMA
	return filters


def prepare_buchungsstapel_transactions(filters):
	ensure_datev_query_filter_defaults(filters)
	transactions = get_transactions(filters)
	transactions = group_sales_invoice_buchungsstapel(transactions, filters)
	transactions = group_payment_entry_buchungsstapel(transactions, filters)
	transactions = group_journal_entry_buchungsstapel(transactions, filters)
	# Before mapping, so a DATEV Mapping on the same column still wins
	transactions = set_eu_vat_id_on_invoice_rows(transactions, filters)
	# Before mapping too: a DATEV Mapping on a KOST column still wins (GitLab #83)
	transactions = apply_kost_columns(transactions, filters)
	transactions = apply_buchungsstapel_mapping(transactions, filters)
	transactions = keep_soll_haben_with_personenkonto(transactions)
	# After mapping and the S/H follow-up, so the final S/H decides
	transactions = clear_faelligkeit_off_invoice_side(transactions, filters)
	# After mapping: mapping finds the voucher by Belegfeld 1
	transactions = apply_payment_entry_belegfeld_1(transactions, filters)
	# After grouping and mapping, so a mapped Buchungstext stays (GitLab #116)
	transactions = replace_default_buchungstext(transactions)
	# After grouping and mapping, so neither can bring the BU back
	transactions = clear_automatic_account_bu_schluessel(transactions, filters)
	# After mapping, which may set a Beleglink of its own; before the Storno rows,
	# so a Storno links the same PDF (GitLab #38)
	transactions = link_belege(transactions, filters)
	# Last: a Storno mirrors the original's final row
	return add_storno_rows(transactions, filters)


def add_storno_rows(transactions, filters):
	"""
	Follow each row of a cancelled voucher with its Storno (GitLab #106).

	The Storno keeps the original's date, accounts, BU and Belegfeld 1.
	generalumkehr keeps Soll/Haben and sets Generalumkehr (GU) = 1;
	swap_soll_haben swaps Soll/Haben instead. Rows only carry the cancelled
	flag when DATEV Settings include cancelled vouchers.
	"""
	if not filters.get("include_cancelled"):
		return transactions

	result = []
	for row in transactions:
		result.append(row)
		if row.get("_datev_cancelled"):
			result.append(make_storno_row(row, filters.get("storno_mode")))

	return result


def make_storno_row(row, storno_mode):
	storno = dict(row)
	voucher_no = row.get("Beleginfo - Inhalt 1") or row.get("Belegfeld 1")
	storno["Buchungstext"] = "Storno {}".format(voucher_no)[:60]
	# A Storno is no new open item; DATEV rejects a Fälligkeit on it (GitLab #97)
	storno["Fälligkeit"] = None
	if storno_mode == STORNO_MODE_SWAP_SOLL_HABEN:
		storno["Soll/Haben-Kennzeichen"] = "H" if row.get("Soll/Haben-Kennzeichen") == "S" else "S"
	else:
		storno["Generalumkehr (GU)"] = "1"
	return storno


def keep_soll_haben_with_personenkonto(transactions):
	"""
	Flip S/H on rows where DATEV Mapping moved the Personenkonto to the other column.

	S/H refers to Konto (DATEV field #2). Grouping sets it for the column it put
	the Debitor/Kreditor in (`_datev_party_column`). A Mapping that swaps Konto and
	Gegenkonto keeps the booking only if S/H flips along; otherwise DATEV books the
	invoice as a Gutschrift (GitLab #97).
	"""
	for row in transactions:
		party_no = cstr(row.get("_datev_party_no"))
		party_column = row.get("_datev_party_column")
		if not party_no or party_column not in ACCOUNT_MAP_COLUMNS:
			continue

		other_column = next(column for column in ACCOUNT_MAP_COLUMNS if column != party_column)
		if cstr(row.get(party_column)) == party_no or cstr(row.get(other_column)) != party_no:
			continue

		row["Soll/Haben-Kennzeichen"] = "H" if row.get("Soll/Haben-Kennzeichen") == "S" else "S"
		row["_datev_party_column"] = other_column

	return transactions


def clear_faelligkeit_off_invoice_side(transactions, filters=None):
	"""
	Drop the Fälligkeit where no Personenkonto is on the invoice side (GitLab #97, #112).

	DATEV keeps open items only on Personenkonten. A row that books no
	Personenkonto, e.g. an invoice of a Customer without Debitor number that falls
	back to the receivable account (1410), loses its Fälligkeit; DATEV would
	discard it with REW02418 anyway.

	DATEV reads Debitor Soll / Kreditor Haben as an invoice and the other side as
	a Gutschrift or payment, which may carry no Fälligkeit (REW02890). Deciding
	per row, not per voucher, also covers negative lines on a normal invoice and
	Is Paid / write-off rows, which copy the invoice's due date.

	S/H refers to Konto, so it is read the other way round when the Personenkonto
	sits on Gegenkonto. Raw GL rows (GL mirror, ungrouped vouchers) book the party
	account on Konto. Rows without a Customer/Supplier keep their Fälligkeit as
	long as Konto or Gegenkonto is a Personenkonto.
	"""
	account_number_length = cint((filters or {}).get("account_number_length")) or 4
	for row in transactions:
		if not row.get("Fälligkeit"):
			continue

		party_column = row.get("_datev_party_column") or "Konto"
		invoice_side = INVOICE_SIDE_BY_PARTY_TYPE.get(row.get("Beleginfo - Art 3"))
		# A Customer/Supplier row is judged by its own column, any other row by both
		columns = [party_column] if invoice_side else ACCOUNT_MAP_COLUMNS
		if not any(is_personenkonto(row.get(column), account_number_length) for column in columns):
			row["Fälligkeit"] = None
			continue

		if not invoice_side:
			continue

		party_side = row.get("Soll/Haben-Kennzeichen")
		if party_column != "Konto":
			party_side = "H" if party_side == "S" else "S"

		if party_side != invoice_side:
			row["Fälligkeit"] = None

	return transactions


def is_personenkonto(account_number, account_number_length):
	"""Debitor/Kreditor numbers are longer than a Sachkonto (DATEV header field #14)."""
	return len(cstr(account_number).strip()) > account_number_length


def replace_default_buchungstext(transactions):
	"""
	Replace ERPNext's own remarks in the Buchungstext with party name and document (GitLab #116).

	"No Remarks", "Amount EUR 169.5 paid to L-0032 Transaction reference no …" or
	"Against Supplier Invoice …" tell the Steuerberater nothing and show the
	internal party ID. A remark a user wrote, or a text a DATEV Mapping set, stays.
	Invoices get the party name, Purchase Invoices also the supplier's bill number;
	payments get the party name and the settled document (for a Purchase Invoice
	its bill number). Rows without a party only lose the "No Remarks" placeholder.
	"""
	rows = [row for row in transactions if is_erpnext_default_remark(row.get("Buchungstext"))]
	if not rows:
		return transactions

	party_names = get_party_names(rows)
	bill_numbers = get_purchase_invoice_bill_numbers(
		{get_buchungstext_reference(row) for row in rows} - {None}
	)
	for row in rows:
		party = (row.get("Beleginfo - Art 3"), row.get("Beleginfo - Inhalt 3"))
		if not party[1]:
			# Without a party ERPNext's text is all there is (an Internal Transfer
			# names both accounts); only the placeholder goes
			if ERPNEXT_PLACEHOLDER_REMARK_PATTERN.match(cstr(row.get("Buchungstext"))):
				row["Buchungstext"] = ""
			continue

		if row.get("Beleginfo - Art 1") == "Purchase Invoice":
			document = row.get("Beleginfo - Inhalt 5")
		else:
			reference = get_buchungstext_reference(row)
			document = bill_numbers.get(reference) or reference

		row["Buchungstext"] = make_buchungstext(party_names.get(party) or party[1], document)

	return transactions


def is_erpnext_default_remark(text):
	return not cstr(text).strip() or bool(ERPNEXT_DEFAULT_REMARK_PATTERN.match(cstr(text)))


def get_buchungstext_reference(row):
	"""The document a payment row settles, if any."""
	if row.get("Beleginfo - Art 1") != "Payment Entry":
		return None
	reference = row.get("_datev_payment_reference") or row.get("Beleginfo - Inhalt 2")
	if not reference or reference == row.get("Beleginfo - Inhalt 1"):
		return None
	return reference


def make_buchungstext(name, document):
	"""
	"<name> <document>" in at most 60 characters.

	The document number is what the Steuerberater matches the Beleg with, so a
	long name is shortened and the number kept whole.
	"""
	name = clean_buchungstext_part(name)
	document = clean_buchungstext_part(document)
	if not document:
		return cut_text(name, BUCHUNGSTEXT_MAX_LENGTH)

	room = BUCHUNGSTEXT_MAX_LENGTH - len(document) - 1
	if not name or room <= 0:
		return cut_text(document, BUCHUNGSTEXT_MAX_LENGTH)

	return f"{cut_text(name, room)} {document}"


def clean_buchungstext_part(value):
	return " ".join(cstr(value).split())


def get_party_names(rows):
	"""{(party_type, party): customer_name / supplier_name} for the rows' parties."""
	names = {}
	for party_type, name_field in (("Customer", "customer_name"), ("Supplier", "supplier_name")):
		parties = {
			row.get("Beleginfo - Inhalt 3") for row in rows if row.get("Beleginfo - Art 3") == party_type
		}
		parties.discard(None)
		if not parties:
			continue
		for party in frappe.get_all(
			party_type, filters={"name": ["in", list(parties)]}, fields=["name", name_field]
		):
			names[(party_type, party.name)] = party.get(name_field)
	return names


def get_purchase_invoice_bill_numbers(names):
	"""{Purchase Invoice: bill_no} for the given names that have one."""
	if not names:
		return {}
	return {
		row.name: row.bill_no
		for row in frappe.get_all(
			"Purchase Invoice", filters={"name": ["in", list(names)]}, fields=["name", "bill_no"]
		)
		if row.bill_no
	}


def clear_automatic_account_bu_schluessel(transactions, filters):
	"""
	Leave BU-Schlüssel empty on rows booked to a DATEV Automatikkonto (GitLab #109).

	DATEV takes the tax from an Automatikkonto (AM/AV). A BU-Schlüssel on the
	same row would set the tax a second time. The account may sit on Konto or
	Gegenkonto, depending on the voucher's orientation and its mapping.
	"""
	if not transactions:
		return transactions

	automatic_accounts = get_automatic_account_numbers(filters.get("company"))
	if not automatic_accounts:
		return transactions

	for row in transactions:
		accounts = {cstr(row.get("Konto")), cstr(row.get("Gegenkonto (ohne BU-Schlüssel)"))}
		if accounts & automatic_accounts:
			row["BU-Schlüssel"] = ""

	return transactions


def get_automatic_account_numbers(company):
	"""Account numbers the company flags as DATEV Automatikkonto."""
	if not company:
		return set()

	account_numbers = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0, "custom_datev_automatic_account": 1},
		pluck="account_number",
	)
	return {cstr(number) for number in account_numbers if number}


def build_buchungsstapel_transactions(filters):
	return prepare_buchungsstapel_transactions(filters)


def build_datev_export_filters(company, from_date, to_date, voucher_type=None):
	filters = {
		"company": company,
		"from_date": from_date,
		"to_date": to_date,
	}
	if voucher_type:
		filters["voucher_type"] = voucher_type

	validate(filters)

	fiscal_year = get_fiscal_year(date=from_date, company=company)
	datev_settings = frappe.get_doc("DATEV Settings", company)

	filters.update(get_datev_export_filter_values(company))
	filters.update(
		{
			"fiscal_year_start": fiscal_year[1],
			"skr": get_company_skr_code(company),
			"account_number_length": datev_settings.account_number_length,
		}
	)
	return filters


def get_datev_csv_files(filters):
	transactions = prepare_buchungsstapel_transactions(filters)
	assert_account_number_lengths(transactions, filters)
	# Master data only for what the Buchungsstapel uses (GitLab #76)
	used = collect_used_master_data(transactions, filters)
	account_names = get_account_names(filters, used["account_numbers"])
	customers = get_customers(filters, used["parties"]["Customer"])
	suppliers = get_suppliers(filters, used["parties"]["Supplier"])

	return {
		"transactions": transactions,
		"master_data_warnings": used["warnings"],
		# Set by link_belege when the DATEV export asks for GUIDs (GitLab #37)
		"belege_plan": filters.pop("belege_plan", None),
		"csv_files": [
			{
				"file_name": "EXTF_Buchungsstapel.csv",
				"csv_data": get_datev_csv(transactions, filters, csv_class=Transactions),
			},
			{
				"file_name": "EXTF_Kontenbeschriftungen.csv",
				"csv_data": get_datev_csv(account_names, filters, csv_class=AccountNames),
			},
			{
				"file_name": "EXTF_Kunden.csv",
				"csv_data": get_datev_csv(customers, filters, csv_class=DebtorsCreditors),
			},
			{
				"file_name": "EXTF_Lieferanten.csv",
				"csv_data": get_datev_csv(suppliers, filters, csv_class=DebtorsCreditors),
			},
		],
	}


def generate_datev_zip_payload(filters):
	export_data = get_datev_csv_files(filters)
	zip_name = "{} DATEV.zip".format(filters.get("to_date") or frappe.utils.datetime.date.today())
	return {
		"zip_bytes": build_datev_zip_bytes(export_data["csv_files"]),
		"zip_filename": zip_name,
		"row_count": len(export_data["transactions"]),
		"master_data_warnings": export_data["master_data_warnings"],
		"belege_plan": export_data.get("belege_plan"),
	}


def collect_used_master_data(transactions, filters):
	"""
	Customers, Suppliers and accounts the Buchungsstapel uses (GitLab #76).

	A party counts when a row names it (Beleginfo 3) or when its Personenkonto
	is on Konto or Gegenkonto, so a number set by a DATEV Mapping is found too.
	Personenkonten go to the Debitoren/Kreditoren files, the other numbers to
	Kontenbeschriftungen. A used party without a Personenkonto cannot be
	imported by DATEV; it is left out and reported in `warnings`. So is a
	disabled party when DATEV Settings say to leave disabled parties out.
	"""
	named = {"Customer": set(), "Supplier": set()}
	numbers = set()
	for row in transactions:
		for column in ACCOUNT_MAP_COLUMNS:
			number = cstr(row.get(column)).strip()
			if number:
				numbers.add(number)

		party_type = row.get("Beleginfo - Art 3")
		if party_type in named and row.get("Beleginfo - Inhalt 3"):
			named[party_type].add(row.get("Beleginfo - Inhalt 3"))

	leave_out_disabled = filters.get("disabled_party_mode") == DISABLED_PARTY_LEAVE_OUT
	parties = {"Customer": set(), "Supplier": set()}
	left_out = {"Customer": set(), "Supplier": set()}
	party_numbers = set()
	for row in get_personenkonten(filters, named, numbers):
		if not row.number:
			continue
		# The number stays a Personenkonto either way: no Sachkonto label, no orphan
		party_numbers.add(row.number)
		if leave_out_disabled and cint(row.disabled):
			left_out[row.party_type].add(row.party)
		else:
			parties[row.party_type].add(row.party)

	# Escaped: the warnings are shown as HTML on the DATEV Export form
	warnings = [
		_("{0} {1} has no Debitor/Kreditor number").format(_(party_type), escape_html(name))
		for party_type, names in named.items()
		for name in sorted(names - parties[party_type] - left_out[party_type])
	]
	warnings += [
		_("{0} {1} is disabled and left out of the master data").format(_(party_type), escape_html(name))
		for party_type, names in left_out.items()
		for name in sorted(names)
	]

	# A Personenkonto no party owns, e.g. an invoice booked on another party's
	# account. It is longer than a Sachkonto, so it does not belong into
	# Kontenbeschriftungen either; DATEV would not know it.
	account_number_length = cint(filters.get("account_number_length") or 4)
	orphans = sorted(n for n in numbers - party_numbers if len(n) > account_number_length)
	warnings += [
		_("Personenkonto {0} is used in the Buchungsstapel but belongs to no Customer or Supplier").format(
			escape_html(number)
		)
		for number in orphans
	]
	warnings += get_invoice_total_gap_warnings(transactions)

	return {
		"parties": {party_type: sorted(names) for party_type, names in parties.items()},
		"account_numbers": sorted(numbers - party_numbers - set(orphans)),
		"warnings": warnings,
	}


def get_invoice_total_gap_warnings(transactions):
	"""Invoices whose export rows miss the invoice total, once per invoice (GitLab #117)."""
	warnings = []
	seen = set()
	for row in transactions:
		gap = row.get("_datev_total_gap")
		# A Storno row copies the flagged row; the invoice is listed once
		if not gap or gap["voucher"] in seen:
			continue

		seen.add(gap["voucher"])
		voucher_type, voucher_no = gap["voucher"]
		warnings.append(
			_(
				"{0} {1}: the export rows add up to {2}, not {3} ({4}). Check the DATEV account and tax of its items."
			).format(
				_(voucher_type),
				escape_html(voucher_no),
				frappe.format_value(gap["rows_total"], {"fieldtype": "Currency"}),
				frappe.format_value(gap["expected"], {"fieldtype": "Currency"}),
				_(gap["total_label"]),
			)
		)
	return warnings


def get_personenkonto_sql(party_account_alias, account_alias):
	"""
	SQL for the Personenkonto of a Party Account row.

	The Debtor/Creditor Number, else the number of the party's own account
	(GitLab #53 setup), as the Buchungsstapel does in get_party_account_number.
	A number no longer than a Sachkonto is a collective account, not a
	Personenkonto.
	"""
	return (
		f"COALESCE(NULLIF({party_account_alias}.debtor_creditor_number, ''), "
		f"IF(CHAR_LENGTH({account_alias}.account_number) > %(account_number_length)s, "
		f"{account_alias}.account_number, NULL))"
	)


def get_personenkonten(filters, named, numbers):
	"""
	Party Account rows of the named parties or with one of the numbers.

	Returns party_type, party, number (None when the party has no
	Personenkonto for the company) and disabled.
	"""
	customers = tuple(named.get("Customer") or ()) or ("",)
	suppliers = tuple(named.get("Supplier") or ()) or ("",)
	return frappe.db.sql(
		"""
		SELECT party_type, party, number, disabled
		FROM (
			SELECT
				par.parenttype as party_type,
				par.parent as party,
				{personenkonto} as number,
				COALESCE(cus.disabled, sup.disabled, 0) as disabled
			FROM `tabParty Account` par
			LEFT JOIN `tabAccount` pacc
			ON pacc.name = par.account
			LEFT JOIN `tabCustomer` cus
			ON par.parenttype = 'Customer' AND cus.name = par.parent
			LEFT JOIN `tabSupplier` sup
			ON par.parenttype = 'Supplier' AND sup.name = par.parent
			WHERE par.company = %(company)s
			AND par.parenttype IN ('Customer', 'Supplier')
		) personenkonto
		WHERE (party_type = 'Customer' AND party IN %(customers)s)
		OR (party_type = 'Supplier' AND party IN %(suppliers)s)
		OR number IN %(numbers)s
		""".format(personenkonto=get_personenkonto_sql("par", "pacc")),
		{
			"company": filters.get("company"),
			"account_number_length": cint(filters.get("account_number_length") or 4),
			"customers": customers,
			"suppliers": suppliers,
			"numbers": tuple(numbers) or ("",),
		},
		as_dict=1,
	)


def get_existing_datev_export(company, from_date, to_date):
	return frappe.db.get_value(
		"DATEV Export",
		{
			"company": company,
			"from_date": from_date,
			"to_date": to_date,
			"status": "Generated",
		},
		["name", "posting_date", "exported_by"],
		as_dict=True,
	)


def get_overlapping_datev_exports(company, from_date, to_date):
	"""Generated exports of the company whose period shares at least one day with this one."""
	return frappe.get_all(
		"DATEV Export",
		filters={
			"company": company,
			"status": "Generated",
			"from_date": ("<=", to_date),
			"to_date": (">=", from_date),
		},
		fields=["name", "from_date", "to_date", "posting_date"],
		order_by="from_date asc, name asc",
	)


def include_cancelled_vouchers(company):
	return cint(frappe.db.get_value("DATEV Settings", company, "include_cancelled"))


DATEV_EXPORT_ROLES = ["Accounts User", "Accounts Manager"]


def check_datev_access(company):
	"""Allow the export only for accounting roles and for a Company the user may read.

	The export reads GL data with raw SQL, which bypasses User Permissions, so the
	Company restriction has to be checked here explicitly.
	"""
	frappe.only_for(DATEV_EXPORT_ROLES)
	frappe.has_permission("Company", "read", doc=company, throw=True)


@frappe.whitelist()
def get_datev_connection_counts(company):
	check_datev_access(company)

	return {
		"DATEV Settings": 1 if frappe.db.exists("DATEV Settings", company) else 0,
		"DATEV Mapping": frappe.db.count("DATEV Mapping"),
		"DATEV Export": frappe.db.count("DATEV Export", {"company": company}),
	}


@frappe.whitelist()
def get_recent_datev_exports(company, limit=10):
	check_datev_access(company)
	limit = max(1, min(cint(limit) or 10, 50))

	return frappe.get_all(
		"DATEV Export",
		filters={"company": company},
		fields=[
			"name",
			"from_date",
			"to_date",
			"posting_date",
			"exported_by",
			"status",
			"row_count",
			"export_file",
			"belege_status",
		],
		order_by="posting_date desc, creation desc",
		limit=limit,
	)


# DATEV Settings that must be set before any export (GitLab #114)
REQUIRED_EXPORT_SETTINGS = ("steuernummer_field", "ust_idnr_field")


def get_missing_datev_settings(company):
	"""Labels of the REQUIRED_EXPORT_SETTINGS that the company's DATEV Settings leave empty."""
	values = get_required_export_setting_values(company) or {}
	meta = frappe.get_meta("DATEV Settings")
	return [
		_(meta.get_label(fieldname)) for fieldname in REQUIRED_EXPORT_SETTINGS if not values.get(fieldname)
	]


def get_required_export_setting_values(company):
	"""REQUIRED_EXPORT_SETTINGS of the company's DATEV Settings; None when there are none."""
	if not company or not frappe.db.exists("DATEV Settings", company):
		return None
	return frappe.db.get_value("DATEV Settings", company, REQUIRED_EXPORT_SETTINGS, as_dict=True)


@frappe.whitelist()
def check_datev_settings(company):
	"""For the DATEV page and report: what to show in the dialog before an export starts."""
	check_datev_access(company)
	missing = get_missing_datev_settings(company)
	settings_exist = get_required_export_setting_values(company) is not None
	if missing and not settings_exist:
		message = _(
			"There are no DATEV Settings for {0} yet. Create them (Beraternummer, Mandantennummer, "
			"account numbers, Steuernummer / USt-IdNr fields) before the first export."
		).format(frappe.bold(frappe.utils.escape_html(company)))
	else:
		message = get_missing_settings_message(company, missing) if missing else ""
	return {"missing": missing, "message": message, "settings_exist": settings_exist}


def get_missing_settings_message(company, missing):
	items = "".join(f"<li>{frappe.utils.escape_html(label)}</li>" for label in missing)
	return (
		_(
			"Before a DATEV export, set in DATEV Settings for {0} which Customer/Supplier field holds the "
			"Steuernummer and which the USt-IdNr. Both may name the same field. Missing:"
		).format(frappe.bold(frappe.utils.escape_html(company)))
		+ f"<ul>{items}</ul>"
	)


def assert_datev_settings_complete(company):
	"""Stop an export whose DATEV Settings miss a REQUIRED_EXPORT_SETTINGS field (GitLab #114)."""
	missing = get_missing_datev_settings(company)
	if missing:
		frappe.throw(get_missing_settings_message(company, missing), title=_("DATEV Settings incomplete"))


@frappe.whitelist()
def create_datev_export(company, from_date, to_date, voucher_type=None, remarks=None, force=0):
	check_datev_access(company)
	assert_datev_settings_complete(company)

	if not cint(force):
		# Storno rows carry the original posting date, so a cancelled voucher of an
		# already exported period either repeats there or never reaches DATEV.
		# Ask before the export runs (GitLab #76).
		if include_cancelled_vouchers(company):
			overlapping = get_overlapping_datev_exports(company, from_date, to_date)
			if overlapping:
				return {
					"duplicate": False,
					"overlap": True,
					"overlapping": overlapping,
				}

		existing = get_existing_datev_export(company, from_date, to_date)
		if existing:
			return {
				"duplicate": True,
				"existing": existing,
			}

	settings = get_datev_export_filter_values(company)
	export_doc = frappe.get_doc(
		{
			"doctype": "DATEV Export",
			"company": company,
			"from_date": from_date,
			"to_date": to_date,
			"remarks": remarks,
			"voucher_type": voucher_type or "",
			"export_mode": EXPORT_MODE_CONSULTANT,
			"invoice_amount_basis": settings.get("invoice_amount_basis"),
			# Never empty on the record: an empty setting exports, so it says export
			"opening_entries": settings.get("opening_entries") or OPENING_ENTRIES_EXPORT,
			"include_cancelled": settings.get("include_cancelled"),
			"storno_mode": settings.get("storno_mode") if settings.get("include_cancelled") else "",
			"status": "Generated",
		}
	)
	export_doc.insert(ignore_permissions=True)

	try:
		filters = build_datev_export_filters(company, from_date, to_date, voucher_type=voucher_type)
		# Plan the Belege package and give its documents a GUID for the Beleglink (GitLab #37, #38)
		filters["assign_datev_guids"] = 1
		payload = generate_datev_zip_payload(filters)
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": payload["zip_filename"],
				"attached_to_doctype": "DATEV Export",
				"attached_to_name": export_doc.name,
				"content": payload["zip_bytes"],
				"is_private": 1,
			}
		)
		file_doc.save(ignore_permissions=True)

		export_doc.export_file = file_doc.file_url
		export_doc.row_count = payload["row_count"]
		export_doc.master_data_warnings = "\n".join(payload.get("master_data_warnings") or [])
		export_doc.status = "Generated"
		build_belege = payload.get("belege_plan") is not None and set_export_belege(
			export_doc, payload["belege_plan"]
		)
		export_doc.save(ignore_permissions=True)
		if build_belege:
			enqueue_belege_package(export_doc.name)
	except Exception as error:
		export_doc.status = "Failed"
		export_doc.error_message = frappe.as_unicode(error)
		export_doc.save(ignore_permissions=True)
		# The throw below rolls the request back; commit first so the Failed record
		# stays as the audit trail of the attempt.
		frappe.db.commit()
		frappe.log_error(message=frappe.get_traceback(), title="DATEV Export failed")
		frappe.throw(_("DATEV export failed: {0}").format(error))

	return {
		"duplicate": False,
		"name": export_doc.name,
		"export_file": export_doc.export_file,
		"row_count": export_doc.row_count,
		"belege_status": export_doc.get("belege_status") or "",
	}


def validate(filters):
	"""Make sure all mandatory filters and settings are present."""
	company = filters.get("company")
	if not company:
		frappe.throw(_("<b>Company</b> is a mandatory filter."))

	from_date = filters.get("from_date")
	if not from_date:
		frappe.throw(_("<b>From Date</b> is a mandatory filter."))

	to_date = filters.get("to_date")
	if not to_date:
		frappe.throw(_("<b>To Date</b> is a mandatory filter."))

	frappe.has_permission("Company", "read", doc=company, throw=True)
	validate_fiscal_year(from_date, to_date, company)

	if not frappe.db.exists("DATEV Settings", filters.get("company")):
		# The report and page scripts tell the user; no Error Log entry for an expected state.
		return False

	return True


def validate_fiscal_year(from_date, to_date, company):
	from_fiscal_year = get_fiscal_year(date=from_date, company=company)
	to_fiscal_year = get_fiscal_year(date=to_date, company=company)
	if from_fiscal_year != to_fiscal_year:
		frappe.throw(_("Dates {} and {} are not in the same fiscal year.").format(from_date, to_date))


def get_transactions(filters, as_dict=1):
	def run(params_method, filters):
		extra_fields, extra_joins, extra_filters = params_method(filters)
		return run_query(filters, extra_fields, extra_joins, extra_filters, as_dict=as_dict)

	def sort_by(row):
		# "Belegdatum" is in the fifth column when list format is used
		return row["Belegdatum" if as_dict else 5]

	type_map = {
		# specific query methods for some voucher types
		"Payment Entry": get_payment_entry_params,
		"Sales Invoice": get_sales_invoice_params,
		"Purchase Invoice": get_purchase_invoice_params,
		"Journal Entry": get_journal_entry_params,
	}

	only_voucher_type = filters.get("voucher_type")
	transactions = []

	for voucher_type, get_voucher_params in type_map.items():
		if only_voucher_type and only_voucher_type != voucher_type:
			continue

		transactions.extend(run(params_method=get_voucher_params, filters=filters))

	if not only_voucher_type or only_voucher_type not in type_map:
		# generic query method for all other voucher types
		filters["exclude_voucher_types"] = tuple(type_map)
		transactions.extend(run(params_method=get_generic_params, filters=filters))

	if filters.get("include_cancelled") and as_dict:
		transactions = filter_cancelled_voucher_rows(transactions)

	return sorted(transactions, key=sort_by)


def filter_cancelled_voucher_rows(transactions):
	"""
	Keep what a cancelled voucher booked before it was cancelled (GitLab #106).

	With "Include Cancelled Vouchers" the query also returns flagged and
	reversal GL rows. Per voucher:
	- submitted: rows with is_cancelled = 0, as without the setting
	- cancelled: its last generation of original rows, flagged for the Storno.
	  ERPNext's reversal rows are dropped; the export writes its own Storno.
	  A Repost Accounting Ledger before the cancel leaves older generations,
	  each followed by its reversal, so only originals newer than the last
	  reversal before them count.
	"""
	rows_by_voucher = {}
	for row in transactions:
		key = (row.get("Beleginfo - Art 1"), row.get("Beleginfo - Inhalt 1"))
		rows_by_voucher.setdefault(key, []).append(row)

	docstatus_by_voucher = get_voucher_docstatus(rows_by_voucher)

	result = []
	for voucher_key, rows in rows_by_voucher.items():
		# A voucher that no longer exists keeps the behaviour without the setting
		docstatus = docstatus_by_voucher.get(voucher_key, 1)

		if docstatus == 1:
			result.extend(row for row in rows if not cint(row.get("_datev_gl_is_cancelled")))
		elif docstatus == 2:
			result.extend(get_cancelled_voucher_original_rows(rows))

	return result


def get_voucher_docstatus(voucher_keys):
	"""docstatus per (voucher_type, voucher_no), one query per voucher type."""
	names_by_type = {}
	for voucher_type, voucher_no in voucher_keys:
		if voucher_type and voucher_no:
			names_by_type.setdefault(voucher_type, []).append(voucher_no)

	docstatus_by_voucher = {}
	for voucher_type, names in names_by_type.items():
		# GL rows of an uninstalled app's doctype: keep the behaviour without the setting
		if not frappe.db.exists("DocType", voucher_type):
			continue

		for voucher in frappe.get_all(
			voucher_type, filters={"name": ["in", names]}, fields=["name", "docstatus"]
		):
			docstatus_by_voucher[(voucher_type, voucher.name)] = cint(voucher.docstatus)

	return docstatus_by_voucher


def get_cancelled_voucher_original_rows(rows):
	originals = [row for row in rows if not row.get("_datev_gl_reversal")]
	if not originals:
		return []

	latest_original = max(row.get("_datev_gl_creation") for row in originals)
	earlier_reversals = [
		row.get("_datev_gl_creation")
		for row in rows
		if row.get("_datev_gl_reversal") and row.get("_datev_gl_creation") < latest_original
	]
	if earlier_reversals:
		last_reversal = max(earlier_reversals)
		originals = [row for row in originals if row.get("_datev_gl_creation") > last_reversal]

	for row in originals:
		row["_datev_cancelled"] = True

	return originals


def get_voucher_docstatus_filter(alias, filters):
	"""Submitted vouchers; with "Include Cancelled Vouchers" also cancelled ones."""
	if filters.get("include_cancelled"):
		return "AND {}.docstatus IN (1, 2)".format(alias)

	return "AND {}.docstatus = 1".format(alias)


def group_sales_invoice_buchungsstapel(transactions, filters):
	"""
	Replace raw invoice GL rows with grouped invoice-item rows.

	The customer expects one Buchungsstapel row per invoice item account group,
	not one row per GL Entry row. Items sharing the same DATEV account and BU key
	are combined into one export line.
	"""
	if not transactions:
		return transactions

	grouped_transactions = []
	invoice_rows_by_voucher = {}

	for row in transactions:
		voucher_type = row.get("Beleginfo - Art 1")
		if voucher_type in {"Sales Invoice", "Purchase Invoice"} and row.get("Belegfeld 1"):
			invoice_rows_by_voucher.setdefault((voucher_type, row.get("Belegfeld 1")), []).append(row)
			continue

		grouped_transactions.append(row)

	for (voucher_type, voucher_no), voucher_rows in invoice_rows_by_voucher.items():
		grouped_transactions.extend(get_grouped_invoice_rows(voucher_type, voucher_no, voucher_rows, filters))

	return sorted(grouped_transactions, key=lambda row: row.get("Belegdatum"))


def get_grouped_invoice_rows(voucher_type, voucher_no, voucher_rows, filters):
	voucher_doc = load_voucher_doc(voucher_type, voucher_no)
	if not voucher_doc:
		return voucher_rows

	base_row = get_invoice_base_row(voucher_rows)
	party_konto = get_invoice_party_konto(voucher_type, voucher_doc, base_row, filters)
	tax_accounts = get_invoice_tax_accounts(voucher_doc)
	invoice_item_taxes = get_invoice_level_item_taxes(voucher_doc)
	grouped_rows = {}
	group_tax_rates = {}

	for item in voucher_doc.get("items") or []:
		item_konto = get_invoice_item_konto(voucher_type, item, filters.get("company"))
		if not item_konto:
			continue

		# Net per item; the gross basis is applied per group below
		amount = get_invoice_item_net_amount(item)
		if amount == 0:
			continue

		# Items without an Item Tax Template: rate and tax accounts as ERPNext computed them
		# per item row; None when the invoice has no such rows (GitLab #117)
		invoice_tax = None if item.get("item_tax_template") else invoice_item_taxes.get(item.get("name"))

		bu_schluessel = item.get("custom_bu_schlussel") or get_invoice_tax_bu_schluessel(invoice_tax)
		tax_grouping_key = get_invoice_item_tax_grouping_key(item, invoice_tax)
		# Items of different spheres (or other KOST values) stay apart (GitLab #83)
		group_key = (item_konto, tax_grouping_key, get_kost_grouping_key(item, filters))
		# The grouping key holds the item tax rate, so one group has one rate
		group_tax_rates.setdefault(
			group_key,
			invoice_tax["rate"] if invoice_tax else get_invoice_item_tax_rate_total(item, tax_accounts),
		)

		if group_key not in grouped_rows:
			grouped_rows[group_key] = make_grouped_invoice_row(
				voucher_type=voucher_type,
				base_row=base_row,
				party_konto=party_konto,
				item_konto=item_konto,
				bu_schluessel=bu_schluessel,
				amount=amount,
			)
			set_kost_values(grouped_rows[group_key], item, filters)
			continue

		# Signed: Umsatz holds the absolute value, a return's lines are negative (GitLab #115)
		existing_amount = get_invoice_row_signed_amount(voucher_type, grouped_rows[group_key])
		total_amount = existing_amount + amount
		grouped_rows[group_key]["Umsatz (ohne Soll/Haben-Kz)"] = abs(total_amount)
		grouped_rows[group_key]["Soll/Haben-Kennzeichen"] = get_grouped_invoice_amount_indicator(
			voucher_type, total_amount
		)

	if (filters or {}).get("invoice_amount_basis") == AMOUNT_BASIS_GROSS:
		# Gross from the summed net of a group, rounded once: rounding every item first
		# drifts from the invoice total by cents (3 x 33.33 at 19 % is 118.99, not 118.98)
		for group_key, row in grouped_rows.items():
			net_total = Decimal(str(row["Umsatz (ohne Soll/Haben-Kz)"]))
			row["Umsatz (ohne Soll/Haben-Kz)"] = to_gross_amount(net_total, group_tax_rates[group_key])

	if grouped_rows:
		rows = list(grouped_rows.values())
		if (filters or {}).get("invoice_amount_basis") == AMOUNT_BASIS_GROSS:
			match_invoice_rows_to_grand_total(voucher_type, voucher_doc, rows)
		# After the cent matching: what is left is a real gap (GitLab #117)
		flag_invoice_total_gap(voucher_type, voucher_doc, rows, filters)
		rows.extend(get_invoice_settlement_rows(voucher_type, voucher_doc, base_row, party_konto, filters))
		set_credit_note_offset_invoice(voucher_doc, base_row, rows)
		return rows

	return voucher_rows


def match_invoice_rows_to_grand_total(voucher_type, voucher_doc, rows):
	"""
	Put the rounding gap between the gross item rows and the invoice total on the largest row.

	Each group (account, tax key, KOST) is rounded to gross on its own, while
	ERPNext rounds the tax once per tax row. Several groups can then miss
	base_grand_total by a cent, and an Is Paid or payment row for the grand
	total leaves 0,01 open in DATEV OPOS (GitLab #115). A gap of more than a
	cent per item means something else is missing (e.g. a charge without item
	account) and is left alone.
	"""
	grand_total = voucher_doc.get("base_grand_total")
	if grand_total in (None, "") or not rows:
		return rows

	signed = [get_invoice_row_signed_amount(voucher_type, row) for row in rows]
	gap = to_datev_amount(grand_total) - sum(signed)
	max_gap = Decimal("0.01") * max(1, len(voucher_doc.get("items") or []))
	if not gap or abs(gap) > max_gap:
		return rows

	# max() keeps the first of equal rows, so the result is the same on every export
	index = max(range(len(rows)), key=lambda i: abs(signed[i]))
	amount = signed[index] + gap
	rows[index]["Umsatz (ohne Soll/Haben-Kz)"] = abs(amount)
	rows[index]["Soll/Haben-Kennzeichen"] = get_grouped_invoice_amount_indicator(voucher_type, amount)
	return rows


def flag_invoice_total_gap(voucher_type, voucher_doc, rows, filters):
	"""
	Mark the first row when the invoice's item rows miss the invoice total (GitLab #117).

	Items without a DATEV account are left out of the export, and so are
	charges and tax the export cannot assign to an item. A rounding difference
	(0,01 per item) is no gap. The DATEV Export lists flagged invoices as warnings.
	"""
	gross = (filters or {}).get("invoice_amount_basis") == AMOUNT_BASIS_GROSS
	expected = voucher_doc.get("base_grand_total" if gross else "base_net_total")
	if expected in (None, "") or not rows:
		return

	expected = to_datev_amount(expected)
	rows_total = sum(get_invoice_row_signed_amount(voucher_type, row) for row in rows)
	if abs(expected - rows_total) <= Decimal("0.01") * max(1, len(voucher_doc.get("items") or [])):
		return

	rows[0]["_datev_total_gap"] = {
		"voucher": (voucher_type, voucher_doc.get("name")),
		"rows_total": rows_total,
		"expected": expected,
		"total_label": "Grand Total" if gross else "Net Total",
	}


def get_invoice_row_signed_amount(voucher_type, row):
	"""Item row amount with the invoice's sign: positive on the invoice side, negative on a return."""
	amount = Decimal(str(row.get("Umsatz (ohne Soll/Haben-Kz)") or 0))
	invoice_indicator = get_grouped_invoice_amount_indicator(voucher_type, Decimal("1"))
	return amount if row.get("Soll/Haben-Kennzeichen") == invoice_indicator else -amount


# DATEV Buchungsstapel field 40 "EU-Land u. UStID (Bestimmung)"
EU_VAT_ID_COLUMN = "EU-Mitgliedstaat u. USt-IdNr."

# VAT ID prefixes of the other EU member states, as DATEV and VIES write them:
# Greece is EL, Northern Ireland XI (goods only). DE is left out: the field is
# for the customer's country of destination, not a domestic sale.
EU_VAT_ID_PREFIXES = frozenset(
	("AT BE BG CY CZ DK EE EL ES FI FR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK XI").split()
)


def set_eu_vat_id_on_invoice_rows(transactions, filters):
	"""
	Customer VAT ID on each EU Sales Invoice item row, field 40 (GitLab #101).

	DATEV builds the Zusammenfassende Meldung from the income account and this
	VAT ID. The invoice's own tax_id comes first, so a later change on the
	Customer does not rewrite old invoices; the Customer's VAT ID field from
	DATEV Settings is the fallback. Settlement rows (paid, write-off) are no
	sale and stay empty, as do German and non-EU VAT IDs.
	"""
	invoice_nos = {
		row.get("Belegfeld 1")
		for row in transactions
		if row.get("_datev_invoice_row") and row.get("Beleginfo - Art 1") == "Sales Invoice"
	}
	if not invoice_nos:
		return transactions

	vat_ids = get_sales_invoice_eu_vat_ids(invoice_nos, (filters or {}).get("ust_idnr_field"))
	for row in transactions:
		if not row.get("_datev_invoice_row") or row.get("Beleginfo - Art 1") != "Sales Invoice":
			continue
		vat_id = vat_ids.get(row.get("Belegfeld 1"))
		if vat_id:
			row[EU_VAT_ID_COLUMN] = vat_id

	return transactions


def get_sales_invoice_eu_vat_ids(invoice_nos, customer_vat_id_field=None):
	"""{invoice: EU VAT ID} for invoices whose customer has one of another EU country."""
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"name": ["in", list(invoice_nos)]},
		fields=["name", "customer", "tax_id"],
	)

	customer_vat_ids = {}
	if customer_vat_id_field and frappe.get_meta("Customer").has_field(customer_vat_id_field):
		customers = {inv.customer for inv in invoices if not cstr(inv.tax_id).strip() and inv.customer}
		if customers:
			customer_vat_ids = {
				c.name: c.get(customer_vat_id_field)
				for c in frappe.get_all(
					"Customer",
					filters={"name": ["in", list(customers)]},
					fields=["name", customer_vat_id_field],
				)
			}

	result = {}
	for inv in invoices:
		vat_id = normalize_eu_vat_id(inv.tax_id or customer_vat_ids.get(inv.customer))
		if vat_id:
			result[inv.name] = vat_id
	return result


def normalize_eu_vat_id(value):
	"""
	"ATU 1234 5678" -> "ATU12345678"; None for German, non-EU or empty IDs.

	GR becomes EL, the code DATEV and VIES use for Greece.
	"""
	number = re.sub(r"[\s.\-]+", "", cstr(value)).upper()
	if number.startswith("GR"):
		number = "EL" + number[2:]
	if len(number) < 4 or number[:2] not in EU_VAT_ID_PREFIXES:
		return None
	# DATEV field 40 takes at most 15 characters
	return number[:15]


def set_credit_note_offset_invoice(voucher_doc, base_row, rows):
	"""
	Remember the invoice a credit note reduces, for "Belegfeld 1 on Credit Notes" (GitLab #113).

	Only when ERPNext books the credit note against that invoice: its party GL
	row names the original in against_voucher. A return that keeps its own
	outstanding (Update Outstanding for Self) names itself and is left alone.
	"""
	offset_invoice = base_row.get("Beleginfo - Inhalt 2")
	if not cint(voucher_doc.get("is_return")) or offset_invoice in (None, "", voucher_doc.name):
		return rows

	for row in rows:
		row["_datev_offset_invoice"] = offset_invoice
	return rows


def get_invoice_base_row(voucher_rows):
	for row in voucher_rows:
		if row.get("Beleginfo - Art 3") in {"Customer", "Supplier"}:
			return dict(row)

	return dict(voucher_rows[0])


def get_invoice_party_konto(voucher_type, voucher_doc, base_row, filters):
	"""Debitor/Kreditor number of the invoice party (DATEV Konto on invoice rows)."""
	if voucher_type == "Sales Invoice":
		return get_party_account_number(
			party_type="Customer",
			party=voucher_doc.customer,
			company=voucher_doc.company,
			primary_account=voucher_doc.debit_to,
			base_row=base_row,
			filters=filters,
		)

	if voucher_type == "Purchase Invoice":
		return get_party_account_number(
			party_type="Supplier",
			party=voucher_doc.supplier,
			company=voucher_doc.company,
			primary_account=voucher_doc.credit_to,
			base_row=base_row,
			filters=filters,
		)

	return base_row.get("Gegenkonto (ohne BU-Schlüssel)") or filters.get("against_account") or ""


def get_party_account_number(party_type, party, company, primary_account, base_row, filters):
	debtor_or_creditor_number = frappe.db.get_value(
		"Party Account",
		{
			"parent": party,
			"parenttype": party_type,
			"company": company,
		},
		"debtor_creditor_number",
	)
	if debtor_or_creditor_number:
		return debtor_or_creditor_number

	account_number = frappe.db.get_value("Account", primary_account, "account_number")
	if account_number:
		return account_number

	return base_row.get("Gegenkonto (ohne BU-Schlüssel)") or filters.get("against_account") or ""


def get_invoice_item_konto(voucher_type, item, company):
	if item.get("custom_datev_account_no"):
		return item.get("custom_datev_account_no")

	account_field = "income_account" if voucher_type == "Sales Invoice" else "expense_account"
	if item.get(account_field):
		account_number = frappe.db.get_value("Account", item.get(account_field), "account_number")
		if account_number:
			return account_number

	if item.get("item_code") and company:
		default_account = frappe.db.get_value(
			"Item Default",
			{"parent": item.get("item_code"), "company": company},
			account_field,
		)
		if default_account:
			return frappe.db.get_value("Account", default_account, "account_number")

	return ""


def get_invoice_tax_accounts(voucher_doc):
	"""Tax accounts the invoice actually posts to (its Taxes and Charges table)."""
	return {row.get("account_head") for row in voucher_doc.get("taxes") or [] if row.get("account_head")}


def get_invoice_item_amount(item, filters=None, tax_accounts=None):
	net_amount = get_invoice_item_net_amount(item)
	if (filters or {}).get("invoice_amount_basis") == AMOUNT_BASIS_GROSS:
		return to_gross_amount(net_amount, get_invoice_item_tax_rate_total(item, tax_accounts))

	return net_amount


def to_gross_amount(net_amount, tax_rate):
	gross_amount = net_amount * (Decimal("1") + tax_rate / Decimal("100"))
	return gross_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_invoice_item_net_amount(item):
	amount = item.get("base_net_amount")
	if amount in (None, ""):
		amount = item.get("base_amount")
	if amount in (None, ""):
		amount = item.get("net_amount")
	if amount in (None, ""):
		amount = item.get("amount") or 0

	return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_invoice_item_tax_rate_total(item, tax_accounts=None):
	"""
	Sum of the item's tax rates, counting only accounts in tax_accounts if given.

	An Item Tax Template may list the Vorsteuer and the Umsatzsteuer account at
	the same rate when Sales and Purchase share it. Only the account the invoice
	posts to applies, else gross would carry the tax twice (GitLab #85).
	"""
	item_tax_rate = item.get("item_tax_rate")
	if isinstance(item_tax_rate, str):
		try:
			item_tax_rate = json.loads(item_tax_rate or "{}")
		except json.JSONDecodeError:
			item_tax_rate = {}

	if not isinstance(item_tax_rate, dict):
		return Decimal("0")

	total_rate = Decimal("0")
	for account, rate in item_tax_rate.items():
		if tax_accounts is not None and account not in tax_accounts:
			continue
		# ERPNext v16 marks tax accounts an Item Tax Template does not apply to with "N/A".
		if rate in (None, "", NOT_APPLICABLE_TAX):
			continue
		total_rate += Decimal(str(rate).replace(",", "."))

	return total_rate


def get_invoice_item_tax_grouping_key(item, invoice_tax=None):
	parts = []
	for fieldname in ("item_tax_template", "item_tax_rate", "custom_bu_schlussel"):
		value = item.get(fieldname)
		if value in (None, "", {}, [], "{}"):
			continue

		parts.append("{}:{}".format(fieldname, normalize_invoice_grouping_value(value)))

	if invoice_tax:
		# Items taxed on the invoice level: one row per tax rate (GitLab #117)
		parts.append("invoice_tax:{}".format(invoice_tax["key"]))

	return "|".join(parts)


def parse_tax_rate(rate):
	"""A tax rate as Decimal, or None for an empty rate or ERPNext v16's "N/A"."""
	if rate in (None, "", NOT_APPLICABLE_TAX):
		return None

	return Decimal(str(rate).replace(",", "."))


def get_invoice_level_item_taxes(voucher_doc):
	"""
	Tax rate per item row from the invoice's Taxes and Charges table (GitLab #117).

	ERPNext v16 stores which item row each tax row taxed at which rate in the
	invoice's Item Wise Tax Detail table (`item_wise_tax_details`). New v16
	invoices also copy the invoice's tax rates into `item_tax_rate`, but
	invoices migrated from v15 keep an empty `item_tax_rate`: for items without
	an Item Tax Template only this table holds their own rate. Only "On Net Total" rows give a percentage
	of the item's net ("On Item Quantity" stores an amount per unit, the
	"Previous Row" types a percentage of another row). Valuation-only rows (no
	tax posting), rows without account and zero rates are skipped; Deduct rows
	subtract. Returns {item row name: {"rate", "accounts", "key"}}.
	"""
	tax_rows = {
		row.get("name"): row
		for row in voucher_doc.get("taxes") or []
		if row.get("account_head")
		and row.get("charge_type") == "On Net Total"
		and row.get("category") != "Valuation"
	}

	taxes = {}
	for detail in voucher_doc.get("item_wise_tax_details") or []:
		tax_row = tax_rows.get(detail.get("tax_row"))
		rate = parse_tax_rate(detail.get("rate"))
		if not tax_row or not rate or not detail.get("item_row"):
			continue

		sign = Decimal("-1") if tax_row.get("add_deduct_tax") == "Deduct" else Decimal("1")
		entry = taxes.setdefault(detail.get("item_row"), {"rate": Decimal("0"), "accounts": set()})
		entry["rate"] += sign * rate
		entry["accounts"].add(tax_row.get("account_head"))

	for entry in taxes.values():
		entry["key"] = "{}:{}".format(
			normalize_tax_rate_key(entry["rate"]), ",".join(sorted(entry["accounts"]))
		)

	return taxes


def get_invoice_tax_bu_schluessel(invoice_tax):
	"""
	BU-Schlüssel for an item taxed on the invoice level, from its tax accounts (GitLab #117).

	Taken from the Item Tax Templates that use the same tax account(s), and
	only when they all agree on one BU-Schlüssel. Otherwise left empty.
	"""
	if not invoice_tax:
		return ""

	bu_by_account = get_item_tax_template_bu_schluessel_by_account()
	candidates = set()
	for account in invoice_tax["accounts"]:
		candidates |= bu_by_account.get(account) or set()

	return next(iter(candidates)) if len(candidates) == 1 else ""


def normalize_invoice_grouping_value(value):
	if isinstance(value, dict | list):
		return json.dumps(value, sort_keys=True, separators=(",", ":"))

	return str(value)


def make_grouped_invoice_row(voucher_type, base_row, party_konto, item_konto, bu_schluessel, amount):
	"""
	Invoice row in DATEV orientation: Personenkonto on Konto, item account on Gegenkonto.

	S/H refers to Konto (DATEV field #2), so the Debitor is Soll and the
	Kreditor Haben on a normal invoice (GitLab #97). The BU-Schlüssel belongs
	to the Gegenkonto, where the Erlös/Aufwand account is.
	"""
	row = dict(base_row)
	row["Umsatz (ohne Soll/Haben-Kz)"] = abs(amount)
	row["Soll/Haben-Kennzeichen"] = get_grouped_invoice_amount_indicator(voucher_type, amount)
	row["Konto"] = party_konto
	row["Gegenkonto (ohne BU-Schlüssel)"] = item_konto
	row["BU-Schlüssel"] = bu_schluessel
	row["_datev_invoice_row"] = True
	row["_datev_party_no"] = party_konto
	row["_datev_party_column"] = "Konto"
	return row


def get_invoice_settlement_rows(voucher_type, voucher_doc, base_row, party_konto, filters):
	"""
	Rows for postings ERPNext writes on the invoice itself (Is Paid, write-off).

	Grouping replaces the raw GL rows with item rows, so these would be lost.
	Orientation follows Payment Entry Pay: Kreditor on Konto, Kasse/Bank on
	Gegenkonto, S. Negative amounts (paid returns) flip to H.

	Rows are flagged so DATEV Mapping keeps their accounts, BU and Umsatz
	(see get_mapping_target_column).
	"""
	if voucher_type != "Purchase Invoice":
		return []

	rows = []
	paid_amount = flt(voucher_doc.get("base_paid_amount") or voucher_doc.get("paid_amount"))
	if cint(voucher_doc.get("is_paid")) and voucher_doc.get("cash_bank_account") and paid_amount:
		rows.append(
			make_invoice_settlement_row(
				base_row=base_row,
				konto=party_konto,
				gegenkonto=get_invoice_settlement_gegenkonto(voucher_doc.get("cash_bank_account"), filters),
				amount=paid_amount,
				bu_schluessel=get_settings_bu_schluessel(voucher_doc.get("company"), "pay_bu_schluessel"),
			)
		)

	write_off_amount = flt(voucher_doc.get("base_write_off_amount") or voucher_doc.get("write_off_amount"))
	if voucher_doc.get("write_off_account") and write_off_amount:
		rows.append(
			make_invoice_settlement_row(
				base_row=base_row,
				konto=party_konto,
				gegenkonto=get_invoice_settlement_gegenkonto(voucher_doc.get("write_off_account"), filters),
				amount=write_off_amount,
				bu_schluessel="",
			)
		)

	return rows


def get_invoice_settlement_gegenkonto(account_name, filters):
	# Fall through to the temporary against account (9090) like other ungroupable rows
	return get_payment_entry_account_number(account_name, None) or filters.get("against_account") or ""


def make_invoice_settlement_row(base_row, konto, gegenkonto, amount, bu_schluessel):
	# Same Decimal type as item rows so the CSV writes both alike (119.00, not 119.0)
	amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	row = dict(base_row)
	row["Umsatz (ohne Soll/Haben-Kz)"] = abs(amount)
	row["Soll/Haben-Kennzeichen"] = get_party_first_amount_indicator("purchase", amount)
	row["Konto"] = konto
	row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
	row["BU-Schlüssel"] = bu_schluessel
	row["_datev_settlement_row"] = True
	# Kreditor on Konto, S: a payment, so clear_faelligkeit_off_invoice_side drops the due date
	row["_datev_party_no"] = konto
	row["_datev_party_column"] = "Konto"
	return row


def get_grouped_invoice_amount_indicator(voucher_type, amount):
	"""S/H for the Personenkonto on Konto; negative amounts (returns) flip."""
	if voucher_type == "Purchase Invoice":
		return "H" if amount >= 0 else "S"

	return "S" if amount >= 0 else "H"


def get_party_first_amount_indicator(direction, amount):
	if direction == "purchase":
		return "S" if amount >= 0 else "H"

	return "H" if amount >= 0 else "S"


def group_payment_entry_buchungsstapel(transactions, filters):
	"""
	Replace raw Payment Entry GL rows with one export row per voucher when safe.

	Bank-driven receive/pay vouchers post one party row and one bank row. DATEV
	export expects those paired entries as one line with account numbers on both
	sides.
	"""
	if not transactions:
		return transactions

	grouped_transactions = []
	payment_rows_by_voucher = {}

	for row in transactions:
		if row.get("Beleginfo - Art 1") == "Payment Entry" and row.get("Belegfeld 1"):
			payment_rows_by_voucher.setdefault(row.get("Belegfeld 1"), []).append(row)
			continue

		grouped_transactions.append(row)

	for voucher_no, voucher_rows in payment_rows_by_voucher.items():
		grouped_transactions.extend(get_grouped_payment_entry_rows(voucher_no, voucher_rows, filters))

	return sorted(grouped_transactions, key=lambda row: row.get("Belegdatum"))


def get_grouped_payment_entry_rows(voucher_no, voucher_rows, filters):
	"""
	Export rows for one Receive/Pay Payment Entry, or its raw GL rows if unsafe.

	ERPNext posts one party GL row per allocated invoice / credit note (plus one
	for an unallocated amount) and one bank row. A single party row becomes one
	line as before. Several party rows become one line per party row
	(per_invoice) or one net line (per_payment), see DATEV Settings. Anything
	else (deductions, exchange differences) stays raw.
	"""
	if len(voucher_rows) < 2:
		return voucher_rows

	voucher_doc = load_voucher_doc("Payment Entry", voucher_no)
	if not voucher_doc or voucher_doc.payment_type not in {"Receive", "Pay"}:
		return voucher_rows

	party_rows = get_payment_entry_party_rows(voucher_rows, voucher_doc)
	other_rows = [row for row in voucher_rows if not any(row is party_row for party_row in party_rows)]
	if not party_rows or len(other_rows) != 1:
		return voucher_rows

	# A payment reconciled afterwards: its GL names no invoice (GitLab #113)
	party_rows = split_unreferenced_party_row(voucher_doc, party_rows)
	bank_row = other_rows[0]
	if len(party_rows) > 1 and not payment_party_rows_settle_bank_row(voucher_doc, party_rows, bank_row):
		return voucher_rows

	# Mapping owns Konto/Gegenkonto via custom_datev_*; fall back if fields empty
	konto = voucher_doc.get("custom_datev_account_no") or ""
	gegenkonto = voucher_doc.get("custom_datev_against_account_no") or ""
	if not konto or not gegenkonto:
		konto, gegenkonto = get_payment_entry_export_accounts(voucher_doc, party_rows[0], bank_row, filters)
	if not konto or not gegenkonto:
		return voucher_rows

	if len(party_rows) == 1:
		row = make_payment_entry_row(party_rows[0], konto, gegenkonto)
		set_payment_entry_reference(row, party_rows[0], voucher_no)
		return [row]

	if filters.get("payment_line_mode") == PAYMENT_LINES_PER_PAYMENT:
		# Net line; it settles several documents, so no single reference
		row = make_payment_entry_row(party_rows[0], konto, gegenkonto)
		row["Umsatz (ohne Soll/Haben-Kz)"] = to_datev_amount(flt(bank_row.get("Umsatz (ohne Soll/Haben-Kz)")))
		row["Beleginfo - Art 2"] = None
		row["Beleginfo - Inhalt 2"] = None
		# No single invoice date either (GitLab #105)
		row["Leistungsdatum"] = None
		row["Datum Zuord. Steuerperiode"] = None
		return [row]

	rows = []
	for party_row in party_rows:
		amount = get_payment_party_row_signed_amount(voucher_doc, party_row)
		row = make_payment_entry_row(party_row, konto, gegenkonto)
		row["Umsatz (ohne Soll/Haben-Kz)"] = to_datev_amount(abs(amount))
		# Credit notes / debit notes run against the payment direction
		row["Soll/Haben-Kennzeichen"] = "S" if amount > 0 else "H"
		# Mapping must keep the allocated amount instead of paid_amount
		row["_datev_payment_line"] = True
		set_payment_entry_reference(row, party_row, voucher_no)
		rows.append(row)

	return rows


def split_unreferenced_party_row(voucher_doc, party_rows):
	"""
	Rebuild the party row a reconciliation left without a reference (GitLab #113).

	Reconciling a payment afterwards (Payment Reconciliation) updates its
	references and the Payment Ledger, but not its GL Entries (see
	erpnext.accounts.utils.reconcile_against_document). The party GL row then
	names no invoice: no Belegfeld 1 for DATEV OPOS, no Beleglink, no
	Leistungsdatum. That row becomes one row per reference no other party row
	names, with Beleginfo - Art 2 / Inhalt 2 set; an unallocated rest keeps a
	row of its own. Each row copies the GL row, so KOST and accounts stay.

	Company currency only, invoices and Journal Entries only (orders are
	advances), and only when the references fit into the row. The split
	follows the live Payment Entry: unreconciling it changes a re-export.
	"""
	# Separate advance accounts: reconciling posts new GL entries, nothing to rebuild
	if cint(voucher_doc.get("book_advance_payments_in_separate_party_account")):
		return party_rows

	unreferenced = [row for row in party_rows if not get_party_row_reference(row, voucher_doc.name)]
	if len(unreferenced) != 1:
		return party_rows

	references = voucher_doc.get("references") or []
	if any(reference.get("reference_doctype") not in SPLIT_REFERENCE_DOCTYPES for reference in references):
		return party_rows

	# A reference with a GL row of its own was allocated when the payment was made.
	# ERPNext writes one party GL row per reference row, so each GL row covers one
	# reference of that name: a later reconciliation with the same invoice still splits.
	gl_references = Counter(get_party_row_reference(row, voucher_doc.name) for row in party_rows)
	open_references = []
	for reference in references:
		if gl_references[reference.get("reference_name")]:
			gl_references[reference.get("reference_name")] -= 1
		elif flt(reference.get("allocated_amount")):
			open_references.append(reference)
	references = open_references
	if not references:
		return party_rows

	company_currency = frappe.get_cached_value("Company", voucher_doc.company, "default_currency")
	if voucher_doc.get("party_account_currency") not in (None, "", company_currency):
		return party_rows

	party_row = unreferenced[0]
	total = get_payment_party_row_signed_amount(voucher_doc, party_row)
	party_account_type = frappe.get_cached_value("Party Type", voucher_doc.party_type, "account_type")
	amounts = [
		get_reference_signed_amount(voucher_doc, reference, party_account_type) for reference in references
	]
	rest = total - sum(amounts)
	# Each allocation is rounded on its own: a cent of difference goes to the last
	# reference, so the rows still add up to the bank amount
	if abs(rest) <= Decimal("0.01"):
		amounts[-1] += rest
		rest = Decimal("0")
	if total <= 0 or rest < 0:
		return party_rows

	# total > 0: the GL row runs in the payment's own direction
	normal_indicator = party_row.get("Soll/Haben-Kennzeichen")
	other_indicator = "S" if normal_indicator == "H" else "H"

	def make_row(amount, reference=None):
		row = dict(party_row)
		row["Umsatz (ohne Soll/Haben-Kz)"] = abs(amount)
		row["Soll/Haben-Kennzeichen"] = normal_indicator if amount > 0 else other_indicator
		row["Beleginfo - Art 2"] = reference.get("reference_doctype") if reference else None
		row["Beleginfo - Inhalt 2"] = reference.get("reference_name") if reference else None
		# The settled invoice's date, as the query gives a referenced GL row (GitLab #105)
		invoice_date = get_reference_invoice_date(reference)
		row["Leistungsdatum"] = invoice_date
		row["Datum Zuord. Steuerperiode"] = invoice_date
		return row

	split_rows = [make_row(amount, reference) for reference, amount in zip(references, amounts, strict=True)]
	if rest:
		split_rows.append(make_row(rest))

	rows = []
	for row in party_rows:
		rows.extend(split_rows if row is party_row else [row])
	return rows


def get_party_row_reference(row, voucher_no):
	"""The document a party GL row settles, or None when it names only the payment itself."""
	reference = row.get("Beleginfo - Inhalt 2")
	return reference if reference and reference != voucher_no else None


def get_reference_signed_amount(voucher_doc, reference, party_account_type):
	"""
	Allocated amount of one reference, positive in the payment's own direction.

	A credit note normally runs against the payment (negative). A refund, a
	Pay entry to a customer against a credit note or a Receive entry from a
	supplier against a debit note, is booked by ERPNext in the payment's own
	direction (see PaymentEntry.add_party_gl_entries), so it counts positive.
	"""
	amount = to_datev_amount(flt(reference.get("allocated_amount")))
	is_refund = (
		amount < 0
		and reference.get("reference_doctype") in ("Sales Invoice", "Purchase Invoice")
		and (
			(party_account_type == "Receivable" and voucher_doc.payment_type == "Pay")
			or (party_account_type == "Payable" and voucher_doc.payment_type == "Receive")
		)
	)
	return abs(amount) if is_refund else amount


def get_reference_invoice_date(reference):
	"""Posting date of a referenced invoice; None for a Journal Entry or the rest row."""
	if not reference or reference.get("reference_doctype") not in ("Sales Invoice", "Purchase Invoice"):
		return None
	return frappe.db.get_value(
		reference.get("reference_doctype"), reference.get("reference_name"), "posting_date"
	)


def make_payment_entry_row(party_row, konto, gegenkonto):
	row = dict(party_row)
	row["Konto"] = konto
	row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
	row["BU-Schlüssel"] = ""
	# Konto is always the debited side for both Receive (Bank) and Pay (Kreditor)
	row["Soll/Haben-Kennzeichen"] = "S"
	# Only grouped lines take accounts, amount and BU from the DATEV Mapping (GitLab #74)
	row["_datev_payment_grouped"] = True
	return row


def set_payment_entry_reference(row, party_row, voucher_no):
	"""Remember the settled invoice for the Belegfeld 1 setting."""
	reference = party_row.get("Beleginfo - Inhalt 2")
	if reference and reference != voucher_no:
		row["_datev_payment_reference"] = reference


def get_payment_entry_party_rows(voucher_rows, voucher_doc):
	if not voucher_doc.get("party_type"):
		return []

	return [row for row in voucher_rows if row.get("Beleginfo - Art 3") == voucher_doc.party_type]


def get_payment_party_row_signed_amount(voucher_doc, party_row):
	"""
	Party row amount, positive in the payment's own direction.

	Receive credits the Debitor for an invoice (H) and debits it for a credit
	note (S). Pay is the mirror image.
	"""
	amount = Decimal(str(flt(party_row.get("Umsatz (ohne Soll/Haben-Kz)"))))
	normal_indicator = "H" if voucher_doc.payment_type == "Receive" else "S"
	return amount if party_row.get("Soll/Haben-Kennzeichen") == normal_indicator else -amount


def payment_party_rows_settle_bank_row(voucher_doc, party_rows, bank_row):
	"""True when the party rows net exactly to the bank posting."""
	bank_indicator = "S" if voucher_doc.payment_type == "Receive" else "H"
	if bank_row.get("Soll/Haben-Kennzeichen") != bank_indicator:
		return False

	net = sum(get_payment_party_row_signed_amount(voucher_doc, row) for row in party_rows)
	bank_amount = Decimal(str(flt(bank_row.get("Umsatz (ohne Soll/Haben-Kz)"))))
	return to_datev_amount(net) == to_datev_amount(bank_amount)


def to_datev_amount(amount):
	return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def apply_payment_entry_belegfeld_1(transactions, filters):
	"""
	Put the settled invoice number into Belegfeld 1 when DATEV Settings ask for it.

	Lets DATEV OPOS match payment and open item. The Payment Entry number stays
	in Beleginfo - Inhalt 1. A credit note booked against its original invoice
	gets that invoice's number the same way when "Belegfeld 1 on Credit Notes"
	says so (GitLab #113); its own number stays in Beleginfo - Inhalt 1.
	"""
	use_payment_reference = filters.get("payment_belegfeld_1") == PAYMENT_BELEGFELD_INVOICE
	use_offset_invoice = filters.get("credit_note_belegfeld_1") == CREDIT_NOTE_BELEGFELD_ORIGINAL_INVOICE
	if not use_payment_reference and not use_offset_invoice:
		return transactions

	for row in transactions:
		reference = use_payment_reference and row.get("_datev_payment_reference")
		offset_invoice = use_offset_invoice and row.get("_datev_offset_invoice")
		if reference:
			row["Belegfeld 1"] = reference
		elif offset_invoice:
			row["Belegfeld 1"] = offset_invoice

	return transactions


def get_payment_entry_export_accounts(voucher_doc, party_row, bank_row, filters):
	if voucher_doc.payment_type == "Receive":
		# Bank on Konto, Debitor on Gegenkonto
		return (
			get_payment_entry_account_number(voucher_doc.paid_to, bank_row),
			get_payment_entry_party_or_account_number(voucher_doc, voucher_doc.paid_from, party_row, filters),
		)

	if voucher_doc.payment_type == "Pay":
		# Kreditor on Konto, Bank on Gegenkonto
		return (
			get_payment_entry_party_or_account_number(voucher_doc, voucher_doc.paid_to, party_row, filters),
			get_payment_entry_account_number(voucher_doc.paid_from, bank_row),
		)

	return "", ""


def get_payment_entry_account_number(account_name, fallback_row):
	account_number = ""
	if account_name:
		account_number = frappe.db.get_value("Account", account_name, "account_number")
	if account_number:
		return account_number

	if fallback_row:
		return fallback_row.get("Konto") or ""

	return ""


def get_payment_entry_party_or_account_number(voucher_doc, account_name, fallback_row, filters):
	if voucher_doc.party_type in {"Customer", "Supplier"} and voucher_doc.party:
		return get_party_account_number(
			party_type=voucher_doc.party_type,
			party=voucher_doc.party,
			company=voucher_doc.company,
			primary_account=account_name,
			base_row=fallback_row or {},
			filters=filters,
		)

	return get_payment_entry_account_number(account_name, fallback_row)


def group_journal_entry_buchungsstapel(transactions, filters):
	"""
	Collapse sales-like or purchase-like Journal Entries into DATEV rows.

	Supported shapes:
	- Legacy: one party + matched business/tax pairs (1:1 or multi-rate by account name)
	- ITT-driven: one party + N business lines with Item Tax Template + bundled tax GL (N:1)
	"""
	if not transactions:
		return transactions

	grouped_transactions = []
	journal_rows_by_voucher = {}

	for row in transactions:
		if row.get("Beleginfo - Art 1") == "Journal Entry" and row.get("Belegfeld 1"):
			journal_rows_by_voucher.setdefault(row.get("Belegfeld 1"), []).append(row)
			continue

		grouped_transactions.append(row)

	for voucher_no, voucher_rows in journal_rows_by_voucher.items():
		grouped_transactions.extend(get_grouped_journal_entry_rows(voucher_no, voucher_rows, filters))

	return sorted(grouped_transactions, key=lambda row: row.get("Belegdatum"))


def get_grouped_journal_entry_rows(voucher_no, voucher_rows, filters):
	voucher_doc = load_voucher_doc("Journal Entry", voucher_no)
	if not voucher_doc:
		return voucher_rows

	soll_row, haben_row = get_journal_entry_transfer_rows(voucher_doc)
	if soll_row:
		return get_grouped_journal_entry_transfer_rows(voucher_rows, soll_row, haben_row, filters)

	party_row, counter_row = get_journal_entry_party_pair_rows(voucher_doc)
	if party_row:
		return get_grouped_journal_entry_party_pair_rows(
			voucher_rows, voucher_doc, party_row, counter_row, filters
		)

	anchor_row, split_rows, unmatched_tax_rows = get_journal_entry_anchor_split(voucher_doc)
	if anchor_row:
		return get_grouped_journal_entry_anchor_rows(
			voucher_rows, anchor_row, split_rows, unmatched_tax_rows, filters
		)

	party_row, grouped_row_inputs = get_qualifying_journal_entry_grouping(voucher_doc)
	if not party_row or not grouped_row_inputs:
		return voucher_rows

	from datev.datev.journal_entry import get_journal_entry_datev_direction

	direction = get_journal_entry_datev_direction(voucher_doc)
	if not direction:
		return voucher_rows

	base_row = get_journal_entry_base_row(voucher_rows, party_row)
	party_no = get_party_account_number(
		party_type=party_row.get("party_type"),
		party=party_row.get("party"),
		company=voucher_doc.company,
		primary_account=party_row.get("account"),
		base_row=base_row,
		filters=filters,
	)
	if not party_no:
		return voucher_rows

	grouped_rows = []
	for business_row, tax_row in grouped_row_inputs:
		business_no = get_journal_entry_export_account_number(business_row)
		if not business_no:
			return voucher_rows

		# Erlös/Aufwand on Konto, party on Gegenkonto; invoices use the mirrored
		# layout, the booking is the same (GitLab #97)
		konto, gegenkonto = business_no, party_no
		export_amount = get_journal_entry_export_amount(business_row, tax_row, filters, voucher_doc.company)

		grouped_row = dict(base_row)
		grouped_row["Umsatz (ohne Soll/Haben-Kz)"] = export_amount
		grouped_row["Soll/Haben-Kennzeichen"] = get_party_first_amount_indicator(direction, export_amount)
		grouped_row["Konto"] = konto
		grouped_row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
		grouped_row["BU-Schlüssel"] = get_business_row_bu_schluessel(business_row, tax_row)
		set_kost_values(grouped_row, business_row, filters)
		grouped_row["_datev_party_no"] = party_no
		grouped_row["_datev_party_column"] = "Gegenkonto (ohne BU-Schlüssel)"
		grouped_rows.append(grouped_row)

	return merge_journal_entry_datev_rows(grouped_rows)


def get_grouped_journal_entry_transfer_rows(voucher_rows, soll_row, haben_row, filters=None):
	"""
	Collapse a party-less two-row transfer (e.g. Bank an Kasse) into one row.

	Like Payment Entry: Konto is the debited side, so S/H is always S. The
	"Journal Entry - Both" mapping sets the same accounts from the header fields.
	"""
	if len(voucher_rows) != 2:
		return voucher_rows

	konto = get_journal_entry_export_account_number(soll_row)
	gegenkonto = get_journal_entry_export_account_number(haben_row)
	if not konto or not gegenkonto:
		return voucher_rows

	# GL row order within a voucher is not deterministic; base on the Soll row
	base_row = next(
		(row for row in voucher_rows if row.get("Soll/Haben-Kennzeichen") == "S"),
		voucher_rows[0],
	)
	amount = soll_row.get("debit") or soll_row.get("debit_in_account_currency") or 0

	grouped_row = dict(base_row)
	grouped_row["Umsatz (ohne Soll/Haben-Kz)"] = abs(
		Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	)
	grouped_row["Soll/Haben-Kennzeichen"] = "S"
	grouped_row["Konto"] = konto
	grouped_row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
	grouped_row["BU-Schlüssel"] = get_journal_entry_transfer_bu_schluessel(soll_row, haben_row)
	# A cash booking (Kasse an Erlöse) takes the KOST of its Erlös/Aufwand row
	profit_and_loss_row = get_journal_entry_profit_and_loss_row(soll_row, haben_row)
	if profit_and_loss_row:
		set_kost_values(grouped_row, profit_and_loss_row, filters)
	return [grouped_row]


def get_journal_entry_profit_and_loss_row(soll_row, haben_row):
	for row in (soll_row, haben_row):
		if get_journal_entry_account_root_type(row.get("account")) in PROFIT_AND_LOSS_ROOT_TYPES:
			return row
	return None


def get_journal_entry_party_pair_rows(voucher_doc):
	"""
	Return (party_row, counter_row) for a two-row Journal Entry of one party
	against one balance-sheet account, else (None, None).

	Covers opening entries (Debitor an 9008, 9009 an Kreditor) and payments booked
	as Journal Entry (Kreditor or Employee an Bank). Without an Erlös/Aufwand row
	the party grouping does not apply, and the raw GL rows would export against
	9090, or against the header Personenkonto once a DATEV Mapping writes it into
	Gegenkonto (Konto = Gegenkonto, GitLab #87).

	Qualifies only when the JE has exactly two amount rows, each on one side;
	one names a party on a Receivable/Payable account; the other has no party,
	is no tax row and books an Asset/Liability/Equity account.
	"""
	account_rows = [row for row in (voucher_doc.get("accounts") or []) if has_journal_entry_amount(row)]
	if len(account_rows) != 2:
		return None, None

	party_rows = [row for row in account_rows if has_journal_entry_party(row)]
	if len(party_rows) != 1:
		return None, None

	party_row = party_rows[0]
	counter_row = account_rows[1] if party_row is account_rows[0] else account_rows[0]

	if get_journal_entry_account_type(party_row.get("account")) not in PARTY_ACCOUNT_TYPES:
		return None, None
	if get_journal_entry_account_root_type(counter_row.get("account")) not in TRANSFER_ROOT_TYPES:
		return None, None
	if is_journal_entry_tax_row(counter_row):
		return None, None

	for row in account_rows:
		if (get_journal_entry_debit_amount(row) > 0) == (get_journal_entry_credit_amount(row) > 0):
			return None, None

	return party_row, counter_row


def get_grouped_journal_entry_party_pair_rows(voucher_rows, voucher_doc, party_row, counter_row, filters):
	"""
	Collapse a party pair (see get_journal_entry_party_pair_rows) into one row.

	Personenkonto on Konto, the other account on Gegenkonto, S/H from the party
	row's side, no BU (a balance-sheet booking carries no tax). The row keeps its
	accounts against DATEV Mapping (get_mapping_target_column).
	"""
	if len(voucher_rows) != 2:
		return voucher_rows

	base_row = get_journal_entry_base_row(voucher_rows, party_row)
	party_no = get_party_account_number(
		party_type=party_row.get("party_type"),
		party=party_row.get("party"),
		company=voucher_doc.company,
		primary_account=party_row.get("account"),
		base_row={},
		filters={},
	)
	counter_no = get_journal_entry_export_account_number(counter_row)
	if not party_no or not counter_no or party_no == counter_no:
		# DATEV rejects Konto = Gegenkonto; such a booking stays visible as raw rows
		return voucher_rows

	party_debit = get_journal_entry_debit_amount(party_row)
	amount = party_debit or get_journal_entry_credit_amount(party_row)

	grouped_row = dict(base_row)
	grouped_row["Umsatz (ohne Soll/Haben-Kz)"] = abs(
		Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	)
	grouped_row["Soll/Haben-Kennzeichen"] = "S" if party_debit > 0 else "H"
	grouped_row["Konto"] = party_no
	grouped_row["Gegenkonto (ohne BU-Schlüssel)"] = counter_no
	grouped_row["BU-Schlüssel"] = ""
	grouped_row["_datev_party_no"] = party_no
	grouped_row["_datev_party_column"] = "Konto"
	grouped_row["_datev_party_pair_row"] = 1
	return [grouped_row]


def get_journal_entry_anchor_split(voucher_doc):
	"""
	Split a party-less multi-row Journal Entry around one anchor row (GitLab #108).

	Returns (anchor_row, [(row, tax_row, tax_amount)], unmatched_tax_rows), else
	(None, [], []). Qualifies when the JE has more than two amount rows, none with
	a party or on both sides, and at least one Asset/Liability row that is no tax
	row. The anchor is the largest of those; on a tie the first.

	Every other row is booked against the anchor. A taxed Erlös/Aufwand row takes
	its share of the matching VAT row (see match_journal_entry_anchor_tax_rows).
	"""
	account_rows = [row for row in (voucher_doc.get("accounts") or []) if has_journal_entry_amount(row)]
	if len(account_rows) <= 2:
		return None, [], []

	for row in account_rows:
		if has_journal_entry_party(row):
			return None, [], []
		if (get_journal_entry_debit_amount(row) > 0) == (get_journal_entry_credit_amount(row) > 0):
			return None, [], []

	tax_rows = [row for row in account_rows if is_journal_entry_tax_row(row)]
	other_rows = [row for row in account_rows if not any(row is tax_row for tax_row in tax_rows)]
	anchor_rows = [
		row
		for row in other_rows
		if get_journal_entry_account_root_type(row.get("account")) in ANCHOR_ROOT_TYPES
	]
	if not anchor_rows:
		return None, [], []

	# max() keeps the first of equal amounts
	anchor_row = max(anchor_rows, key=get_journal_entry_row_amount)
	other_rows = [row for row in other_rows if row is not anchor_row]
	taxed_rows = get_journal_entry_taxed_rows(other_rows, voucher_doc.get("company"))
	tax_by_row, unmatched_tax_rows = match_journal_entry_anchor_tax_rows(taxed_rows, tax_rows)

	split_rows = []
	for index, row in enumerate(other_rows):
		tax_row, tax_amount = tax_by_row.get(index, (None, Decimal("0")))
		split_rows.append((row, tax_row, tax_amount))
	return anchor_row, split_rows, unmatched_tax_rows


def get_journal_entry_taxed_rows(rows, company):
	"""
	{index: row} of the Erlös/Aufwand rows that carry tax: an Item Tax Template,
	a BU-Schlüssel or an Automatikkonto (GitLab #108).
	"""
	automatic_accounts = None
	taxed_rows = {}
	for index, row in enumerate(rows):
		if get_journal_entry_account_root_type(row.get("account")) not in PROFIT_AND_LOSS_ROOT_TYPES:
			continue
		if row.get("custom_item_tax_template") or row.get("custom_bu_schlussel"):
			taxed_rows[index] = row
			continue
		if automatic_accounts is None:
			automatic_accounts = get_automatic_account_numbers(company)
		if cstr(get_journal_entry_export_account_number(row)) in automatic_accounts:
			taxed_rows[index] = row
	return taxed_rows


def match_journal_entry_anchor_tax_rows(taxed_rows, tax_rows):
	"""
	Spread each VAT row over the taxed rows it belongs to (GitLab #108).

	A taxed row belongs to a VAT row on the same side whose account is that of its
	Item Tax Template, or whose rate is its rate (Item Tax Template, or the rate in
	the account name). A row without a known rate takes the only VAT account on its
	side. Among several VAT rows the one on the row's Cost Center wins. A VAT row
	shared by several rows is split by their net amounts; the last row takes the
	rounding difference.

	Returns ({index: (tax_row, tax_amount)}, unmatched tax rows).
	"""
	rows_by_tax_row = {}
	for index, row in taxed_rows.items():
		tax_row = get_journal_entry_anchor_tax_row(row, tax_rows)
		if tax_row is not None:
			rows_by_tax_row.setdefault(id(tax_row), []).append(index)

	tax_by_row = {}
	unmatched_tax_rows = []
	for tax_row in tax_rows:
		indexes = rows_by_tax_row.get(id(tax_row))
		if not indexes:
			unmatched_tax_rows.append(tax_row)
			continue

		tax_total = get_journal_entry_row_amount(tax_row)
		net_total = sum(get_journal_entry_row_amount(taxed_rows[index]) for index in indexes)
		remaining = tax_total
		for position, index in enumerate(indexes):
			if position == len(indexes) - 1:
				share = remaining
			else:
				share = (tax_total * get_journal_entry_row_amount(taxed_rows[index]) / net_total).quantize(
					Decimal("0.01"), rounding=ROUND_HALF_UP
				)
			remaining -= share
			tax_by_row[index] = (tax_row, share)

	return tax_by_row, unmatched_tax_rows


def get_journal_entry_anchor_tax_row(row, tax_rows):
	is_debit = get_journal_entry_debit_amount(row) > 0
	candidates = [
		tax_row for tax_row in tax_rows if (get_journal_entry_debit_amount(tax_row) > 0) == is_debit
	]

	tax_rate = get_journal_entry_account_tax_rate(row)
	template = row.get("custom_item_tax_template")
	if template:
		matches = [tax_row for tax_row in candidates if tax_row.get("custom_item_tax_template") == template]
		if not matches:
			from datev.datev.journal_entry import get_item_tax_template_details

			details = get_item_tax_template_details(template) or {}
			matches = [
				tax_row for tax_row in candidates if tax_row.get("account") == details.get("tax_account")
			]
			tax_rate = normalize_tax_rate_key(details.get("tax_rate") or "") or tax_rate
		if matches:
			candidates, tax_rate = matches, ""

	if tax_rate:
		candidates = [
			tax_row for tax_row in candidates if get_journal_entry_tax_row_rate(tax_row) == tax_rate
		]

	same_cost_center = [
		tax_row for tax_row in candidates if tax_row.get("cost_center") == row.get("cost_center")
	]
	candidates = same_cost_center or candidates
	if len({tax_row.get("account") for tax_row in candidates}) != 1:
		return None
	return candidates[0]


def get_journal_entry_tax_row_rate(tax_row):
	"""Rate of a VAT row: from the account name, else the account's Tax Rate."""
	tax_rate = get_journal_entry_account_tax_rate(tax_row)
	if tax_rate or not tax_row.get("account"):
		return tax_rate

	return normalize_tax_rate_key(frappe.db.get_value("Account", tax_row.get("account"), "tax_rate") or "")


def get_grouped_journal_entry_anchor_rows(voucher_rows, anchor_row, split_rows, unmatched_tax_rows, filters):
	"""
	One DATEV row per other row against the anchor (GitLab #108).

	Like a transfer, Konto is the debited side and S/H is always S. A taxed
	Erlös/Aufwand row exports gross with its own BU; its VAT row is absorbed. A VAT
	row without such a row exports on its own. Each row keeps the KOST of its source
	row. A row on the anchor's own account books nothing and is left out.
	"""
	anchor_no = get_journal_entry_export_account_number(anchor_row)
	if not anchor_no:
		return voucher_rows

	base_row = next(
		(row for row in voucher_rows if row.get("Soll/Haben-Kennzeichen") == "S"),
		voucher_rows[0],
	)
	inputs = list(split_rows) + [(tax_row, None, None) for tax_row in unmatched_tax_rows]

	grouped_rows = []
	for row, tax_row, tax_amount in inputs:
		row_no = get_journal_entry_export_account_number(row)
		if not row_no:
			return voucher_rows
		if cstr(row_no) == cstr(anchor_no):
			continue

		bu_schluessel = ""
		if tax_amount is not None and (
			get_journal_entry_account_root_type(row.get("account")) in PROFIT_AND_LOSS_ROOT_TYPES
		):
			bu_schluessel = get_business_row_bu_schluessel(row, tax_row)

		amount = get_journal_entry_row_amount(row) + (tax_amount or 0)
		if get_journal_entry_debit_amount(row) > 0:
			konto, gegenkonto = row_no, anchor_no
		else:
			konto, gegenkonto = anchor_no, row_no

		grouped_row = dict(base_row)
		grouped_row["Umsatz (ohne Soll/Haben-Kz)"] = abs(
			Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
		)
		grouped_row["Soll/Haben-Kennzeichen"] = "S"
		grouped_row["Konto"] = konto
		grouped_row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
		grouped_row["BU-Schlüssel"] = bu_schluessel
		set_kost_values(grouped_row, row, filters)
		grouped_row["_datev_anchor_row"] = 1
		grouped_rows.append(grouped_row)

	return merge_journal_entry_datev_rows(grouped_rows)


def get_journal_entry_anchor_warnings(unmatched_tax_rows):
	return [
		_("VAT row {0} could not be matched to a revenue or expense row").format(tax_row.get("idx"))
		for tax_row in unmatched_tax_rows
	]


def get_journal_entry_transfer_bu_schluessel(soll_row, haben_row):
	"""
	BU of a party-less two-row Journal Entry.

	A transfer between balance-sheet accounts (Bank an Kasse) carries no tax, so
	no BU. A cash booking (Kasse/Bank against Erlös/Aufwand) takes the BU of its
	Erlös/Aufwand row, like a grouped sales Journal Entry. On an Automatikkonto
	clear_automatic_account_bu_schluessel removes it again (GitLab #86).
	"""
	for row in (soll_row, haben_row):
		if get_journal_entry_account_root_type(row.get("account")) in PROFIT_AND_LOSS_ROOT_TYPES:
			return get_business_row_bu_schluessel(row)

	return ""


def get_journal_entry_transfer_rows(voucher_doc):
	"""
	Return (soll_row, haben_row) for a party-less two-row Journal Entry.

	Qualifies only when the JE has exactly two amount rows, neither row has a
	party or is a tax row, and the accounts are either
	- both Asset/Liability/Equity (Bank an Kasse), or
	- one Kasse/Bank account (account type Cash/Bank) and one Income/Expense
	  account, e.g. a Kassenbericht 1000 Kasse an 8400 Erlöse (GitLab #86).
	Any other shape returns (None, None) and keeps the raw GL rows (9090).
	"""
	account_rows = [row for row in (voucher_doc.get("accounts") or []) if has_journal_entry_amount(row)]
	if len(account_rows) != 2:
		return None, None

	for row in account_rows:
		if has_journal_entry_party(row):
			return None, None
		if is_journal_entry_tax_row(row):
			return None, None

	if not is_journal_entry_transfer_pair(account_rows) and not is_journal_entry_cash_pair(account_rows):
		return None, None

	soll_rows = [
		row
		for row in account_rows
		if get_journal_entry_debit_amount(row) > 0 and get_journal_entry_credit_amount(row) == 0
	]
	haben_rows = [
		row
		for row in account_rows
		if get_journal_entry_credit_amount(row) > 0 and get_journal_entry_debit_amount(row) == 0
	]
	if len(soll_rows) != 1 or len(haben_rows) != 1:
		return None, None

	soll_number = get_journal_entry_export_account_number(soll_rows[0])
	if soll_number and soll_number == get_journal_entry_export_account_number(haben_rows[0]):
		# DATEV rejects Konto = Gegenkonto; a booking on one account against itself
		# is most likely an error and stays visible as raw rows. Checked here so the
		# header fields stay empty too and Mapping cannot write it back (GitLab #86)
		return None, None

	return soll_rows[0], haben_rows[0]


def is_journal_entry_transfer_pair(account_rows):
	"""Both accounts are balance-sheet accounts (Bank an Kasse)."""
	return all(
		get_journal_entry_account_root_type(row.get("account")) in TRANSFER_ROOT_TYPES for row in account_rows
	)


def is_journal_entry_cash_pair(account_rows):
	"""One Kasse/Bank account against one Erlös/Aufwand account."""
	first, second = account_rows
	return any(
		get_journal_entry_account_type(cash.get("account")) in CASH_ACCOUNT_TYPES
		and get_journal_entry_account_root_type(other.get("account")) in PROFIT_AND_LOSS_ROOT_TYPES
		for cash, other in ((first, second), (second, first))
	)


def has_journal_entry_party(row):
	"""
	True when the row names a party.

	A Party Type without a Party (left over in the form, e.g. "Customer" on a
	Geldtransit row) is no party: ERPNext books no party ledger for it, and the
	row exports like one without Party Type (GitLab #86).
	"""
	return bool(row.get("party"))


def get_journal_entry_account_root_type(account_name):
	if not account_name:
		return ""

	return frappe.db.get_value("Account", account_name, "root_type") or ""


def get_journal_entry_export_amount(business_row, tax_row, filters, company=None):
	"""Return net or gross Umsatz for a JE business line (same basis as invoices)."""
	net_amount = abs(get_journal_entry_row_amount(business_row))
	if (filters or {}).get("invoice_amount_basis") != AMOUNT_BASIS_GROSS:
		return net_amount

	template = business_row.get("custom_item_tax_template")
	if template:
		# Lazy import avoids circular import with journal_entry.py
		from datev.datev.journal_entry import get_item_tax_template_details

		details = get_item_tax_template_details(template, company)
		tax_rate = Decimal(str((details or {}).get("tax_rate") or 0))
		if tax_rate:
			gross_amount = net_amount * (Decimal("1") + tax_rate / Decimal("100"))
			return gross_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
		return net_amount

	if tax_row:
		return abs(net_amount + get_journal_entry_row_amount(tax_row))

	return net_amount


def merge_journal_entry_datev_rows(grouped_rows):
	"""Sum Umsatz for rows with the same Konto + BU + S/H + Gegenkonto (invoice-style)."""
	if not grouped_rows:
		return grouped_rows

	merged = {}
	order = []
	for row in grouped_rows:
		group_key = (
			row.get("Konto") or "",
			row.get("BU-Schlüssel") or "",
			row.get("Soll/Haben-Kennzeichen") or "",
			row.get("Gegenkonto (ohne BU-Schlüssel)") or "",
			row.get("_datev_kost1") or "",
			row.get("_datev_kost2") or "",
		)
		if group_key not in merged:
			merged[group_key] = dict(row)
			order.append(group_key)
			continue

		existing = merged[group_key]
		existing_amount = Decimal(str(existing.get("Umsatz (ohne Soll/Haben-Kz)") or 0))
		add_amount = Decimal(str(row.get("Umsatz (ohne Soll/Haben-Kz)") or 0))
		existing["Umsatz (ohne Soll/Haben-Kz)"] = abs(existing_amount + add_amount)

	return [merged[key] for key in order]


def get_business_row_bu_schluessel(business_row, tax_row=None):
	"""BU comes from the business row; tax GL never carries BU."""
	if business_row.get("custom_bu_schlussel"):
		return str(business_row.get("custom_bu_schlussel"))

	template = business_row.get("custom_item_tax_template")
	if template:
		bu = frappe.db.get_value("Item Tax Template", template, "custom_bu_schlussel")
		if bu:
			return str(bu)

	# Legacy fallback: unique BU mapped from tax account (old entries without ITT)
	if tax_row:
		return get_journal_entry_bu_schluessel(tax_row)

	return ""


def get_qualifying_journal_entry_grouping(voucher_doc):
	account_rows = [row for row in (voucher_doc.get("accounts") or []) if has_journal_entry_amount(row)]
	if len(account_rows) < 3:
		return None, None

	sales_party_rows = [row for row in account_rows if is_sales_journal_entry_party_row(row)]
	if len(sales_party_rows) == 1:
		matched = match_sales_journal_entry_rows(account_rows, sales_party_rows[0])
		if matched:
			return sales_party_rows[0], matched

	purchase_party_rows = [row for row in account_rows if is_purchase_journal_entry_party_row(row)]
	if len(purchase_party_rows) == 1:
		matched = match_purchase_journal_entry_rows(account_rows, purchase_party_rows[0])
		if matched:
			return purchase_party_rows[0], matched

	return None, None


def match_sales_journal_entry_rows(account_rows, party_row):
	counter_rows = [
		row for row in account_rows if row is not party_row and get_journal_entry_credit_amount(row) > 0
	]
	return match_journal_entry_counter_rows(counter_rows)


def match_purchase_journal_entry_rows(account_rows, party_row):
	counter_rows = [
		row for row in account_rows if row is not party_row and get_journal_entry_debit_amount(row) > 0
	]
	return match_journal_entry_counter_rows(counter_rows)


def match_journal_entry_counter_rows(counter_rows):
	tax_rows = [row for row in counter_rows if is_journal_entry_tax_row(row)]
	business_rows = [row for row in counter_rows if row not in tax_rows]
	if not business_rows:
		return []

	# ITT-driven path: one DATEV row per business line; tax rows may be bundled (N:1)
	template_business_rows = [
		row for row in business_rows if row.get("custom_item_tax_template") or row.get("custom_bu_schlussel")
	]
	if template_business_rows and len(template_business_rows) == len(business_rows):
		return match_journal_entry_by_template(business_rows, tax_rows)

	if not tax_rows or len(business_rows) != len(tax_rows):
		return []

	if len(business_rows) == 1:
		return [(business_rows[0], tax_rows[0])] if len(tax_rows) == 1 else []

	return match_multi_row_journal_entry_counter_rows(business_rows, tax_rows)


def match_journal_entry_by_template(business_rows, tax_rows):
	"""Pair each business row with a tax row for the same Item Tax Template when possible."""
	tax_by_template = {}
	for tax_row in tax_rows:
		template = tax_row.get("custom_item_tax_template")
		if template and template not in tax_by_template:
			tax_by_template[template] = tax_row

	# Fallback: unique tax account → tax row
	tax_by_account = {}
	for tax_row in tax_rows:
		account = tax_row.get("account")
		if account and account not in tax_by_account:
			tax_by_account[account] = tax_row

	grouped_row_inputs = []
	for business_row in business_rows:
		tax_row = None
		template = business_row.get("custom_item_tax_template")
		if template:
			tax_row = tax_by_template.get(template)

		if not tax_row and tax_rows:
			# Prefer first tax row only as legacy pairing hint; BU still from business row
			tax_row = tax_rows[0] if len(tax_rows) == 1 else tax_by_account.get(business_row.get("account"))

		grouped_row_inputs.append((business_row, tax_row))

	return grouped_row_inputs


def match_multi_row_journal_entry_counter_rows(business_rows, tax_rows):
	tax_rows_by_rate = {}
	for tax_row in tax_rows:
		tax_rate = get_journal_entry_account_tax_rate(tax_row)
		if not tax_rate or tax_rate in tax_rows_by_rate:
			return []

		tax_rows_by_rate[tax_rate] = tax_row

	grouped_row_inputs = []
	seen_tax_rates = set()

	for business_row in business_rows:
		tax_rate = get_journal_entry_account_tax_rate(business_row)
		if not tax_rate or tax_rate in seen_tax_rates or tax_rate not in tax_rows_by_rate:
			return []

		seen_tax_rates.add(tax_rate)
		grouped_row_inputs.append((business_row, tax_rows_by_rate[tax_rate]))

	return grouped_row_inputs


def get_journal_entry_account_tax_rate(row):
	account_name = row.get("account") or ""
	match = ACCOUNT_TAX_RATE_PATTERN.search(account_name)
	if not match:
		return ""

	return normalize_tax_rate_key(match.group(1).replace(",", "."))


def is_sales_journal_entry_party_row(row):
	return (
		get_journal_entry_account_type(row.get("account")) == "Receivable"
		and row.get("party_type") == "Customer"
		and bool(row.get("party"))
		and get_journal_entry_debit_amount(row) > 0
		and get_journal_entry_credit_amount(row) == 0
	)


def is_purchase_journal_entry_party_row(row):
	return (
		get_journal_entry_account_type(row.get("account")) == "Payable"
		and row.get("party_type") == "Supplier"
		and bool(row.get("party"))
		and get_journal_entry_credit_amount(row) > 0
		and get_journal_entry_debit_amount(row) == 0
	)


def has_journal_entry_amount(row):
	return get_journal_entry_row_amount(row) > 0


def get_journal_entry_row_amount(row):
	return max(get_journal_entry_debit_amount(row), get_journal_entry_credit_amount(row))


def get_journal_entry_debit_amount(row):
	# Company currency first: the Buchungsstapel is in the company currency, like the GL.
	return Decimal(str(row.get("debit") or row.get("debit_in_account_currency") or 0))


def get_journal_entry_credit_amount(row):
	return Decimal(str(row.get("credit") or row.get("credit_in_account_currency") or 0))


def get_journal_entry_account_type(account_name):
	if not account_name:
		return ""

	return frappe.db.get_value("Account", account_name, "account_type") or ""


def get_journal_entry_export_account_number(row):
	if row.get("custom_datev_account_no"):
		return row.get("custom_datev_account_no")

	if not row.get("account"):
		return ""

	return frappe.db.get_value("Account", row.get("account"), "account_number") or ""


def get_journal_entry_bu_schluessel(row):
	if not row.get("account"):
		return ""

	bu_schluessel_by_account = get_item_tax_template_bu_schluessel_by_account()
	matches = bu_schluessel_by_account.get(row.get("account")) or set()
	if len(matches) != 1:
		return ""

	return next(iter(matches))


def is_journal_entry_tax_row(row):
	account_name = row.get("account")
	if not account_name:
		return False

	if cint_bool_local(row.get("custom_datev_auto_tax")):
		return True

	if get_journal_entry_account_type(account_name) == "Tax":
		return True

	return account_name in get_item_tax_template_accounts()


def cint_bool_local(value):
	return int(value or 0) == 1


def get_item_tax_template_accounts():
	return set(build_item_tax_template_bu_schluessel_by_account(include_blank=True))


@request_cache
def get_item_tax_template_bu_schluessel_by_account():
	# Once per request: invoices without Item Tax Template ask for it per item (GitLab #117)
	return build_item_tax_template_bu_schluessel_by_account(include_blank=False)


def get_item_tax_template_bu_schluessel_by_tax_rate():
	return build_item_tax_template_bu_schluessel_by_tax_rate(include_blank=False)


def build_item_tax_template_bu_schluessel_by_account(include_blank=False):
	template_rows = frappe.get_all(
		"Item Tax Template",
		fields=["name", "custom_bu_schlussel"],
		limit_page_length=0,
	)
	if not template_rows:
		return {}

	template_meta = frappe.get_meta("Item Tax Template")
	table_fields = [df for df in template_meta.fields if df.fieldtype == "Table" and df.options]
	if not table_fields:
		return {}

	child_meta_cache = {}
	bu_schluessel_by_account = {}

	for template_row in template_rows:
		template_doc = load_voucher_doc("Item Tax Template", template_row.name)
		if not template_doc:
			continue

		for table_df in table_fields:
			if table_df.options not in child_meta_cache:
				child_meta_cache[table_df.options] = frappe.get_meta(table_df.options)
			child_meta = child_meta_cache[table_df.options]
			account_fields = [
				df.fieldname for df in child_meta.fields if df.fieldtype == "Link" and df.options == "Account"
			]
			if not account_fields:
				continue

			for child_row in template_doc.get(table_df.fieldname) or []:
				for account_field in account_fields:
					account_name = child_row.get(account_field)
					if not account_name:
						continue

					bu_schluessel = template_row.custom_bu_schlussel
					if bu_schluessel in (None, "") and not include_blank:
						continue

					bu_schluessel_by_account.setdefault(account_name, set()).add(
						"" if bu_schluessel in (None, "") else str(bu_schluessel)
					)

	return bu_schluessel_by_account


def build_item_tax_template_bu_schluessel_by_tax_rate(include_blank=False):
	template_rows = frappe.get_all(
		"Item Tax Template",
		fields=["name", "custom_bu_schlussel"],
		limit_page_length=0,
	)
	if not template_rows:
		return {}

	template_meta = frappe.get_meta("Item Tax Template")
	table_fields = [df for df in template_meta.fields if df.fieldtype == "Table" and df.options]
	if not table_fields:
		return {}

	bu_schluessel_by_tax_rate = {}

	for template_row in template_rows:
		template_doc = load_voucher_doc("Item Tax Template", template_row.name)
		if not template_doc:
			continue

		for table_df in table_fields:
			for child_row in template_doc.get(table_df.fieldname) or []:
				tax_rate = normalize_tax_rate_key(child_row.get("tax_rate"))
				if not tax_rate:
					continue

				bu_schluessel = template_row.custom_bu_schlussel
				if bu_schluessel in (None, "") and not include_blank:
					continue

				bu_schluessel_by_tax_rate.setdefault(tax_rate, set()).add(
					"" if bu_schluessel in (None, "") else str(bu_schluessel)
				)

	return bu_schluessel_by_tax_rate


def normalize_tax_rate_key(value):
	if value in (None, ""):
		return ""

	return str(Decimal(str(value)).normalize())


def get_journal_entry_base_row(voucher_rows, party_row):
	for row in voucher_rows:
		if row.get("Beleginfo - Art 3") == party_row.get("party_type") and row.get(
			"Beleginfo - Inhalt 3"
		) == party_row.get("party"):
			return dict(row)

	return dict(voucher_rows[0])


def get_payment_entry_params(filters):
	extra_fields = """
		, 'Zahlungsreferenz' as 'Beleginfo - Art 5'
		, pe.reference_no as 'Beleginfo - Inhalt 5'
		, 'Buchungstag' as 'Beleginfo - Art 6'
		, pe.reference_date as 'Beleginfo - Inhalt 6'
		, '' as 'Fälligkeit'
		-- The settled invoice's date; empty on the bank row and unallocated amounts (GitLab #105)
		, COALESCE(ref_si.posting_date, ref_pi.posting_date) as 'Leistungsdatum'
		, COALESCE(ref_si.posting_date, ref_pi.posting_date) as 'Datum Zuord. Steuerperiode'
	"""

	extra_joins = """
		LEFT JOIN `tabPayment Entry` pe
		ON gl.voucher_no = pe.name

		LEFT JOIN `tabSales Invoice` ref_si
		ON gl.against_voucher_type = 'Sales Invoice'
		AND gl.against_voucher = ref_si.name

		LEFT JOIN `tabPurchase Invoice` ref_pi
		ON gl.against_voucher_type = 'Purchase Invoice'
		AND gl.against_voucher = ref_pi.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Payment Entry'
		{docstatus_filter}
	""".format(docstatus_filter=get_voucher_docstatus_filter("pe", filters))

	return extra_fields, extra_joins, extra_filters


def get_sales_invoice_params(filters):
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		-- DATEV allows no Fälligkeit on a Gutschrift (REW02890, GitLab #97)
		, CASE WHEN si.is_return = 1 THEN NULL ELSE si.due_date END as 'Fälligkeit'
		-- Leistungsdatum and Datum Zuord. Steuerperiode: the invoice date (GitLab #105)
		, si.posting_date as 'Leistungsdatum'
		, si.posting_date as 'Datum Zuord. Steuerperiode'
	"""

	extra_joins = """
		LEFT JOIN `tabSales Invoice` si
		ON gl.voucher_no = si.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Sales Invoice'
		{docstatus_filter}
	""".format(docstatus_filter=get_voucher_docstatus_filter("si", filters))

	return extra_fields, extra_joins, extra_filters


def get_purchase_invoice_params(filters):
	extra_fields = """
		-- Beleginfo - Art takes 20 characters (REW00967, GitLab #113)
		, 'Lief.-Rechnungsnr.' as 'Beleginfo - Art 5'
		, pi.bill_no as 'Beleginfo - Inhalt 5'
		, 'Lief.-Rechnungsdatum' as 'Beleginfo - Art 6'
		, pi.bill_date as 'Beleginfo - Inhalt 6'
		-- DATEV allows no Fälligkeit on a Gutschrift (REW02890, GitLab #97)
		, CASE WHEN pi.is_return = 1 THEN NULL ELSE pi.due_date END as 'Fälligkeit'
		-- Leistungsdatum and Datum Zuord. Steuerperiode: the invoice date (GitLab #105)
		, pi.posting_date as 'Leistungsdatum'
		, pi.posting_date as 'Datum Zuord. Steuerperiode'
	"""

	extra_joins = """
		LEFT JOIN `tabPurchase Invoice` pi
		ON gl.voucher_no = pi.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Purchase Invoice'
		{docstatus_filter}
	""".format(docstatus_filter=get_voucher_docstatus_filter("pi", filters))

	return extra_fields, extra_joins, extra_filters


def get_journal_entry_params(filters):
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		, '' as 'Fälligkeit'
		, '' as 'Leistungsdatum'
		, '' as 'Datum Zuord. Steuerperiode'
	"""

	extra_joins = """
		LEFT JOIN `tabJournal Entry` je
		ON gl.voucher_no = je.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Journal Entry'
		{docstatus_filter}
	""".format(docstatus_filter=get_voucher_docstatus_filter("je", filters))

	return extra_fields, extra_joins, extra_filters


def get_generic_params(filters):
	# produce empty fields so all rows will have the same length
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		, '' as 'Fälligkeit'
		, '' as 'Leistungsdatum'
		, '' as 'Datum Zuord. Steuerperiode'
	"""
	extra_joins = ""

	if filters.get("exclude_voucher_types"):
		# exclude voucher types that are queried by a dedicated method
		extra_filters = "AND gl.voucher_type NOT IN %(exclude_voucher_types)s"

	# if voucher type filter is set, allow only this type
	if filters.get("voucher_type"):
		extra_filters += " AND gl.voucher_type = %(voucher_type)s"

	return extra_fields, extra_joins, extra_filters


def run_query(filters, extra_fields, extra_joins, extra_filters, as_dict=1):
	"""
	Get a list of accounting entries.

	Select GL Entries joined with Account and Party Account in order to get the
	account numbers. Returns a list of accounting entries.

	Arguments:
	filters -- dict of filters to be passed to the sql query
	as_dict -- return as list of dicts [0,1]
	"""
	ensure_datev_query_filter_defaults(filters)
	cancelled_fields, cancelled_filter = get_cancelled_query_parts(filters)
	query = """
		SELECT

			/* either debit or credit amount; always positive */
			case ROUND(gl.debit, 2) when 0 then ROUND(gl.credit, 2) else ROUND(gl.debit, 2) end as 'Umsatz (ohne Soll/Haben-Kz)',

			/* 'H' when credit, 'S' when debit */
			case ROUND(gl.debit, 2) when 0 then 'H' else 'S' end as 'Soll/Haben-Kennzeichen',

			/* A party row on a receivable/payable account books on the Personenkonto:
			   DATEV refuses postings on the Debitoren/Kreditoren Sammelkonto (GitLab #72).
			   Debtor/Creditor Number first, as in get_party_account_number. */
			CASE
				WHEN gl.party_type IN ('Customer', 'Supplier')
					AND acc.account_type IN ('Receivable', 'Payable')
				THEN COALESCE(NULLIF(par.debtor_creditor_number, ''), acc.account_number)
				ELSE acc.account_number
			END as 'Konto',

			/* against number or, if empty, party against number */
			CASE gl.is_opening when 'Yes' then %(opening_account)s else %(against_account)s end as 'Gegenkonto (ohne BU-Schlüssel)',

			/* disable automatic VAT deduction */
			'' as 'BU-Schlüssel',

			gl.posting_date as 'Belegdatum',
			gl.voucher_no as 'Belegfeld 1',
			REPLACE(REPLACE(LEFT(gl.remarks, 60), '\r', ''), '\n', ' ') as 'Buchungstext',
			gl.voucher_type as 'Beleginfo - Art 1',
			gl.voucher_no as 'Beleginfo - Inhalt 1',
			gl.against_voucher_type as 'Beleginfo - Art 2',
			gl.against_voucher as 'Beleginfo - Inhalt 2',
			gl.party_type as 'Beleginfo - Art 3',
			gl.party as 'Beleginfo - Inhalt 3',
			case gl.party_type when 'Customer' then 'Debitorennummer' when 'Supplier' then 'Kreditorennummer' else NULL end as 'Beleginfo - Art 4',
			par.debtor_creditor_number as 'Beleginfo - Inhalt 4'

			{cancelled_fields}
			{kost_fields}
			{extra_fields}

		FROM `tabGL Entry` gl

			/* Kontonummer */
			LEFT JOIN `tabAccount` acc
			ON gl.account = acc.name

			LEFT JOIN `tabParty Account` par
			ON par.parent = gl.party
			AND par.parenttype = gl.party_type
			AND par.company = %(company)s

			{extra_joins}

		WHERE gl.company = %(company)s
		AND DATE(gl.posting_date) >= %(from_date)s
		AND DATE(gl.posting_date) <= %(to_date)s
		{cancelled_filter}
		{opening_filter}

		{extra_filters}

		ORDER BY gl.posting_date, gl.voucher_no""".format(
		cancelled_fields=cancelled_fields,
		kost_fields=get_kost_query_fields(filters),
		cancelled_filter=cancelled_filter,
		opening_filter=get_opening_entries_filter(filters),
		extra_fields=extra_fields,
		extra_joins=extra_joins,
		extra_filters=extra_filters,
	)

	gl_entries = frappe.db.sql(query, filters, as_dict=as_dict)

	return gl_entries


def get_opening_entries_filter(filters):
	"""
	Leave opening bookings out when DATEV Settings say so (GitLab #114).

	When the Steuerberater carries balances and open items forward in DATEV
	(Jahresübernahme), ERPNext's opening bookings would book them a second
	time. Opening means GL Entry "Is Opening" (Opening Invoice Creation Tool,
	Journal Entries with Is Opening) or any row of a Journal Entry of type
	Opening Entry, whose Is Opening may have been left at No.

	A return or debit note against an opening invoice ("Return Against" set)
	is no opening booking, but ERPNext copies Is Opening from the invoice onto
	it and its GL rows. It stays in the export: DATEV carried the opening
	invoice forward, so only the return clears that open item in DATEV's OPOS.
	A stand-alone opening credit note (no "Return Against") was carried
	forward itself and stays out.
	"""
	if filters.get("opening_entries") != OPENING_ENTRIES_LEAVE_OUT:
		return ""

	return """
		AND (
			IFNULL(gl.is_opening, 'No') != 'Yes'
			OR (
				gl.voucher_type = 'Sales Invoice'
				AND EXISTS (
					SELECT 1 FROM `tabSales Invoice` opening_return
					WHERE opening_return.name = gl.voucher_no
					AND (opening_return.is_return = 1 OR opening_return.is_debit_note = 1)
					AND IFNULL(opening_return.return_against, '') != ''
				)
			)
			OR (
				gl.voucher_type = 'Purchase Invoice'
				AND EXISTS (
					SELECT 1 FROM `tabPurchase Invoice` opening_return
					WHERE opening_return.name = gl.voucher_no
					AND opening_return.is_return = 1
					AND IFNULL(opening_return.return_against, '') != ''
				)
			)
		)
		AND NOT (
			gl.voucher_type = 'Journal Entry'
			AND EXISTS (
				SELECT 1 FROM `tabJournal Entry` opening_je
				WHERE opening_je.name = gl.voucher_no
				AND opening_je.voucher_type = 'Opening Entry'
			)
		)
	"""


def get_cancelled_query_parts(filters):
	"""
	Without "Include Cancelled Vouchers" cancelled GL rows stay out in SQL.

	With it, all rows come back with what filter_cancelled_voucher_rows needs
	to pick a cancelled voucher's originals.
	"""
	if not filters.get("include_cancelled"):
		return "", "AND IFNULL(gl.is_cancelled, 0) = 0"

	fields = """
			, IFNULL(gl.is_cancelled, 0) as '_datev_gl_is_cancelled'
			, IFNULL(gl.remarks, '') = CONCAT('{remark}', gl.voucher_no) as '_datev_gl_reversal'
			, gl.creation as '_datev_gl_creation'
	""".format(remark=ERPNEXT_REVERSAL_REMARK)
	return fields, ""


def apply_buchungsstapel_mapping(transactions, filters):
	"""
	Apply DATEV Mapping only for EXTF_Buchungsstapel export.

	The existing SQL-generated values remain the base behavior. Mapping rows
	override selected columns on a per-voucher basis. Mapping is selected by
	voucher_type + party_account_type (Receivable / Payable / Both).
	"""
	if not transactions:
		return transactions

	voucher_types = {
		row.get("Beleginfo - Art 1")
		for row in transactions
		if row.get("Beleginfo - Art 1") and row.get("Belegfeld 1")
	}
	if not voucher_types:
		return transactions

	mappings = get_buchungsstapel_mappings(voucher_types)
	if not mappings:
		return transactions

	account_number_to_name, account_name_to_number = get_account_maps(filters.get("company"))
	voucher_cache = {}
	child_meta_cache = {}
	direction_cache = {}

	for row in transactions:
		voucher_type = row.get("Beleginfo - Art 1")
		voucher_no = row.get("Belegfeld 1")
		if not voucher_type or not voucher_no:
			continue

		cache_key = (voucher_type, voucher_no)
		if cache_key not in voucher_cache:
			voucher_cache[cache_key] = load_voucher_doc(voucher_type, voucher_no)

		voucher_doc = voucher_cache.get(cache_key)
		if not voucher_doc:
			continue

		if cache_key not in direction_cache:
			direction_cache[cache_key] = get_voucher_party_account_type(voucher_type, voucher_doc)

		field_mappings = select_buchungsstapel_field_mappings(
			mappings, voucher_type, direction_cache[cache_key]
		)
		if not field_mappings:
			continue

		row["_datev_pre_map_konto"] = row.get("Konto")
		row["_datev_pre_map_gegenkonto"] = row.get("Gegenkonto (ohne BU-Schlüssel)")
		row["_datev_party_account_type"] = direction_cache[cache_key]

		for mapping in field_mappings:
			if not mapping.get("map_to_column") or not mapping.get("map_to_field"):
				continue

			if should_preserve_existing_mapped_value(
				row=row,
				mapping=mapping,
			):
				continue

			target_column = get_mapping_target_column(row, mapping.get("map_to_column"))
			if not target_column:
				continue

			if target_column == "Fälligkeit" and cint(voucher_doc.get("is_return")):
				# DATEV allows no Fälligkeit on a Gutschrift (REW02890, GitLab #97)
				continue

			value = resolve_map_to_value(
				voucher_doc=voucher_doc,
				map_to_field=mapping.get("map_to_field"),
				transaction_row=row,
				child_meta_cache=child_meta_cache,
				account_number_to_name=account_number_to_name,
				account_name_to_number=account_name_to_number,
			)
			if value is None:
				continue

			# An empty header field must never blank an account column (e.g. the
			# 9090 Gegenkonto on Journal Entries that fall through to raw GL rows)
			if target_column in ACCOUNT_MAP_COLUMNS and cstr(value).strip() == "":
				continue

			row[target_column] = normalize_mapped_value(
				value,
				map_to_column=target_column,
				account_name_to_number=account_name_to_number,
			)

	return drop_journal_entry_self_bookings(transactions)


def drop_journal_entry_self_bookings(transactions):
	"""
	Leave out raw Journal Entry party rows whose Konto equals the Gegenkonto.

	An ungrouped Journal Entry with one Customer/Supplier row maps the Personenkonto
	onto the Gegenkonto of every raw row. The counter rows then carry the whole booking
	(Konto = their account, Gegenkonto = the Personenkonto); the party row itself would
	only book the Debitor/Kreditor against itself and double the receivable.
	"""
	kept = []
	for row in transactions:
		if (
			row.get("Beleginfo - Art 1") == "Journal Entry"
			and row.get("Beleginfo - Art 3") in {"Customer", "Supplier"}
			and not row.get("_datev_party_no")
			and is_self_booking(row)
		):
			continue
		kept.append(row)
	return kept


def is_self_booking(row):
	"""
	True when the row books the Personenkonto against itself.

	Konto is the Personenkonto before the Mapping (GitLab #72); the Mapping may
	have replaced it with the Sammelkonto number from the Journal Entry row.
	"""
	gegenkonto = cstr(row.get("Gegenkonto (ohne BU-Schlüssel)"))
	if not gegenkonto:
		return False

	return gegenkonto in {cstr(row.get("Konto")), cstr(row.get("_datev_pre_map_konto"))}


def get_voucher_party_account_type(voucher_type, voucher_doc):
	"""Map a voucher to Receivable / Payable / Both for DATEV Mapping lookup."""
	from datev.datev.doctype.datev_mapping.datev_mapping import (
		PARTY_ACCOUNT_TYPE_BOTH,
		PARTY_ACCOUNT_TYPE_PAYABLE,
		PARTY_ACCOUNT_TYPE_RECEIVABLE,
	)

	if voucher_type == "Payment Entry":
		if voucher_doc.get("payment_type") == "Receive":
			return PARTY_ACCOUNT_TYPE_RECEIVABLE
		if voucher_doc.get("payment_type") == "Pay":
			return PARTY_ACCOUNT_TYPE_PAYABLE
		return PARTY_ACCOUNT_TYPE_BOTH

	if voucher_type == "Journal Entry":
		from datev.datev.journal_entry import get_journal_entry_datev_direction

		direction = get_journal_entry_datev_direction(voucher_doc)
		if direction == "sales":
			return PARTY_ACCOUNT_TYPE_RECEIVABLE
		if direction == "purchase":
			return PARTY_ACCOUNT_TYPE_PAYABLE
		return PARTY_ACCOUNT_TYPE_BOTH

	if voucher_type == "Sales Invoice":
		return PARTY_ACCOUNT_TYPE_RECEIVABLE
	if voucher_type == "Purchase Invoice":
		return PARTY_ACCOUNT_TYPE_PAYABLE

	return PARTY_ACCOUNT_TYPE_BOTH


def select_buchungsstapel_field_mappings(mappings, voucher_type, party_account_type):
	"""Prefer exact direction mapping, then Both. Accept legacy flat list for tests."""
	by_type = mappings.get(voucher_type) or {}
	if isinstance(by_type, list):
		return by_type

	if by_type.get(party_account_type):
		return by_type[party_account_type]

	from datev.datev.doctype.datev_mapping.datev_mapping import (
		PARTY_ACCOUNT_TYPE_BOTH,
	)

	return by_type.get(PARTY_ACCOUNT_TYPE_BOTH) or []


def get_mapping_target_column(row, map_to_column):
	"""
	Column a mapping writes to on this row, or None to skip it.

	Grouped invoice rows keep the accounts grouping set (Personenkonto on Konto,
	item account on Gegenkonto). A Mapping that moved one of them would not
	move S/H along, and DATEV would read the invoice as a Gutschrift (GitLab #97).

	Settlement rows (Is Paid, write-off) keep their own accounts, BU and Umsatz.

	Raw Payment Entry GL rows (deductions, exchange differences) keep theirs too:
	the Mapping describes the one Bank/Debitor line of a grouped payment and
	would book every raw row with the paid amount (GitLab #74).
	"""
	keeps_own_booking = {"BU-Schlüssel", "Umsatz (ohne Soll/Haben-Kz)"} | ACCOUNT_MAP_COLUMNS
	if (
		row.get("Beleginfo - Art 1") == "Payment Entry"
		and not row.get("_datev_payment_grouped")
		and map_to_column in keeps_own_booking
	):
		return None

	if row.get("_datev_payment_line") and map_to_column == "Umsatz (ohne Soll/Haben-Kz)":
		# Per-invoice payment line keeps its allocated amount, not paid_amount
		return None

	if row.get("_datev_invoice_row") and map_to_column in ACCOUNT_MAP_COLUMNS:
		return None

	if row.get("_datev_anchor_row") and map_to_column in ACCOUNT_MAP_COLUMNS:
		# Each row has its own accounts; the header has one pair at most (GitLab #108)
		return None

	if row.get("_datev_party_pair_row") and map_to_column in ACCOUNT_MAP_COLUMNS:
		# A Mapping writing the header Personenkonto into Gegenkonto would leave
		# Konto = Gegenkonto (GitLab #87)
		return None

	if row.get("_datev_settlement_row") and map_to_column in (
		ACCOUNT_MAP_COLUMNS | {"BU-Schlüssel", "Umsatz (ohne Soll/Haben-Kz)"}
	):
		return None

	return map_to_column


def should_preserve_existing_mapped_value(row, mapping):
	if should_preserve_existing_item_bu_schluessel(row, mapping):
		return True

	if should_preserve_existing_item_umsatz(row, mapping):
		return True

	return False


def should_preserve_existing_item_bu_schluessel(row, mapping):
	if mapping.get("map_to_column") != "BU-Schlüssel":
		return False

	if row.get("Beleginfo - Art 1") not in {"Sales Invoice", "Purchase Invoice"}:
		return False

	return bool(row.get("BU-Schlüssel"))


def should_preserve_existing_item_umsatz(row, mapping):
	if mapping.get("map_to_column") != "Umsatz (ohne Soll/Haben-Kz)":
		return False

	if row.get("Beleginfo - Art 1") not in {"Sales Invoice", "Purchase Invoice"}:
		return False

	return row.get("Umsatz (ohne Soll/Haben-Kz)") not in (None, "")


def get_buchungsstapel_mappings(voucher_types):
	"""
	Return mappings nested as {voucher_type: {party_account_type: [fields...]}}.
	"""
	parent_rows = frappe.get_all(
		"DATEV Mapping",
		filters={"voucher_type": ["in", list(voucher_types)]},
		fields=["name", "voucher_type", "party_account_type"],
		limit_page_length=0,
	)
	if not parent_rows:
		return {}

	parents = [row.name for row in parent_rows]
	parent_meta = {
		row.name: {
			"voucher_type": row.voucher_type,
			"party_account_type": row.party_account_type or "Both",
		}
		for row in parent_rows
	}

	child_rows = frappe.get_all(
		"DATEV Mapping Field",
		filters={
			"parent": ["in", parents],
			"parenttype": "DATEV Mapping",
			"report_type": BUCHUNGSSTAPEL_REPORT,
		},
		fields=["parent", "map_to_field", "map_to_column"],
		order_by="idx asc",
		limit_page_length=0,
	)

	mappings = {}
	for row in child_rows:
		meta = parent_meta.get(row.parent) or {}
		voucher_type = meta.get("voucher_type") or row.parent
		party_account_type = meta.get("party_account_type") or "Both"
		mappings.setdefault(voucher_type, {}).setdefault(party_account_type, []).append(row)

	return mappings


def get_account_maps(company):
	rows = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0},
		fields=["name", "account_number"],
		limit_page_length=0,
	)

	account_number_to_name = {}
	account_name_to_number = {}
	for row in rows:
		if row.account_number:
			account_number_to_name[row.account_number] = row.name
		if row.name and row.account_number:
			account_name_to_number[row.name] = row.account_number

	return account_number_to_name, account_name_to_number


def load_voucher_doc(voucher_type, voucher_no):
	try:
		return frappe.get_doc(voucher_type, voucher_no)
	except frappe.DoesNotExistError:
		return None


def resolve_map_to_value(
	voucher_doc,
	map_to_field,
	transaction_row,
	child_meta_cache,
	account_number_to_name,
	account_name_to_number,
):
	if "." not in map_to_field:
		return voucher_doc.get(map_to_field)

	table_field, child_field = map_to_field.split(".", 1)
	child_rows = voucher_doc.get(table_field) or []
	if not child_rows:
		return None

	table_df = voucher_doc.meta.get_field(table_field)
	if not table_df or not table_df.options:
		return child_rows[0].get(child_field)

	child_doctype = table_df.options
	if child_doctype not in child_meta_cache:
		child_meta_cache[child_doctype] = frappe.get_meta(child_doctype)
	child_meta = child_meta_cache[child_doctype]

	account_fields = [
		df.fieldname for df in child_meta.fields if df.fieldtype == "Link" and df.options == "Account"
	]

	selected_child = select_matching_child_row(
		child_rows=child_rows,
		child_field=child_field,
		account_fields=account_fields,
		transaction_row=transaction_row,
		account_number_to_name=account_number_to_name,
		account_name_to_number=account_name_to_number,
	)

	return selected_child.get(child_field) if selected_child else None


def select_matching_child_row(
	child_rows,
	child_field,
	account_fields,
	transaction_row,
	account_number_to_name,
	account_name_to_number,
):
	if len(child_rows) == 1:
		return child_rows[0]

	target_values = get_child_row_match_targets(
		transaction_row,
		account_number_to_name,
		account_name_to_number,
	)
	transaction_bu = transaction_row.get("BU-Schlüssel")
	transaction_amount = get_transaction_row_amount(transaction_row)

	best_row = None
	best_score = -1
	for row in child_rows:
		score = 0
		row_child_value = row.get(child_field)
		if row_child_value in target_values:
			score += 3

		for account_field in account_fields:
			if row.get(account_field) in target_values:
				score += 2

		if transaction_bu and str(row.get("custom_bu_schlussel") or "") == str(transaction_bu):
			score += 4

		if transaction_amount is not None and child_amount_matches(row, transaction_amount):
			score += 3

		if score > best_score:
			best_score = score
			best_row = row

	if best_row and best_score > 0:
		return best_row

	for row in child_rows:
		if row.get(child_field) is not None:
			return row

	return child_rows[0]


def get_child_row_match_targets(transaction_row, account_number_to_name, account_name_to_number):
	target_values = set()
	for account_value in (
		transaction_row.get("Konto"),
		transaction_row.get("Gegenkonto (ohne BU-Schlüssel)"),
		transaction_row.get("_datev_pre_map_konto"),
		transaction_row.get("_datev_pre_map_gegenkonto"),
	):
		add_account_match_targets(
			target_values,
			account_value,
			account_number_to_name,
			account_name_to_number,
		)

	target_values.discard(None)
	target_values.discard("")
	return target_values


def add_account_match_targets(
	target_values,
	account_value,
	account_number_to_name,
	account_name_to_number,
):
	if account_value in (None, ""):
		return

	target_values.add(account_value)

	account_name = account_number_to_name.get(account_value)
	if account_name:
		target_values.add(account_name)

	account_number = account_name_to_number.get(account_value)
	if account_number:
		target_values.add(account_number)


def get_transaction_row_amount(transaction_row):
	amount = transaction_row.get("Umsatz (ohne Soll/Haben-Kz)")
	if amount in (None, ""):
		return None

	return abs(Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def child_amount_matches(child_row, transaction_amount):
	for amount_field in ("net_amount", "base_net_amount", "amount"):
		item_amount = child_row.get(amount_field)
		if item_amount in (None, ""):
			continue

		normalized_item_amount = abs(
			Decimal(str(item_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
		)
		if normalized_item_amount == transaction_amount:
			return True

	return False


def normalize_mapped_value(value, map_to_column=None, account_name_to_number=None):
	if isinstance(value, datetime):
		return value
	if isinstance(value, date):
		return value
	if (
		map_to_column in {"Konto", "Gegenkonto (ohne BU-Schlüssel)"}
		and account_name_to_number
		and value in account_name_to_number
	):
		return account_name_to_number[value]
	if map_to_column == "Umsatz (ohne Soll/Haben-Kz)":
		return normalize_mapped_umsatz(value)
	return str(value)


def normalize_mapped_umsatz(value):
	"""
	Keep a mapped Umsatz numeric (GitLab #103).

	As a string, "303.41" was read as 30.341,00 by the German-formatted report
	preview and was quoted without the decimal comma in the CSV.
	"""
	if isinstance(value, str):
		value = value.strip()
		# German "1.234,56" -> "1234.56"
		if "," in value:
			value = value.replace(".", "").replace(",", ".")
	return Decimal(str(flt(value))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_customers(filters, customers=None):
	"""
	Debitoren for the EXTF_Kunden file.

	Arguments:
	filters -- dict of filters to be passed to the sql query
	customers -- Customer names to export; only these (GitLab #76). None: all.
	"""
	return get_debtors_creditors(filters, "Customer", customers)


def get_suppliers(filters, suppliers=None):
	"""
	Kreditoren for the EXTF_Lieferanten file.

	Arguments:
	filters -- dict of filters to be passed to the sql query
	suppliers -- Supplier names to export; only these (GitLab #76). None: all.
	"""
	return get_debtors_creditors(filters, "Supplier", suppliers)


def get_debtors_creditors(filters, party_type, names=None):
	"""
	Debitoren/Kreditoren rows of one party type.

	Only parties with a Personenkonto (see get_personenkonto_sql): DATEV
	rejects a record without Konto. The address is the primary one, else a
	billing address, else none, so a Personenkonto used in the Buchungsstapel
	is never missing from the file.
	"""
	if names is not None and not names:
		return []

	# party_type is "Customer" or "Supplier", never user input
	table, alias, type_field, name_field = {
		"Customer": ("tabCustomer", "cus", "customer_type", "customer_name"),
		"Supplier": ("tabSupplier", "sup", "supplier_type", "supplier_name"),
	}[party_type]
	zahlungssperre = (
		f", case {alias}.on_hold when 1 then DATE_FORMAT({alias}.release_date, '%%d%%m%%Y') else null end"
		" as 'Zahlungssperre bis'"
		if party_type == "Supplier"
		else ""
	)
	name_filter = f"AND {alias}.name IN %(names)s" if names is not None else ""
	# Only disabled parties get a Status; DATEV keeps the status of the others
	status = (
		f", case {alias}.disabled when 1 then '1' else null end as 'Status'"
		if filters.get("disabled_party_mode") == DISABLED_PARTY_EXPORT_INACTIVE
		else ""
	)
	personenkonto = get_personenkonto_sql("par", "pacc")
	steuernummer_field, ust_idnr_field = get_tax_id_fields(filters)
	tax_id_columns = "".join(
		f", {alias}.`{fieldname}` as '{key}'"
		for fieldname, key in ((steuernummer_field, STEUERNUMMER_KEY), (ust_idnr_field, UST_IDNR_KEY))
		if fieldname
	)

	rows = frappe.db.sql(
		f"""
		SELECT

			{personenkonto} as 'Konto',
			CASE {alias}.{type_field}
				WHEN 'Company' THEN {alias}.{name_field}
				ELSE null
				END as 'Name (Adressatentyp Unternehmen)',
			/* split into Vorname/Nachname by split_person_name */
			CASE {alias}.{type_field}
				WHEN 'Individual' THEN {alias}.{name_field}
				ELSE null
				END as '{PERSON_NAME_KEY}',
			CASE {alias}.{type_field}
				WHEN 'Individual' THEN '1'
				WHEN 'Company' THEN '2'
				ELSE '0'
				END as 'Adressatentyp',
			adr.address_line1 as 'Straße',
			adr.pincode as 'Postleitzahl',
			adr.city as 'Ort',
			UPPER(country.code) as 'Land',
			adr.address_line2 as 'Adresszusatz',
			adr.email_id as 'E-Mail',
			adr.phone as 'Telefon',
			adr.fax as 'Fax',
			{alias}.website as 'Internet'
			{tax_id_columns}
			{zahlungssperre}
			{status}

		FROM `{table}` {alias}

			join `tabParty Account` par
			on par.parent = {alias}.name
			and par.parenttype = %(party_type)s
			and par.company = %(company)s

			left join `tabAccount` pacc
			on pacc.name = par.account

			/* primary address, else a billing address, else none */
			left join `tabAddress` adr
			on adr.name = (
				SELECT a.name
				FROM `tabAddress` a
				JOIN `tabDynamic Link` dl
				ON dl.parent = a.name
				AND dl.parenttype = 'Address'
				AND dl.link_doctype = %(party_type)s
				AND dl.link_name = {alias}.name
				WHERE a.disabled = 0
				ORDER BY a.is_primary_address DESC, (a.address_type = 'Billing') DESC, a.creation
				LIMIT 1
			)

			left join `tabCountry` country
			on country.name = adr.country

		WHERE {personenkonto} IS NOT NULL
		{name_filter}
		ORDER BY 1
		""",
		{
			**filters,
			"account_number_length": cint(filters.get("account_number_length") or 4),
			"party_type": party_type,
			"names": tuple(names) if names is not None else None,
		},
		as_dict=1,
	)

	same_field = bool(steuernummer_field) and steuernummer_field == ust_idnr_field
	for row in rows:
		vorname, nachname = split_person_name(row.pop(PERSON_NAME_KEY, None))
		row["Vorname (Adressatentyp natürl. Person)"] = vorname
		row["Name (Adressatentyp natürl. Person)"] = nachname
		row.update(
			get_tax_id_columns(
				row.pop(STEUERNUMMER_KEY, None), row.pop(UST_IDNR_KEY, None), same_field, row.get("Land")
			)
		)
	return rows


def get_tax_id_fields(filters):
	"""
	Customer/Supplier fieldnames for Steuernummer and USt-IdNr from DATEV Settings (GitLab #114).

	Not set in filters at all (reports, tests): tax_id as Steuernummer, as before.
	A name that is no text field on both doctypes is left out, since it goes
	into the SQL as a column; DATEV Settings refuses to save such a name anyway.
	"""
	if "steuernummer_field" not in filters and "ust_idnr_field" not in filters:
		return "tax_id", None

	return tuple(
		fieldname if is_party_tax_id_field(fieldname) else None
		for fieldname in (filters.get("steuernummer_field"), filters.get("ust_idnr_field"))
	)


def get_tax_id_columns(steuernummer, ust_idnr, same_field=False, country_code=None):
	"""
	DATEV Steuernummer / EU-Land / EU-USt-IdNr. of one party (GitLab #114).

	Same field for both: a value with a two-letter prefix (DE123…) is a
	USt-IdNr, any other a Steuernummer.
	"""
	if same_field:
		value = cstr(steuernummer).strip()
		if is_ust_idnr(value):
			return split_ust_idnr(value, country_code)
		return {"Steuernummer": value or None}

	columns = {"Steuernummer": cstr(steuernummer).strip() or None}
	columns.update(split_ust_idnr(ust_idnr, country_code))
	return columns


def is_ust_idnr(value):
	"""True if value starts with a two-letter country prefix, like every EU USt-IdNr."""
	return bool(re.match(r"^[A-Za-z]{2}", re.sub(r"\s+", "", cstr(value))))


def split_person_name(name):
	"""
	(Vorname, Nachname) of an Individual's name (GitLab #114).

	The first word is the Vorname, the rest the Nachname. A one-word name is
	the Nachname: DATEV needs a Nachname for a natürliche Person.
	"""
	words = cstr(name).split()
	if not words:
		return None, None
	if len(words) == 1:
		return None, words[0]
	return words[0], " ".join(words[1:])


def split_ust_idnr(tax_id, country_code=None):
	"""
	EU-Land and EU-USt-IdNr. from a USt-IdNr (GitLab #114).

	DATEV wants the number without its country prefix: "DE 123 456 789" ->
	EU-Land "DE", EU-USt-IdNr. "123456789". A number without a letter prefix
	takes the country of the address.
	"""
	number = re.sub(r"\s+", "", cstr(tax_id)).upper()
	if not number:
		return {}
	if is_ust_idnr(number):
		return {"EU-Land": number[:2], "EU-USt-IdNr.": number[2:]}
	return {"EU-Land": cstr(country_code).upper() or None, "EU-USt-IdNr.": number}


def get_account_names(filters, account_numbers=None):
	"""
	Sachkonten for the EXTF_Kontenbeschriftungen file.

	account_numbers -- only these accounts (GitLab #76); None: every account
	with a number.
	"""
	if account_numbers is not None and not account_numbers:
		return []

	number_filter = "AND account_number IN %(account_numbers)s" if account_numbers is not None else ""
	accounts = frappe.db.sql(
		f"""
		SELECT

			account_number as 'Konto',
			LEFT(account_name, 40) as 'Kontenbeschriftung',
			'de-DE' as 'Sprach-ID'

		FROM `tabAccount`
		WHERE company = %(company)s
		AND is_group = 0
		AND account_number != ''
		{number_filter}
		ORDER BY account_number
	""",
		{
			**filters,
			"account_numbers": tuple(account_numbers) if account_numbers is not None else None,
		},
		as_dict=1,
	)
	return [cut_personenkonto_label(row, filters.get("account_number_length")) for row in accounts]


def cut_personenkonto_label(row, account_number_length):
	"""
	Cut the label of a Personenkonto to 30 characters (GitLab #113).

	A number longer than the Sachkontenlänge is a Personenkonto. DATEV writes its
	label into the Debitor/Kreditor's "Nachname" and warns when it is longer.
	"""
	sachkontenlaenge = cint(account_number_length) or 4
	if len(cstr(row.get("Konto")).strip()) > sachkontenlaenge:
		row["Kontenbeschriftung"] = cut_text(row.get("Kontenbeschriftung"), PERSONENKONTO_LABEL_MAX_LENGTH)
	return row


@frappe.whitelist()
def download_datev_csv(filters):
	"""
	Provide accounting entries for download in DATEV format.

	Validate the filters, get the data, produce the CSV file and provide it for
	download. Can be called like this:

	GET /api/method/datev.datev.report.datev.datev.download_datev_csv

	Arguments / Params:
	filters -- dict of filters to be passed to the sql query
	"""
	if isinstance(filters, str):
		filters = json.loads(filters)

	validate(filters)
	check_datev_access(filters.get("company"))
	assert_datev_settings_complete(filters.get("company"))

	filters = build_datev_export_filters(
		company=filters.get("company"),
		from_date=filters.get("from_date"),
		to_date=filters.get("to_date"),
		voucher_type=filters.get("voucher_type"),
	)
	export_data = get_datev_csv_files(filters)
	zip_name = "{} DATEV.zip".format(filters.get("to_date") or frappe.utils.datetime.date.today())
	zip_and_download(zip_name, export_data["csv_files"])
