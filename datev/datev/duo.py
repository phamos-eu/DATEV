# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt
"""
Belege for DATEV Unternehmen online (DUO): document package and Beleglink.

The PDFs of the exported documents go to DUO as a document package of the
DATEV XML-Schnittstelle online v6.0: a ZIP with one document.xml and the PDF
files, uploaded with DATEV Belegtransfer (GitLab #37). Each document carries a
GUID that is created once and stored on the voucher (GitLab #36). The EXTF
Buchungsstapel points every booking of that voucher to its PDF through
Beleglink #20 = BEDI "<GUID>" (GitLab #38).

Only documents (no ledger data) are sent, so the bookings still come from the
Buchungsstapel and nothing is booked twice.
"""

import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import getdate, now_datetime


BELEGE_TRANSFER_PACKAGE = "Document Package"

# Document types the Buchungsstapel exports with their own query (see get_transactions).
BELEGE_DOCUMENT_TYPES = ("Sales Invoice", "Purchase Invoice", "Journal Entry", "Payment Entry")
# Payment rows of these vouchers link the Beleg of the invoice they settle (#110)
PAYMENT_VOUCHER_TYPES = ("Payment Entry", "Journal Entry")
SETTLED_DOCUMENT_TYPES = ("Sales Invoice", "Purchase Invoice")

GUID_FIELD = "custom_datev_guid"
PACKAGE_FIELD = "custom_duo_package"
PACKAGE_DATE_FIELD = "custom_duo_package_date"

PDF_SOURCE_ATTACHED = "Attached PDFs"
PDF_SOURCE_PRINT = "Print Format"
PDF_SOURCE_ATTACHED_ELSE_PRINT = "Attached PDFs, else Print Format"

STATUS_INCLUDED = "Included"
STATUS_NO_PDF = "No PDF"
STATUS_FAILED = "Failed"

BELEGE_QUEUED = "Queued"
BELEGE_GENERATING = "Generating"
BELEGE_GENERATED = "Generated"
BELEGE_FAILED = "Failed"

# document@type in document.xml
BELEGKREIS_TYPES = {"Rechnungseingang": "1", "Rechnungsausgang": "2"}

# Limits of the XML-Schnittstelle online (Document_v060.xsd and the DATEV text)
MAX_DOCUMENTS_PER_PACKAGE = 4999  # XSD; the DATEV text says 5,000
MAX_FILES_PER_DOCUMENT = 50
MAX_FILE_BYTES = 20 * 1024 * 1024
# DATEV recommends packages of at most 100 MB (technical maximum 465 MB)
MAX_PACKAGE_BYTES = 100 * 1024 * 1024
REPOSITORY_LEVEL_MAX_LENGTH = 30
GENERATING_SYSTEM_MAX_LENGTH = 40
# Folder names: letters (with umlauts), digits, space and a few separators.
# DUO rejects characters outside its allow-list, so keep to a safe subset.
REPOSITORY_NAME_PATTERN = re.compile(r"^[\w .,&()+\-/]+$")

DOCUMENT_NAMESPACE = "http://xml.datev.de/bedi/tps/document/v06.0"
XSI_NAMESPACE = "http://www.w3.org/2001/XMLSchema-instance"
DOCUMENT_SCHEMA_LOCATION = f"{DOCUMENT_NAMESPACE} Document_v060.xsd"
XML_DECLARATION = b'<?xml version="1.0" encoding="utf-8"?>\n'

BELEGE_REALTIME_EVENT = "datev_belege_status"


# --- Settings ---------------------------------------------------------------


def get_belege_settings(company):
	"""
	Belege settings of the company, or None when it sends no document package.

	Returns a dict with generating_system and mappings {document type: row}.
	"""
	if not company or not frappe.db.exists("DATEV Settings", company):
		return None
	settings = frappe.get_cached_doc("DATEV Settings", company)
	if settings.get("belege_transfer") != BELEGE_TRANSFER_PACKAGE:
		return None
	return frappe._dict(
		generating_system=(settings.get("duo_generating_system") or "ERPNext")[:GENERATING_SYSTEM_MAX_LENGTH],
		mappings={row.document_type: row for row in settings.get("duo_document_mappings") or []},
	)


