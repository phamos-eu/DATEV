# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Switch the chart of accounts of a company that already has transactions (GitLab #84).

The Chart of Accounts Switch document holds one row per existing ledger account. A person decides
for every row what happens to the account:

- **Map**: the account becomes an account of the target chart. One source is renumbered and renamed
  to the target account; further sources for the same target are merged into it. This is ERPNext's
  own renumbering and merge, so every posted entry follows and amounts never change.
- **Keep**: the account stays as it is, with its number, name and group (for example Personenkonten).
- **Remove**: the account is deleted. Only for accounts without ledger entries.

Rules that come from ERPNext:
- Merging is only possible between accounts of the same root type and currency
  (`erpnext.accounts.doctype.account.account.merge_account`), so the target must have the source's
  root type. This is checked on save.
- The account type of a Receivable, Payable or Stock account with entries cannot be changed
  (`Account.validate_receivable_payable_account_type`, `validate_stock_account_type_change`): such
  an account keeps its type after the switch, and the row shows a warning.

Target accounts are read from the chart template (ERPNext's or the app's, see
`datev.datev.chart_of_accounts`); they are created only when the switch runs.
"""

import difflib
import json
import os
import re
import time
from functools import lru_cache

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from datev.datev.chart_of_accounts import get_chart
from datev.datev.coa_switch_length import apply_after_accounts, apply_length_to_plan


# account types ERPNext does not let change once the account has ledger entries
PROTECTED_ACCOUNT_TYPES = ("Receivable", "Payable", "Stock")
# write limit for the one transaction of a switch; see `execute_switch`
SWITCH_MAX_WRITES = 20_000_000
# a failed run was rolled back completely, so the mapping can be changed and run again
EDITABLE_STATUSES = ("Draft", "Failed")
OPEN_STATUSES = ("Draft", "Queued", "Running", "Failed")

ACTION_MAP = "Map to Target"
ACTION_KEEP = "Keep"
ACTION_REMOVE = "Remove"

PROPOSAL_SHIPPED = "Shipped mapping"
PROPOSAL_NUMBER = "Same number"
PROPOSAL_NAME = "Similar name"
PROPOSAL_UNUSED = "Unused account"
PROPOSAL_PARTY = "Personenkonto"
PROPOSAL_MANUAL = "Manual"

# Wizard steps that hold rows (GitLab #94). Every row is in exactly one: a row with a warning in
# "warnings", any other row with ledger entries in "bookings", the rest in "unused". The form
# script (`row_step` in chart_of_accounts_switch.js) uses the same rule.
STEP_BOOKINGS = "bookings"
STEP_WARNINGS = "warnings"
STEP_UNUSED = "unused"
ROW_STEPS = (STEP_BOOKINGS, STEP_WARNINGS, STEP_UNUSED)
# a warning row is confirmed one by one: confirming it is acknowledging the warning
BULK_STEPS = (STEP_BOOKINGS, STEP_UNUSED)
# blocker of an unused account set to Remove that some record still links to; the fix is Keep
BLOCKER_IN_USE = "in_use"

SIMILAR_NAME_CUTOFF = 0.9
# a target with the same number is only proposed when its name agrees at least this much
SAME_NUMBER_CUTOFF = 0.5
# abbreviations ERPNext's SKR charts use, expanded before names are compared
ABBREVIATIONS = {
	"vg": "vermögensgegenstände",
	"verb": "verbindlichkeiten",
	"anz": "anzahlungen",
	"f": "für",
	"gg": "gegenüber",
	"b": "bis",
	"j": "jahr",
	"ust": "umsatzsteuer",
	"vst": "vorsteuer",
	"innergem": "innergemeinschaftlich",
	"untern": "unternehmen",
	"aufw": "aufwendungen",
	"rückst": "rückstellungen",
	"abschr": "abschreibungen",
}
MAPPINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chart_of_accounts", "mappings")


# ---------------------------------------------------------------------------
# Target chart
# ---------------------------------------------------------------------------


def get_target_accounts(chart_name):
	"""Return the ledger accounts of a chart template as ``{account_number: dict}``.

	Each dict has number, name, root_type, account_type, tax_rate and ``groups`` (the group names
	from the root down to the account's parent), in template order. Accounts without a number are
	left out: the switch maps by number.
	"""
	return dict(_get_target_accounts(chart_name))


@lru_cache(maxsize=8)
def _get_target_accounts(chart_name):
	tree = get_chart(chart_name)
	if not tree:
		frappe.throw(_("Chart of accounts template {0} not found.").format(frappe.bold(chart_name)))

	from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import (
		get_chart_metadata_fields,
	)

	meta_fields = set(get_chart_metadata_fields())
	accounts = []

	def walk(node, groups, root_type):
		for name, child in node.items():
			if name in meta_fields or not isinstance(child, dict):
				continue
			child_root_type = child.get("root_type") or root_type
			children = [k for k, v in child.items() if k not in meta_fields and isinstance(v, dict)]
			if children or cint(child.get("is_group")):
				walk(child, [*groups, name], child_root_type)
			elif child.get("account_number"):
				number = str(child["account_number"]).strip()
				accounts.append(
					(
						number,
						{
							"number": number,
							"name": name.strip(),
							"root_type": child_root_type,
							"account_type": child.get("account_type") or "",
							"tax_rate": child.get("tax_rate"),
							"groups": tuple(groups),
						},
					)
				)

	walk(tree, [], None)
	return tuple(accounts)


def get_target_groups(chart_name):
	"""Return the group accounts of a chart template in tree order (parents first).

	``{group name: {"parent": parent group name or None, "root_type", "account_type"}}``
	"""
	return dict(_get_target_groups(chart_name))


@lru_cache(maxsize=8)
def _get_target_groups(chart_name):
	from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import (
		get_chart_metadata_fields,
	)

	tree = get_chart(chart_name)
	if not tree:
		frappe.throw(_("Chart of accounts template {0} not found.").format(frappe.bold(chart_name)))
	meta_fields = set(get_chart_metadata_fields())
	groups = []

	def walk(node, parent, root_type):
		for name, child in node.items():
			if name in meta_fields or not isinstance(child, dict):
				continue
			child_root_type = child.get("root_type") or root_type
			children = [k for k, v in child.items() if k not in meta_fields and isinstance(v, dict)]
			if children or cint(child.get("is_group")):
				groups.append(
					(
						name,
						{
							"parent": parent,
							"root_type": child_root_type,
							"account_type": child.get("account_type") or "",
						},
					)
				)
				walk(child, name, child_root_type)

	walk(tree, None, None)
	return tuple(groups)


def target_label(target):
	return f"{target['number']} - {target['name']}"


def parse_target_number(value):
	"""'4400 - Erlöse 19 % USt' -> '4400'; a bare number is accepted too."""
	value = (value or "").strip()
	match = re.match(r"^(\w+)(\s+-\s+.*)?$", value)
	return match.group(1) if match else value


# ---------------------------------------------------------------------------
# Source accounts and proposals
# ---------------------------------------------------------------------------


def get_source_accounts(company):
	"""Ledger accounts of the company with their count of ledger entries and balance."""
	accounts = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 0},
		fields=[
			"name",
			"account_number",
			"account_name",
			"root_type",
			"account_type",
			"account_currency",
			"parent_account",
		],
		order_by="account_number, name",
	)
	totals = {
		row.account: row
		for row in frappe.db.sql(
			"""select account, count(*) as entries, sum(debit) - sum(credit) as balance
			from `tabGL Entry` where company = %s and is_cancelled = 0 group by account""",
			company,
			as_dict=True,
		)
	}
	for account in accounts:
		total = totals.get(account.name)
		account.gl_entries = cint(total.entries) if total else 0
		account.balance = flt(total.balance) if total else 0.0
	return accounts


def load_shipped_mapping(source_chart, target_chart):
	"""Return ``{source number: target number}`` shipped with the app for this pair of charts, or {}.

	Mapping files live in ``chart_of_accounts/mappings`` as JSON with ``source_chart``,
	``target_chart`` and ``accounts`` (``{source number: target number}``).
	"""
	if not (source_chart and target_chart and os.path.isdir(MAPPINGS_PATH)):
		return {}
	for fname in sorted(os.listdir(MAPPINGS_PATH)):
		if not fname.endswith(".json"):
			continue
		with open(os.path.join(MAPPINGS_PATH, fname), encoding="utf-8") as f:
			content = json.load(f)
		if content.get("source_chart") == source_chart and content.get("target_chart") == target_chart:
			return {str(k): str(v) for k, v in content.get("accounts", {}).items()}
	return {}


def _normalize(name):
	words = re.sub(r"[^a-z0-9äöüß%]+", " ", (name or "").lower()).split()
	return " ".join(ABBREVIATIONS.get(word, word) for word in words)


def name_similarity(a, b):
	return difflib.SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


class Proposer:
	"""Proposes a target account per source account; see `propose`."""

	def __init__(self, targets, shipped=None, source_numbers=None):
		self.targets = targets
		self.shipped = shipped or {}
		# numbers of the source chart template; only used together with a shipped mapping
		self.source_numbers = set(source_numbers or ())
		self.by_root_type = {}
		self.by_name = {}
		for target in targets.values():
			self.by_root_type.setdefault(target["root_type"], []).append(target)
			self.by_name.setdefault((target["root_type"], _normalize(target["name"])), target)
		self.max_number_length = max((len(n) for n in targets), default=0)
		self.names_by_root_type = {
			root_type: [_normalize(t["name"]) for t in items]
			for root_type, items in self.by_root_type.items()
		}

	def propose(self, account):
		"""Return ``(action, target number, proposal)`` or ``("", "", "")`` when a person has to decide.

		Order: the mapping shipped for this pair of charts; the same account number, if the names
		agree too (charts reuse numbers for other things, e.g. tax accounts); a similar name with the
		same root type; Keep for accounts with longer numbers than the target chart has
		(Personenkonten); Remove for unused accounts.
		"""
		number = (account.account_number or "").strip()
		target = self.targets.get(self.shipped.get(number, ""))
		if target and target["root_type"] == account.root_type:
			return ACTION_MAP, target["number"], PROPOSAL_SHIPPED
		if self.shipped and number in self.source_numbers:
			# The shipped mapping was reviewed for this pair of charts; an account of the source chart
			# it leaves out is left out on purpose (for example a tax account whose number means
			# something else in the target chart). No guessing by number or name then.
			return ("", "", "") if account.gl_entries else (ACTION_REMOVE, "", PROPOSAL_UNUSED)

		target = self.targets.get(number)
		if (
			target
			and target["root_type"] == account.root_type
			and name_similarity(account.account_name, target["name"]) >= SAME_NUMBER_CUTOFF
		):
			return ACTION_MAP, target["number"], PROPOSAL_NUMBER

		name = _normalize(account.account_name)
		target = self.by_name.get((account.root_type, name))
		if not target and name:
			close = difflib.get_close_matches(
				name, self.names_by_root_type.get(account.root_type, []), n=1, cutoff=SIMILAR_NAME_CUTOFF
			)
			if close:
				target = self.by_name.get((account.root_type, close[0]))
		if target:
			return ACTION_MAP, target["number"], PROPOSAL_NAME

		if number.isdigit() and len(number) > self.max_number_length:
			return ACTION_KEEP, "", PROPOSAL_PARTY

		if not account.gl_entries:
			return ACTION_REMOVE, "", PROPOSAL_UNUSED
		return "", "", ""


def build_rows(doc):
	"""(Re)load the source accounts into ``doc.accounts``.

	Decisions on rows whose account still exists are kept; new accounts get a proposal. Rows of
	accounts that no longer exist are dropped.
	"""
	targets = get_target_accounts(doc.target_chart)
	shipped = load_shipped_mapping(doc.source_chart, doc.target_chart)
	source_numbers = get_target_accounts(doc.source_chart).keys() if shipped else ()
	proposer = Proposer(targets, shipped, source_numbers)
	existing = {row.account: row for row in doc.get("accounts", [])}

	rows = []
	for account in get_source_accounts(doc.company):
		row = existing.get(account.name)
		values = {
			"account": account.name,
			"account_number": account.account_number,
			"account_name": account.account_name,
			"root_type": account.root_type,
			"account_type": account.account_type,
			"account_currency": account.account_currency,
			"gl_entries": account.gl_entries,
			"balance": account.balance,
		}
		if row and (row.action or row.target_account):
			values.update(
				action=row.action,
				target_account=row.target_account,
				proposal=row.proposal,
				confirmed=row.confirmed,
			)
		else:
			action, target_number, proposal = proposer.propose(account)
			values.update(
				action=action,
				target_account=target_label(targets[target_number]) if target_number else "",
				proposal=proposal,
				confirmed=0,
			)
		rows.append(values)

	doc.set("accounts", [])
	for values in rows:
		doc.append("accounts", values)


def validate_rows(doc):
	"""Resolve and check every row; raise on rules ERPNext would refuse, warn on the rest."""
	targets = get_target_accounts(doc.target_chart)
	errors = []
	for row in doc.accounts:
		row.warning = ""
		row.target_number = ""
		row.target_account_type = ""

		if row.action == ACTION_MAP:
			target = targets.get(parse_target_number(row.target_account))
			if not target:
				errors.append(
					_("Row {0}: {1} is not an account of {2}.").format(
						row.idx, frappe.bold(row.target_account or _("(empty)")), doc.target_chart
					)
				)
				continue
			if target["root_type"] != row.root_type:
				errors.append(
					_(
						"Row {0}: {1} is {2}, the target {3} is {4}. Only accounts of the same root type can be merged."
					).format(
						row.idx,
						frappe.bold(row.account),
						_(row.root_type),
						frappe.bold(target_label(target)),
						_(target["root_type"]),
					)
				)
				continue
			row.target_account = target_label(target)
			row.target_number = target["number"]
			row.target_account_type = target["account_type"]
		elif row.action == ACTION_REMOVE:
			if row.gl_entries:
				errors.append(
					_("Row {0}: {1} has ledger entries and cannot be removed.").format(
						row.idx, frappe.bold(row.account)
					)
				)
			row.target_account = ""
		elif row.action == ACTION_KEEP:
			row.target_account = ""
		else:
			row.target_account = ""
			row.confirmed = 0

		# stored in English, so the same warning has the same text for every user (the Warnings
		# step groups rows by it); `translated_warnings` gives the text in the reader's language
		row.warning = "\n".join(row_warnings(row, targets, _=_as_is))

	if errors:
		frappe.throw("<br>".join(errors[:20]), title=_("Mapping cannot be saved"))


def _as_is(message, context=None):
	"""Marks nothing and translates nothing: the warnings are stored in English."""
	return message


# Translation context of the account type names in the warnings. ERPNext's own German for the
# Account Type options is written for a select box and reads oddly in a sentence ("Zahlbar",
# "Abschliessen"). With "Accounting Terms for Account Types" on DATEV Settings, the warnings ask
# for the name with this context, which the app translates in accounting terms (Kreditoren,
# Rundungsdifferenzen); without it they use ERPNext's names. ERPNext's forms are never affected.
ACCOUNT_TYPE_CONTEXT = "Account Type"


def account_type_label(account_type, _=_, accounting_terms=False):
	"""An account type's name for a warning; "none" for an account without type."""
	if accounting_terms:
		return _(account_type or "none", context=ACCOUNT_TYPE_CONTEXT)
	return _(account_type or "none")


def uses_accounting_terms(company):
	"""Whether DATEV Settings of the company asks for the accounting terms of account types."""
	return bool(company and frappe.db.get_value("DATEV Settings", company, "accounting_account_type_names"))


def row_warnings(row, targets, _=_, accounting_terms=False):
	"""The warnings of a row after `validate_rows` resolved its target; plain text, no HTML.

	``_`` is the translation function: `_as_is` for the stored English text, Frappe's ``_`` for the
	reader's language. Named ``_`` so the messages stay marked for translation.
	``accounting_terms``: name account types as `account_type_label` does with that setting.
	"""
	warnings = []
	target = targets.get(row.target_number) if row.action == ACTION_MAP else None
	if target and (row.account_type or "") != target["account_type"]:
		if row.gl_entries and row.account_type in PROTECTED_ACCOUNT_TYPES:
			warnings.append(
				_(
					"Keeps account type {0}: ERPNext does not change it on accounts with ledger entries."
				).format(account_type_label(row.account_type, _, accounting_terms))
			)
		else:
			warnings.append(
				_("Account type changes from {0} to {1}.").format(
					account_type_label(row.account_type, _, accounting_terms),
					account_type_label(target["account_type"], _, accounting_terms),
				)
			)
	elif row.action == ACTION_KEEP and row.account_number in targets:
		warnings.append(
			_("Number {0} is also used by {1} in the target chart.").format(
				row.account_number, target_label(targets[row.account_number])
			)
		)
	elif not row.action and row.account_number in targets:
		warnings.append(
			_("Number {0} means {1} in the target chart; check whether that is the same account.").format(
				row.account_number, target_label(targets[row.account_number])
			)
		)
	return warnings


def translated_warnings(doc):
	"""The rows' warnings in the reader's language, by row name; for the form (`onload`)."""
	if (frappe.local.lang or "en") == "en":
		return {}
	targets = get_target_accounts(doc.target_chart)
	accounting_terms = uses_accounting_terms(doc.company)
	return {
		row.name: "\n".join(row_warnings(row, targets, accounting_terms=accounting_terms))
		for row in doc.accounts
		if row.warning
	}


def row_step(row):
	"""The wizard step a row belongs to; see ``ROW_STEPS``."""
	if row.warning:
		return STEP_WARNINGS
	return STEP_BOOKINGS if row.gl_entries else STEP_UNUSED


def get_summary(doc):
	"""Counts for the overview at the top of the form."""
	rows = doc.accounts
	with_entries = [r for r in rows if r.gl_entries]
	open_rows = [r for r in rows if r.gl_entries and not (r.action and r.confirmed)]
	return {
		"accounts": len(rows),
		"with_entries": len(with_entries),
		"open": len(open_rows),
		"proposed": len(
			[r for r in rows if r.action and r.proposal and r.proposal != PROPOSAL_MANUAL and not r.confirmed]
		),
		"warnings": len([r for r in rows if r.warning]),
		"map": len([r for r in rows if r.action == ACTION_MAP]),
		"keep": len([r for r in rows if r.action == ACTION_KEEP]),
		"remove": len([r for r in rows if r.action == ACTION_REMOVE]),
	}


# ---------------------------------------------------------------------------
# Whitelisted methods
# ---------------------------------------------------------------------------


def _get_switch(name, ptype="write"):
	doc = frappe.get_doc("Chart of Accounts Switch", name)
	doc.check_permission(ptype)
	return doc


@frappe.whitelist()
def reload_accounts(name):
	"""Reload the company's ledger accounts; decisions already taken are kept."""
	doc = _get_switch(name)
	doc.check_editable()
	build_rows(doc)
	doc.save()
	return get_summary(doc)


@frappe.whitelist()
def accept_step(name, step):
	"""Confirm the decisions of one wizard step at once ("Accept all in this step").

	Only for Accounts with bookings and Unused accounts: those rows have no warning. A row with a
	warning is confirmed on its own, so nobody acknowledges a warning without reading it. Rows
	without an action stay open; they need a decision first.
	"""
	if step not in BULK_STEPS:
		frappe.throw(_("Rows with a warning are confirmed one by one."))
	doc = _get_switch(name)
	doc.check_editable()
	count = 0
	for row in doc.accounts:
		if row_step(row) == step and row.action and not row.confirmed:
			row.confirmed = 1
			count += 1
	if count:
		doc.save()
	return count


@frappe.whitelist()
def confirm_warning(name, warning):
	"""Confirm the open rows that carry exactly this warning and have a decision (Warnings step).

	The person reads the warning once and confirms every row it applies to, instead of ticking the
	same text row by row. Rows without an action stay open; they need a decision first.
	"""
	doc = _get_switch(name)
	doc.check_editable()
	count = 0
	for row in doc.accounts:
		if row.warning and row.warning == warning and row.action and not row.confirmed:
			row.confirmed = 1
			count += 1
	if count:
		doc.save()
	return count


@frappe.whitelist()
def keep_accounts_in_use(name):
	"""Fix the dry run's "is used elsewhere" blockers: those unused accounts are kept, not removed.

	ERPNext refuses to delete an account that a template, a default or another record links to, so
	Keep is the only decision that lets the switch run without touching those records. The rows are
	confirmed, because the person chose this fix in the Dry run step (GitLab #98).
	"""
	doc = _get_switch(name)
	doc.check_editable()
	accounts = {b["account"] for b in build_plan(doc)["blockers"] if b["kind"] == BLOCKER_IN_USE}
	count = 0
	for row in doc.accounts:
		if row.account in accounts and row.action == ACTION_REMOVE and not row.gl_entries:
			row.update({"action": ACTION_KEEP, "proposal": PROPOSAL_MANUAL, "confirmed": 1})
			count += 1
	if count:
		doc.save()
	return count


@frappe.whitelist()
def get_target_account_labels(switch, txt=None, root_type=None):
	"""Autocomplete for the target account: accounts of the target chart with the row's root type.

	Called by the Autocomplete field in the grid with the typed text; returns at most 30 labels
	("4400 - Erlöse 19 % USt").
	"""
	doc = _get_switch(switch, "read")
	txt = (txt or "").lower().strip()
	results = []
	for target in get_target_accounts(doc.target_chart).values():
		if root_type and target["root_type"] != root_type:
			continue
		label = target_label(target)
		if txt and txt not in label.lower():
			continue
		results.append(label)
		if len(results) >= 30:
			break
	return results


EXPORT_COLUMNS = [
	("account", "Account"),
	("account_number", "Number"),
	("account_name", "Account Name"),
	("root_type", "Root Type"),
	("account_type", "Account Type"),
	("gl_entries", "Ledger Entries"),
	("balance", "Balance"),
	("action", "Action"),
	("target_account", "Target Account"),
	("confirmed", "Confirmed"),
	("proposal", "Proposal"),
	("warning", "Warning"),
]
IMPORT_COLUMNS = ("action", "target_account", "confirmed")


@frappe.whitelist()
def export_mapping(name):
	"""Download the mapping as an Excel file, for example for the Steuerberater."""
	from frappe.utils.xlsxutils import make_xlsx

	doc = _get_switch(name, "read")
	targets = get_target_accounts(doc.target_chart)
	accounting_terms = uses_accounting_terms(doc.company)
	data = [[_(label) for _fieldname, label in EXPORT_COLUMNS]]
	for row in doc.accounts:
		# the columns are written in the reader's language; Action is read back by `import_mapping`,
		# which accepts it translated as well as in English
		values = {
			"root_type": _(row.root_type) if row.root_type else "",
			"account_type": account_type_label(row.account_type, _, accounting_terms)
			if row.account_type
			else "",
			"action": _(row.action) if row.action else "",
			"proposal": _(row.proposal) if row.proposal else "",
			"warning": "\n".join(row_warnings(row, targets, accounting_terms=accounting_terms))
			if row.warning
			else "",
		}
		data.append([values.get(fieldname, row.get(fieldname)) for fieldname, _label in EXPORT_COLUMNS])
	xlsx = make_xlsx(data, _("Mapping"))
	frappe.response["filename"] = f"{frappe.scrub(doc.name)}.xlsx"
	frappe.response["filecontent"] = xlsx.getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist()
def import_mapping(name, file_url):
	"""Take Action, Target Account and Confirmed from an exported (and edited) Excel file.

	Rows are matched by the Account column; other columns are ignored. Returns the number of
	changed rows. The usual checks run on save, so an invalid target stops the import.
	"""
	from frappe.utils.xlsxutils import read_xlsx_file_from_attached_file

	doc = _get_switch(name)
	doc.check_editable()
	file = frappe.get_doc("File", {"file_url": file_url})
	file.check_permission("read")
	rows = read_xlsx_file_from_attached_file(fcontent=file.get_content())
	if not rows:
		frappe.throw(_("The file is empty."))

	header = [str(cell or "").strip() for cell in rows[0]]
	labels = {_(label): fieldname for fieldname, label in EXPORT_COLUMNS}
	labels.update({label: fieldname for fieldname, label in EXPORT_COLUMNS})
	columns = {labels[h]: i for i, h in enumerate(header) if h in labels}
	if "account" not in columns:
		frappe.throw(_("The file has no {0} column.").format(frappe.bold(_("Account"))))

	# Action as exported: in English, the importing user's language or the system language (a file
	# exported by a colleague with another language)
	languages = {frappe.local.lang, frappe.db.get_default("lang")} - {None, "en"}
	actions = {action: action for action in (ACTION_MAP, ACTION_KEEP, ACTION_REMOVE)}
	for lang in languages:
		actions.update({_(action, lang=lang): action for action in (ACTION_MAP, ACTION_KEEP, ACTION_REMOVE)})
	by_account = {row.account: row for row in doc.accounts}
	changed = 0
	for values in rows[1:]:
		row = by_account.get(str(values[columns["account"]] or "").strip())
		if not row:
			continue
		new = {}
		for fieldname in IMPORT_COLUMNS:
			if fieldname in columns:
				value = values[columns[fieldname]]
				new[fieldname] = cint(value) if fieldname == "confirmed" else str(value or "").strip()
		if new.get("action") in actions:
			new["action"] = actions[new["action"]]
		if any(str(row.get(k) or "") != str(v or "") for k, v in new.items()):
			row.update(new)
			if "action" in new or "target_account" in new:
				row.proposal = PROPOSAL_MANUAL
			changed += 1
	doc.save()
	return changed


# ---------------------------------------------------------------------------
# Plan (dry run), GitLab #89
# ---------------------------------------------------------------------------


def build_plan(doc):
	"""Work out what the switch will do, without changing anything.

	Returns a dict with:
	- ``blockers``: reasons the switch cannot run; each ``{"account", "message"}``.
	- ``warnings``: points to check that do not stop the run.
	- ``groups``: target group accounts that will be created.
	- ``renumber``: one source account per target; it becomes the target account (number, name,
	  group, account type). ``temporary`` marks accounts whose new number is still taken by another
	  account at that moment; they get a temporary number first.
	- ``merge``: further source accounts merged into a target.
	- ``create``: target accounts no source maps to; they are created empty.
	- ``keep`` / ``remove``: accounts kept as they are / deleted.
	- ``replace``: mapped accounts without ledger entries that nothing links to; they are deleted
	  and their target account is created fresh (cheaper than renaming, same result).
	- ``totals``: balance per root type before and after, and the expected balance per resulting
	  account (``by_account``, keyed by target number or kept account name). The run compares
	  against these.

	The same plan is what the run executes (GitLab #90), so the dry run shows exactly that.
	"""
	from erpnext.accounts.doctype.account.account import get_account_autoname

	targets = get_target_accounts(doc.target_chart)
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	plan = {
		"blockers": [],
		"warnings": [],
		"groups": [],
		"renumber": [],
		"merge": [],
		"create": [],
		"keep": [],
		"remove": [],
		"replace": [],
		"totals": {"before": {}, "after": {}, "by_account": {}},
	}

	def block(account, message, kind=""):
		# ``kind`` names blockers the wizard offers a fix for (GitLab #98)
		plan["blockers"].append({"account": account, "message": message, "kind": kind})

	_check_company(doc, block)

	sources_by_target = {}
	for row in doc.accounts:
		root_totals = plan["totals"]["before"]
		root_totals[row.root_type] = flt(root_totals.get(row.root_type)) + flt(row.balance)

		if row.gl_entries and not (row.action and row.confirmed):
			block(row.account, _("Has ledger entries but no confirmed decision."))
			continue
		if row.warning and not (row.action and row.confirmed):
			# the Warnings step of the wizard: every warning is acknowledged by confirming its row
			block(row.account, _("Has a warning; check it and confirm the row."))
			continue
		if row.action == ACTION_MAP:
			target = targets.get(parse_target_number(row.target_account))
			if not target or target["root_type"] != row.root_type:
				block(
					row.account,
					_("Target {0} is not valid; save the mapping again.").format(row.target_account),
				)
				continue
			sources_by_target.setdefault(target["number"], []).append(row)
		elif row.action == ACTION_KEEP:
			plan["keep"].append(row.account)
			plan["totals"]["by_account"][row.account] = flt(row.balance)
			if row.account_number and row.account_number in targets:
				block(
					row.account,
					_(
						"Is kept, but its number {0} is needed for {1}. Map it, or change its number first."
					).format(row.account_number, target_label(targets[row.account_number])),
				)
		elif row.action == ACTION_REMOVE:
			if row.gl_entries:
				block(row.account, _("Has ledger entries and cannot be removed."))
				continue
			plan["remove"].append(row.account)
		elif not row.gl_entries:
			plan["warnings"].append(
				{"account": row.account, "message": _("No decision; the account stays as it is.")}
			)
			plan["keep"].append(row.account)
			plan["totals"]["by_account"][row.account] = flt(row.balance)
			if row.account_number and row.account_number in targets:
				block(
					row.account,
					_("Stays as it is, but its number {0} is needed for {1}. Map or remove it.").format(
						row.account_number, target_label(targets[row.account_number])
					),
				)

	# Unused accounts no record links to carry nothing worth moving: instead of renaming them
	# (one update per linking field each), they are removed and the target account is created
	# fresh. Removed accounts must not be linked anywhere.
	unused = [row.account for rows in sources_by_target.values() for row in rows if not row.gl_entries]
	referenced = get_referenced_accounts(unused + plan["remove"])
	for account in plan["remove"]:
		if account in referenced:
			block(
				account,
				_(
					"Is used elsewhere (for example in a template or a default) and cannot be removed. Map or keep it instead."
				),
				kind=BLOCKER_IN_USE,
			)
	for number, rows in list(sources_by_target.items()):
		kept = [row for row in rows if row.gl_entries or row.account in referenced]
		for row in rows:
			if row not in kept:
				plan["replace"].append(row.account)
		if kept:
			sources_by_target[number] = kept
		else:
			del sources_by_target[number]

	# one source per target becomes the target account, the others are merged into it
	for number, target in targets.items():
		sources = sources_by_target.get(number)
		if not sources:
			plan["create"].append(number)
			plan["totals"]["by_account"][number] = 0.0
			continue
		main = _pick_main_source(sources, number)
		currencies = {row.account_currency or company_currency for row in sources}
		if len(currencies) > 1:
			block(
				main.account,
				_("Accounts of different currencies ({0}) cannot be merged into {1}.").format(
					", ".join(sorted(currencies)), target_label(target)
				),
			)
		protected = {
			row.account_type
			for row in sources
			if row.account_type in PROTECTED_ACCOUNT_TYPES and row.gl_entries
		}
		if len(protected) > 1 or (protected and len({row.account_type or "" for row in sources}) > 1):
			block(
				main.account,
				_(
					"Accounts of type {0} with ledger entries can only be merged with accounts of the same type ({1})."
				).format(", ".join(sorted(protected)), target_label(target)),
			)
		account_type = target["account_type"]
		if main.account_type in PROTECTED_ACCOUNT_TYPES and main.gl_entries:
			account_type = main.account_type
		plan["renumber"].append(
			{
				"account": main.account,
				"number": number,
				"name": target["name"],
				"new_docname": get_account_autoname(number, target["name"], doc.company),
				"groups": list(target["groups"]),
				"account_type": account_type,
				"tax_rate": target["tax_rate"],
				"temporary": 0,
			}
		)
		for row in sources:
			if row is not main:
				plan["merge"].append({"account": row.account, "number": number})
		plan["totals"]["by_account"][number] = sum(flt(row.balance) for row in sources)

	plan["groups"] = _groups_to_create(doc.company, targets, block)
	# a new account number length gives every account and Personenkonto its new number (GitLab #99)
	apply_length_to_plan(doc, plan, block)
	_mark_temporary_numbers(doc.company, plan)

	after = plan["totals"]["after"]
	for row in doc.accounts:
		if row.action in (ACTION_MAP, ACTION_KEEP) or (not row.action and not row.gl_entries):
			after[row.root_type] = flt(after.get(row.root_type)) + flt(row.balance)

	plan["counts"] = {
		key: len(plan[key])
		for key in (
			"blockers",
			"warnings",
			"groups",
			"renumber",
			"merge",
			"create",
			"keep",
			"remove",
			"replace",
			"rekey",
			"party_numbers",
		)
	}
	plan["counts"]["temporary"] = len([r for r in plan["renumber"] + plan["rekey"] if r["temporary"]])
	plan["counts"]["numbers"] = len(plan["numbers"])
	return plan


def _check_company(doc, block):
	"""ERPNext renames accounts of child companies along with the parent; the switch does not."""
	from frappe.utils.nestedset import get_ancestors_of, get_descendants_of

	if get_ancestors_of("Company", doc.company) or get_descendants_of("Company", doc.company):
		block(
			doc.company,
			_("Companies in a group (parent or child companies) cannot be switched with this tool."),
		)
	if doc.status == "Completed":
		block(doc.name, _("The switch is {0}.").format(_(doc.status)))


def get_referenced_accounts(accounts):
	"""Return the accounts of ``accounts`` that some record links to (besides the switch itself).

	One query per field that links to Account (the same list ``frappe.rename_doc`` updates), plus
	Dynamic Links, so checking hundreds of accounts costs a few hundred queries, not one link
	check per account. Ledger entries count as links too.
	"""
	from frappe.model.rename_doc import get_link_fields

	accounts = list(accounts)
	if not accounts:
		return set()
	ignored = {
		"Chart of Accounts Switch",
		"Chart of Accounts Switch Account",
		*frappe.get_hooks("ignore_links_on_delete"),
	}
	referenced = set()
	for field in get_link_fields("Account"):
		if field["parent"] in ignored:
			continue
		if field.get("issingle"):
			rows = frappe.db.sql(
				"select value from `tabSingles` where doctype = %s and field = %s and value in %s",
				(field["parent"], field["fieldname"], tuple(accounts)),
			)
		else:
			rows = frappe.db.sql(
				f"select distinct `{field['fieldname']}` from `tab{field['parent']}` where `{field['fieldname']}` in %s",
				(tuple(accounts),),
			)
		referenced.update(row[0] for row in rows)
	referenced.update(
		frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Account", "link_name": ["in", accounts]},
			pluck="link_name",
		)
	)
	return referenced


