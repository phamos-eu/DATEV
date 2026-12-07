# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
Fill the DATEV fields on records that were submitted before the app (GitLab #82).

`fetch_from` and the validate hooks only run on save, so older Sales Invoices,
Purchase Invoices, Payment Entries and Journal Entries have empty DATEV fields
and the DATEV Mapping finds nothing on them. This fills them from the same
sources as a save would.

Rules:
- Only DATEV fields are written, with `update_modified=False`. Amounts, taxes,
  GL Entries and the automatic tax lines of Journal Entries stay as they are.
- A value is never blanked.
- By default only empty fields are filled. "Refresh" also replaces values that
  differ (after an account renumbering), except fields a user types in by hand.
- Preview and run go through the same code; the run is a background job.
"""

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from datev.datev.journal_entry import sync_journal_entry_header_datev_account_no
from datev.datev.payment_entry import set_datev_fields as set_payment_entry_datev_fields


FILL_ROLES = ["Accounts Manager", "System Manager"]
FILL_DOCTYPES = ["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"]
SAMPLE_SIZE = 5
COMMIT_EVERY = 100
RESULT_TTL = 24 * 60 * 60

# Journal Entry rows: account types whose BU-Schlüssel the save clears
NO_BU_ACCOUNT_TYPES = {"Tax", "Receivable", "Payable"}


@frappe.whitelist()
def start_fill_datev_fields(company, from_date=None, refresh=0, apply=0):
	"""Start a preview (apply=0) or a run (apply=1) as a background job."""
	check_fill_access(company)

	set_result(company, {"status": "running", "apply": cint(apply), "started_on": str(now_datetime())})
	frappe.enqueue(
		"datev.datev.fill_datev_fields.run_fill_job",
		queue="long",
		timeout=3600,
		company=company,
		from_date=from_date or None,
		refresh=cint(refresh),
		apply=cint(apply),
	)
	return {"started": True}


@frappe.whitelist()
def get_fill_datev_fields_result(company):
	check_fill_access(company)
	return frappe.cache.get_value(result_key(company))


def check_fill_access(company):
	frappe.only_for(FILL_ROLES)
	if not company or not frappe.db.exists("DATEV Settings", company):
		frappe.throw(_("Save the DATEV Settings for this company first."))
	frappe.has_permission("DATEV Settings", "write", doc=company, throw=True)


def result_key(company):
	return f"datev_fill_datev_fields::{company}"


def set_result(company, result):
	frappe.cache.set_value(result_key(company), result, expires_in_sec=RESULT_TTL)


def run_fill_job(company, from_date=None, refresh=0, apply=0):
	try:
		result = fill_datev_fields(company, from_date=from_date, refresh=refresh, apply=apply)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title="DATEV: fill DATEV fields failed")
		set_result(company, {"status": "failed", "apply": cint(apply), "error": frappe.get_traceback()})
		raise

	set_result(company, result)
	return result


def fill_datev_fields(company, from_date=None, refresh=0, apply=0):
	"""
	Compute, and with apply also write, the DATEV field values of submitted and
	cancelled records of the company. Returns a summary per doctype.
	"""
	lookups = Lookups()
	summary = {}
	for doctype in FILL_DOCTYPES:
		counts = {"records": 0, "values": 0, "samples": []}
		for index, name in enumerate(get_record_names(doctype, company, from_date), start=1):
			doc = frappe.get_doc(doctype, name)
			changes = get_changes(doc, lookups, cint(refresh))
			if not changes:
				continue

			counts["records"] += 1
			counts["values"] += len(changes)
			if len(counts["samples"]) < SAMPLE_SIZE:
				counts["samples"].append(name)

			if cint(apply):
				write_changes(changes)
				if index % COMMIT_EVERY == 0:
					frappe.db.commit()

		summary[doctype] = counts

	if cint(apply):
		frappe.db.commit()

	return {
		"status": "done",
		"apply": cint(apply),
		"refresh": cint(refresh),
		"from_date": from_date,
		"doctypes": summary,
		"finished_on": str(now_datetime()),
	}


def get_record_names(doctype, company, from_date=None):
	# Cancelled records count too: Include Cancelled Vouchers exports them
	filters = {"company": company, "docstatus": ("in", (1, 2))}
	if from_date:
		filters["posting_date"] = (">=", from_date)
	return frappe.get_all(doctype, filters=filters, pluck="name", order_by="posting_date asc, name asc")


class Lookups:
	"""Cached account numbers, account types and Item Tax Template BU-Schlüssel."""

	def __init__(self):
		self.accounts = {}
		self.templates = {}

	def account(self, account):
		if not account:
			return {}
		if account not in self.accounts:
			self.accounts[account] = (
				frappe.db.get_value("Account", account, ["account_number", "account_type"], as_dict=True)
				or {}
			)
		return self.accounts[account]

	def account_number(self, account):
		return self.account(account).get("account_number") or ""

	def account_type(self, account):
		return self.account(account).get("account_type") or ""

	def template_bu(self, template):
		if not template:
			return ""
		if template not in self.templates:
			self.templates[template] = (
				frappe.db.get_value("Item Tax Template", template, "custom_bu_schlussel") or ""
			)
		return self.templates[template]


def get_changes(doc, lookups, refresh):
	collector = Changes(refresh)
	if doc.doctype == "Sales Invoice":
		collect_invoice(doc, collector, lookups, party_account=doc.debit_to, item_account="income_account")
	elif doc.doctype == "Purchase Invoice":
		collect_invoice(doc, collector, lookups, party_account=doc.credit_to, item_account="expense_account")
	elif doc.doctype == "Payment Entry":
		collect_payment_entry(doc, collector)
	elif doc.doctype == "Journal Entry":
		collect_journal_entry(doc, collector, lookups)
	return collector.items


CURRENT = object()


class Changes:
	def __init__(self, refresh):
		self.refresh = refresh
		self.items = []

	def add(self, row, fieldname, new, old=CURRENT, typed_by_user=False):
		"""Queue `row.fieldname = new` when the rules allow it."""
		old = row.get(fieldname) if old is CURRENT else old
		old, new = old or "", new or ""
		if not new or old == new:
			return
		if old and (not self.refresh or typed_by_user):
			return
		self.items.append(
			{"doctype": row.doctype, "name": row.name, "fieldname": fieldname, "old": old, "new": new}
		)


def collect_invoice(doc, collector, lookups, party_account, item_account):
	# Same sources as the fetch_from of the custom fields
	collector.add(doc, "custom_datev_account_no", lookups.account_number(party_account))
	for item in doc.get("items") or []:
		collector.add(item, "custom_datev_account_no", lookups.account_number(item.get(item_account)))
		collector.add(item, "custom_bu_schlussel", lookups.template_bu(item.get("item_tax_template")))


PAYMENT_ENTRY_FIELDS = ("custom_bu_schlussel", "custom_datev_account_no", "custom_datev_against_account_no")


def collect_payment_entry(doc, collector):
	# The validate hook computes the values; it only changes the document in memory
	old = {fieldname: doc.get(fieldname) for fieldname in PAYMENT_ENTRY_FIELDS}
	set_payment_entry_datev_fields(doc)
	for fieldname in PAYMENT_ENTRY_FIELDS:
		collector.add(doc, fieldname, doc.get(fieldname), old=old[fieldname])


JOURNAL_ENTRY_FIELDS = ("custom_datev_account_no", "custom_datev_against_account_no")


def collect_journal_entry(doc, collector, lookups):
	for row in doc.get("accounts") or []:
		collector.add(row, "custom_datev_account_no", lookups.account_number(row.get("account")))
		if lookups.account_type(row.get("account")) not in NO_BU_ACCOUNT_TYPES:
			# Users type the BU-Schlüssel on Journal Entry rows; only fill it when empty
			collector.add(
				row,
				"custom_bu_schlussel",
				lookups.template_bu(row.get("custom_item_tax_template")),
				typed_by_user=True,
			)

	# Header from the party row, as on save; the automatic tax lines stay untouched
	old = {fieldname: doc.get(fieldname) for fieldname in JOURNAL_ENTRY_FIELDS}
	sync_journal_entry_header_datev_account_no(doc)
	for fieldname in JOURNAL_ENTRY_FIELDS:
		collector.add(doc, fieldname, doc.get(fieldname), old=old[fieldname])


def write_changes(changes):
	for change in changes:
		frappe.db.set_value(
			change["doctype"], change["name"], change["fieldname"], change["new"], update_modified=False
		)
