# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Belege package for DATEV Unternehmen online and the Beleglink (GitLab #36, #37, #38)."""

import os
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import today
from pypdf import PdfWriter

from datev.datev import duo
from datev.datev.report.datev.datev import (
	build_datev_export_filters,
	get_datev_csv_files,
	prepare_buchungsstapel_transactions,
)
from datev.datev.report.datev.test_datev import (
	make_company,
	make_customer_with_account,
	make_datev_settings,
	make_item,
	setup_fiscal_year,
)
from datev.datev.tests.test_export_end_to_end import export_filters


NS = {"d": duo.DOCUMENT_NAMESPACE}
XSI_TYPE = f"{{{duo.XSI_NAMESPACE}}}type"
GUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def make_pdf():
	"""A one-page blank PDF; Frappe checks uploaded PDFs with pypdf."""
	writer = PdfWriter()
	writer.add_blank_page(width=595, height=842)
	buffer = BytesIO()
	writer.write(buffer)
	return buffer.getvalue()


TINY_PDF = make_pdf()


def document(guid=None, type=None, file_names=None, repository=None):
	guid = guid or str(uuid.uuid4())
	return frappe._dict(
		guid=guid,
		type=type,
		file_names=[f"{guid}.pdf"] if file_names is None else file_names,
		repository=repository or [],
	)


class TestDocumentXml(TestCase):
	def parse(self, documents, generating_system="ERPNext"):
		xml = duo.build_document_xml(documents, generating_system, created=datetime(2026, 2, 2, 10, 15))
		self.assertTrue(xml.startswith(b'<?xml version="1.0" encoding="utf-8"?>'))
		return ET.fromstring(xml)

	def test_archive_and_header(self):
		archive = self.parse([document()])

		self.assertEqual(archive.tag, f"{{{duo.DOCUMENT_NAMESPACE}}}archive")
		self.assertEqual(archive.get("version"), "6.0")
		self.assertEqual(archive.get("generatingSystem"), "ERPNext")
		# xsd:dateTime without timezone; no Berater/Mandant numbers
		header = archive.find("d:header", NS)
		self.assertEqual([child.tag.split("}")[1] for child in header], ["date"])
		self.assertEqual(header.find("d:date", NS).text, "2026-02-02T10:15:00")

	def test_document_elements_follow_xsd_order(self):
		guid = str(uuid.uuid4())
		archive = self.parse(
			[
				document(
					guid=guid,
					type="2",
					file_names=[f"{guid}.pdf", f"{guid}_2.pdf"],
					repository=["ERPNext", "Ausgangsrechnungen 2026", "01"],
				)
			]
		)

		element = archive.find("d:content/d:document", NS)
		self.assertEqual(element.get("guid"), guid)
		self.assertEqual(element.get("type"), "2")
		self.assertEqual(
			[child.tag.split("}")[1] for child in element], ["extension", "extension", "repository"]
		)
		extensions = element.findall("d:extension", NS)
		self.assertEqual([ext.get(XSI_TYPE) for ext in extensions], ["File", "File"])
		self.assertEqual([ext.get("name") for ext in extensions], [f"{guid}.pdf", f"{guid}_2.pdf"])
		levels = element.findall("d:repository/d:level", NS)
		self.assertEqual(
			[(level.get("id"), level.get("name")) for level in levels],
			[
				("1", "ERPNext"),
				("2", "Ausgangsrechnungen 2026"),
				("3", "01"),
			],
		)

	def test_no_empty_attributes_or_elements(self):
		element = self.parse([document()]).find("d:content/d:document", NS)

		# DATEV rejects empty attributes: no type without a Belegkreis, no empty repository
		self.assertNotIn("type", element.attrib)
		self.assertIsNone(element.find("d:repository", NS))

	def test_special_characters_are_escaped(self):
		xml = duo.build_document_xml(
			[document(repository=["Müller & Söhne"])], "ERP <Next>", created=datetime(2026, 1, 1)
		)

		self.assertIn("Müller &amp; Söhne".encode(), xml)
		self.assertIn(b"ERP &lt;Next&gt;", xml)
		ET.fromstring(xml)