def _pick_main_source(sources, number):
	"""The source that becomes the target: one that already has the number, else the busiest."""
	for row in sources:
		if (row.account_number or "") == number:
			return row
	return sorted(sources, key=lambda row: (-cint(row.gl_entries), row.idx))[0]


def _groups_to_create(company, targets, block):
	"""Target groups that do not exist yet as groups of the company, in tree order.

	ERPNext names a group "<name> - <abbr>" and a ledger "<number> - <name> - <abbr>", so a group
	only clashes with an existing account of exactly that document name.
	"""
	from erpnext.accounts.doctype.account.account import get_account_autoname

	existing = {
		row.name: row
		for row in frappe.get_all(
			"Account", filters={"company": company}, fields=["name", "is_group", "root_type"]
		)
	}
	groups = []
	seen = set()
	for target in targets.values():
		for depth, name in enumerate(target["groups"]):
			if name in seen:
				continue
			seen.add(name)
			docname = get_account_autoname(None, name, company)
			current = existing.get(docname)
			if not current:
				groups.append(name)
			elif not current.is_group:
				block(
					current.name,
					_(
						"The target chart needs a group named {0}, but this ledger account has that name."
					).format(frappe.bold(name)),
				)
			elif depth == 0 and current.root_type != target["root_type"]:
				block(
					current.name,
					_("The target chart has a group {0} of root type {1}; the existing group is {2}.").format(
						frappe.bold(name), _(target["root_type"]), _(current.root_type)
					),
				)
	return groups