def validate_belege_settings(settings):
	"""DATEV Settings.validate: the mapping must lead to a valid document.xml."""
	if settings.get("belege_transfer") != BELEGE_TRANSFER_PACKAGE:
		return

	rows = settings.get("duo_document_mappings") or []
	if not rows:
		frappe.throw(
			_("Belege Transfer {0} needs at least one row in {1}.").format(
				_(BELEGE_TRANSFER_PACKAGE), _(settings.meta.get_label("duo_document_mappings"))
			)
		)

	seen = set()
	for row in rows:
		prefix = _("Belege per Document Type, row {0}").format(row.idx)
		if row.document_type in seen:
			frappe.throw(_("{0}: {1} appears twice.").format(prefix, _(row.document_type)))
		seen.add(row.document_type)

		if row.pdf_source == PDF_SOURCE_ATTACHED:
			row.print_format = None
		elif row.print_format:
			print_format_doctype = frappe.db.get_value("Print Format", row.print_format, "doc_type")
			if print_format_doctype != row.document_type:
				frappe.throw(
					_("{0}: Print Format {1} is for {2}, not for {3}.").format(
						prefix,
						frappe.bold(row.print_format),
						_(print_format_doctype or ""),
						_(row.document_type),
					)
				)

		validate_repository_levels(row, prefix)


def validate_repository_levels(row, prefix):
	levels = [cstr_strip(row.get(f"repository_level_{level}")) for level in (1, 2, 3)]
	for level, value in enumerate(levels, start=1):
		row.set(f"repository_level_{level}", value)
		if not value:
			continue
		if level > 1 and not levels[level - 2]:
			frappe.throw(
				_("{0}: fill the folder levels from Kategorie downwards, without gaps.").format(prefix)
			)
		resolved = resolve_repository_name(value, "2026-01-01")
		if len(resolved) > REPOSITORY_LEVEL_MAX_LENGTH:
			frappe.throw(
				_("{0}: the folder name {1} is longer than {2} characters.").format(
					prefix, frappe.bold(value), REPOSITORY_LEVEL_MAX_LENGTH
				)
			)
		if not REPOSITORY_NAME_PATTERN.match(resolved):
			frappe.throw(
				_(
					"{0}: the folder name {1} may only hold letters, digits, spaces and . , & ( ) + - /"
				).format(prefix, frappe.bold(value))
			)


def resolve_repository_name(value, period_date):
	period_date = getdate(period_date)
	return value.replace("{YYYY}", f"{period_date.year:04d}").replace("{MM}", f"{period_date.month:02d}")


def cstr_strip(value):
	return (value or "").strip()


# --- Selection, GUIDs and Beleglink (at export time) ------------------------


def link_belege(transactions, filters):
	"""
	Write the Beleglink of every row whose document has a DATEV GUID (GitLab #38).

	With filters["assign_datev_guids"] (the DATEV export, not the preview), the
	documents of the batch are planned for the Belege package first: those with
	a PDF get a GUID, the plan goes to filters["belege_plan"]. A document without
	a PDF gets no GUID and therefore no link, so DATEV never points to a missing
	file.

	A payment row without a Beleg of its own links the Beleg of the invoice it
	settles (Beleginfo - Art 2 / Inhalt 2), as DATEV exports do: the Steuerberater
	opens the invoice from the payment (GitLab #110).
	"""
	belege_settings = get_belege_settings(filters.get("company"))
	if not belege_settings:
		return transactions

	documents = get_row_documents(transactions, belege_settings.mappings)
	plan = None
	if filters.get("assign_datev_guids"):
		plan = plan_belege(documents, belege_settings.mappings)
		assign_guids(
			[
				(entry.reference_doctype, entry.reference_name)
				for entry in plan
				if entry.status == STATUS_INCLUDED
			]
		)

	guids = get_guids(documents + get_settled_documents(transactions))
	if plan is not None:
		for entry in plan:
			entry.guid = guids.get((entry.reference_doctype, entry.reference_name)) or ""
		filters["belege_plan"] = plan

	for row in transactions:
		guid = guids.get(get_row_document(row)) or guids.get(get_settled_document(row))
		if guid and not row.get("Beleglink"):
			row["Beleglink"] = make_beleglink(guid)
	return transactions


