# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import flt

from datev.datev.report.datev.datev import (
	get_journal_entry_account_type,
	get_journal_entry_anchor_split,
	get_journal_entry_anchor_warnings,
	get_journal_entry_export_account_number,
	get_journal_entry_party_pair_rows,
	get_journal_entry_row_amount,
	get_journal_entry_transfer_rows,
	get_qualifying_journal_entry_grouping,
	has_journal_entry_party,
	is_purchase_journal_entry_party_row,
	is_sales_journal_entry_party_row,
)


BUSINESS_ACCOUNT_TYPES = {
	"Income",
	"Expense",
	"Direct Income",
	"Direct Expense",
	"Cost of Goods Sold",
}


def validate_datev_fields(doc, method=None):
	"""Sync auto tax lines, clear invalid BU/ITT on tax rows, validate DATEV readiness."""
	clear_datev_fields_on_tax_rows(doc)
	sync_datev_tax_lines(doc)
	clear_datev_fields_on_tax_rows(doc)
	sync_journal_entry_header_datev_account_no(doc)
	validate_item_tax_templates(doc)
	validate_grouped_journal_entry_bu(doc)


def clear_datev_fields_on_tax_rows(doc):
	for row in doc.get("accounts") or []:
		account_type = get_journal_entry_account_type(row.get("account"))
		if account_type == "Tax":
			row.custom_bu_schlussel = ""
			# Keep template on auto tax rows for bundling identity only
			if not cint_bool(row.get("custom_datev_auto_tax")):
				row.custom_item_tax_template = ""
		elif account_type in {"Receivable", "Payable"}:
			row.custom_item_tax_template = ""
			row.custom_bu_schlussel = ""
			row.custom_datev_auto_tax = 0


def cint_bool(value):
	return int(value or 0) == 1


def validate_item_tax_templates(doc):
	for row in doc.get("accounts") or []:
		template = row.get("custom_item_tax_template")
		if not template or cint_bool(row.get("custom_datev_auto_tax")):
			continue

		account_type = get_journal_entry_account_type(row.get("account"))
		if account_type == "Tax":
			frappe.throw(_("Row {0}: Item Tax Template cannot be set on Tax accounts.").format(row.idx))

		details = get_item_tax_template_details(template, doc.company)
		if not details:
			frappe.throw(
				_("Row {0}: Item Tax Template {1} is invalid for company {2}.").format(
					row.idx, template, doc.company
				)
			)

		if details.get("tax_detail_count", 0) != 1:
			frappe.msgprint(
				_(
					"Row {0}: Item Tax Template {1} has {2} tax rows; DATEV export is best-effort and may be wrong. Prefer a single-rate template."
				).format(row.idx, template, details.get("tax_detail_count")),
				indicator="orange",
				alert=True,
			)

		if not row.get("custom_bu_schlussel"):
			row.custom_bu_schlussel = details.get("bu_schluessel") or ""


def validate_grouped_journal_entry_bu(doc):
	party_row, grouped_row_inputs = get_qualifying_journal_entry_grouping(doc)
	if not party_row or not grouped_row_inputs:
		return

	for business_row, _tax_row in grouped_row_inputs:
		if business_row.get("custom_bu_schlussel"):
			continue
		if business_row.get("custom_item_tax_template"):
			continue
		frappe.throw(
			_("Row {0}: set Item Tax Template so BU-Schlüssel can be determined for DATEV export.").format(
				business_row.idx
			)
		)