XSD_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "datev_xsd")
DOCUMENT_XSD = os.path.join(XSD_DIR, "Document_v060.xsd")


def get_document_schema():
	"""DATEV's Document_v060.xsd (official, stored unchanged in the test fixtures)."""
	from lxml import etree

	return etree.XMLSchema(etree.parse(DOCUMENT_XSD))


def assert_valid_document_xml(test, xml):
	from lxml import etree

	schema = get_document_schema()
	valid = schema.validate(etree.fromstring(xml))
	test.assertTrue(valid, [f"{error.line}: {error.message}" for error in schema.error_log])


class TestDocumentXmlSchema(TestCase):
	"""document.xml against DATEV's official XSD, version 6.0 (GitLab #37)."""

	def build(self, documents, generating_system="ERPNext"):
		return duo.build_document_xml(documents, generating_system, created=datetime(2026, 2, 2, 10, 15))

	def test_minimal_document(self):
		assert_valid_document_xml(self, self.build([document()]))

	def test_document_with_belegkreis_files_and_folders(self):
		guid = str(uuid.uuid4())
		xml = self.build(
			[
				document(
					guid=guid,
					type=duo.BELEGKREIS_TYPES["Rechnungseingang"],
					file_names=[duo.get_pdf_file_name(guid, index) for index in range(3)],
					repository=["ERPNext", "Eingangsrechnungen 2026", "02"],
				),
				document(type=duo.BELEGKREIS_TYPES["Rechnungsausgang"], repository=["ERPNext"]),
			]
		)
		assert_valid_document_xml(self, xml)

	def test_umlauts_and_escaped_characters(self):
		xml = self.build([document(repository=["Müller & Söhne", "Größe <30>"])], "ERPNext für Ä&Ö")
		assert_valid_document_xml(self, xml)

	def test_longest_allowed_values(self):
		xml = self.build(
			[document(repository=["x" * duo.REPOSITORY_LEVEL_MAX_LENGTH] * 3)],
			"y" * duo.GENERATING_SYSTEM_MAX_LENGTH,
		)
		assert_valid_document_xml(self, xml)

	def test_most_documents_and_files_per_package(self):
		documents = [document() for _ in range(duo.MAX_DOCUMENTS_PER_PACKAGE)]
		guid = documents[0].guid
		documents[0].file_names = [
			duo.get_pdf_file_name(guid, index) for index in range(duo.MAX_FILES_PER_DOCUMENT)
		]
		assert_valid_document_xml(self, self.build(documents))

	def test_schema_rejects_what_the_builder_must_avoid(self):
		"""The XSD check itself works: these are the mistakes the builder must not make."""
		schema = get_document_schema()
		from lxml import etree

		def is_valid(xml):
			return schema.validate(etree.fromstring(xml))

		self.assertFalse(is_valid(self.build([document(guid="not-a-guid")])))
		self.assertFalse(is_valid(self.build([document(repository=["x" * 31])])))
		self.assertFalse(is_valid(self.build([document(file_names=[])])))
		self.assertFalse(is_valid(self.build([document() for _ in range(duo.MAX_DOCUMENTS_PER_PACKAGE + 1)])))
		self.assertFalse(is_valid(self.build([document(type="3")])))


class TestHelpers(TestCase):
	def test_beleglink_is_bedi_with_guid(self):
		self.assertEqual(duo.make_beleglink("abc"), 'BEDI "abc"')

	def test_pdf_file_names_are_ascii_guid_names(self):
		guid = str(uuid.uuid4())
		self.assertEqual(duo.get_pdf_file_name(guid, 0), f"{guid}.pdf")
		self.assertEqual(duo.get_pdf_file_name(guid, 2), f"{guid}_3.pdf")

	def test_repository_placeholders(self):
		self.assertEqual(duo.resolve_repository_name("RA {YYYY}/{MM}", "2026-03-31"), "RA 2026/03")

	def test_repository_levels_stop_at_the_first_gap(self):
		mapping = frappe._dict(repository_level_1="A", repository_level_2="", repository_level_3="C")
		self.assertEqual(duo.get_repository_levels(mapping, "2026-01-01"), ["A"])