def get_settled_document(row):
	"""
	The invoice a payment row settles, or None.

	Only payment vouchers borrow the invoice's link. A credit note or a Storno
	row also carries the original in Beleginfo - Art 2, but is a Beleg of its own.
	A net payment line for several invoices has no reference, so it gets no link.
	"""
	if row.get("Beleginfo - Art 1") not in PAYMENT_VOUCHER_TYPES:
		return None
	settled = (row.get("Beleginfo - Art 2"), row.get("Beleginfo - Inhalt 2"))
	if settled[0] not in SETTLED_DOCUMENT_TYPES or not settled[1]:
		return None
	return settled


def get_settled_documents(transactions):
	"""
	Invoices settled by the batch's payment rows, once each.

	Their GUIDs are only read, never created: an invoice gets its GUID when its
	own period is exported with its PDF.
	"""
	settled = {}
	for row in transactions:
		document = get_settled_document(row)
		if document:
			settled[document] = None
	return list(settled)


def make_beleglink(guid):
	"""BEDI = DATEV Unternehmen online. The CSV writer doubles the inner quotes."""
	return f'BEDI "{guid}"'


def get_row_document(row):
	return (row.get("Beleginfo - Art 1"), row.get("Beleginfo - Inhalt 1"))


def get_row_documents(transactions, mappings):
	"""(doctype, name) of the rows' vouchers whose type is mapped, in row order, once each."""
	documents = {}
	for row in transactions:
		doctype, name = get_row_document(row)
		if doctype in mappings and name:
			documents[(doctype, name)] = None
	return list(documents)


def plan_belege(documents, mappings):
	"""
	One plan entry per submitted document: Included when a PDF can be made, else No PDF.

	Cancelled documents get no new entry: a Storno needs no new Beleg, and one sent
	before keeps its GUID and link.
	"""
	plan = []
	for doctype, names in group_by_doctype(documents).items():
		submitted = set(
			frappe.get_all(doctype, filters={"name": ("in", names), "docstatus": 1}, pluck="name")
		)
		names = [name for name in names if name in submitted]
		mapping = mappings[doctype]
		attached = get_attached_pdfs(doctype, names) if mapping.pdf_source != PDF_SOURCE_PRINT else {}
		for name in names:
			if mapping.pdf_source == PDF_SOURCE_ATTACHED and not attached.get(name):
				status, message = STATUS_NO_PDF, _("No PDF attached")
			else:
				status, message = STATUS_INCLUDED, ""
			plan.append(
				frappe._dict(
					reference_doctype=doctype,
					reference_name=name,
					status=status,
					message=message,
					guid="",
					file_count=0,
					package_no=0,
				)
			)
	return plan


def group_by_doctype(documents):
	grouped = {}
	for doctype, name in documents:
		grouped.setdefault(doctype, []).append(name)
	return grouped


def get_attached_pdfs(doctype, names):
	"""{name: [File rows]} of the PDF files attached to the documents, oldest first."""
	if not names:
		return {}
	files = frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": doctype,
			"attached_to_name": ("in", names),
			"is_folder": 0,
		},
		fields=["name", "file_name", "file_url", "file_size", "attached_to_name"],
		order_by="creation asc, name asc",
	)
	attached = {}
	for file in files:
		if is_pdf_file_name(file.file_name or file.file_url):
			attached.setdefault(file.attached_to_name, []).append(file)
	return attached


def is_pdf_file_name(file_name):
	return (file_name or "").lower().endswith(".pdf")


def assign_guids(documents):
	"""
	Give each document a DATEV GUID unless it has one; an existing GUID never changes.

	The UPDATE only fills an empty field, so two exports running at once cannot
	give one document two GUIDs. The modified date stays as it is.
	"""
	for doctype, name in documents:
		if doctype not in BELEGE_DOCUMENT_TYPES:
			continue
		frappe.db.sql(
			f"""UPDATE `tab{doctype}` SET `{GUID_FIELD}` = %(guid)s
			WHERE name = %(name)s AND IFNULL(`{GUID_FIELD}`, '') = ''""",
			{"guid": str(uuid.uuid4()), "name": name},
		)