def sync_journal_entry_header_datev_account_no(doc, party_account_fallback=True):
	"""
	Set header DATEV Account No from the party row (Debitor/Kreditor), like Sales Invoice.

	Party-less two-row transfers (Bank an Kasse) follow Payment Entry instead:
	Account No = Soll account, Against Account No = Haben account.

	A party pair (one party against one balance-sheet account, e.g. an opening
	entry against 9008/9009) also fills Against Account No with that account,
	the Gegenkonto of its export row (GitLab #87).

	Without a Debitor/Kreditor number the party account's number is used, unless
	`party_account_fallback` is False (the one-time backfill can leave those blank for
	manual entry, GitLab #82).
	"""
	soll_row, haben_row = get_journal_entry_transfer_rows(doc)
	if soll_row:
		doc.custom_datev_account_no = get_journal_entry_export_account_number(soll_row)
		doc.custom_datev_against_account_no = get_journal_entry_export_account_number(haben_row)
		return

	doc.custom_datev_against_account_no = ""

	party_row, counter_row = get_journal_entry_party_pair_rows(doc)
	if not party_row:
		party_row = get_journal_entry_header_party_row(doc)

	doc.custom_datev_account_no = get_journal_entry_header_party_number(
		doc, party_row, party_account_fallback
	)

	if counter_row and doc.custom_datev_account_no:
		counter_no = get_journal_entry_export_account_number(counter_row)
		if counter_no != doc.custom_datev_account_no:
			doc.custom_datev_against_account_no = counter_no


def get_journal_entry_header_party_number(doc, party_row, party_account_fallback=True):
	"""Debitor/Kreditor number of the party row, else its account number (or "")."""
	if not party_row:
		return ""

	party_type = party_row.get("party_type")
	party = party_row.get("party")
	if party_type and party and doc.company:
		debtor_or_creditor_number = frappe.db.get_value(
			"Party Account",
			{
				"parent": party,
				"parenttype": party_type,
				"company": doc.company,
			},
			"debtor_creditor_number",
		)
		if debtor_or_creditor_number:
			return debtor_or_creditor_number

	if party_account_fallback and party_row.get("account"):
		return frappe.db.get_value("Account", party_row.get("account"), "account_number") or ""

	return ""


def get_journal_entry_header_party_row(doc):
	"""Return the single Customer (sales) or Supplier (purchase) row the header Account No comes from."""
	direction = get_journal_entry_datev_direction(doc)
	for row in doc.get("accounts") or []:
		if direction == "sales" and is_sales_journal_entry_party_row(row):
			return row
		if direction == "purchase" and is_purchase_journal_entry_party_row(row):
			return row
	return None


def sync_datev_tax_lines(doc):
	"""Rebuild bundled auto tax lines from business rows grouped by Item Tax Template."""
	direction = get_journal_entry_datev_direction(doc)
	business_rows = get_datev_business_rows(doc)

	if not direction or not business_rows:
		remove_auto_tax_rows(doc, keep_templates=set())
		return

	bundles = {}
	for row in business_rows:
		template = row.get("custom_item_tax_template")
		if not template:
			continue

		details = get_item_tax_template_details(template, doc.company)
		if not details or details.get("tax_detail_count", 0) != 1:
			continue

		if not row.get("custom_bu_schlussel"):
			row.custom_bu_schlussel = details.get("bu_schluessel") or ""

		net_amount = flt(get_journal_entry_row_amount(row))
		tax_amount = flt(net_amount * flt(details["tax_rate"]) / 100.0, 2)
		bundle = bundles.setdefault(
			template,
			{
				"template": template,
				"tax_account": details["tax_account"],
				"tax_rate": details["tax_rate"],
				"bu_schluessel": details.get("bu_schluessel") or "",
				"tax_amount": 0.0,
			},
		)
		bundle["tax_amount"] = flt(bundle["tax_amount"] + tax_amount, 2)

	upsert_auto_tax_rows(doc, bundles, direction)
	remove_auto_tax_rows(doc, keep_templates=set(bundles.keys()))
	update_party_row_gross(doc, direction, business_rows, bundles)


def get_journal_entry_datev_direction(doc):
	account_rows = [row for row in (doc.get("accounts") or []) if get_journal_entry_row_amount(row) > 0]
	sales_party_rows = [row for row in account_rows if is_sales_journal_entry_party_row(row)]
	if len(sales_party_rows) == 1:
		return "sales"

	purchase_party_rows = [row for row in account_rows if is_purchase_journal_entry_party_row(row)]
	if len(purchase_party_rows) == 1:
		return "purchase"

	return None


def get_datev_business_rows(doc):
	rows = []
	for row in doc.get("accounts") or []:
		if cint_bool(row.get("custom_datev_auto_tax")):
			continue
		account_type = get_journal_entry_account_type(row.get("account"))
		if account_type == "Tax" or account_type in {"Receivable", "Payable"}:
			continue
		if row.get("custom_item_tax_template") or account_type in BUSINESS_ACCOUNT_TYPES:
			rows.append(row)
	return rows