def _mark_temporary_numbers(company, plan):
	"""Flag renumberings whose new number is held by an account that only changes later.

	Account numbers are unique per company. When source A gets number 4400 while source B still has
	4400 (and moves on to another number), A first gets a temporary number; the run gives it the
	final number once B has moved. Kept accounts that only get a new length (``rekey``, GitLab #99)
	take part the same way: 1234 becoming 12340 waits while the Personenkonto 12340 still has it.
	"""
	current_number = {
		row.name: (row.account_number or "")
		for row in frappe.get_all("Account", filters={"company": company}, fields=["name", "account_number"])
	}
	renamed = plan["renumber"] + plan.get("rekey", [])
	moving = {r["account"] for r in renamed} | {m["account"] for m in plan["merge"]} | set(plan["remove"])
	holder = {number: name for name, number in current_number.items() if number}
	for item in renamed:
		owner = holder.get(item["number"])
		if owner and owner != item["account"] and owner in moving:
			item["temporary"] = 1


@frappe.whitelist()
def dry_run(name):
	"""Return the plan for the current mapping (see `build_plan`); nothing is changed."""
	doc = _get_switch(name, "read")
	plan = build_plan(doc)
	plan["blockers"] = plan["blockers"][:200]
	return plan


# ---------------------------------------------------------------------------
# Run, GitLab #90
# ---------------------------------------------------------------------------


