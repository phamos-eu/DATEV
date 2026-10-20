"""
Provide a report and downloadable CSV according to the German DATEV format.

- Query report showing only the columns that contain data, formatted nicely for
	dispay to the user.
- CSV download functionality `download_datev_csv` that provides a CSV file with
	all required columns. Used to import the data into the DATEV Software.
"""

import json
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

import frappe
from erpnext.accounts.utils import get_fiscal_year
from frappe import _
from frappe.utils import cint, flt

from datev.utils.datev_amount import is_zero_amount, quantize_amount
from datev.utils.datev_constants import (
	AccountNames,
	DebtorsCreditors,
	Transactions,
)
from datev.utils.datev_csv import build_datev_zip_bytes, get_datev_csv, zip_and_download


BUCHUNGSSTAPEL_REPORT = "EXTF_Buchungsstapel.csv"
UMSATZ_COLUMN = "Umsatz (ohne Soll/Haben-Kz)"
ACCOUNT_TAX_RATE_PATTERN = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")

EXPORT_MODE_CONSULTANT = "consultant_booking"

KONTO_COLUMN = "Konto"
GEGENKONTO_COLUMN = "Gegenkonto (ohne BU-Schlüssel)"
BU_COLUMN = "BU-Schlüssel"
FAELLIGKEIT_COLUMN = "Fälligkeit"

# Row model (see docs/settlement_rows_and_payment_lines.md). Every row the export builds
# carries its kind and the column that holds the Personenkonto; raw GL rows carry neither.
# The keys start with "_" and are never written: the CSV and the preview use fixed columns.
ROW_KIND_KEY = "_datev_row_kind"
PARTY_COLUMN_KEY = "_datev_party_column"
ROW_KIND_INVOICE_ITEM = "invoice_item"
ROW_KIND_SETTLEMENT = "settlement"
ROW_KIND_PAYMENT = "payment"
ROW_KIND_PAYMENT_LINE = "payment_line"
ROW_KIND_JOURNAL = "journal"
ROW_KIND_TRANSFER = "transfer"

# Party-less two-row Journal Entries between these root types export as one transfer row
TRANSFER_ROOT_TYPES = frozenset({"Asset", "Liability", "Equity"})

AMOUNT_BASIS_NET = "net"
AMOUNT_BASIS_GROSS = "gross"

# DATEV Settings "Lines per Payment" and "Belegfeld 1 on Payment Lines"
PAYMENT_LINES_PER_INVOICE = "per_invoice"
PAYMENT_LINES_PER_PAYMENT = "per_payment"
PAYMENT_BELEGFELD_PAYMENT_ENTRY = "payment_entry"
PAYMENT_BELEGFELD_INVOICE = "invoice"
# Settled document of a payment row, used by apply_payment_entry_belegfeld_1
PAYMENT_REFERENCE_KEY = "_datev_payment_reference"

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
]


def execute(filters=None):
	"""Entry point for frappe."""
	data = []
	if filters and validate(filters):
		filters.update(get_datev_export_filter_values(filters.get("company")))
		data = prepare_buchungsstapel_transactions(filters)
		data = [[row.get(column.get("fieldname")) for column in COLUMNS] for row in data]

	return COLUMNS, data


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
	transactions = apply_buchungsstapel_mapping(transactions, filters)
	# After the mapping: the mapping finds each voucher by its Belegfeld 1
	transactions = apply_payment_entry_belegfeld_1(transactions, filters)
	return drop_zero_amount_rows(transactions)


def drop_zero_amount_rows(transactions):
	"""Leave out rows whose Umsatz is 0.00.

	DATEV rejects an Umsatz of 0,00 (field 1). Such rows come from zero GL entries or
	from grouped items that are fully discounted, and carry no booking. Preview and
	export use the same pipeline, so the preview shows exactly what is exported.
	"""
	return [row for row in transactions if not is_zero_amount(row.get(UMSATZ_COLUMN))]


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
	coa = frappe.get_value("Company", company, "chart_of_accounts")
	datev_settings = frappe.get_doc("DATEV Settings", company)

	filters.update(get_datev_export_filter_values(company))
	filters.update(
		{
			"fiscal_year_start": fiscal_year[1],
			"skr": "04" if "SKR04" in coa else ("03" if "SKR03" in coa else ""),
			"account_number_length": datev_settings.account_number_length,
		}
	)
	return filters


# DATEV accepts at most 99,999 bookings per Buchungsstapel file
MAX_ROWS_PER_BUCHUNGSSTAPEL = 99999