def upsert_auto_tax_rows(doc, bundles, direction):
	existing_by_template = {
		row.get("custom_item_tax_template"): row
		for row in doc.get("accounts") or []
		if cint_bool(row.get("custom_datev_auto_tax")) and row.get("custom_item_tax_template")
	}

	for template, bundle in bundles.items():
		tax_amount = flt(bundle["tax_amount"], 2)
		if tax_amount <= 0:
			continue

		row = existing_by_template.get(template)
		if not row:
			row = doc.append(
				"accounts",
				{
					"account": bundle["tax_account"],
					"custom_datev_auto_tax": 1,
					"custom_item_tax_template": template,
					"custom_bu_schlussel": "",
				},
			)

		row.account = bundle["tax_account"]
		row.custom_datev_auto_tax = 1
		row.custom_item_tax_template = template
		row.custom_bu_schlussel = ""
		row.party_type = ""
		row.party = ""

		if direction == "sales":
			row.debit_in_account_currency = 0
			row.credit_in_account_currency = tax_amount
			row.debit = 0
			row.credit = tax_amount
		else:
			row.debit_in_account_currency = tax_amount
			row.credit_in_account_currency = 0
			row.debit = tax_amount
			row.credit = 0


def remove_auto_tax_rows(doc, keep_templates):
	to_remove = [
		row
		for row in list(doc.get("accounts") or [])
		if cint_bool(row.get("custom_datev_auto_tax"))
		and row.get("custom_item_tax_template") not in keep_templates
	]
	for row in to_remove:
		doc.remove(row)


def update_party_row_gross(doc, direction, business_rows, bundles):
	party_row = None
	for row in doc.get("accounts") or []:
		if direction == "sales" and is_sales_journal_entry_party_row(row):
			party_row = row
			break
		if direction == "purchase" and is_purchase_journal_entry_party_row(row):
			party_row = row
			break

	# Party row amount check may fail mid-edit; fall back to first matching party type row
	if not party_row:
		for row in doc.get("accounts") or []:
			account_type = get_journal_entry_account_type(row.get("account"))
			if direction == "sales" and account_type == "Receivable" and row.get("party_type") == "Customer":
				party_row = row
				break
			if direction == "purchase" and account_type == "Payable" and row.get("party_type") == "Supplier":
				party_row = row
				break

	if not party_row:
		return

	net_total = sum(
		flt(get_journal_entry_row_amount(row)) for row in business_rows if row.get("custom_item_tax_template")
	)
	tax_total = sum(flt(bundle["tax_amount"]) for bundle in bundles.values())
	gross = flt(net_total + tax_total, 2)
	if gross <= 0:
		return

	if direction == "sales":
		party_row.debit_in_account_currency = gross
		party_row.credit_in_account_currency = 0
		party_row.debit = gross
		party_row.credit = 0
	else:
		party_row.debit_in_account_currency = 0
		party_row.credit_in_account_currency = gross
		party_row.debit = 0
		party_row.credit = gross


def check_journal_entry_access():
	# These helpers only compute values for the form, but they are reachable by any
	# logged-in user (including website users), so require access to Journal Entry.
	frappe.has_permission("Journal Entry", "read", throw=True)


@frappe.whitelist()
def get_item_tax_template_details_for_form(template, company=None):
	"""Form endpoint for get_item_tax_template_details (Journal Entry client script)."""
	check_journal_entry_access()
	return get_item_tax_template_details(template, company)


def get_item_tax_template_details(template, company=None):
	"""Return tax account, rate and BU for a single-detail Item Tax Template."""
	if not template:
		return None

	filters = {"name": template}
	if company:
		filters["company"] = company

	template_doc = frappe.db.get_value(
		"Item Tax Template",
		filters,
		["name", "company", "custom_bu_schlussel"],
		as_dict=True,
	)
	if not template_doc:
		return None

	tax_rows = frappe.get_all(
		"Item Tax Template Detail",
		filters={"parent": template_doc.name},
		fields=["tax_type", "tax_rate"],
		order_by="idx asc",
	)

	result = {
		"name": template_doc.name,
		"company": template_doc.company,
		"bu_schluessel": template_doc.custom_bu_schlussel or "",
		"tax_detail_count": len(tax_rows),
		"tax_account": "",
		"tax_rate": 0,
	}
	if tax_rows:
		result["tax_account"] = tax_rows[0].tax_type
		result["tax_rate"] = flt(tax_rows[0].tax_rate)

	return result