def get_guids(documents):
	guids = {}
	for doctype, names in group_by_doctype(documents).items():
		if doctype not in BELEGE_DOCUMENT_TYPES:
			continue
		for row in frappe.get_all(
			doctype,
			filters={"name": ("in", names), GUID_FIELD: ("is", "set")},
			fields=["name", GUID_FIELD],
		):
			guids[(doctype, row.name)] = row.get(GUID_FIELD)
	return guids


def set_export_belege(export_doc, plan):
	"""Store the plan on the DATEV Export; returns True when a package has to be built."""
	export_doc.set("belege", [])
	for entry in sorted(plan, key=lambda entry: entry.status == STATUS_INCLUDED):
		export_doc.append(
			"belege",
			{
				"reference_doctype": entry.reference_doctype,
				"reference_name": entry.reference_name,
				"status": entry.status,
				"guid": entry.guid,
				"message": entry.message,
			},
		)
	included = sum(1 for entry in plan if entry.status == STATUS_INCLUDED)
	export_doc.belege_document_count = included
	export_doc.belege_missing_count = len(plan) - included
	export_doc.belege_status = BELEGE_QUEUED if included else BELEGE_GENERATED
	return bool(included)


# --- Package (background job) ------------------------------------------------


def enqueue_belege_package(export_name):
	frappe.enqueue(
		"datev.datev.duo.build_belege_package",
		queue="long",
		timeout=3600,
		enqueue_after_commit=True,
		job_id=f"datev_belege::{export_name}",
		deduplicate=True,
		export_name=export_name,
	)


@frappe.whitelist(methods=["POST"])
def rebuild_belege_package(export_name):
	"""Build the Belege package of an export again, e.g. after a failed run."""
	from datev.datev.report.datev.datev import check_datev_access

	export_doc = frappe.get_doc("DATEV Export", export_name)
	check_datev_access(export_doc.company)
	export_doc.check_permission("read")
	if export_doc.belege_status not in (BELEGE_GENERATED, BELEGE_FAILED):
		frappe.throw(_("The Belege package of {0} is being built already.").format(export_name))
	if not get_belege_settings(export_doc.company):
		frappe.throw(_("Belege Transfer is off in the DATEV Settings of {0}.").format(export_doc.company))

	export_doc.db_set({"belege_status": BELEGE_QUEUED, "belege_error": ""}, notify=True)
	enqueue_belege_package(export_name)
	return BELEGE_QUEUED


def build_belege_package(export_name):
	export_doc = frappe.get_doc("DATEV Export", export_name)
	export_doc.db_set("belege_status", BELEGE_GENERATING, notify=True)
	frappe.db.commit()
	try:
		belege_settings = get_belege_settings(export_doc.company)
		if not belege_settings:
			frappe.throw(_("Belege Transfer is off in the DATEV Settings of {0}.").format(export_doc.company))
		# Old ZIPs go only after the new ones exist: a failed rebuild keeps them
		old_files = (export_doc.belege_files or "").splitlines()
		files = write_belege_packages(export_doc, belege_settings)
		remove_package_files(export_doc.name, old_files)
		export_doc.belege_files = "\n".join(file.file_url for file in files)
		export_doc.belege_document_count = sum(
			1 for row in export_doc.belege if row.status == STATUS_INCLUDED
		)
		export_doc.belege_missing_count = len(export_doc.belege) - export_doc.belege_document_count
		export_doc.belege_status = BELEGE_GENERATED
		export_doc.belege_error = ""
		export_doc.save(ignore_permissions=True)
		mark_documents_packaged(export_doc)
		frappe.db.commit()
	except Exception as error:
		frappe.db.rollback()
		frappe.log_error(
			title=_("DATEV Belege package failed"),
			reference_doctype="DATEV Export",
			reference_name=export_name,
		)
		frappe.db.set_value(
			"DATEV Export",
			export_name,
			{"belege_status": BELEGE_FAILED, "belege_error": frappe.as_unicode(error)},
		)
		frappe.db.commit()
	finally:
		frappe.publish_realtime(
			BELEGE_REALTIME_EVENT,
			{"name": export_name},
			doctype="DATEV Export",
			docname=export_name,
		)