def get_datev_csv_files(filters):
	transactions = prepare_buchungsstapel_transactions(filters)
	validate_account_number_lengths(transactions, filters)
	account_names = get_account_names(filters)
	customers = get_customers(filters)
	suppliers = get_suppliers(filters)

	return {
		"transactions": transactions,
		"csv_files": [
			*get_buchungsstapel_csv_files(transactions, filters),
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


def get_buchungsstapel_csv_files(transactions, filters):
	"""One EXTF_Buchungsstapel.csv, or several (…_2.csv, …_3.csv) above 99,999 rows."""
	transactions = sorted(transactions, key=lambda row: row.get("Belegdatum"))
	chunks = [
		transactions[start : start + MAX_ROWS_PER_BUCHUNGSSTAPEL]
		for start in range(0, len(transactions), MAX_ROWS_PER_BUCHUNGSSTAPEL)
	] or [[]]

	files = []
	for number, chunk in enumerate(chunks, start=1):
		suffix = "" if number == 1 else f"_{number}"
		files.append(
			{
				"file_name": f"EXTF_Buchungsstapel{suffix}.csv",
				"csv_data": get_datev_csv(chunk, filters, csv_class=Transactions),
			}
		)
	return files


def validate_account_number_lengths(transactions, filters, limit=20):
	"""Refuse the export when a Konto or Gegenkonto cannot be a DATEV account.

	Personenkonten (Debitoren/Kreditoren) have the Sachkontenlänge from DATEV Settings plus
	one digit, so no account may be longer than that. Shorter numbers are fine: DATEV pads
	a Sachkonto with leading zeros (420 is 0420 with length 4). Empty, all-zero or
	non-numeric values are refused too. DATEV would reject the whole batch otherwise, so
	failing here names the vouchers to fix.
	"""
	length = cint(filters.get("account_number_length"))
	if not length:
		return

	problems = []
	for row in transactions:
		for column in (KONTO_COLUMN, GEGENKONTO_COLUMN):
			number = str(row.get(column) or "").strip()
			if number.isdigit() and number.isascii() and int(number) and len(number) <= length + 1:
				continue
			problems.append(
				_("{0}: {1} {2}").format(row.get("Belegfeld 1") or "?", _(column), number or _("(empty)"))
			)

	if not problems:
		return

	shown = sorted(set(problems))
	more = len(shown) - limit
	message = _(
		"These account numbers do not fit the account number length {0} from DATEV Settings "
		"(Sachkonten up to {0} digits, Personenkonten {1} digits). DATEV would reject the file:"
	).format(length, length + 1)
	message += "<br>" + "<br>".join(frappe.utils.escape_html(problem) for problem in shown[:limit])
	if more > 0:
		message += "<br>" + _("… and {0} more").format(more)
	frappe.throw(message, title=_("DATEV account numbers"))


def generate_datev_zip_payload(filters):
	export_data = get_datev_csv_files(filters)
	zip_name = "{} DATEV.zip".format(filters.get("to_date") or frappe.utils.datetime.date.today())
	return {
		"zip_bytes": build_datev_zip_bytes(export_data["csv_files"]),
		"zip_filename": zip_name,
		"row_count": len(export_data["transactions"]),
	}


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
	limit = min(int(limit or 10), 50)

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
		],
		order_by="posting_date desc, creation desc",
		limit=limit,
	)