@frappe.whitelist()
def run_switch(name, backup_confirmed=0):
	"""Start the switch as a background job after the last checks.

	The person confirms that a backup of the site exists: the switch renumbers, merges and deletes
	accounts, and the only way back is the backup.
	"""
	from erpnext.accounts.doctype.account.account import _ensure_idle_system

	doc = _get_switch(name)
	doc.check_editable()
	if not cint(backup_confirmed):
		frappe.throw(_("Please confirm that a backup of the site was made."))
	plan = build_plan(doc)
	if plan["blockers"]:
		frappe.throw(
			_("The dry run still shows {0} blockers.").format(len(plan["blockers"])),
			title=_("Switch cannot run"),
		)
	_ensure_idle_system()  # ERPNext's own rule for renaming accounts: no ledger entries in the last 5 minutes

	doc.db_set({"status": "Queued", "log": ""})
	frappe.enqueue(
		"datev.datev.coa_switch.execute_switch_job",
		queue="long",
		timeout=3 * 60 * 60,
		job_id=f"coa-switch-{doc.name}",
		deduplicate=True,
		name=doc.name,
		enqueue_after_commit=True,
	)
	return "Queued"


def execute_switch_job(name):
	"""Background job: run the switch in one transaction; on any error nothing is changed."""
	doc = frappe.get_doc("Chart of Accounts Switch", name)
	doc.db_set("status", "Running")
	frappe.db.commit()
	try:
		log = execute_switch(doc)
	except Exception:
		frappe.db.rollback()
		error = frappe.get_traceback()
		doc.reload()
		doc.db_set(
			{
				"status": "Failed",
				"log": _("The switch was rolled back; nothing was changed.") + "\n\n" + error,
			}
		)
		frappe.db.commit()
		frappe.log_error(title=f"Chart of Accounts Switch {name} failed")
		return
	doc.db_set(
		{
			"status": "Completed",
			"log": "\n".join(log),
			"completed_on": frappe.utils.now_datetime(),
			"completed_by": frappe.session.user,
		}
	)
	frappe.db.commit()