def remove_package_files(export_name, file_urls):
	"""Delete the package ZIPs of an earlier run of this export."""
	for file_url in file_urls:
		file_name = frappe.db.get_value(
			"File",
			{"file_url": file_url, "attached_to_doctype": "DATEV Export", "attached_to_name": export_name},
		)
		if file_name:
			frappe.delete_doc("File", file_name, ignore_permissions=True)


def write_belege_packages(export_doc, belege_settings):
	"""Build the PDFs of the Included rows and write them into one or more package ZIPs."""
	builder = PackageBuilder(export_doc, belege_settings)
	try:
		for row in export_doc.belege:
			if row.status not in (STATUS_INCLUDED, STATUS_FAILED):
				continue
			mapping = belege_settings.mappings.get(row.reference_doctype)
			try:
				if not mapping:
					raise BelegeDocumentError(
						_("{0} is no longer in Belege per Document Type.").format(_(row.reference_doctype))
					)
				if not row.guid:
					raise BelegeDocumentError(_("The document has no DATEV GUID."))
				pdfs = get_document_pdfs(row.reference_doctype, row.reference_name, mapping)
				builder.add(row, mapping, pdfs)
				row.status, row.message = STATUS_INCLUDED, ""
			except BelegeDocumentError as error:
				row.status, row.message, row.file_count, row.package_no = STATUS_FAILED, str(error), 0, 0
		return builder.finish()
	except Exception:
		builder.abort()
		raise


class BelegeDocumentError(Exception):
	"""A single document cannot go into the package; the others still do."""


def get_document_pdfs(doctype, name, mapping):
	"""[(content bytes)] of the document's PDFs as the mapping says."""
	pdfs = []
	if mapping.pdf_source != PDF_SOURCE_PRINT:
		for file in get_attached_pdfs(doctype, [name]).get(name, [])[:MAX_FILES_PER_DOCUMENT]:
			content = frappe.get_doc("File", file.name).get_content()
			if isinstance(content, str):
				content = content.encode()
			pdfs.append(content)

	if not pdfs and mapping.pdf_source != PDF_SOURCE_ATTACHED:
		print_format = mapping.print_format or frappe.get_meta(doctype).default_print_format or "Standard"
		try:
			pdfs.append(frappe.get_print(doctype, name, print_format=print_format, as_pdf=True))
		except Exception as error:
			raise BelegeDocumentError(_("Printing failed: {0}").format(frappe.as_unicode(error))) from error

	if not pdfs:
		raise BelegeDocumentError(_("No PDF attached"))
	for content in pdfs:
		if len(content) > MAX_FILE_BYTES:
			raise BelegeDocumentError(_("A PDF is larger than 20 MB, the DATEV limit per file."))
	if sum(len(content) for content in pdfs) > MAX_PACKAGE_BYTES:
		raise BelegeDocumentError(_("The PDFs together are larger than 100 MB, the size of one package."))
	return pdfs


