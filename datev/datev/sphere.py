# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
Sphären for companies on the SKR42 chart (GitLab #83).

Tax-privileged bodies (Verein, Stiftung, gGmbH) split every booking into
Sphären. DATEV's SKR42 package carries them as Kostenstellen in KOST1, with
the KOST system "Nr. 9 DATEV SKR42 mit Sphärenkostenstellen" (DATEV help
document 1022900):

	1 Ideeller Bereich, 2 Vermögensverwaltung, 3 Zweckbetrieb,
	4 Wirtschaftlicher Geschäftsbetrieb, 9 Sammelposten
	(11-19, 21-29, 31-39, 41-49 optional for subdivisions)

In ERPNext the sphere is a standard Accounting Dimension on the doctype
Sphere. A company created with the SKR42 chart gets it set up here: the
standard spheres, the dimension, Sammelposten as the company default, and
KOST1 from the sphere in its DATEV Settings. Every step keeps what exists.
"""

import frappe
from frappe import _


SKR42_CHART = "SKR42 mit Kontonummern"
SPHERE_DOCTYPE = "Sphere"

# (DATEV Kostenstelle, name) of DATEV's KOST system Nr. 9
STANDARD_SPHERES = (
	("1", "Ideeller Bereich"),
	("2", "Vermögensverwaltung"),
	("3", "Zweckbetrieb"),
	("4", "Wirtschaftlicher Geschäftsbetrieb"),
	("9", "Sammelposten"),
)
# DATEV: "noch zu klärende oder die Gesamtkörperschaft betreffende Positionen"
DEFAULT_SPHERE = "Sammelposten"


def is_skr42_company(company):
	return bool(company) and frappe.db.get_value("Company", company, "chart_of_accounts") == SKR42_CHART


def setup_spheres_on_company_insert(doc, method=None):
	"""Company after_insert: set up the spheres when the company starts on the SKR42 chart."""
	if doc.get("chart_of_accounts") == SKR42_CHART:
		setup_spheres_for_company(doc.name)


@frappe.whitelist()
def setup_spheres(company):
	"""Set up the spheres for a company, e.g. after a switch to SKR42 (button in DATEV Settings)."""
	frappe.has_permission("DATEV Settings", "write", doc=company, throw=True)
	frappe.has_permission("Accounting Dimension", "create", throw=True)
	setup_spheres_for_company(company)
	frappe.msgprint(
		_("Spheres are set up for {0}: KOST1 is filled from the sphere number.").format(frappe.bold(company)),
		alert=True,
	)


def setup_spheres_for_company(company):
	"""Standard spheres, the Accounting Dimension, the company default and KOST1. Idempotent."""
	create_standard_spheres()
	fieldname = ensure_sphere_dimension(company)
	set_kost1_from_sphere(company, fieldname)


def create_standard_spheres():
	"""Create DATEV's standard spheres; give an existing sphere of the same name its number if it has none."""
	for number, name in STANDARD_SPHERES:
		if frappe.db.exists(SPHERE_DOCTYPE, name):
			if not frappe.db.get_value(SPHERE_DOCTYPE, name, "sphere_number") and not frappe.db.exists(
				SPHERE_DOCTYPE, {"sphere_number": number}
			):
				frappe.db.set_value(SPHERE_DOCTYPE, name, "sphere_number", number)
			continue
		if frappe.db.exists(SPHERE_DOCTYPE, {"sphere_number": number}):
			# The number is taken by a sphere the user named differently: keep theirs
			continue
		frappe.get_doc({"doctype": SPHERE_DOCTYPE, "sphere_number": number, "sphere_name": name}).insert(
			ignore_permissions=True  # standard master data, created by the setup
		)


def ensure_sphere_dimension(company):
	"""
	The Accounting Dimension on Sphere, with Sammelposten as the company's default.

	Returns its fieldname on GL Entry and the vouchers ("sphere" unless renamed).
	ERPNext adds the dimension fields to the accounting doctypes in a background job.
	"""
	name = frappe.db.get_value("Accounting Dimension", {"document_type": SPHERE_DOCTYPE}, "name")
	dimension = frappe.get_doc("Accounting Dimension", name) if name else None
	if not dimension:
		dimension = frappe.get_doc({"doctype": "Accounting Dimension", "document_type": SPHERE_DOCTYPE})

	if not any(row.company == company for row in dimension.get("dimension_defaults") or []):
		default = DEFAULT_SPHERE if frappe.db.exists(SPHERE_DOCTYPE, DEFAULT_SPHERE) else None
		dimension.append(
			"dimension_defaults",
			{"company": company, "reference_document": SPHERE_DOCTYPE, "default_dimension": default},
		)
		dimension.flags.ignore_permissions = True  # set up for the company by the app
		dimension.save()

	return dimension.fieldname


def set_kost1_from_sphere(company, fieldname):
	"""KOST1 from the sphere in the company's DATEV Settings, unless KOST1 or KOST2 is already set."""
	if not fieldname or not frappe.db.exists("DATEV Settings", company):
		return
	sources = frappe.db.get_value("DATEV Settings", company, ["kost1_source", "kost2_source"])
	if fieldname in sources or sources[0]:
		return
	frappe.db.set_value("DATEV Settings", company, "kost1_source", fieldname)


def get_sphere_fieldname():
	"""Fieldname of the sphere dimension, or None if it is not set up."""
	return frappe.db.get_value(
		"Accounting Dimension", {"document_type": SPHERE_DOCTYPE, "disabled": 0}, "fieldname"
	)


def default_kost1_for_new_settings(settings):
	"""New DATEV Settings of an SKR42 company take KOST1 from the sphere, as DATEV's SKR42 does."""
	if settings.get("kost1_source") or settings.get("kost2_source") or not is_skr42_company(settings.client):
		return
	fieldname = get_sphere_fieldname()
	if fieldname:
		settings.kost1_source = fieldname