def execute_switch(doc):
	"""Execute the plan of `build_plan`. Raises on any problem; the caller rolls back.

	Order matters because account numbers are unique per company:
	1. create the target groups (an existing group of the same name is reused and moved);
	2. delete the unused accounts that are removed;
	3. give accounts a temporary number where their new number is still held by an account that
	   moves later;
	4. renumber and rename the other accounts;
	5. merge further sources into their target account;
	6. give the temporarily numbered accounts their final number;
	7. move every renumbered account into its group and set its account type;
	8. create the target accounts no source maps to;
	9. delete old groups that are empty now;
	10. check the balances, and remember the new chart on the Company.

	Renumbering and merging are ERPNext's own operations (see `rename_account`, `merge_into`), so
	every ledger entry and every link moves with the account.
	"""
	plan = build_plan(doc)
	if plan["blockers"]:
		frappe.throw(_("The dry run shows blockers; the switch did not run."))

	# The switch must be all or nothing. If any code called during the run commits, stop and roll
	# back instead of leaving half a chart behind.
	#
	# Frappe counts the writes of a transaction. Above the limit it either refuses the next write
	# or, inside `rebuild_tree` (which ERPNext runs after every merge), commits on its own. Every
	# rename updates each field that links to Account, so a large switch passes the default limit;
	# it is raised for the run and the guard below turns any commit into a rollback.
	frappe.local.flags.coa_switch_running = True
	frappe.db.before_commit.add(_refuse_commit_during_switch)
	max_writes = frappe.db.MAX_WRITES_PER_TRANSACTION
	frappe.db.MAX_WRITES_PER_TRANSACTION = max(max_writes, SWITCH_MAX_WRITES)
	# Like ERPNext's own chart import (`create_charts`): do not update the account tree on every
	# insert and move (each update touches every account of the site), rebuild it once at the end.
	frappe.local.flags.ignore_update_nsm = True
	try:
		return _execute_plan(doc, plan)
	finally:
		frappe.local.flags.coa_switch_running = False
		frappe.local.flags.ignore_update_nsm = False
		frappe.db.MAX_WRITES_PER_TRANSACTION = max_writes