class PackageBuilder:
	"""
	Fill package ZIPs one document at a time and start a new one at the limits.

	A package holds at most MAX_DOCUMENTS_PER_PACKAGE documents and about
	MAX_PACKAGE_BYTES of PDFs. All files sit in the ZIP root, named by GUID.
	"""

	def __init__(self, export_doc, belege_settings):
		self.export_doc = export_doc
		self.belege_settings = belege_settings
		self.files = []
		self.package_no = 0
		self._start()

	def _start(self):
		self.buffer = BytesIO()
		self.zip = zipfile.ZipFile(self.buffer, mode="w", compression=zipfile.ZIP_DEFLATED)
		self.documents = []
		self.size = 0

	def add(self, row, mapping, pdfs):
		size = sum(len(content) for content in pdfs)
		if self.documents and (
			len(self.documents) >= MAX_DOCUMENTS_PER_PACKAGE or self.size + size > MAX_PACKAGE_BYTES
		):
			self._close()
			self._start()

		file_names = [get_pdf_file_name(row.guid, index) for index in range(len(pdfs))]
		for file_name, content in zip(file_names, pdfs, strict=True):
			self.zip.writestr(file_name, content)
		self.documents.append(
			frappe._dict(
				guid=row.guid,
				type=BELEGKREIS_TYPES.get(mapping.belegkreis or ""),
				file_names=file_names,
				repository=get_repository_levels(mapping, self.export_doc.from_date),
			)
		)
		self.size += size
		row.file_count = len(pdfs)
		row.package_no = self.package_no + 1

	def _close(self):
		self.package_no += 1
		self.zip.writestr(
			"document.xml",
			build_document_xml(self.documents, self.belege_settings.generating_system),
		)
		self.zip.close()
		self.files.append(save_package_file(self.export_doc, self.package_no, self.buffer.getvalue()))

	def abort(self):
		"""Close the open ZIP without saving it, so nothing is left half written."""
		self.zip.close()

	def finish(self):
		if self.documents:
			self._close()
		return self.files


def get_pdf_file_name(guid, index):
	"""ASCII-only file names, as DUO requires: <GUID>.pdf, <GUID>_2.pdf, ..."""
	return f"{guid}.pdf" if index == 0 else f"{guid}_{index + 1}.pdf"


def get_repository_levels(mapping, period_date):
	levels = []
	for level in (1, 2, 3):
		value = cstr_strip(mapping.get(f"repository_level_{level}"))
		if not value:
			break
		levels.append(resolve_repository_name(value, period_date)[:REPOSITORY_LEVEL_MAX_LENGTH])
	return levels


def build_document_xml(documents, generating_system, created=None):
	"""
	document.xml per Document_v060.xsd.

	No Berater/Mandant numbers in the header: DATEV asks for them at upload and
	advises against sending them. Elements follow the XSD order; empty
	attributes are left out.
	"""
	ET.register_namespace("", DOCUMENT_NAMESPACE)
	ET.register_namespace("xsi", XSI_NAMESPACE)
	ns = f"{{{DOCUMENT_NAMESPACE}}}"

	archive = ET.Element(
		f"{ns}archive",
		{
			f"{{{XSI_NAMESPACE}}}schemaLocation": DOCUMENT_SCHEMA_LOCATION,
			"version": "6.0",
			"generatingSystem": generating_system,
		},
	)
	header = ET.SubElement(archive, f"{ns}header")
	ET.SubElement(header, f"{ns}date").text = (created or now_datetime()).strftime("%Y-%m-%dT%H:%M:%S")

	content = ET.SubElement(archive, f"{ns}content")
	for document in documents:
		attributes = {"guid": document.guid}
		if document.type:
			attributes["type"] = document.type
		element = ET.SubElement(content, f"{ns}document", attributes)
		for file_name in document.file_names:
			ET.SubElement(element, f"{ns}extension", {f"{{{XSI_NAMESPACE}}}type": "File", "name": file_name})
		if document.repository:
			repository = ET.SubElement(element, f"{ns}repository")
			for level, name in enumerate(document.repository, start=1):
				ET.SubElement(repository, f"{ns}level", {"id": str(level), "name": name})

	# Declaration with double quotes, as in DATEV's sample files
	return XML_DECLARATION + ET.tostring(archive, encoding="unicode").encode("utf-8")


def save_package_file(export_doc, package_no, content):
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{export_doc.name}_Belege_{package_no}.zip",
			"attached_to_doctype": "DATEV Export",
			"attached_to_name": export_doc.name,
			"content": content,
			"is_private": 1,
		}
	)
	file_doc.save(ignore_permissions=True)
	return file_doc


def mark_documents_packaged(export_doc):
	"""Note on each document which package holds it; the modified date stays."""
	now = now_datetime()
	for row in export_doc.belege:
		if row.status == STATUS_INCLUDED and row.reference_doctype in BELEGE_DOCUMENT_TYPES:
			frappe.db.set_value(
				row.reference_doctype,
				row.reference_name,
				{PACKAGE_FIELD: export_doc.name, PACKAGE_DATE_FIELD: now},
				update_modified=False,
			)
