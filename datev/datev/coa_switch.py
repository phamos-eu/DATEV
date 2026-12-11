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
from functools import lru_cache

import frappe
from frappe import _
from frappe.utils import cint, flt

from datev.datev.chart_of_accounts import get_chart


# account types ERPNext does not let change once the account has ledger entries
PROTECTED_ACCOUNT_TYPES = ("Receivable", "Payable", "Stock")

ACTION_MAP = "Map"
ACTION_KEEP = "Keep"
ACTION_REMOVE = "Remove"

PROPOSAL_SHIPPED = "Shipped mapping"
PROPOSAL_NUMBER = "Same number"
PROPOSAL_NAME = "Similar name"
PROPOSAL_UNUSED = "Unused account"
PROPOSAL_PARTY = "Personenkonto"
PROPOSAL_MANUAL = "Manual"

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

	def __init__(self, targets, shipped=None):
		self.targets = targets
		self.shipped = shipped or {}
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
	proposer = Proposer(targets, load_shipped_mapping(doc.source_chart, doc.target_chart))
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
		warnings = []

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
			if (row.account_type or "") != target["account_type"]:
				if row.gl_entries and row.account_type in PROTECTED_ACCOUNT_TYPES:
					warnings.append(
						_(
							"Keeps account type {0}: ERPNext does not change it on accounts with ledger entries."
						).format(_(row.account_type))
					)
				else:
					warnings.append(
						_("Account type changes from {0} to {1}.").format(
							_(row.account_type) if row.account_type else _("none"),
							_(target["account_type"]) if target["account_type"] else _("none"),
						)
					)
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
			if row.account_number and row.account_number in targets:
				warnings.append(
					_("Number {0} is also used by {1} in the target chart.").format(
						row.account_number, frappe.bold(target_label(targets[row.account_number]))
					)
				)
		else:
			row.target_account = ""
			row.confirmed = 0
			if row.account_number and row.account_number in targets:
				warnings.append(
					_(
						"Number {0} means {1} in the target chart; check whether that is the same account."
					).format(row.account_number, frappe.bold(target_label(targets[row.account_number])))
				)

		row.warning = "\n".join(warnings)

	if errors:
		frappe.throw("<br>".join(errors[:20]), title=_("Mapping cannot be saved"))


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
def accept_proposals(name):
	"""Confirm every row that has a proposal and no confirmation yet."""
	doc = _get_switch(name)
	doc.check_editable()
	count = 0
	for row in doc.accounts:
		if row.action and row.proposal and row.proposal != PROPOSAL_MANUAL and not row.confirmed:
			row.confirmed = 1
			count += 1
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
	data = [[_(label) for _fieldname, label in EXPORT_COLUMNS]]
	for row in doc.accounts:
		data.append([row.get(fieldname) for fieldname, _label in EXPORT_COLUMNS])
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
		"totals": {"before": {}, "after": {}, "by_account": {}},
	}

	def block(account, message):
		plan["blockers"].append({"account": account, "message": message})

	_check_company(doc, block)

	sources_by_target = {}
	for row in doc.accounts:
		root_totals = plan["totals"]["before"]
		root_totals[row.root_type] = flt(root_totals.get(row.root_type)) + flt(row.balance)

		if row.gl_entries and not (row.action and row.confirmed):
			block(row.account, _("Has ledger entries but no confirmed decision."))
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
			_check_removable(row.account, block)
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
	_mark_temporary_numbers(doc.company, plan)

	after = plan["totals"]["after"]
	for row in doc.accounts:
		if row.action in (ACTION_MAP, ACTION_KEEP) or (not row.action and not row.gl_entries):
			after[row.root_type] = flt(after.get(row.root_type)) + flt(row.balance)

	plan["counts"] = {
		key: len(plan[key])
		for key in ("blockers", "warnings", "groups", "renumber", "merge", "create", "keep", "remove")
	}
	plan["counts"]["temporary"] = len([r for r in plan["renumber"] if r["temporary"]])
	return plan


def _check_company(doc, block):
	"""ERPNext renames accounts of child companies along with the parent; the switch does not."""
	from frappe.utils.nestedset import get_ancestors_of, get_descendants_of

	if get_ancestors_of("Company", doc.company) or get_descendants_of("Company", doc.company):
		block(
			doc.company,
			_("Companies in a group (parent or child companies) cannot be switched with this tool."),
		)
	if doc.status != "Draft":
		block(doc.name, _("The switch is {0}.").format(_(doc.status)))


def _check_removable(account, block):
	from frappe.model.delete_doc import check_if_doc_is_dynamically_linked, check_if_doc_is_linked

	account_doc = frappe.get_doc("Account", account)
	try:
		check_if_doc_is_linked(account_doc)
		check_if_doc_is_dynamically_linked(account_doc)
	except frappe.LinkExistsError:
		frappe.clear_last_message()
		block(
			account,
			_(
				"Is used elsewhere (for example in a template or a default) and cannot be removed. Map or keep it instead."
			),
		)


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
	final number once B has moved.
	"""
	current_number = {
		row.name: (row.account_number or "")
		for row in frappe.get_all("Account", filters={"company": company}, fields=["name", "account_number"])
	}
	moving = (
		{r["account"] for r in plan["renumber"]} | {m["account"] for m in plan["merge"]} | set(plan["remove"])
	)
	holder = {number: name for name, number in current_number.items() if number}
	for item in plan["renumber"]:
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
