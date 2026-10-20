# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import frappe


BUCHUNGSSTAPEL_REPORT = "EXTF_Buchungsstapel.csv"


def after_install():
	create_default_datev_mappings()


def create_default_datev_mappings():
	"""Create the DATEV Mapping records the Consultant Booking export expects.

	Safe to run more than once: rows that already exist are kept, missing rows are added.
	See datev/datev/docs/accepted_export_contract.md for why each column is mapped this way.
	"""
	for (voucher_type, party_account_type), mappings in get_default_mappings().items():
		upsert_mapping(voucher_type, party_account_type, mappings)


def create_missing_default_datev_mappings():
	"""Create default DATEV Mapping records that do not exist yet; leave existing ones alone.

	Used by the migrate patch on sites that are already in use. A user may have removed
	rows from a default mapping on purpose (for example the paid_amount → Umsatz row), so
	an existing record is never completed or changed here.
	"""
	for (voucher_type, party_account_type), mappings in get_default_mappings().items():
		if frappe.db.exists("DATEV Mapping", mapping_name(voucher_type, party_account_type)):
			continue
		upsert_mapping(voucher_type, party_account_type, mappings)


def mapping_name(voucher_type, party_account_type="Both"):
	# Must match the autoname expression of DATEV Mapping.
	return f"{voucher_type} - {party_account_type}"


def upsert_mapping(voucher_type, party_account_type, mappings):
	name = mapping_name(voucher_type, party_account_type)
	if frappe.db.exists("DATEV Mapping", name):
		doc = frappe.get_doc("DATEV Mapping", name)
	else:
		doc = frappe.new_doc("DATEV Mapping")
		doc.voucher_type = voucher_type
		doc.party_account_type = party_account_type

	existing = {(row.report_type, row.map_to_field, row.map_to_column) for row in doc.mapping_fields}
	for mapping in mappings:
		key = (BUCHUNGSSTAPEL_REPORT, mapping["map_to_field"], mapping["map_to_column"])
		if key in existing:
			continue
		doc.append(
			"mapping_fields",
			{
				"report_type": BUCHUNGSSTAPEL_REPORT,
				"map_to_field": mapping["map_to_field"],
				"map_to_column": mapping["map_to_column"],
			},
		)

	# Runs during app install as Administrator; the mapping is system configuration, not user data.
	doc.save(ignore_permissions=True)


def get_default_mappings():
	"""Default field → Buchungsstapel column mappings, keyed by (voucher_type, party_account_type)."""
	payment_entry = [
		{"map_to_field": "paid_amount", "map_to_column": "Umsatz (ohne Soll/Haben-Kz)"},
		{"map_to_field": "custom_datev_account_no", "map_to_column": "Konto"},
		{
			"map_to_field": "custom_datev_against_account_no",
			"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
		},
		{"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"},
		{"map_to_field": "reference_no", "map_to_column": "Beleginfo - Inhalt 5"},
		{"map_to_field": "reference_date", "map_to_column": "Beleginfo - Inhalt 6"},
	]
	journal_entry = [
		{"map_to_field": "accounts.custom_datev_account_no", "map_to_column": "Konto"},
		{"map_to_field": "custom_datev_account_no", "map_to_column": "Gegenkonto (ohne BU-Schlüssel)"},
		{"map_to_field": "accounts.custom_bu_schlussel", "map_to_column": "BU-Schlüssel"},
	]

	return {
		("Sales Invoice", "Both"): [
			{"map_to_field": "due_date", "map_to_column": "Fälligkeit"},
		],
		("Purchase Invoice", "Both"): [
			{"map_to_field": "bill_no", "map_to_column": "Beleginfo - Inhalt 5"},
			{"map_to_field": "bill_date", "map_to_column": "Beleginfo - Inhalt 6"},
			{"map_to_field": "due_date", "map_to_column": "Fälligkeit"},
		],
		("Payment Entry", "Receivable"): payment_entry,
		("Payment Entry", "Payable"): payment_entry,
		("Journal Entry", "Receivable"): journal_entry,
		("Journal Entry", "Payable"): journal_entry,
	}