def _refuse_commit_during_switch():
	if frappe.local.flags.coa_switch_running:
		frappe.throw(
			_(
				"Something tried to commit while the chart of accounts was being switched; the switch is rolled back."
			)
		)


def _execute_plan(doc, plan):
	from frappe.utils.nestedset import rebuild_tree

	company = doc.company
	started = time.monotonic()
	log = []

	def step(message):
		log.append(f"[{time.monotonic() - started:7.1f} s] {message}")

	before = _balances_by_account(company)

	group_names = _create_groups(company, get_target_groups(doc.target_chart), step)

	for account in plan["remove"] + plan["replace"]:
		frappe.delete_doc("Account", account, ignore_permissions=False)
	step(
		_("{0} unused accounts removed, {1} unused accounts replaced by their target account.").format(
			len(plan["remove"]), len(plan["replace"])
		)
	)

	# accounts that only get a new length (GitLab #99) are renamed together with the renumbered
	# ones, so a number one of them gives up is free for the other
	renamed = plan["renumber"] + plan["rekey"]
	current = {}  # source account -> its document name right now
	for index, item in enumerate(renamed):
		if item["temporary"]:
			current[item["account"]] = rename_account(company, item["account"], f"TMP{index}", item["name"])
	for item in renamed:
		if not item["temporary"]:
			current[item["account"]] = rename_account(company, item["account"], item["number"], item["name"])
	step(
		_("{0} accounts renumbered, {1} of them via a temporary number.").format(
			len(plan["renumber"]), plan["counts"]["temporary"]
		)
	)
	if plan["rekey"]:
		step(_("{0} kept accounts got the new account number length.").format(len(plan["rekey"])))

	main_by_number = {item["number"]: item["account"] for item in plan["renumber"]}
	for merge in plan["merge"]:
		merge_into(merge["account"], current[main_by_number[merge["number"]]])
	step(_("{0} accounts merged.").format(len(plan["merge"])))

	for item in renamed:
		if item["temporary"]:
			current[item["account"]] = rename_account(
				company, current[item["account"]], item["number"], item["name"]
			)

	for item in plan["renumber"]:
		account = frappe.get_doc("Account", current[item["account"]])
		account.parent_account = group_names[item["groups"][-1]]
		account.account_type = item["account_type"]
		if item["tax_rate"] is not None:
			account.tax_rate = item["tax_rate"]
		account.save()
	step(_("{0} accounts moved into their target groups.").format(len(plan["renumber"])))

	targets = get_target_accounts(doc.target_chart)
	for number in plan["create"]:
		target = targets[number]
		frappe.get_doc(
			{
				"doctype": "Account",
				"company": company,
				"account_number": plan["target_numbers"].get(number, number),
				"account_name": target["name"],
				"parent_account": group_names[target["groups"][-1]],
				"account_type": target["account_type"],
				"tax_rate": target["tax_rate"],
				"is_group": 0,
			}
		).insert()
	step(_("{0} target accounts created.").format(len(plan["create"])))

	removed_groups = _remove_empty_groups(company, set(group_names.values()), step)
	step(_("{0} empty old groups removed.").format(removed_groups))
	rebuild_tree("Account")
	# the tree was not updated while accounts moved; the next save of an account compares
	# old_parent with parent_account, so both must agree now
	frappe.db.sql(
		"update `tabAccount` set old_parent = parent_account where company = %s and ifnull(old_parent, '') != ifnull(parent_account, '')",
		company,
	)
	step(_("Account tree rebuilt."))

	_check_balances(company, plan, before, step)
	apply_after_accounts(doc, plan, step)
	frappe.db.set_value("Company", company, "chart_of_accounts", doc.target_chart)
	step(_("Company {0} now uses {1}.").format(company, doc.target_chart))
	return log


