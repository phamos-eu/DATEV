# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
Personenkonten (Debitoren/Kreditoren) for Customers and Suppliers (GitLab #42, #43).

Ported from the lillesisters app and generalised. DATEV Settings of a company
switch it on with one of two modes:

- account: the party gets its own ledger account below a parent account, with
  the next free number of the range; ERPNext then books on that account.
- number: the party keeps the receivable/payable account and only gets the
  next free number of the range as Debtor/Creditor Number.

In both modes the number is stored as Debtor/Creditor Number in the party's
Accounts table; the export reads it from there.

A party has its Personenkonto for a company when that Accounts row has a
Debtor/Creditor Number. In mode account, a party whose row already holds an
own account below the parent (for example created by an older app) only gets
that account's number copied.
"""

import frappe
from frappe import _
from frappe.utils import cint, get_link_to_form


# Maximum length of a document name (varchar column of tabAccount.name)
MAX_NAME_LENGTH = 140

PARTY_CONFIG = {
	"Customer": {
		"kind": "debtor",
		"account_type": "Receivable",
		"root_type": "Asset",
		"name_field": "customer_name",
	},
	"Supplier": {
		"kind": "creditor",
		"account_type": "Payable",
		"root_type": "Liability",
		"name_field": "supplier_name",
	},
}


class NumberRangeUsedUpError(frappe.ValidationError):
	pass


# Settings


def validate_personenkonto_settings(settings):
	"""Called from DATEV Settings.validate."""
	mode = settings.get("personenkonto_mode")
	if not mode:
		return
	if mode not in ("account", "number"):
		frappe.throw(_("Personenkonto must be account or number."))

	digits = cint(settings.account_number_length) + 1
	ranges = {}
	for config in PARTY_CONFIG.values():
		kind = config["kind"]
		label = get_side_label(kind)
		start, end = get_number_range(settings, kind)
		if not start or not end or start > end:
			frappe.throw(_("{0}: the number range {1} to {2} is not valid.").format(label, start, end))
		if len(str(start)) != digits or len(str(end)) != digits:
			frappe.throw(
				_(
					"{0}: Personenkonten have {1} digits (Account Number Length + 1), but the range is {2} to {3}."
				).format(label, digits, start, end)
			)
		ranges[kind] = (start, end)

		if mode == "account":
			parent_account = settings.get(f"{kind}_parent_account")
			if parent_account:
				validate_parent_account(parent_account, settings.client, config["root_type"], label)
			elif settings.get(f"auto_create_{kind}_account"):
				frappe.throw(
					_("{0}: set the parent account or untick Create Automatically and Require.").format(label)
				)

	(debtor_start, debtor_end), (creditor_start, creditor_end) = ranges["debtor"], ranges["creditor"]
	if debtor_start <= creditor_end and creditor_start <= debtor_end:
		frappe.throw(_("The Debitoren and Kreditoren number ranges overlap."))


def validate_parent_account(account, company, root_type, label):
	values = frappe.db.get_value("Account", account, ["company", "is_group", "root_type"], as_dict=True)
	if not values or values.company != company or not values.is_group or values.root_type != root_type:
		frappe.throw(
			_(
				"{0}: the parent account {1} must be a group account of company {2} with root type {3}."
			).format(label, frappe.bold(account), frappe.bold(company), _(root_type))
		)


def get_side_label(kind):
	return _("Debitoren") if kind == "debtor" else _("Kreditoren")


def get_number_range(settings, kind):
	return cint(settings.get(f"{kind}_number_start")), cint(settings.get(f"{kind}_number_end"))


def get_party_config(party_type):
	if party_type not in PARTY_CONFIG:
		frappe.throw(_("Party Type must be Customer or Supplier."))
	return PARTY_CONFIG[party_type]


def get_settings(company):
	"""DATEV Settings of the company when Personenkonten are switched on, else None."""
	if not company or not frappe.db.exists("DATEV Settings", company):
		return None
	settings = frappe.get_doc("DATEV Settings", company)
	return settings if settings.get("personenkonto_mode") else None


def get_all_settings():
	names = frappe.get_all(
		"DATEV Settings", filters={"personenkonto_mode": ("is", "set")}, pluck="name", order_by="name"
	)
	return [frappe.get_doc("DATEV Settings", name) for name in names]


def is_side_configured(settings, kind):
	"""Mode number needs nothing more; mode account needs the parent account."""
	return settings.personenkonto_mode == "number" or bool(settings.get(f"{kind}_parent_account"))


def get_configured_settings(company, kind):
	settings = get_settings(company)
	if not settings or not is_side_configured(settings, kind):
		frappe.throw(
			_("Personenkonten for {0} are not set up for company {1}. Please set them in {2}.").format(
				get_side_label(kind),
				frappe.bold(company),
				get_link_to_form("DATEV Settings", company) if settings else _("DATEV Settings"),
			),
			title=_("Missing Configuration"),
		)
	return settings


# What a party is missing


def get_party_account_row(party_doc, company):
	return next((row for row in party_doc.get("accounts") or [] if row.company == company), None)


def get_missing_action(party_doc, settings):
	"""
	None when the party has its Personenkonto for the settings' company,
	("copy", number) when its own account below the parent only lacks the
	Debtor/Creditor Number, else ("create", None).
	"""
	row = get_party_account_row(party_doc, settings.client)
	if row and row.get("debtor_creditor_number"):
		return None

	kind = PARTY_CONFIG[party_doc.doctype]["kind"]
	if settings.personenkonto_mode == "account" and row and row.get("account"):
		number = get_own_account_number(row.account, settings.get(f"{kind}_parent_account"))
		if number:
			return ("copy", number)
	return ("create", None)


def get_own_account_number(account, parent_account):
	if not parent_account:
		return ""
	values = frappe.db.get_value("Account", account, ["parent_account", "account_number"], as_dict=True)
	if values and values.parent_account == parent_account:
		return values.account_number or ""
	return ""


# Allocation


def add_personenkonto(party_doc, settings, ignore_permissions=False):
	"""
	Give the party its Personenkonto for the settings' company. The party
	document itself is not saved. Returns {"number", "account", "action"}, or
	None when nothing is missing.
	"""
	action = get_missing_action(party_doc, settings)
	if not action:
		return None

	company = settings.client
	config = PARTY_CONFIG[party_doc.doctype]
	kind = config["kind"]
	row = get_party_account_row(party_doc, company) or party_doc.append("accounts", {"company": company})

	if action[0] == "copy":
		row.debtor_creditor_number = action[1]
		return {"number": action[1], "account": row.account, "action": "copy"}

	# Queue concurrent requests: the second one waits here until the first has
	# committed its number; get_next_free_number then reads with a lock as well.
	frappe.db.get_value("DATEV Settings", company, "name", for_update=True)
	start, end = get_number_range(settings, kind)
	number = get_next_free_number(company, start, end)

	if settings.personenkonto_mode == "account":
		account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": get_account_name(
					party_doc.get(config["name_field"]), number, company, party_doc.name
				),
				"account_number": str(number),
				"parent_account": settings.get(f"{kind}_parent_account"),
				"company": company,
				"is_group": 0,
				# Not inherited from the parent; without it the account does not
				# show up in the party's account picker
				"account_type": config["account_type"],
				"account_currency": party_doc.get("default_currency")
				or frappe.get_cached_value("Company", company, "default_currency"),
			}
		).insert(ignore_permissions=ignore_permissions)
		row.account = account.name

	row.debtor_creditor_number = str(number)
	return {"number": str(number), "account": row.get("account"), "action": "create"}


def get_used_numbers(company, for_update=True):
	"""
	Account numbers and Debtor/Creditor Numbers of the company. A locking read
	on purpose: at REPEATABLE READ a plain SELECT after waiting for the lock
	would still see the old snapshot and reuse a number committed meanwhile.
	"""
	account_numbers = frappe.db.get_values(
		"Account",
		{"company": company, "account_number": ("is", "set")},
		"account_number",
		pluck=True,
		for_update=for_update,
	)
	party_numbers = frappe.db.get_values(
		"Party Account",
		{"company": company, "debtor_creditor_number": ("is", "set")},
		"debtor_creditor_number",
		pluck=True,
		for_update=for_update,
	)
	# isdecimal, not isdigit: "²" is a digit but int() cannot parse it
	return {int(number) for number in account_numbers + party_numbers if (number or "").strip().isdecimal()}


def get_next_free_number(company, start, end, for_update=True):
	"""The number after the highest one used in [start, end], else start."""
	in_range = [number for number in get_used_numbers(company, for_update) if start <= number <= end]
	next_number = max(in_range) + 1 if in_range else start
	if next_number > end:
		throw_range_used_up(company, start, end)
	return next_number


def throw_range_used_up(company, start, end):
	frappe.throw(
		_("The number range {0} to {1} of company {2} is used up.").format(start, end, frappe.bold(company)),
		exc=NumberRangeUsedUpError,
		title=_("No Free Personenkonto"),
	)


def get_account_name(party_name, number, company, party):
	"""Party name made safe for an Account name "<number> - <name> - <abbr>"."""

	def clean(name):
		# Frappe rejects "<" and ">" in document names
		return " ".join((name or "").replace("<", " ").replace(">", " ").split())

	account_name = clean(party_name) or clean(party)
	abbr = frappe.get_cached_value("Company", company, "abbr")
	max_length = MAX_NAME_LENGTH - len(str(number)) - len(abbr) - len(" - ") * 2
	return account_name[:max_length].strip()


# On save (#42)


def ensure_personenkonten(doc, method=None):
	"""
	doc_events `before_validate` of Customer and Supplier: for every company
	with "Create Automatically and Require" on this side, a party without a
	Personenkonto gets one. A used-up range stops the save.
	"""
	kind = PARTY_CONFIG[doc.doctype]["kind"]
	for settings in get_all_settings():
		if settings.get(f"auto_create_{kind}_account") and is_side_configured(settings, kind):
			# System rights for the Account insert: Frappe has already checked that
			# the user may save this party, and every value of the account comes
			# from DATEV Settings. Purchasing users typically may not create Accounts.
			add_personenkonto(doc, settings, ignore_permissions=True)


# Button on the Customer and Supplier form (#42)


@frappe.whitelist()
def get_companies_without_personenkonto(party_type, party):
	kind = get_party_config(party_type)["kind"]
	frappe.has_permission(party_type, "read", doc=party, throw=True)
	party_doc = frappe.get_doc(party_type, party)
	return [
		settings.client
		for settings in get_all_settings()
		if is_side_configured(settings, kind) and get_missing_action(party_doc, settings)
	]


@frappe.whitelist()
def create_personenkonto(party_type, party, company):
	kind = get_party_config(party_type)["kind"]
	frappe.has_permission(party_type, "write", doc=party, throw=True)
	settings = get_configured_settings(company, kind)
	if settings.personenkonto_mode == "account":
		frappe.has_permission("Account", "create", throw=True)

	party_doc = frappe.get_doc(party_type, party)
	result = add_personenkonto(party_doc, settings)
	if not result:
		frappe.throw(
			_("{0} {1} already has a Personenkonto for company {2}.").format(
				_(party_type), frappe.bold(party), frappe.bold(company)
			)
		)
	party_doc.save()
	return result