def assert_journal_entry_payload(doc):
	"""The form endpoints build a Document from client JSON; only a Journal Entry is allowed."""
	if not isinstance(doc, dict) or doc.get("doctype") != "Journal Entry":
		frappe.throw(_("Only a Journal Entry can be previewed."))


@frappe.whitelist()
def sync_journal_entry_datev_tax_lines(doc):
	"""Whitelisted helper for client-side recalc before save."""
	check_journal_entry_access()
	if isinstance(doc, str):
		doc = frappe.parse_json(doc)

	assert_journal_entry_payload(doc)
	journal_entry = frappe.get_doc(doc)
	sync_datev_tax_lines(journal_entry)
	clear_datev_fields_on_tax_rows(journal_entry)

	return {
		"accounts": [row.as_dict() for row in journal_entry.get("accounts") or []],
		"preview": get_journal_entry_datev_preview(journal_entry),
	}


@frappe.whitelist()
def get_journal_entry_datev_preview(doc):
	"""Return whether the Journal Entry will be exported as grouped rows, and what is missing."""
	if isinstance(doc, str):
		# Called from the form (JSON payload); internal callers pass a Document.
		check_journal_entry_access()
		doc = frappe.parse_json(doc)
		assert_journal_entry_payload(doc)
		doc = frappe.get_doc(doc)

	soll_row, _haben_row = get_journal_entry_transfer_rows(doc)
	if soll_row:
		return {
			"grouped": True,
			"rows": 1,
			"missing_bu": [],
			"direction": None,
			"party_account_type": "Both",
			"transfer": True,
			"party_less": True,
		}

	anchor_row, split_rows, unmatched_tax_rows = get_journal_entry_anchor_split(doc)
	if anchor_row:
		# Party-less multi-row entry: every other row against the anchor (GitLab #108)
		return {
			"grouped": True,
			"rows": len(split_rows) + len(unmatched_tax_rows),
			"missing_bu": [],
			"direction": None,
			"party_account_type": "Both",
			"transfer": False,
			"party_less": True,
			"warnings": get_journal_entry_anchor_warnings(unmatched_tax_rows),
		}

	direction = get_journal_entry_datev_direction(doc)
	party_account_type = {
		"sales": "Receivable",
		"purchase": "Payable",
	}.get(direction or "", "Both")

	pair_party_row, _counter_row = get_journal_entry_party_pair_rows(doc)
	if pair_party_row:
		# One party against a balance-sheet account: one row, no BU needed (GitLab #87)
		return {
			"grouped": True,
			"rows": 1,
			"missing_bu": [],
			"direction": direction,
			"party_account_type": party_account_type,
			"transfer": False,
			"party_less": False,
		}

	party_row, grouped_row_inputs = get_qualifying_journal_entry_grouping(doc)
	missing_bu = []
	if grouped_row_inputs:
		for business_row, _tax_row in grouped_row_inputs:
			if not (business_row.get("custom_bu_schlussel") or business_row.get("custom_item_tax_template")):
				missing_bu.append(business_row.idx)

	return {
		"grouped": bool(party_row and grouped_row_inputs),
		"rows": len(grouped_row_inputs or []),
		"missing_bu": missing_bu,
		"direction": direction,
		"party_account_type": party_account_type,
		"transfer": False,
		"party_less": is_party_less_journal_entry(doc),
	}


def is_party_less_journal_entry(doc):
	"""True when the JE has amount rows and none of them carries a party."""
	account_rows = [row for row in (doc.get("accounts") or []) if get_journal_entry_row_amount(row) > 0]
	if not account_rows:
		return False

	return not any(has_journal_entry_party(row) for row in account_rows)