class FakeExport(frappe._dict):
	pass


class TestPackageSplit(TestCase):
	def build(self, rows, pdf_size=10):
		export_doc = FakeExport(name="DATEV-EXP-TEST", from_date="2026-01-01", belege=rows)
		settings = frappe._dict(generating_system="ERPNext")
		saved = []
		with patch.object(
			duo, "save_package_file", side_effect=lambda doc, no, content: saved.append(content)
		):
			builder = duo.PackageBuilder(export_doc, settings)
			for row in rows:
				builder.add(row, frappe._dict(belegkreis="Rechnungsausgang"), [b"x" * pdf_size])
			builder.finish()
		return [zipfile.ZipFile(BytesIO(content)) for content in saved]

	def rows(self, count):
		return [frappe._dict(guid=str(uuid.uuid4())) for _ in range(count)]

	def test_one_package_holds_document_xml_and_pdfs_in_the_root(self):
		rows = self.rows(2)
		packages = self.build(rows)

		self.assertEqual(len(packages), 1)
		names = sorted(packages[0].namelist())
		self.assertEqual(names, sorted(["document.xml", *(f"{row.guid}.pdf" for row in rows)]))
		self.assertTrue(all("/" not in name for name in names))
		self.assertEqual([row.package_no for row in rows], [1, 1])
		self.assertEqual([row.file_count for row in rows], [1, 1])

	def test_split_at_document_limit(self):
		rows = self.rows(5)
		with patch.object(duo, "MAX_DOCUMENTS_PER_PACKAGE", 2):
			packages = self.build(rows)

		self.assertEqual(len(packages), 3)
		self.assertEqual([row.package_no for row in rows], [1, 1, 2, 2, 3])
		for package in packages:
			xml = ET.fromstring(package.read("document.xml"))
			guids = {element.get("guid") for element in xml.findall("d:content/d:document", NS)}
			pdfs = {name[:-4] for name in package.namelist() if name.endswith(".pdf")}
			self.assertEqual(guids, pdfs)

	def test_split_at_size_limit(self):
		rows = self.rows(3)
		with patch.object(duo, "MAX_PACKAGE_BYTES", 25):
			packages = self.build(rows, pdf_size=10)

		self.assertEqual(len(packages), 2)
		self.assertEqual([row.package_no for row in rows], [1, 1, 2])

	def test_oversized_pdf_is_refused(self):
		mapping = frappe._dict(pdf_source=duo.PDF_SOURCE_PRINT, print_format="X")
		with (
			patch.object(duo, "MAX_FILE_BYTES", 5),
			patch.object(duo.frappe, "get_print", return_value=b"123456"),
			self.assertRaises(duo.BelegeDocumentError),
		):
			duo.get_document_pdfs("Sales Invoice", "SINV-1", mapping)


