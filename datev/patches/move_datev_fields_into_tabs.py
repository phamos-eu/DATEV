# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import frappe


# Section breaks that held the DATEV fields on parent doctypes before the fields moved into a
# DATEV tab. Fixture sync adds and updates custom fields but never deletes them, so the old
# breaks are removed here; the tab and the new anchors come from datev/fixtures/custom_field.json
# right after this patch, when bench migrate syncs the fixtures.
OBSOLETE_FIELDS = [
	("Sales Invoice", "custom_datev_section"),
	("Sales Invoice", "custom_datev_end_section"),
	("Purchase Invoice", "custom_datev_section"),
	("Purchase Invoice", "custom_datev_end_section"),
	("Payment Entry", "custom_datev_section"),
	("Payment Entry", "custom_datev_end_section"),
	("Journal Entry", "custom_datev_section"),
	("Journal Entry", "custom_datev_end_section"),
	("Item Tax Template", "custom_datev_section"),
	("Account", "custom_datev_section"),
]


def execute():
	for doctype, fieldname in OBSOLETE_FIELDS:
		name = f"{doctype}-{fieldname}"
		if frappe.db.exists("Custom Field", name):
			frappe.delete_doc("Custom Field", name, ignore_permissions=True)
		frappe.clear_cache(doctype=doctype)
