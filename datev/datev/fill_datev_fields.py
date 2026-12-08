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

Two gaps cannot be filled from a source, so the preview lists them for the user:
- Journal Entry income/expense rows with neither a BU-Schlüssel nor an Item Tax
  Template, grouped by account combination (the row's account and the tax
  accounts of its entry). A BU-Schlüssel entered per combination is written to
  every such row; the first preview suggests one where the Item Tax Templates
  of those tax accounts agree on a single value.
- Journal Entry headers whose Customer or Supplier has no Debitor/Kreditor
  number, by party. The save falls back to the party account's number; an
  Account No entered for the party replaces that fallback.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from datev.datev.journal_entry import (
	get_journal_entry_datev_direction,
	sync_journal_entry_header_datev_account_no,
)
from datev.datev.payment_entry import set_datev_fields as set_payment_entry_datev_fields
from datev.datev.report.datev.datev import (
	get_item_tax_template_accounts,
	get_item_tax_template_bu_schluessel_by_account,
	is_purchase_journal_entry_party_row,
	is_sales_journal_entry_party_row,
)


FILL_ROLES = ["Accounts Manager", "System Manager"]
FILL_DOCTYPES = ["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"]
SAMPLE_SIZE = 5
COMMIT_EVERY = 100
RESULT_TTL = 24 * 60 * 60

# Journal Entry rows: account types whose BU-Schlüssel the save clears
NO_BU_ACCOUNT_TYPES = {"Tax", "Receivable", "Payable"}


@frappe.whitelist()
def start_fill_datev_fields(
	company, from_date=None, refresh=0, apply=0, bu_combinations=None, header_parties=None
):
	"""
	Start a preview (apply=0) or a run (apply=1) as a background job.

	`bu_combinations` and `header_parties` are the dialog's two tables. Left out
	(the first preview), suggested BU-Schlüssel are used; sent, exactly the
	values in the tables are used.
	"""
	check_fill_access(company)
	bu_combinations = parse_table(bu_combinations)
	header_parties = parse_table(header_parties)
	validate_entered_values(bu_combinations, header_parties)

	set_result(company, {"status": "running", "apply": cint(apply), "started_on": str(now_datetime())})
	frappe.enqueue(
		"datev.datev.fill_datev_fields.run_fill_job",
		queue="long",
		timeout=3600,
		company=company,
		from_date=from_date or None,
		refresh=cint(refresh),
		apply=cint(apply),
		bu_combinations=bu_combinations,
		header_parties=header_parties,
	)
	return {"started": True}


def parse_table(rows):
	if rows is None or rows == "":
		return None
	if isinstance(rows, str):
		rows = json.loads(rows)
	return [frappe._dict(row) for row in rows or []]


def validate_entered_values(bu_combinations, header_parties):
	for row in bu_combinations or []:
		bu = (row.get("bu_schlussel") or "").strip()
		if bu and not (bu.isdigit() and len(bu) <= 4):
			frappe.throw(
				_("BU-Schlüssel {0} for {1}: use up to 4 digits.").format(
					frappe.bold(bu), frappe.bold(row.get("business_account"))
				)
			)
	for row in header_parties or []:
		account_no = (row.get("account_no") or "").strip()
		if account_no and not account_no.isdigit():
			frappe.throw(
				_("Account No {0} for {1}: use digits only.").format(
					frappe.bold(account_no), frappe.bold(row.get("party"))
				)
			)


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


def run_fill_job(company, from_date=None, refresh=0, apply=0, bu_combinations=None, header_parties=None):
	try:
		result = fill_datev_fields(
			company,
			from_date=from_date,
			refresh=refresh,
			apply=apply,
			bu_combinations=bu_combinations,
			header_parties=header_parties,
		)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title="DATEV: fill DATEV fields failed")
		set_result(company, {"status": "failed", "apply": cint(apply), "error": frappe.get_traceback()})
		raise

	set_result(company, result)
	return result