class BelegeCase(TestCase):
	"""Real invoices on the test company with Belege Transfer switched on."""

	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		self.customer = make_customer_with_account("_Test Kunde GmbH", self.company)
		make_datev_settings(self.company)
		setup_fiscal_year()
		self.item = make_item("_Test Item", self.company)
		self.income_account = frappe.db.get_value(
			"Account", {"account_number": "4200", "company": self.company.name}, "name"
		)
		self.set_belege_transfer(
			[
				{
					"document_type": "Sales Invoice",
					"pdf_source": duo.PDF_SOURCE_ATTACHED,
					"belegkreis": "Rechnungsausgang",
				}
			]
		)
		self.addCleanup(self.set_belege_transfer, None)

	def set_belege_transfer(self, mappings):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.belege_transfer = duo.BELEGE_TRANSFER_PACKAGE if mappings else ""
		settings.set("duo_document_mappings", mappings or [])
		settings.save()

	def make_invoice(self, attach_pdf=False):
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company.name,
				"customer": self.customer.name,
				"posting_date": today(),
				"due_date": today(),
				"debit_to": self.customer.accounts[0].account,
				"currency": self.company.default_currency,
				"items": [
					{
						"item_code": self.item.name,
						"qty": 1,
						"rate": 100,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()
		if attach_pdf:
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": f"{invoice.name}.pdf",
					"attached_to_doctype": "Sales Invoice",
					"attached_to_name": invoice.name,
					"content": TINY_PDF,
					"is_private": 1,
				}
			).save()
		return invoice

	def export(self, assign=True):
		filters = export_filters(self.company.name)
		if assign:
			filters["assign_datev_guids"] = 1
		rows = prepare_buchungsstapel_transactions(filters)
		return rows, filters.get("belege_plan") or []

	def rows_of(self, rows, invoice):
		return [row for row in rows if row.get("Beleginfo - Inhalt 1") == invoice.name]

	def guid_of(self, invoice):
		return frappe.db.get_value("Sales Invoice", invoice.name, duo.GUID_FIELD)


class TestBeleglink(BelegeCase):
	def test_invoice_with_pdf_gets_guid_and_beleglink(self):
		invoice = self.make_invoice(attach_pdf=True)
		modified = frappe.db.get_value("Sales Invoice", invoice.name, "modified")

		rows, plan = self.export()

		guid = self.guid_of(invoice)
		self.assertRegex(guid, GUID_PATTERN)
		invoice_rows = self.rows_of(rows, invoice)
		self.assertTrue(invoice_rows)
		self.assertTrue(all(row["Beleglink"] == f'BEDI "{guid}"' for row in invoice_rows))
		entry = next(entry for entry in plan if entry.reference_name == invoice.name)
		self.assertEqual((entry.status, entry.guid), (duo.STATUS_INCLUDED, guid))
		# Setting the GUID does not touch the document's modified date
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "modified"), modified)

	def test_guid_stays_the_same_on_the_next_export(self):
		invoice = self.make_invoice(attach_pdf=True)
		self.export()
		first = self.guid_of(invoice)

		self.export()

		self.assertEqual(self.guid_of(invoice), first)

	def test_invoice_without_pdf_gets_no_guid_and_no_link(self):
		invoice = self.make_invoice()

		rows, plan = self.export()

		self.assertFalse(self.guid_of(invoice))
		self.assertTrue(all(not row.get("Beleglink") for row in self.rows_of(rows, invoice)))
		entry = next(entry for entry in plan if entry.reference_name == invoice.name)
		self.assertEqual(entry.status, duo.STATUS_NO_PDF)

	def test_preview_assigns_no_guid(self):
		invoice = self.make_invoice(attach_pdf=True)

		_rows, plan = self.export(assign=False)

		self.assertFalse(self.guid_of(invoice))
		self.assertEqual(plan, [])

	def test_no_link_when_belege_transfer_is_off(self):
		invoice = self.make_invoice(attach_pdf=True)
		self.export()
		self.set_belege_transfer(None)

		rows, _plan = self.export()

		self.assertTrue(self.guid_of(invoice))
		self.assertTrue(all(not row.get("Beleglink") for row in self.rows_of(rows, invoice)))

	def test_guid_is_not_copied(self):
		invoice = self.make_invoice(attach_pdf=True)
		self.export()

		# Like Duplicate and Amend in the form, which leave out no_copy fields
		copy = frappe.copy_doc(frappe.get_doc("Sales Invoice", invoice.name), ignore_no_copy=False)

		self.assertFalse(copy.get(duo.GUID_FIELD))
		self.assertFalse(copy.get(duo.PACKAGE_FIELD))

	def test_buchungsstapel_csv_quotes_the_beleglink(self):
		invoice = self.make_invoice(attach_pdf=True)
		filters = build_datev_export_filters(self.company.name, today(), today())
		filters["assign_datev_guids"] = 1

		data = get_datev_csv_files(filters)

		guid = self.guid_of(invoice)
		csv = data["csv_files"][0]["csv_data"].decode("cp1252")
		lines = csv.split("\r\n")
		self.assertIn(f'"BEDI ""{guid}"""', csv)
		self.assertTrue(any(entry.reference_name == invoice.name for entry in data["belege_plan"]))
		# Beleglink is field #20 and fits ".{0,210}"
		row = next(line for line in lines[2:] if guid in line)
		fields = split_fields(row)
		self.assertEqual(len(fields), 125)
		self.assertEqual(fields[19], f'"BEDI ""{guid}"""')
		self.assertRegex(fields[19], r'^".{0,210}"$')