@frappe.whitelist()
def create_datev_export(company, from_date, to_date, voucher_type=None, remarks=None, force=0):
	check_datev_access(company)

	if not cint(force):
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
			# Snapshot of the export logic used; Consultant Booking is the only mode
			"export_mode": EXPORT_MODE_CONSULTANT,
			"invoice_amount_basis": settings.get("invoice_amount_basis"),
			"status": "Generated",
		}
	)
	export_doc.insert(ignore_permissions=True)

	try:
		filters = build_datev_export_filters(company, from_date, to_date, voucher_type=voucher_type)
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
		export_doc.status = "Generated"
		export_doc.save(ignore_permissions=True)
	except Exception as error:
		export_doc.status = "Failed"
		export_doc.error_message = frappe.as_unicode(error)
		export_doc.save(ignore_permissions=True)
		frappe.log_error(message=frappe.get_traceback(), title="DATEV Export failed")
		frappe.throw(_("DATEV export failed: {0}").format(error))

	return {
		"duplicate": False,
		"name": export_doc.name,
		"export_file": export_doc.export_file,
		"row_count": export_doc.row_count,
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
		msg = _("Please create DATEV Settings for Company {}").format(filters.get("company"))
		frappe.log_error(message=msg, title=_("DATEV Settings missing"))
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

	if as_dict:
		# One amount type for every later step: a two-decimal Decimal (see datev_amount)
		for row in transactions:
			row[UMSATZ_COLUMN] = quantize_amount(row.get(UMSATZ_COLUMN))

	return sorted(transactions, key=sort_by)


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
	gegenkonto = get_invoice_gegenkonto(voucher_type, voucher_doc, base_row, filters)
	grouped_rows = {}

	for item in voucher_doc.get("items") or []:
		konto = get_invoice_item_konto(voucher_type, item, filters.get("company"))
		if not konto:
			continue

		amount = get_invoice_item_amount(item, filters)
		if amount == 0:
			continue

		bu_schluessel = item.get("custom_bu_schlussel") or ""
		tax_grouping_key = get_invoice_item_tax_grouping_key(item)
		group_key = (konto, tax_grouping_key)

		if group_key not in grouped_rows:
			grouped_rows[group_key] = make_grouped_invoice_row(
				voucher_type=voucher_type,
				base_row=base_row,
				konto=konto,
				gegenkonto=gegenkonto,
				bu_schluessel=bu_schluessel,
				amount=amount,
			)
			continue

		existing_amount = Decimal(str(grouped_rows[group_key]["Umsatz (ohne Soll/Haben-Kz)"]))
		total_amount = existing_amount + amount
		grouped_rows[group_key]["Umsatz (ohne Soll/Haben-Kz)"] = abs(total_amount)
		grouped_rows[group_key]["Soll/Haben-Kennzeichen"] = get_grouped_invoice_amount_indicator(
			voucher_type, total_amount
		)

	if grouped_rows:
		rows = list(grouped_rows.values())
		rows.extend(get_invoice_settlement_rows(voucher_type, voucher_doc, base_row, gegenkonto, filters))
		return rows

	return voucher_rows


def get_invoice_settlement_rows(voucher_type, voucher_doc, base_row, party_konto, filters):
	"""Rows for payments and write-offs that ERPNext posts on the invoice itself.

	Grouping replaces all GL rows of an invoice with its item rows, so these postings would
	be lost. A Purchase Invoice with "Is Paid" posts Dr Kreditor / Cr Kasse-Bank, and a
	write-off Dr Kreditor / Cr write-off account. Both follow the Payment Entry "Pay"
	orientation: Konto = Kreditor, S; a paid return (negative amount) becomes H.
	Belegfeld 1 stays the invoice number, so DATEV can clear the open item.
	"""
	if voucher_type != "Purchase Invoice":
		return []

	from datev.datev.payment_entry import get_settings_bu_schluessel

	rows = []
	paid_amount = flt(voucher_doc.get("base_paid_amount") or voucher_doc.get("paid_amount"))
	if cint(voucher_doc.get("is_paid")) and voucher_doc.get("cash_bank_account") and paid_amount:
		rows.append(
			make_purchase_settlement_row(
				base_row,
				party_konto=party_konto,
				account=voucher_doc.get("cash_bank_account"),
				amount=paid_amount,
				bu_schluessel=get_settings_bu_schluessel(voucher_doc.get("company"), "pay_bu_schluessel"),
				filters=filters,
			)
		)

	write_off_amount = flt(voucher_doc.get("base_write_off_amount") or voucher_doc.get("write_off_amount"))
	if voucher_doc.get("write_off_account") and write_off_amount:
		# No BU: a write-off carries no tax key until the Steuerberater asks for one
		rows.append(
			make_purchase_settlement_row(
				base_row,
				party_konto=party_konto,
				account=voucher_doc.get("write_off_account"),
				amount=write_off_amount,
				bu_schluessel="",
				filters=filters,
			)
		)

	return rows


def make_purchase_settlement_row(base_row, party_konto, account, amount, bu_schluessel, filters):
	# An account without number goes to the temporary against account (9090) for review
	gegenkonto = get_payment_entry_account_number(account, None) or filters.get("against_account") or ""
	row = make_datev_row(
		base_row,
		kind=ROW_KIND_SETTLEMENT,
		konto=party_konto,
		gegenkonto=gegenkonto,
		amount=amount,
		indicator=get_party_first_amount_indicator("purchase", amount),
		party_column=KONTO_COLUMN,
		bu_schluessel=bu_schluessel,
	)
	# The due date belongs to the open item (the invoice row), not to the payment that clears it
	row[FAELLIGKEIT_COLUMN] = None
	return row


def get_invoice_base_row(voucher_rows):
	for row in voucher_rows:
		if row.get("Beleginfo - Art 3") in {"Customer", "Supplier"}:
			return dict(row)

	return dict(voucher_rows[0])


def get_invoice_gegenkonto(voucher_type, voucher_doc, base_row, filters):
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


def get_invoice_item_amount(item, filters=None):
	net_amount = get_invoice_item_net_amount(item)
	if (filters or {}).get("invoice_amount_basis") == AMOUNT_BASIS_GROSS:
		tax_rate = get_invoice_item_tax_rate_total(item)
		gross_amount = net_amount * (Decimal("1") + tax_rate / Decimal("100"))
		return gross_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

	return net_amount


def get_invoice_item_net_amount(item):
	amount = item.get("base_net_amount")
	if amount in (None, ""):
		amount = item.get("base_amount")
	if amount in (None, ""):
		amount = item.get("net_amount")
	if amount in (None, ""):
		amount = item.get("amount") or 0

	return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_invoice_item_tax_rate_total(item):
	item_tax_rate = item.get("item_tax_rate")
	if isinstance(item_tax_rate, str):
		try:
			item_tax_rate = json.loads(item_tax_rate or "{}")
		except json.JSONDecodeError:
			item_tax_rate = {}

	if not isinstance(item_tax_rate, dict):
		return Decimal("0")

	total_rate = Decimal("0")
	for rate in item_tax_rate.values():
		if rate in (None, ""):
			continue
		total_rate += Decimal(str(rate).replace(",", "."))

	return total_rate


def get_invoice_item_tax_grouping_key(item):
	parts = []
	for fieldname in ("item_tax_template", "item_tax_rate", "custom_bu_schlussel"):
		value = item.get(fieldname)
		if value in (None, "", {}, []):
			continue

		parts.append("{}:{}".format(fieldname, normalize_invoice_grouping_value(value)))

	return "|".join(parts)


def normalize_invoice_grouping_value(value):
	if isinstance(value, dict | list):
		return json.dumps(value, sort_keys=True, separators=(",", ":"))

	return str(value)


def make_grouped_invoice_row(voucher_type, base_row, konto, gegenkonto, bu_schluessel, amount):
	return make_datev_row(
		base_row,
		kind=ROW_KIND_INVOICE_ITEM,
		konto=konto,
		gegenkonto=gegenkonto,
		amount=amount,
		indicator=get_grouped_invoice_amount_indicator(voucher_type, amount),
		party_column=GEGENKONTO_COLUMN,
		bu_schluessel=bu_schluessel,
	)


def make_datev_row(base_row, *, kind, konto, gegenkonto, amount, indicator, party_column, bu_schluessel=""):
	"""Build one Buchungsstapel row from ``base_row`` (Belegdatum, Belegfeld 1, Beleginfo …).

	``amount`` may be signed; DATEV wants it positive, so the direction lives in
	``indicator`` (S/H, always relative to Konto). ``kind`` and ``party_column`` drive the
	mapping routing in ``get_mapping_target_column``.
	"""
	row = dict(base_row)
	row[UMSATZ_COLUMN] = abs(quantize_amount(amount))
	row["Soll/Haben-Kennzeichen"] = indicator
	row[KONTO_COLUMN] = konto
	row[GEGENKONTO_COLUMN] = gegenkonto
	row[BU_COLUMN] = bu_schluessel or ""
	row[ROW_KIND_KEY] = kind
	row[PARTY_COLUMN_KEY] = party_column
	return row


def get_grouped_invoice_amount_indicator(voucher_type, amount):
	if voucher_type == "Purchase Invoice":
		return "S" if amount >= 0 else "H"

	return "H" if amount >= 0 else "S"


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
	"""Export rows for one Receive/Pay Payment Entry, or its raw GL rows when that is not safe.

	ERPNext posts one party GL row per allocated invoice or credit note (plus one for an
	unallocated amount) and one bank row. A single party row becomes one line, as before.
	Several party rows become one line per party row (``per_invoice``) or one line with the
	bank amount (``per_payment``), see DATEV Settings. Any other shape, for example a
	deduction or an exchange difference, keeps its raw rows (#21).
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

	bank_row = other_rows[0]
	if len(party_rows) > 1 and not payment_party_rows_settle_bank_row(voucher_doc, party_rows, bank_row):
		return voucher_rows

	# Mapping owns Konto/Gegenkonto via custom_datev_*; fall back if the fields are empty
	konto = voucher_doc.get("custom_datev_account_no") or ""
	gegenkonto = voucher_doc.get("custom_datev_against_account_no") or ""
	if not konto or not gegenkonto:
		konto, gegenkonto = get_payment_entry_export_accounts(voucher_doc, party_rows[0], bank_row, filters)
	if not konto or not gegenkonto:
		return voucher_rows

	party_column = GEGENKONTO_COLUMN if voucher_doc.payment_type == "Receive" else KONTO_COLUMN

	if len(party_rows) == 1:
		row = make_payment_entry_row(party_rows[0], ROW_KIND_PAYMENT, konto, gegenkonto, party_column)
		set_payment_entry_reference(row, party_rows[0], voucher_no)
		return [row]

	if filters.get("payment_line_mode") == PAYMENT_LINES_PER_PAYMENT:
		# One net line; it settles several documents, so it has no single reference
		row = make_payment_entry_row(party_rows[0], ROW_KIND_PAYMENT, konto, gegenkonto, party_column)
		row[UMSATZ_COLUMN] = quantize_amount(bank_row.get(UMSATZ_COLUMN))
		row["Beleginfo - Art 2"] = None
		row["Beleginfo - Inhalt 2"] = None
		return [row]

	rows = []
	for party_row in party_rows:
		amount = get_payment_party_row_signed_amount(voucher_doc, party_row)
		row = make_payment_entry_row(party_row, ROW_KIND_PAYMENT_LINE, konto, gegenkonto, party_column)
		row[UMSATZ_COLUMN] = abs(amount)
		# Credit notes and supplier debit notes run against the payment direction
		row["Soll/Haben-Kennzeichen"] = "S" if amount > 0 else "H"
		set_payment_entry_reference(row, party_row, voucher_no)
		rows.append(row)

	return rows


def make_payment_entry_row(party_row, kind, konto, gegenkonto, party_column):
	row = dict(party_row)
	row[KONTO_COLUMN] = konto
	row[GEGENKONTO_COLUMN] = gegenkonto
	row[BU_COLUMN] = ""
	# Konto is always the debited side, for Receive (Bank) and Pay (Kreditor) alike
	row["Soll/Haben-Kennzeichen"] = "S"
	row[ROW_KIND_KEY] = kind
	row[PARTY_COLUMN_KEY] = party_column
	return row


def set_payment_entry_reference(row, party_row, voucher_no):
	"""Remember the settled invoice of this line for the "Belegfeld 1 on Payment Lines" setting."""
	reference = party_row.get("Beleginfo - Inhalt 2")
	if reference and reference != voucher_no:
		row[PAYMENT_REFERENCE_KEY] = reference


def get_payment_entry_party_rows(voucher_rows, voucher_doc):
	if not voucher_doc.get("party_type"):
		return []

	return [row for row in voucher_rows if row.get("Beleginfo - Art 3") == voucher_doc.party_type]


def get_payment_party_row_signed_amount(voucher_doc, party_row):
	"""Party row amount, positive in the payment's own direction.

	Receive credits the Debitor for an invoice (H) and debits it for a credit note (S).
	Pay is the mirror image.
	"""
	amount = quantize_amount(party_row.get(UMSATZ_COLUMN)) or Decimal("0")
	normal_indicator = "H" if voucher_doc.payment_type == "Receive" else "S"
	return amount if party_row.get("Soll/Haben-Kennzeichen") == normal_indicator else -amount


def payment_party_rows_settle_bank_row(voucher_doc, party_rows, bank_row):
	"""True when the party rows net exactly to the bank posting, so no amount is lost."""
	bank_indicator = "S" if voucher_doc.payment_type == "Receive" else "H"
	if bank_row.get("Soll/Haben-Kennzeichen") != bank_indicator:
		return False

	net = sum(get_payment_party_row_signed_amount(voucher_doc, row) for row in party_rows)
	return quantize_amount(net) == quantize_amount(bank_row.get(UMSATZ_COLUMN))


def apply_payment_entry_belegfeld_1(transactions, filters):
	"""Put the settled invoice number into Belegfeld 1 when DATEV Settings ask for it.

	This lets DATEV OPOS match the payment and the open item. The Payment Entry number
	stays in Beleginfo - Inhalt 1.
	"""
	if filters.get("payment_belegfeld_1") != PAYMENT_BELEGFELD_INVOICE:
		return transactions

	for row in transactions:
		reference = row.get(PAYMENT_REFERENCE_KEY)
		if reference:
			row["Belegfeld 1"] = reference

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
		return get_grouped_journal_entry_transfer_rows(voucher_rows, soll_row, haben_row)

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

		# SI/PI orientation: Konto = business (Erlös/Aufwand), Gegenkonto = party
		konto, gegenkonto = business_no, party_no
		export_amount = get_journal_entry_export_amount(business_row, tax_row, filters, voucher_doc.company)

		grouped_row = dict(base_row)
		grouped_row["Umsatz (ohne Soll/Haben-Kz)"] = export_amount
		grouped_row["Soll/Haben-Kennzeichen"] = get_party_first_amount_indicator(direction, export_amount)
		grouped_row["Konto"] = konto
		grouped_row["Gegenkonto (ohne BU-Schlüssel)"] = gegenkonto
		grouped_row["BU-Schlüssel"] = get_business_row_bu_schluessel(business_row, tax_row)
		grouped_row[ROW_KIND_KEY] = ROW_KIND_JOURNAL
		grouped_row[PARTY_COLUMN_KEY] = GEGENKONTO_COLUMN
		grouped_rows.append(grouped_row)

	return merge_journal_entry_datev_rows(grouped_rows)


def get_journal_entry_transfer_rows(voucher_doc):
	"""Return ``(soll_row, haben_row)`` when the Journal Entry is a party-less transfer.

	A transfer such as "Bank an Kasse" has exactly two rows with an amount, no party,
	no tax row, both accounts on a balance-sheet root type (Asset / Liability / Equity),
	and one pure debit and one pure credit row. Any other shape returns ``(None, None)``
	and keeps its raw GL rows against the temporary account (9090) for review.

	Opening entries are never transfers: their rows go against the opening account (9000),
	which is how DATEV books the Saldenvortrag.
	"""
	if voucher_doc.get("is_opening") == "Yes":
		return None, None

	account_rows = [row for row in (voucher_doc.get("accounts") or []) if has_journal_entry_amount(row)]
	if len(account_rows) != 2:
		return None, None

	for row in account_rows:
		if row.get("party_type") or row.get("party") or is_journal_entry_tax_row(row):
			return None, None
		if get_journal_entry_account_root_type(row.get("account")) not in TRANSFER_ROOT_TYPES:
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

	return soll_rows[0], haben_rows[0]


def get_grouped_journal_entry_transfer_rows(voucher_rows, soll_row, haben_row):
	"""Collapse a party-less transfer into one row: Konto = Soll account, Gegenkonto = Haben account, S.

	This is the Payment Entry pattern: Konto is the debited side, so S/H is always S. No BU,
	because a transfer between balance-sheet accounts carries no tax.
	"""
	if len(voucher_rows) != 2:
		return voucher_rows

	konto = get_journal_entry_export_account_number(soll_row)
	gegenkonto = get_journal_entry_export_account_number(haben_row)
	if not konto or not gegenkonto:
		return voucher_rows

	# GL row order within a voucher is not deterministic, so base the row on the Soll GL row
	base_row = next(
		(row for row in voucher_rows if row.get("Soll/Haben-Kennzeichen") == "S"), voucher_rows[0]
	)
	# Company currency, like the GL rows (#13 covers foreign-currency amounts)
	amount = soll_row.get("debit") or soll_row.get("debit_in_account_currency") or 0
	return [
		make_datev_row(
			base_row,
			kind=ROW_KIND_TRANSFER,
			konto=konto,
			gegenkonto=gegenkonto,
			amount=amount,
			indicator="S",
			party_column=None,
		)
	]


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
	return Decimal(str(row.get("debit_in_account_currency") or row.get("debit") or 0))


def get_journal_entry_credit_amount(row):
	return Decimal(str(row.get("credit_in_account_currency") or row.get("credit") or 0))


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


def get_item_tax_template_bu_schluessel_by_account():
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
	"""

	extra_joins = """
		LEFT JOIN `tabPayment Entry` pe
		ON gl.voucher_no = pe.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Payment Entry'
		AND pe.docstatus = 1
	"""

	return extra_fields, extra_joins, extra_filters


def get_sales_invoice_params(filters):
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		, si.due_date as 'Fälligkeit'
	"""

	extra_joins = """
		LEFT JOIN `tabSales Invoice` si
		ON gl.voucher_no = si.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Sales Invoice'
		AND si.docstatus = 1
	"""

	return extra_fields, extra_joins, extra_filters


def get_purchase_invoice_params(filters):
	extra_fields = """
		, 'Lief.-Rechnungsnr.' as 'Beleginfo - Art 5'
		, pi.bill_no as 'Beleginfo - Inhalt 5'
		, 'Lief.-Rechnungsdatum' as 'Beleginfo - Art 6'
		, pi.bill_date as 'Beleginfo - Inhalt 6'
		, pi.due_date as 'Fälligkeit'
	"""

	extra_joins = """
		LEFT JOIN `tabPurchase Invoice` pi
		ON gl.voucher_no = pi.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Purchase Invoice'
		AND pi.docstatus = 1
	"""

	return extra_fields, extra_joins, extra_filters


def get_journal_entry_params(filters):
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		, '' as 'Fälligkeit'
	"""

	extra_joins = """
		LEFT JOIN `tabJournal Entry` je
		ON gl.voucher_no = je.name
	"""

	extra_filters = """
		AND gl.voucher_type = 'Journal Entry'
		AND je.docstatus = 1
	"""

	return extra_fields, extra_joins, extra_filters


def get_generic_params(filters):
	# produce empty fields so all rows will have the same length
	extra_fields = """
		, '' as 'Beleginfo - Art 5'
		, '' as 'Beleginfo - Inhalt 5'
		, '' as 'Beleginfo - Art 6'
		, '' as 'Beleginfo - Inhalt 6'
		, '' as 'Fälligkeit'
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
	query = """
		SELECT

			/* either debit or credit amount; always positive */
			case ROUND(gl.debit, 2) when 0 then ROUND(gl.credit, 2) else ROUND(gl.debit, 2) end as 'Umsatz (ohne Soll/Haben-Kz)',

			/* 'H' when credit, 'S' when debit */
			case ROUND(gl.debit, 2) when 0 then 'H' else 'S' end as 'Soll/Haben-Kennzeichen',

			/* account number or, if empty, party account number */
			acc.account_number as 'Konto',

			/* against number or, if empty, party against number */
			CASE gl.is_opening when 'Yes' then %(opening_account)s else %(against_account)s end as 'Gegenkonto (ohne BU-Schlüssel)',

			/* disable automatic VAT deduction */
			'' as 'BU-Schlüssel',

			gl.posting_date as 'Belegdatum',
			gl.voucher_no as 'Belegfeld 1',
			REPLACE(LEFT(gl.remarks, 60), '\n', ' ') as 'Buchungstext',
			gl.voucher_type as 'Beleginfo - Art 1',
			gl.voucher_no as 'Beleginfo - Inhalt 1',
			gl.against_voucher_type as 'Beleginfo - Art 2',
			gl.against_voucher as 'Beleginfo - Inhalt 2',
			gl.party_type as 'Beleginfo - Art 3',
			gl.party as 'Beleginfo - Inhalt 3',
			case gl.party_type when 'Customer' then 'Debitorennummer' when 'Supplier' then 'Kreditorennummer' else NULL end as 'Beleginfo - Art 4',
			par.debtor_creditor_number as 'Beleginfo - Inhalt 4'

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
		AND IFNULL(gl.is_cancelled, 0) = 0

		{extra_filters}

		ORDER BY 'Belegdatum', gl.voucher_no""".format(
		extra_fields=extra_fields, extra_joins=extra_joins, extra_filters=extra_filters
	)

	gl_entries = frappe.db.sql(query, filters, as_dict=as_dict)

	return gl_entries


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

			target_column = get_mapping_target_column(row, mapping)
			if not target_column:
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

			try:
				normalized = normalize_mapped_value(
					value,
					map_to_column=target_column,
					account_name_to_number=account_name_to_number,
				)
			except ValueError:
				# A mapping that points Umsatz at a text field; say which one instead of a traceback
				frappe.throw(
					_(
						"DATEV Mapping for {0}: field {1} does not hold an amount ({2}) on {3}. "
						"Map Umsatz to a currency field."
					).format(
						voucher_type,
						mapping.get("map_to_field"),
						frappe.bold(frappe.utils.escape_html(str(value))),
						voucher_no,
					),
					title=_("DATEV Mapping"),
				)
			if target_column == UMSATZ_COLUMN and normalized is None:
				# An empty mapped amount must not wipe the amount the row already has
				continue
			if target_column in ACCOUNT_COLUMNS and str(normalized).strip() == "":
				# An empty header field must never blank an account, e.g. the 9090 Gegenkonto
				# of a Journal Entry that falls through to raw GL rows
				continue

			row[target_column] = normalized

	return transactions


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


# Columns a DATEV Mapping may not write on rows the export built for a settlement.
# Their accounts, amount and BU come from the invoice itself (see get_invoice_settlement_rows).
SETTLEMENT_OWNED_COLUMNS = frozenset({KONTO_COLUMN, BU_COLUMN, UMSATZ_COLUMN, FAELLIGKEIT_COLUMN})
ACCOUNT_COLUMNS = frozenset({KONTO_COLUMN, GEGENKONTO_COLUMN})


def get_mapping_target_column(row, mapping):
	"""Column a DATEV Mapping value may be written to on ``row``, or ``None`` to skip it.

	Mappings are set up for a voucher's main booking, but one voucher can produce rows of
	different kinds. A Purchase Invoice mapping that sets Gegenkonto to the Kreditor must
	not turn a settlement row (Kreditor an Kasse) into Kreditor an Kreditor, so on
	settlement rows a mapped party account goes to the Personenkonto column instead.
	"""
	map_to_column = mapping.get("map_to_column")

	if row.get(ROW_KIND_KEY) == ROW_KIND_TRANSFER:
		# Accounts, amount and BU come from the two account rows; a Journal Entry mapping
		# is written for party bookings and would put a party account on a transfer
		if map_to_column in ACCOUNT_COLUMNS or map_to_column in SETTLEMENT_OWNED_COLUMNS:
			return None
		return map_to_column

	if row.get(ROW_KIND_KEY) == ROW_KIND_PAYMENT_LINE and map_to_column in {UMSATZ_COLUMN, "Belegfeld 1"}:
		# One line per invoice keeps its allocated amount; paid_amount is the whole payment
		return None

	if row.get(ROW_KIND_KEY) == ROW_KIND_SETTLEMENT:
		if map_to_column == GEGENKONTO_COLUMN:
			return row.get(PARTY_COLUMN_KEY) or None
		if map_to_column in SETTLEMENT_OWNED_COLUMNS:
			return None
		return map_to_column

	if should_preserve_existing_mapped_value(row=row, mapping=mapping):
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
	if map_to_column == UMSATZ_COLUMN:
		# Keep a mapped amount numeric; as text the preview reads "303.41" as 30.341,00
		return quantize_amount(value)
	return str(value)


def get_customers(filters):
	"""
	Get a list of Customers.

	Arguments:
	filters -- dict of filters to be passed to the sql query
	"""
	return frappe.db.sql(
		"""
		SELECT

			par.debtor_creditor_number as 'Konto',
			CASE cus.customer_type
				WHEN 'Company' THEN cus.customer_name
				ELSE null
				END as 'Name (Adressatentyp Unternehmen)',
			CASE cus.customer_type
				WHEN 'Individual' THEN TRIM(SUBSTR(cus.customer_name, LOCATE(' ', cus.customer_name)))
				ELSE null
				END as 'Name (Adressatentyp natürl. Person)',
			CASE cus.customer_type
				WHEN 'Individual' THEN SUBSTRING_INDEX(SUBSTRING_INDEX(cus.customer_name, ' ', 1), ' ', -1)
				ELSE null
				END as 'Vorname (Adressatentyp natürl. Person)',
			CASE cus.customer_type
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
			cus.website as 'Internet',
			cus.tax_id as 'Steuernummer'

		FROM `tabCustomer` cus

			left join `tabParty Account` par
			on par.parent = cus.name
			and par.parenttype = 'Customer'
			and par.company = %(company)s

			left join `tabDynamic Link` dyn_adr
			on dyn_adr.link_name = cus.name
			and dyn_adr.link_doctype = 'Customer'
			and dyn_adr.parenttype = 'Address'

			left join `tabAddress` adr
			on adr.name = dyn_adr.parent
			and adr.is_primary_address = '1'

			left join `tabCountry` country
			on country.name = adr.country

		WHERE adr.is_primary_address = '1'
		""",
		filters,
		as_dict=1,
	)


def get_suppliers(filters):
	"""
	Get a list of Suppliers.

	Arguments:
	filters -- dict of filters to be passed to the sql query
	"""
	return frappe.db.sql(
		"""
		SELECT

			par.debtor_creditor_number as 'Konto',
			CASE sup.supplier_type
				WHEN 'Company' THEN sup.supplier_name
				ELSE null
				END as 'Name (Adressatentyp Unternehmen)',
			CASE sup.supplier_type
				WHEN 'Individual' THEN TRIM(SUBSTR(sup.supplier_name, LOCATE(' ', sup.supplier_name)))
				ELSE null
				END as 'Name (Adressatentyp natürl. Person)',
			CASE sup.supplier_type
				WHEN 'Individual' THEN SUBSTRING_INDEX(SUBSTRING_INDEX(sup.supplier_name, ' ', 1), ' ', -1)
				ELSE null
				END as 'Vorname (Adressatentyp natürl. Person)',
			CASE sup.supplier_type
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
			sup.website as 'Internet',
			sup.tax_id as 'Steuernummer',
			case sup.on_hold when 1 then sup.release_date else null end as 'Zahlungssperre bis'

		FROM `tabSupplier` sup

			left join `tabParty Account` par
			on par.parent = sup.name
			and par.parenttype = 'Supplier'
			and par.company = %(company)s

			left join `tabDynamic Link` dyn_adr
			on dyn_adr.link_name = sup.name
			and dyn_adr.link_doctype = 'Supplier'
			and dyn_adr.parenttype = 'Address'

			left join `tabAddress` adr
			on adr.name = dyn_adr.parent
			and adr.is_primary_address = '1'

			left join `tabCountry` country
			on country.name = adr.country

		WHERE adr.is_primary_address = '1'
		""",
		filters,
		as_dict=1,
	)


def get_account_names(filters):
	return frappe.db.sql(
		"""
		SELECT

			account_number as 'Konto',
			LEFT(account_name, 40) as 'Kontenbeschriftung',
			'de-DE' as 'Sprach-ID'

		FROM `tabAccount`
		WHERE company = %(company)s
		AND is_group = 0
		AND account_number != ''
	""",
		filters,
		as_dict=1,
	)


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

	filters = build_datev_export_filters(
		company=filters.get("company"),
		from_date=filters.get("from_date"),
		to_date=filters.get("to_date"),
		voucher_type=filters.get("voucher_type"),
	)
	export_data = get_datev_csv_files(filters)
	zip_name = "{} DATEV.zip".format(filters.get("to_date") or frappe.utils.datetime.date.today())
	zip_and_download(zip_name, export_data["csv_files"])