def fill_datev_fields(company, from_date=None, refresh=0, apply=0, bu_combinations=None, header_parties=None):
	"""
	Compute, and with apply also write, the DATEV field values of submitted and
	cancelled records of the company. Returns a summary per doctype and the two
	gap tables (see the module docstring).
	"""
	lookups = Lookups()
	entered = Entered(bu_combinations, header_parties)
	gaps = Gaps()
	summary = {}
	for doctype in FILL_DOCTYPES:
		counts = {"records": 0, "values": 0, "samples": []}
		for index, name in enumerate(get_record_names(doctype, company, from_date), start=1):
			doc = frappe.get_doc(doctype, name)
			changes = get_changes(doc, lookups, cint(refresh), entered=entered, gaps=gaps)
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
		"bu_combinations": gaps.bu_combination_rows(entered, lookups),
		"header_parties": gaps.header_party_rows(entered),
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
		self.party_numbers = {}
		self._tax_template_accounts = None
		self._bu_by_tax_account = None

	def account(self, account):
		if not account:
			return {}
		if account not in self.accounts:
			self.accounts[account] = (
				frappe.db.get_value(
					"Account", account, ["account_number", "account_type", "root_type"], as_dict=True
				)
				or {}
			)
		return self.accounts[account]

	def root_type(self, account):
		return self.account(account).get("root_type") or ""

	def tax_template_accounts(self):
		if self._tax_template_accounts is None:
			self._tax_template_accounts = get_item_tax_template_accounts()
		return self._tax_template_accounts

	def guess_bu(self, tax_accounts):
		"""The BU-Schlüssel of these tax accounts' Item Tax Templates, when they agree on one."""
		if self._bu_by_tax_account is None:
			self._bu_by_tax_account = get_item_tax_template_bu_schluessel_by_account()
		candidates = set()
		for account in tax_accounts:
			candidates |= set(self._bu_by_tax_account.get(account) or ())
		return next(iter(candidates)) if len(candidates) == 1 else ""

	def party_number(self, party_type, party, company):
		key = (party_type, party, company)
		if key not in self.party_numbers:
			self.party_numbers[key] = (
				frappe.db.get_value(
					"Party Account",
					{"parenttype": party_type, "parent": party, "company": company},
					"debtor_creditor_number",
				)
				or ""
			)
		return self.party_numbers[key]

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


class Entered:
	"""The values the user typed in the dialog's two tables."""

	def __init__(self, bu_combinations=None, header_parties=None):
		# None: the tables were not sent yet, so suggested BU-Schlüssel apply
		self.bu = None
		if bu_combinations is not None:
			self.bu = {
				(row.get("business_account"), row.get("tax_accounts") or ""): (
					row.get("bu_schlussel") or ""
				).strip()
				for row in bu_combinations
			}
		self.account_no = {
			(row.get("party_type"), row.get("party")): (row.get("account_no") or "").strip()
			for row in header_parties or []
		}

	def bu_for(self, business_account, tax_accounts, lookups):
		if self.bu is None:
			return lookups.guess_bu(tax_accounts)
		return self.bu.get((business_account, ", ".join(tax_accounts))) or ""

	def account_no_for(self, party_type, party):
		return self.account_no.get((party_type, party)) or ""


class Gaps:
	"""Journal Entry values without a source, collected for the dialog's tables."""

	def __init__(self):
		self.combinations = {}
		self.parties = {}

	def add_combination(self, business_account, tax_accounts, entry):
		combination = self.combinations.setdefault(
			(business_account, tuple(tax_accounts)), {"entries": set(), "rows": 0}
		)
		combination["entries"].add(entry)
		combination["rows"] += 1

	def add_party(self, party_type, party, entry):
		self.parties.setdefault((party_type, party), set()).add(entry)

	def bu_combination_rows(self, entered, lookups):
		return [
			{
				"business_account": business_account,
				"tax_accounts": ", ".join(tax_accounts),
				"entries": len(combination["entries"]),
				"rows": combination["rows"],
				"bu_schlussel": entered.bu_for(business_account, tax_accounts, lookups),
			}
			for (business_account, tax_accounts), combination in sorted(self.combinations.items())
		]

	def header_party_rows(self, entered):
		return [
			{
				"party_type": party_type,
				"party": party,
				"entries": len(entries),
				"account_no": entered.account_no_for(party_type, party),
			}
			for (party_type, party), entries in sorted(self.parties.items())
		]


