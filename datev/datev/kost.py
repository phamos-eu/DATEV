# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
KOST1 / KOST2 in the Buchungsstapel from a booking dimension (GitLab #83).

DATEV Settings name a GL Entry field per KOST column: Cost Center, Project or
any Accounting Dimension, e.g. the Sphäre of a non-profit on SKR42. The export
writes the row's DATEV code into that column: a row of the KOST Codes table,
else the record's number (Sphere number, Cost Center number), else its name.
Nothing is set up by default, except for SKR42 companies (see datev.datev.sphere).
"""

import re

import frappe
from frappe import _


KOST_COLUMNS = {
	"kost1_source": "KOST1 - Kostenstelle",
	"kost2_source": "KOST2 - Kostenstelle",
}

# Hidden row keys that carry the raw value from the query and the grouping to
# apply_kost_columns; like every "_datev_" key they never reach the CSV
KOST_ROW_KEYS = {
	"KOST1 - Kostenstelle": "_datev_kost1",
	"KOST2 - Kostenstelle": "_datev_kost2",
}

# DATEV Buchungsstapel fields 37/38: letters, digits, underscore and space, at most 36
KOST_MAX_LENGTH = 36
KOST_CODE_PATTERN = re.compile(r"^[\w ]{1,36}$")
KOST_INVALID_CHARACTERS = re.compile(r"[^\w ]")

# Number field of a source doctype: DATEV Kostenstellen are numbers, and ERPNext
# keeps one on Cost Center; the Sphere of SKR42 carries DATEV's sphere number
KOST_NUMBER_FIELDS = {
	"Cost Center": "cost_center_number",
	"Sphere": "sphere_number",
}

STANDARD_KOST_SOURCES = {
	"cost_center": "Cost Center",
	"project": "Project",
}

FIELDNAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

# Zusatzinformation label per KOST source field (GitLab #106)
ZUSATZINFO_LABEL_FIELDS = {
	"kost1_source": "kost1_zusatzinfo_label",
	"kost2_source": "kost2_zusatzinfo_label",
}
ZUSATZINFO_SLOTS = 20
ZUSATZINFO_ART_MAX_LENGTH = 20
ZUSATZINFO_INHALT_MAX_LENGTH = 210
# Cost Center has no title field in its meta, but a name without the company abbreviation
TITLE_FIELDS = {"Cost Center": "cost_center_name"}
LINE_BREAKS = re.compile(r"\s*[\r\n]+\s*")


@frappe.whitelist()
def get_kost_source_options():
	"""Fields a KOST column can come from: [{"value": fieldname, "label": label, "doctype": doctype}]."""
	frappe.has_permission("DATEV Settings", throw=True)
	return [
		{"value": fieldname, "label": _(doctype), "doctype": doctype}
		for fieldname, doctype in get_kost_source_doctypes().items()
	]


def get_kost_source_doctypes():
	"""{GL Entry fieldname: linked doctype} for Cost Center, Project and enabled Accounting Dimensions."""
	sources = dict(STANDARD_KOST_SOURCES)
	for dimension in frappe.get_all(
		"Accounting Dimension",
		filters={"disabled": 0},
		fields=["fieldname", "document_type"],
		order_by="document_type",
	):
		if dimension.fieldname and dimension.document_type:
			sources[dimension.fieldname] = dimension.document_type
	return sources


def validate_kost_settings(settings):
	"""Check the KOST sources, the Zusatzinformation labels and the code table of a DATEV Settings document."""
	for label_field in ZUSATZINFO_LABEL_FIELDS.values():
		label = (settings.get(label_field) or "").strip()
		settings.set(label_field, label)
		if len(label) > ZUSATZINFO_ART_MAX_LENGTH:
			frappe.throw(
				_("{0}: DATEV allows at most {1} characters, {2} has {3}.").format(
					_(settings.meta.get_label(label_field)),
					ZUSATZINFO_ART_MAX_LENGTH,
					frappe.bold(frappe.utils.escape_html(label)),
					len(label),
				)
			)

	sources = get_kost_source_doctypes()
	chosen = {}
	for fieldname in KOST_COLUMNS:
		source = settings.get(fieldname)
		if not source:
			continue
		if source not in sources or not frappe.db.has_column("GL Entry", source):
			frappe.throw(
				_("{0}: {1} is neither Cost Center, Project nor an enabled Accounting Dimension.").format(
					_(settings.meta.get_label(fieldname)), source
				)
			)
		chosen[fieldname] = source

	if len(set(chosen.values())) < len(chosen):
		frappe.throw(_("KOST1 and KOST2 cannot come from the same field."))

	source_doctypes = {sources[source] for source in chosen.values()}
	seen = set()
	for row in settings.get("kost_codes") or []:
		if row.link_doctype not in source_doctypes:
			frappe.throw(
				_(
					"Row {0} of KOST Codes: {1} is not a KOST source. Choose it in KOST1 from or KOST2 from."
				).format(row.idx, row.link_doctype)
			)
		if not KOST_CODE_PATTERN.match(row.kost_code or ""):
			frappe.throw(
				_(
					"Row {0} of KOST Codes: DATEV Code {1} may only hold letters, digits, underscore and spaces, at most 36 characters."
				).format(row.idx, frappe.bold(row.kost_code or ""))
			)
		key = (row.link_doctype, row.link_name)
		if key in seen:
			frappe.throw(_("Row {0} of KOST Codes: {1} {2} appears twice.").format(row.idx, *key))
		seen.add(key)


def get_kost_config(company):
	"""
	{KOST column: (GL Entry fieldname, {value: DATEV code})} of the company.

	Empty when the company has no DATEV Settings or no KOST source. The grouping
	asks once per item and JE row, so the result is kept for the request, keyed
	by the settings' modified: a saved change is seen at once. Only companies
	that have settings are remembered; without settings the export is refused.
	"""
	if not company:
		return {}

	cache = getattr(frappe.local, "datev_kost_config", None)
	if cache is None:
		cache = frappe.local.datev_kost_config = {}
	if company not in cache.setdefault("companies", set()):
		if not frappe.db.exists("DATEV Settings", company):
			return {}
		cache["companies"].add(company)

	settings = frappe.get_cached_doc("DATEV Settings", company)
	key = (company, str(settings.modified))
	if key not in cache:
		cache[key] = build_kost_config(settings)
	return cache[key]


def build_kost_config(settings):
	sources = None
	config = {}
	for fieldname, column in KOST_COLUMNS.items():
		source = settings.get(fieldname)
		if not source:
			continue
		# The name goes into SQL as a column: only known, existing fieldnames
		if not FIELDNAME_PATTERN.match(source):
			continue
		sources = sources if sources is not None else get_kost_source_doctypes()
		if source not in sources or not frappe.db.has_column("GL Entry", source):
			continue

		link_doctype = sources[source]
		codes = get_kost_numbers(link_doctype)
		# A row in KOST Codes overrides the number
		codes.update(
			{
				row.link_name: row.kost_code
				for row in settings.get("kost_codes") or []
				if row.link_doctype == link_doctype and row.link_name and row.kost_code
			}
		)
		config[column] = (source, codes)
	return config


def get_kost_numbers(link_doctype):
	"""{record name: number} of a source doctype that keeps a DATEV number, e.g. Sphere 3 Zweckbetrieb."""
	number_field = KOST_NUMBER_FIELDS.get(link_doctype)
	if not number_field or not frappe.get_meta(link_doctype).has_field(number_field):
		return {}
	return {
		row.name: row.get(number_field)
		for row in frappe.get_all(
			link_doctype, filters={number_field: ("is", "set")}, fields=["name", number_field]
		)
		if KOST_CODE_PATTERN.match(row.get(number_field) or "")
	}


def get_kost_config_from_filters(filters):
	return get_kost_config((filters or {}).get("company"))


def get_kost_query_fields(filters):
	"""Extra SELECT fields that carry the KOST values of each GL Entry."""
	return "".join(
		", gl.`{fieldname}` as '{key}'".format(fieldname=fieldname, key=KOST_ROW_KEYS[column])
		for column, (fieldname, _codes) in get_kost_config_from_filters(filters).items()
	)


def set_kost_values(row, source_row, filters):
	"""Copy the KOST values of a voucher child row (item, JE account) onto an export row."""
	for column, (fieldname, _codes) in get_kost_config_from_filters(filters).items():
		row[KOST_ROW_KEYS[column]] = source_row.get(fieldname) or None


def get_kost_grouping_key(source_row, filters):
	"""KOST values of a child row, so rows of different spheres stay apart when grouped."""
	return tuple(
		source_row.get(fieldname) or ""
		for fieldname, _codes in get_kost_config_from_filters(filters).values()
	)


def to_kost_code(value, codes):
	"""DATEV code of a dimension value: KOST Codes row or the record's number, else the value made DATEV-safe."""
	if not value:
		return ""
	if value in codes:
		return codes[value]
	return KOST_INVALID_CHARACTERS.sub("", str(value)).strip()[:KOST_MAX_LENGTH].strip()


def apply_kost_columns(transactions, filters):
	"""Write the KOST1/KOST2 columns from the hidden KOST values of each row."""
	config = get_kost_config_from_filters(filters)
	if not config:
		return transactions

	for row in transactions:
		for column, (_fieldname, codes) in config.items():
			key = KOST_ROW_KEYS[column]
			if key in row:
				row[column] = to_kost_code(row.get(key), codes)
	return apply_kost_zusatzinfo(transactions, filters)


def get_kost_zusatzinfo(company):
	"""{KOST column: (Zusatzinformation label, linked doctype)} for KOST columns that have a label."""
	config = get_kost_config(company)
	if not config or not frappe.db.exists("DATEV Settings", company):
		return {}

	settings = frappe.get_cached_doc("DATEV Settings", company)
	sources = get_kost_source_doctypes()
	zusatzinfo = {}
	for fieldname, column in KOST_COLUMNS.items():
		label = (settings.get(ZUSATZINFO_LABEL_FIELDS[fieldname]) or "").strip()
		if column in config and label:
			zusatzinfo[column] = (label[:ZUSATZINFO_ART_MAX_LENGTH], sources.get(config[column][0]))
	return zusatzinfo


def get_kost_titles(transactions, zusatzinfo):
	"""{(doctype, name): title} of every KOST value in the export, one query per doctype."""
	names_by_doctype = {}
	for column, (_label, doctype) in zusatzinfo.items():
		names_by_doctype.setdefault(doctype, set()).update(
			row.get(KOST_ROW_KEYS[column]) for row in transactions if row.get(KOST_ROW_KEYS[column])
		)

	titles = {}
	for doctype, names in names_by_doctype.items():
		if not doctype or not names:
			continue
		title_field = frappe.get_meta(doctype).title_field or TITLE_FIELDS.get(doctype)
		if title_field and title_field != "name" and frappe.db.has_column(doctype, title_field):
			for name, title in frappe.get_all(
				doctype, filters={"name": ("in", list(names))}, fields=["name", title_field], as_list=True
			):
				titles[(doctype, name)] = title
	return titles


def to_zusatzinfo_inhalt(title):
	"""One line of at most 210 characters."""
	return LINE_BREAKS.sub(" ", str(title)).strip()[:ZUSATZINFO_INHALT_MAX_LENGTH].strip()


def set_kost_zusatzinfo(row, label, inhalt):
	"""Write the pair into the first free Zusatzinformation slot of the row."""
	for n in range(1, ZUSATZINFO_SLOTS + 1):
		art_column = f"Zusatzinformation - Art {n}"
		inhalt_column = f"Zusatzinformation - Inhalt {n}"
		if not row.get(art_column) and not row.get(inhalt_column):
			row[art_column] = label
			row[inhalt_column] = inhalt
			return


def apply_kost_zusatzinfo(transactions, filters):
	"""
	Label and title of the KOST values as Zusatzinformation (GitLab #106).

	For each KOST column with a label in DATEV Settings, a row with a value gets
	the label as Art and the value's title (e.g. the project name) as Inhalt in
	the next free slot, KOST1 first. Without labels nothing changes.
	"""
	zusatzinfo = get_kost_zusatzinfo((filters or {}).get("company"))
	if not zusatzinfo:
		return transactions

	titles = get_kost_titles(transactions, zusatzinfo)
	for row in transactions:
		for column, (label, doctype) in zusatzinfo.items():
			value = row.get(KOST_ROW_KEYS[column])
			if not value:
				continue
			inhalt = to_zusatzinfo_inhalt(titles.get((doctype, value)) or value)
			if inhalt:
				set_kost_zusatzinfo(row, label, inhalt)
	return transactions
