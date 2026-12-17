# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Change the DATEV account number length together with the chart of accounts (GitLab #99).

DATEV knows one length, the Sachkontenlänge L (4 to 8 digits). A Sachkonto has L digits, a
Personenkonto (Debitor/Kreditor) one more. Changing L on DATEV Settings alone renumbers nothing
(see `DATEVSettings.validate_account_number_length_change`), so the switch does it: every account
and every Debtor/Creditor Number gets the new length, and DATEV Settings follow, in the switch's one
transaction.

Rules:
- Sachkonten get zeros at the end (1200 → 12000); shortening needs as many zeros at the end.
- Personenkonten follow the rule the person picks: zeros at the end (10001 → 100010) or zeros after
  the first digit (10001 → 100001); shortening needs the zeros at those places.
- Numbers are classified by the current length: L digits is a Sachkonto, L + 1 a Personenkonto.
  Any other length cannot be converted and blocks the switch.
- After the switch no two accounts and no two parties share a number, the Debitoren and Kreditoren
  ranges have L + 1 digits, do not overlap and hold every Personenkonto of their side, and the
  9090 / 9000 accounts have L digits.
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr


MIN_LENGTH = 4
MAX_LENGTH = 8

RULE_END = "Zeros at the end"
RULE_AFTER_FIRST = "Zeros after the first digit"

# DATEV Settings fields the switch sets, and the kind of number each holds
RANGE_FIELDS = (
	"debtor_number_start",
	"debtor_number_end",
	"creditor_number_start",
	"creditor_number_end",
)
SACHKONTO_FIELDS = ("temporary_against_account_number", "opening_against_account_number")
PARTY_SIDES = {"Customer": "debtor", "Supplier": "creditor"}


def get_settings(company):
	if not company or not frappe.db.exists("DATEV Settings", company):
		return None
	return frappe.get_cached_doc("DATEV Settings", company)


def length_changes(doc):
	"""Whether this switch changes the account number length."""
	return bool(
		cint(doc.source_account_number_length)
		and cint(doc.account_number_length)
		and cint(doc.account_number_length) != cint(doc.source_account_number_length)
	)


# ---------------------------------------------------------------------------
# Converting numbers
# ---------------------------------------------------------------------------


def resize(number, length, rule=RULE_END):
	"""Return ``number`` with ``length`` digits by the rule, or None when it cannot be shortened.

	Longer: zeros at the end, or after the first digit. Shorter: the same places must hold zeros,
	which are dropped; otherwise two numbers could become one.
	"""
	number = cstr(number)
	diff = length - len(number)
	if diff == 0:
		return number
	if rule == RULE_END:
		if diff > 0:
			return number + "0" * diff
		return number[:diff] if set(number[diff:]) == {"0"} else None
	if diff > 0:
		return number[0] + "0" * diff + number[1:]
	cut = number[1 : 1 - diff]
	return number[0] + number[1 - diff :] if set(cut) == {"0"} else None


def resize_bound(number, length, rule, is_end):
	"""A range bound for the new length: the range must hold every converted number.

	Converted numbers keep their order, so converting both bounds by the rule keeps every number
	inside. Where that is not possible (shortening a bound without zeros), the digits are cut; a
	longer end bound gets nines instead of zeros at the end, so it stays the largest number.
	"""
	number = cstr(cint(number)) if number else ""
	if not number:
		return 0
	diff = length - len(number)
	if diff > 0 and rule == RULE_END:
		return cint(number + ("9" if is_end else "0") * diff)
	if diff > 0:
		return cint(resize(number, length, rule))
	if diff < 0:
		cut = number[:diff] if rule == RULE_END else number[0] + number[1 - diff :]
		return cint(cut)
	return cint(number)