class TestPaymentBeleglink(BelegeCase):
	"""Payment rows link the Beleg of the invoice they settle (GitLab #110)."""

	def make_payment(self, invoice, attach_pdf=False):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		bank = frappe.db.get_value(
			"Account", {"account_number": "1800", "company": self.company.name}, "name"
		)
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=bank)
		payment.posting_date = today()
		payment.reference_no = "_Test #110"
		payment.reference_date = today()
		payment.insert()
		payment.submit()
		if attach_pdf:
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": f"{payment.name}.pdf",
					"attached_to_doctype": "Payment Entry",
					"attached_to_name": payment.name,
					"content": TINY_PDF,
					"is_private": 1,
				}
			).save()
		return payment

	def test_payment_row_links_the_invoice(self):
		invoice = self.make_invoice(attach_pdf=True)
		payment = self.make_payment(invoice)

		rows, plan = self.export()

		guid = self.guid_of(invoice)
		payment_rows = self.rows_of(rows, payment)
		self.assertTrue(payment_rows)
		self.assertTrue(all(row["Beleglink"] == f'BEDI "{guid}"' for row in payment_rows), payment_rows)
		# The payment borrows the link: it gets no GUID and is no document of the package
		self.assertFalse(frappe.db.get_value("Payment Entry", payment.name, duo.GUID_FIELD))
		self.assertFalse(any(entry.reference_name == payment.name for entry in plan))

	def test_payment_of_an_invoice_without_pdf_has_no_link(self):
		invoice = self.make_invoice()
		payment = self.make_payment(invoice)

		rows, _plan = self.export()

		self.assertTrue(all(not row.get("Beleglink") for row in self.rows_of(rows, payment)))

	def test_payment_with_its_own_pdf_keeps_its_own_link(self):
		self.set_belege_transfer(
			[
				{"document_type": "Sales Invoice", "pdf_source": duo.PDF_SOURCE_ATTACHED},
				{"document_type": "Payment Entry", "pdf_source": duo.PDF_SOURCE_ATTACHED},
			]
		)
		invoice = self.make_invoice(attach_pdf=True)
		payment = self.make_payment(invoice, attach_pdf=True)

		rows, _plan = self.export()

		own = frappe.db.get_value("Payment Entry", payment.name, duo.GUID_FIELD)
		self.assertRegex(own, GUID_PATTERN)
		self.assertNotEqual(own, self.guid_of(invoice))
		self.assertTrue(all(row["Beleglink"] == f'BEDI "{own}"' for row in self.rows_of(rows, payment)))

	def test_preview_shows_the_link_of_an_exported_invoice(self):
		invoice = self.make_invoice(attach_pdf=True)
		self.export()
		payment = self.make_payment(invoice)

		rows, _plan = self.export(assign=False)

		guid = self.guid_of(invoice)
		self.assertTrue(all(row["Beleglink"] == f'BEDI "{guid}"' for row in self.rows_of(rows, payment)))

	def test_credit_note_and_other_rows_do_not_borrow_a_link(self):
		row = {
			"Beleginfo - Art 1": "Sales Invoice",
			"Beleginfo - Inhalt 1": "SINV-RET-1",
			"Beleginfo - Art 2": "Sales Invoice",
			"Beleginfo - Inhalt 2": "SINV-1",
		}
		self.assertIsNone(duo.get_settled_document(row))
		row["Beleginfo - Art 1"] = "Payment Entry"
		self.assertEqual(duo.get_settled_document(row), ("Sales Invoice", "SINV-1"))
		row["Beleginfo - Inhalt 2"] = None
		self.assertIsNone(duo.get_settled_document(row))