def get_changes(doc, lookups, refresh, entered=None, gaps=None):
	entered = entered or Entered()
	gaps = gaps or Gaps()
	collector = Changes(refresh)
	if doc.doctype == "Sales Invoice":
		collect_invoice(doc, collector, lookups, party_account=doc.debit_to, item_account="income_account")
	elif doc.doctype == "Purchase Invoice":
		collect_invoice(doc, collector, lookups, party_account=doc.credit_to, item_account="expense_account")
	elif doc.doctype == "Payment Entry":
		collect_payment_entry(doc, collector)
	elif doc.doctype == "Journal Entry":
		collect_journal_entry(doc, collector, lookups, entered, gaps)
	return collector.items


CURRENT = object()


class Changes:
	def __init__(self, refresh):
		self.refresh = refresh
		self.items = []

	def add(self, row, fieldname, new, old=CURRENT, typed_by_user=False, replaces=""):
		"""
		Queue `row.fieldname = new` when the rules allow it. `replaces` is an old
		value that may be replaced without refresh (a fallback the save set).
		"""
		old = row.get(fieldname) if old is CURRENT else old
		old, new = old or "", new or ""
		if not new or old == new:
			return
		if old and old != replaces and (not self.refresh or typed_by_user):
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


def collect_journal_entry(doc, collector, lookups, entered, gaps):
	tax_accounts = get_journal_entry_tax_accounts(doc, lookups)
	for row in doc.get("accounts") or []:
		collector.add(row, "custom_datev_account_no", lookups.account_number(row.get("account")))
		if lookups.account_type(row.get("account")) in NO_BU_ACCOUNT_TYPES:
			continue

		# Users type the BU-Schlüssel on Journal Entry rows; only fill it when empty
		if row.get("custom_item_tax_template"):
			collector.add(
				row,
				"custom_bu_schlussel",
				lookups.template_bu(row.get("custom_item_tax_template")),
				typed_by_user=True,
			)
		elif is_business_row_without_bu(row, lookups):
			gaps.add_combination(row.account, tax_accounts, doc.name)
			collector.add(
				row,
				"custom_bu_schlussel",
				entered.bu_for(row.account, tax_accounts, lookups),
				typed_by_user=True,
			)

	# Header from the party row, as on save; the automatic tax lines stay untouched
	old = {fieldname: doc.get(fieldname) for fieldname in JOURNAL_ENTRY_FIELDS}
	sync_journal_entry_header_datev_account_no(doc)
	fallback = ""
	party_row = get_journal_entry_header_party_row(doc)
	if (
		party_row
		and not lookups.party_number(party_row.party_type, party_row.party, doc.company)
		and (old["custom_datev_account_no"] or "") in ("", doc.custom_datev_account_no or "")
	):
		# No Debitor/Kreditor number: the save used the party account's number
		fallback = doc.custom_datev_account_no or ""
		gaps.add_party(party_row.party_type, party_row.party, doc.name)
		doc.custom_datev_account_no = (
			entered.account_no_for(party_row.party_type, party_row.party) or fallback
		)
	for fieldname in JOURNAL_ENTRY_FIELDS:
		collector.add(
			doc,
			fieldname,
			doc.get(fieldname),
			old=old[fieldname],
			replaces=fallback if fieldname == "custom_datev_account_no" else "",
		)


def get_journal_entry_tax_accounts(doc, lookups):
	"""Sorted tax accounts of the entry, with the export's rule for tax rows."""
	return sorted(
		{
			row.account
			for row in doc.get("accounts") or []
			if row.get("account")
			and (
				cint(row.get("custom_datev_auto_tax"))
				or lookups.account_type(row.account) == "Tax"
				or row.account in lookups.tax_template_accounts()
			)
		}
	)


def is_business_row_without_bu(row, lookups):
	return (
		lookups.root_type(row.get("account")) in ("Income", "Expense")
		and not cint(row.get("custom_datev_auto_tax"))
		and not row.get("custom_bu_schlussel")
		and row.get("account") not in lookups.tax_template_accounts()
	)


def get_journal_entry_header_party_row(doc):
	"""The Customer or Supplier row the save takes the header Account No from."""
	direction = get_journal_entry_datev_direction(doc)
	is_party_row = {
		"sales": is_sales_journal_entry_party_row,
		"purchase": is_purchase_journal_entry_party_row,
	}.get(direction)
	if not is_party_row:
		return None
	return next((row for row in doc.get("accounts") or [] if is_party_row(row)), None)


def write_changes(changes):
	for change in changes:
		frappe.db.set_value(
			change["doctype"], change["name"], change["fieldname"], change["new"], update_modified=False
		)