class Converter:
	"""Old → new numbers for one switch."""

	def __init__(self, doc):
		self.old = cint(doc.source_account_number_length)
		self.new = cint(doc.account_number_length)
		self.rule = doc.personenkonto_rule or RULE_END

	def account(self, number):
		"""(new number, None), or (None, reason) when the number cannot be converted."""
		number = cstr(number).strip()
		if not number.isdecimal():
			return number, None
		if len(number) == self.old:
			new = resize(number, self.new, RULE_END)
		elif len(number) == self.old + 1:
			new = resize(number, self.new + 1, self.rule)
		else:
			return None, _("Has {0} digits: neither a Sachkonto ({1}) nor a Personenkonto ({2}).").format(
				len(number), self.old, self.old + 1
			)
		if new is None:
			return None, _(
				"Cannot be shortened to {0} digits without losing digits other than zeros."
			).format(len(number) - (self.old - self.new))
		return new, None

	def target(self, number):
		"""A target chart's account is a Sachkonto: zeros at the end, from its own length."""
		return resize(number, self.new, RULE_END) or number


# ---------------------------------------------------------------------------
# Plan, GitLab #89 / #99
# ---------------------------------------------------------------------------


def apply_length_to_plan(doc, plan, block):
	"""Give the plan's accounts their numbers for the new length; add the other changes.

	Called by `coa_switch.build_plan` after the accounts are assigned and before the temporary
	numbers are worked out. Adds:
	- ``target_numbers``: template number → new number, for the accounts created empty;
	- ``rekey``: kept accounts whose number changes ({account, number, name});
	- ``party_numbers``: Debtor/Creditor Numbers that change;
	- ``settings``: the DATEV Settings values after the switch;
	- ``numbers``: old → new for every account and Personenkonto, for the dry run.
	"""
	for key in ("rekey", "party_numbers", "numbers"):
		plan[key] = []
	plan["target_numbers"] = {}
	plan["settings"] = {}
	if not length_changes(doc):
		return

	from erpnext.accounts.doctype.account.account import get_account_autoname

	convert = Converter(doc)
	_check_length(doc, block)

	accounts = {
		row.name: row
		for row in frappe.get_all(
			"Account",
			filters={"company": doc.company},
			fields=["name", "account_number", "account_name", "is_group"],
		)
	}

	# target accounts: renumbered, merged and created ones get the new length right away
	by_account = plan["totals"]["by_account"]
	for item in plan["renumber"]:
		new = convert.target(item["number"])
		if item["number"] in by_account:
			by_account[new] = by_account.pop(item["number"])
		plan["numbers"].append(
			{"account": item["account"], "old": accounts[item["account"]].account_number, "new": new}
		)
		item["number"] = new
		item["new_docname"] = get_account_autoname(new, item["name"], doc.company)
	for item in plan["merge"]:
		item["number"] = convert.target(item["number"])
	for number in plan["create"]:
		new = convert.target(number)
		plan["target_numbers"][number] = new
		if number in by_account:
			by_account[new] = by_account.pop(number)

	# kept accounts, Personenkonten among them, keep their place but get the new length
	for account in plan["keep"]:
		old = accounts[account].account_number
		if not old:
			continue
		new, problem = convert.account(old)
		if problem:
			block(account, problem)
			continue
		if new != old:
			plan["rekey"].append(
				{"account": account, "number": new, "name": accounts[account].account_name, "temporary": 0}
			)
			plan["numbers"].append({"account": account, "old": old, "new": new})
			if account in by_account:
				by_account[new] = by_account.pop(account)

	# Numbered groups that are not rows of the switch, like SKR04's collective accounts 10000
	# Debitoren and 70000 Kreditoren, may stay (a group is removed only when it is empty). They get
	# the new length as well; numbers of other lengths (SKR04's "1", "2" for structure) stay.
	for row in accounts.values():
		old = cstr(row.account_number)
		if not row.is_group or not old.isdecimal() or len(old) not in (convert.old, convert.old + 1):
			continue
		new, problem = convert.account(old)
		if problem:
			block(row.name, problem)
			continue
		plan["rekey"].append({"account": row.name, "number": new, "name": row.account_name, "temporary": 0})
		plan["numbers"].append({"account": row.name, "old": old, "new": new})

	_check_unique_accounts(doc, plan, block)
	_plan_party_numbers(doc, plan, convert, block)
	_plan_settings(doc, plan, block)