class TestBelegePackageJob(BelegeCase):
	def make_export(self, plan):
		export_doc = frappe.get_doc(
			{
				"doctype": "DATEV Export",
				"company": self.company.name,
				"from_date": today(),
				"to_date": today(),
				"status": "Generated",
			}
		)
		duo.set_export_belege(export_doc, plan)
		export_doc.insert(ignore_permissions=True)
		return export_doc

	def test_package_holds_the_attached_pdf(self):
		with_pdf = self.make_invoice(attach_pdf=True)
		without_pdf = self.make_invoice()
		_rows, plan = self.export()
		plan = [entry for entry in plan if entry.reference_name in (with_pdf.name, without_pdf.name)]
		export_doc = self.make_export(plan)
		self.assertEqual(export_doc.belege_status, duo.BELEGE_QUEUED)
		self.assertEqual((export_doc.belege_document_count, export_doc.belege_missing_count), (1, 1))

		with patch.object(duo.frappe, "publish_realtime"):
			duo.build_belege_package(export_doc.name)

		export_doc.reload()
		self.assertEqual(export_doc.belege_status, duo.BELEGE_GENERATED, export_doc.belege_error)
		files = export_doc.belege_files.splitlines()
		self.assertEqual(len(files), 1)
		content = frappe.get_doc("File", {"file_url": files[0]}).get_content()
		package = zipfile.ZipFile(BytesIO(content))
		guid = self.guid_of(with_pdf)
		self.assertEqual(sorted(package.namelist()), sorted(["document.xml", f"{guid}.pdf"]))
		self.assertEqual(package.read(f"{guid}.pdf"), TINY_PDF)
		xml = ET.fromstring(package.read("document.xml"))
		element = xml.find("d:content/d:document", NS)
		self.assertEqual((element.get("guid"), element.get("type")), (guid, "2"))
		assert_valid_document_xml(self, package.read("document.xml"))

		# Only the packaged document is marked
		packaged = frappe.db.get_value(
			"Sales Invoice", with_pdf.name, [duo.PACKAGE_FIELD, duo.PACKAGE_DATE_FIELD], as_dict=True
		)
		self.assertEqual(packaged[duo.PACKAGE_FIELD], export_doc.name)
		self.assertTrue(packaged[duo.PACKAGE_DATE_FIELD])
		self.assertFalse(frappe.db.get_value("Sales Invoice", without_pdf.name, duo.PACKAGE_FIELD))

	def test_rebuild_replaces_the_old_package(self):
		invoice = self.make_invoice(attach_pdf=True)
		_rows, plan = self.export()
		export_doc = self.make_export([entry for entry in plan if entry.reference_name == invoice.name])
		with patch.object(duo.frappe, "publish_realtime"):
			duo.build_belege_package(export_doc.name)
			first = frappe.db.get_value("DATEV Export", export_doc.name, "belege_files")
			duo.build_belege_package(export_doc.name)

		export_doc.reload()
		self.assertEqual(export_doc.belege_status, duo.BELEGE_GENERATED)
		self.assertTrue(first)
		# One package File left; Frappe may reuse the URL when the content is the same
		packages = frappe.get_all(
			"File",
			{"attached_to_doctype": "DATEV Export", "attached_to_name": export_doc.name},
			pluck="file_url",
		)
		self.assertEqual(packages, export_doc.belege_files.splitlines())

	def test_failed_rebuild_keeps_the_old_package(self):
		invoice = self.make_invoice(attach_pdf=True)
		_rows, plan = self.export()
		export_doc = self.make_export([entry for entry in plan if entry.reference_name == invoice.name])
		with patch.object(duo.frappe, "publish_realtime"):
			duo.build_belege_package(export_doc.name)
			first = frappe.db.get_value("DATEV Export", export_doc.name, "belege_files")
			with patch.object(duo, "build_document_xml", side_effect=RuntimeError("boom")):
				duo.build_belege_package(export_doc.name)

		export_doc.reload()
		self.assertEqual(export_doc.belege_status, duo.BELEGE_FAILED)
		self.assertEqual(export_doc.belege_files, first)
		self.assertTrue(frappe.db.exists("File", {"file_url": first}))

	def test_removed_pdf_marks_the_document_failed(self):
		invoice = self.make_invoice(attach_pdf=True)
		_rows, plan = self.export()
		plan = [entry for entry in plan if entry.reference_name == invoice.name]
		export_doc = self.make_export(plan)
		for file_name in frappe.get_all(
			"File", {"attached_to_doctype": "Sales Invoice", "attached_to_name": invoice.name}, pluck="name"
		):
			frappe.delete_doc("File", file_name)

		with patch.object(duo.frappe, "publish_realtime"):
			duo.build_belege_package(export_doc.name)

		export_doc.reload()
		self.assertEqual(export_doc.belege_status, duo.BELEGE_GENERATED)
		self.assertEqual(export_doc.belege[0].status, duo.STATUS_FAILED)
		self.assertFalse(export_doc.belege_files)
		self.assertFalse(frappe.db.get_value("Sales Invoice", invoice.name, duo.PACKAGE_FIELD))