def rename_account(company, name, number, account_name):
	"""Give an account a new number and name; return its new document name.

	The same steps as ERPNext's `update_account_number`, without its checks that do not apply here
	(the switch refuses groups of companies, and checks for an idle system once before it starts).
	"""
	from erpnext.accounts.doctype.account.account import get_account_autoname

	account = frappe.get_doc("Account", name)
	account.check_permission("write")
	account.validate_account_number(number)
	frappe.db.set_value("Account", name, {"account_number": number, "account_name": account_name})
	new_name = get_account_autoname(number, account_name, company)
	if new_name != name:
		frappe.rename_doc("Account", name, new_name, force=True, show_alert=False, rebuild_search=False)
	return new_name


def merge_into(old, new):
	"""Merge account ``old`` into ``new`` with ERPNext's rule: same group flag, root type, company
	and currency (`erpnext.accounts.doctype.account.account.merge_account`)."""
	fields = ["is_group", "root_type", "company", "account_currency"]
	old_values = frappe.db.get_value("Account", old, fields, as_dict=True)
	new_values = frappe.db.get_value("Account", new, fields, as_dict=True)
	if any(cstr(old_values[f]) != cstr(new_values[f]) for f in fields):
		frappe.throw(
			_("{0} cannot be merged into {1}: {2} must be the same.").format(old, new, ", ".join(fields))
		)
	frappe.get_doc("Account", old).check_permission("write")
	frappe.rename_doc("Account", old, new, merge=True, force=True, show_alert=False, rebuild_search=False)