def _check_length(doc, block):
	if not MIN_LENGTH <= cint(doc.account_number_length) <= MAX_LENGTH:
		block(
			doc.name,
			_("The account number length must be between {0} and {1}.").format(MIN_LENGTH, MAX_LENGTH),
		)


def _check_unique_accounts(doc, plan, block):
	"""No two accounts may end up with the same number."""
	moving = (
		{item["account"] for item in plan["renumber"] + plan["rekey"]}
		| {item["account"] for item in plan["merge"]}
		| set(plan["remove"])
		| set(plan["replace"])
	)
	final = {}
	for row in frappe.get_all("Account", filters={"company": doc.company}, fields=["name", "account_number"]):
		if row.account_number and row.name not in moving:
			final.setdefault(row.account_number, []).append(row.name)
	for item in plan["renumber"] + plan["rekey"]:
		final.setdefault(item["number"], []).append(item["account"])
	for number, new in plan["target_numbers"].items():
		final.setdefault(new, []).append(number)
	for number, accounts in final.items():
		if len(accounts) > 1:
			block(
				accounts[0],
				_("Number {0} would be used by {1} accounts after the switch: {2}.").format(
					number, len(accounts), ", ".join(accounts)
				),
			)


def _plan_party_numbers(doc, plan, convert, block):
	"""Debtor/Creditor Numbers of the company's customers and suppliers."""
	seen = {}
	for row in frappe.get_all(
		"Party Account",
		filters={"company": doc.company, "debtor_creditor_number": ("is", "set")},
		fields=["name", "parenttype", "parent", "debtor_creditor_number"],
	):
		old = cstr(row.debtor_creditor_number).strip()
		new, problem = convert.account(old)
		label = f"{_(row.parenttype)} {row.parent}"
		if problem:
			block(label, problem)
			continue
		if new in seen:
			block(label, _("Number {0} would also be used by {1}.").format(new, seen[new]))
		seen[new] = label
		plan["party_numbers"].append(
			{"name": row.name, "party_type": row.parenttype, "party": row.parent, "old": old, "new": new}
		)
		if new != old:
			plan["numbers"].append({"account": label, "old": old, "new": new})


def _plan_settings(doc, plan, block):
	"""DATEV Settings after the switch; every rule DATEV Settings itself checks, and more."""
	length = cint(doc.account_number_length)
	values = {"account_number_length": length}
	for fieldname in SACHKONTO_FIELDS:
		value = cstr(doc.get(fieldname)).strip()
		values[fieldname] = value
		if value and (len(value) != length or not value.isdecimal()):
			block(doc.name, _("{0} must have {1} digits.").format(_(doc.meta.get_label(fieldname)), length))
	for fieldname in RANGE_FIELDS:
		values[fieldname] = cint(doc.get(fieldname))
	plan["settings"] = values

	ranges = {}
	for side in ("debtor", "creditor"):
		start, end = values[f"{side}_number_start"], values[f"{side}_number_end"]
		label = _("Debitoren") if side == "debtor" else _("Kreditoren")
		if (
			not start
			or not end
			or start > end
			or len(str(start)) != length + 1
			or len(str(end)) != length + 1
		):
			block(
				doc.name,
				_("{0}: the range {1} to {2} must have {3} digits (Account Number Length + 1).").format(
					label, start, end, length + 1
				),
			)
		ranges[side] = (start, end)
	(d_start, d_end), (c_start, c_end) = ranges["debtor"], ranges["creditor"]
	if d_start and c_start and d_start <= c_end and c_start <= d_end:
		block(doc.name, _("The Debitoren and Kreditoren number ranges overlap."))
	for item in plan["party_numbers"]:
		side = PARTY_SIDES.get(item["party_type"])
		start, end = ranges.get(side, (0, 0))
		if side and not start <= cint(item["new"]) <= end:
			block(
				f"{_(item['party_type'])} {item['party']}",
				_("Number {0} is outside the range {1} to {2}.").format(item["new"], start, end),
			)