class TestBelegeSettings(BelegeCase):
	def settings_with(self, **row):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.set(
			"duo_document_mappings",
			[{"document_type": "Sales Invoice", "pdf_source": duo.PDF_SOURCE_ATTACHED, **row}],
		)
		return settings

	def test_document_type_only_once(self):
		settings = self.settings_with()
		settings.append(
			"duo_document_mappings", {"document_type": "Sales Invoice", "pdf_source": duo.PDF_SOURCE_ATTACHED}
		)
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_folder_levels_without_gaps(self):
		self.assertRaises(frappe.ValidationError, self.settings_with(repository_level_2="Ordner").save)

	def test_folder_name_max_30_characters_after_placeholders(self):
		self.settings_with(repository_level_1="x" * 24 + " {YYYY}").save()  # 29 characters
		self.assertRaises(
			frappe.ValidationError, self.settings_with(repository_level_1="x" * 26 + " {YYYY}").save
		)

	def test_folder_name_characters(self):
		self.assertRaises(frappe.ValidationError, self.settings_with(repository_level_1="Belege 😀").save)

	def test_print_format_of_another_document_type(self):
		print_format = frappe.db.get_value("Print Format", {"doc_type": "Purchase Invoice"}, "name")
		if not print_format:
			self.skipTest("no Purchase Invoice print format on this site")
		settings = self.settings_with(pdf_source=duo.PDF_SOURCE_PRINT, print_format=print_format)
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_needs_a_mapping_row(self):
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.set("duo_document_mappings", [])
		self.assertRaises(frappe.ValidationError, settings.save)


def split_fields(line):
	"""Split a CSV line on ';' outside quotes, keeping the quotes (from datev-spec-extf)."""
	out, buf, in_quotes, i = [], "", False, 0
	while i < len(line):
		char = line[i]
		if in_quotes and char == '"' and line[i + 1 : i + 2] == '"':
			buf += '""'
			i += 2
			continue
		if char == '"':
			in_quotes = not in_quotes
		if char == ";" and not in_quotes:
			out.append(buf)
			buf = ""
		else:
			buf += char
		i += 1
	out.append(buf)
	return out