def _create_groups(company, groups, log):
	"""Make sure every target group exists under its target parent; return name -> document name."""
	from erpnext.accounts.doctype.account.account import get_account_autoname

	docnames = {}
	created = 0
	for name, group in groups.items():
		docname = get_account_autoname(None, name, company)
		parent = docnames.get(group["parent"]) if group["parent"] else None
		if frappe.db.exists("Account", docname):
			account = frappe.get_doc("Account", docname)
			changed = False
			if parent and account.parent_account != parent:
				account.parent_account = parent
				changed = True
			if group["account_type"] and account.account_type != group["account_type"]:
				account.account_type = group["account_type"]
				changed = True
			if changed:
				account.save()
		else:
			values = {
				"doctype": "Account",
				"company": company,
				"account_name": name,
				"is_group": 1,
				"parent_account": parent,
				"account_type": group["account_type"],
			}
			if not parent:
				values.update(
					root_type=group["root_type"],
					report_type="Balance Sheet"
					if group["root_type"] in ("Asset", "Liability", "Equity")
					else "Profit and Loss",
				)
			account = frappe.get_doc(values)
			# a root has no parent; ERPNext's own chart import inserts roots the same way
			account.flags.ignore_mandatory = not parent
			account.insert()
			created += 1
		docnames[name] = docname
	log(_("{0} groups created, {1} existing groups reused.").format(created, len(docnames) - created))
	return docnames


def _remove_empty_groups(company, keep, log):
	"""Delete groups that are not part of the target chart and have no accounts left, bottom up."""
	removed = 0
	while True:
		empty = frappe.db.sql(
			"""select g.name from `tabAccount` g
			where g.company = %(company)s and g.is_group = 1 and g.name not in %(keep)s
			and not exists (select 1 from `tabAccount` c where c.parent_account = g.name)""",
			{"company": company, "keep": tuple(keep) or ("",)},
			pluck=True,
		)
		deleted_now = 0
		for name in empty:
			try:
				frappe.delete_doc("Account", name)
				deleted_now += 1
			except frappe.LinkExistsError:
				frappe.clear_last_message()
				log(_("Group {0} is empty but still used elsewhere; it stays.").format(name))
				keep = {*keep, name}
		removed += deleted_now
		if not deleted_now:
			return removed


def _balances_by_account(company):
	return {
		row.account: flt(row.balance)
		for row in frappe.db.sql(
			"""select account, sum(debit) - sum(credit) as balance from `tabGL Entry`
			where company = %s and is_cancelled = 0 group by account""",
			company,
			as_dict=True,
		)
	}


def _check_balances(company, plan, before, log):
	"""Every resulting account must hold exactly the balance the plan expects; else raise."""
	after = _balances_by_account(company)
	if abs(sum(before.values()) - sum(after.values())) > 0.005:
		frappe.throw(_("The total of all ledger entries changed; the switch was rolled back."))

	by_number = {
		row.account_number: row.name
		for row in frappe.get_all(
			"Account", filters={"company": company, "is_group": 0}, fields=["name", "account_number"]
		)
		if row.account_number
	}
	differences = []
	for key, expected in plan["totals"]["by_account"].items():
		account = by_number.get(key) if key in by_number and not frappe.db.exists("Account", key) else key
		actual = flt(after.get(account))
		if abs(actual - flt(expected)) > 0.005:
			differences.append(f"{account}: {expected} != {actual}")
	if differences:
		frappe.throw(
			_("Balances differ after the switch; it was rolled back:")
			+ "<br>"
			+ "<br>".join(differences[:20])
		)
	log(_("Balances checked: {0} accounts, all as expected.").format(len(plan["totals"]["by_account"])))


# ---------------------------------------------------------------------------
# After the switch, GitLab #91
# ---------------------------------------------------------------------------

# Company default account fields and the account type ERPNext uses to fill them on a new company
# (`Company.set_default_accounts`); fields without a type are only checked, not suggested.
DEFAULT_ACCOUNT_TYPES = {
	"default_receivable_account": "Receivable",
	"default_payable_account": "Payable",
	"default_cash_account": "Cash",
	"default_bank_account": "Bank",
	"default_income_account": "Income Account",
	"default_expense_account": "Cost of Goods Sold",
	"round_off_account": "Round Off",
	"accumulated_depreciation_account": "Accumulated Depreciation",
	"depreciation_expense_account": "Depreciation",
	"capital_work_in_progress_account": "Capital Work in Progress",
	"stock_received_but_not_billed": "Stock Received But Not Billed",
	"default_inventory_account": "Stock",
	"stock_adjustment_account": "Stock Adjustment",
}


@frappe.whitelist()
def get_default_accounts_check(name):
	"""Check the Company's default accounts after a completed switch.

	Renaming and merging carried every default along, so nothing points to a missing account. What
	can be left is a default on an account that was kept as it is (not part of the new chart), or an
	empty default. For those, the account of the new chart with the matching account type is
	suggested, the way ERPNext fills defaults on a new company.
	"""
	from erpnext.accounts.doctype.account.account import get_company_default_account_fields

	doc = _get_switch(name, "read")
	company = frappe.get_doc("Company", doc.company)
	targets = get_target_accounts(doc.target_chart)
	in_new_chart = set(
		frappe.get_all(
			"Account",
			filters={"company": doc.company, "is_group": 0, "account_number": ["in", list(targets)]},
			pluck="name",
		)
	)
	rows = []
	for fieldname, label in get_company_default_account_fields().items():
		current = company.get(fieldname)
		expected_type = DEFAULT_ACCOUNT_TYPES.get(fieldname)
		if (
			current
			and current in in_new_chart
			and expected_type
			and frappe.db.get_value("Account", current, "account_type") != expected_type
		):
			# for example ERPNext's SKR04 template makes 3250 the default receivable account
			status = "wrong_type"
		elif current and current in in_new_chart:
			status = "ok"
		elif current and frappe.db.exists("Account", current):
			status = "kept"
		elif current:
			status = "missing"
		else:
			status = "empty"
		suggestion = None
		if status != "ok" and DEFAULT_ACCOUNT_TYPES.get(fieldname):
			suggestion = frappe.db.get_value(
				"Account",
				{
					"company": doc.company,
					"is_group": 0,
					"account_type": DEFAULT_ACCOUNT_TYPES[fieldname],
					"name": ["in", list(in_new_chart) or [""]],
				},
				"name",
				order_by="account_number",
			)
		rows.append(
			{
				"fieldname": fieldname,
				"label": _(label),
				"current": current,
				"status": status,
				"suggestion": suggestion,
			}
		)
	return rows


@frappe.whitelist()
def apply_default_suggestions(name, fieldnames):
	"""Set the suggested default accounts for the given Company fields."""
	doc = _get_switch(name)
	frappe.get_doc("Company", doc.company).check_permission("write")
	fieldnames = set(frappe.parse_json(fieldnames) or [])
	changed = {
		row["fieldname"]: row["suggestion"]
		for row in get_default_accounts_check(name)
		if row["fieldname"] in fieldnames and row["suggestion"]
	}
	if changed:
		company = frappe.get_doc("Company", doc.company)
		company.update(changed)
		company.save()
	return len(changed)