# ---------------------------------------------------------------------------
# The switch document
# ---------------------------------------------------------------------------


def set_defaults(doc):
	"""The current length from DATEV Settings; the length after the switch starts with it.

	The current length follows DATEV Settings while the switch is editable: the numbers are
	converted from the length the company has when the switch runs. A new length that was not
	picked yet (still the old current length) follows as well.
	"""
	settings = get_settings(doc.company)
	if not settings or not cint(settings.account_number_length):
		return
	before = cint(doc.source_account_number_length)
	doc.source_account_number_length = cint(settings.account_number_length)
	if not cint(doc.account_number_length) or cint(doc.account_number_length) == before:
		doc.account_number_length = doc.source_account_number_length
	if not doc.personenkonto_rule:
		doc.personenkonto_rule = RULE_END


def propose_settings_values(doc):
	"""Ranges and 9090 / 9000 converted to the new length, when the length or the rule changed.

	Values the person entered stay as long as length and rule stay; any change of either proposes
	them again from DATEV Settings.
	"""
	before = doc.get_doc_before_save()
	changed = (
		not before
		or cint(before.account_number_length) != cint(doc.account_number_length)
		or cstr(before.personenkonto_rule) != cstr(doc.personenkonto_rule)
	)
	empty = not any(doc.get(f) for f in RANGE_FIELDS + SACHKONTO_FIELDS)
	settings = get_settings(doc.company)
	if not settings or not (changed or empty):
		return
	length = cint(doc.account_number_length)
	for fieldname in RANGE_FIELDS:
		doc.set(
			fieldname,
			resize_bound(
				settings.get(fieldname), length + 1, doc.personenkonto_rule, fieldname.endswith("_end")
			),
		)
	for fieldname in SACHKONTO_FIELDS:
		value = cstr(settings.get(fieldname))
		doc.set(fieldname, (resize(value, length, RULE_END) or value) if value else "")


def validate_length(doc):
	set_defaults(doc)
	if not cint(doc.source_account_number_length):
		return
	if not MIN_LENGTH <= cint(doc.account_number_length) <= MAX_LENGTH:
		frappe.throw(
			_("The account number length must be between {0} and {1}.").format(MIN_LENGTH, MAX_LENGTH)
		)
	if doc.personenkonto_rule not in (RULE_END, RULE_AFTER_FIRST):
		frappe.throw(_("Pick how Personenkonten get their new length."))
	propose_settings_values(doc)


# ---------------------------------------------------------------------------
# Run, GitLab #90 / #99
# ---------------------------------------------------------------------------


def apply_after_accounts(doc, plan, log):
	"""Debtor/Creditor Numbers and DATEV Settings, after the accounts have their numbers.

	Runs inside the switch's transaction (`coa_switch.execute_switch`); the DATEV Settings lock on
	the length (GitLab #95) lets the switch through, because ``coa_switch_running`` is set.
	"""
	if not length_changes(doc):
		return
	changed = [item for item in plan["party_numbers"] if item["new"] != item["old"]]
	# Written directly, like the renames write every link to an account: the person running the
	# switch was checked for write on the switch (`run_switch`) and on every account it renames;
	# write on each customer and supplier is not required, and their validation would re-run
	# DATEV checks against the old settings, which change only after this loop.
	for item in changed:
		frappe.db.set_value(
			"Party Account", item["name"], "debtor_creditor_number", item["new"], update_modified=False
		)
	log(_("{0} Debtor/Creditor Numbers changed.").format(len(changed)))

	settings = frappe.get_doc("DATEV Settings", doc.company)
	settings.update(plan["settings"])
	settings.save()
	log(
		_("DATEV Settings: Account Number Length {0}, Personenkonten {1} digits.").format(
			settings.account_number_length, cint(settings.account_number_length) + 1
		)
	)
