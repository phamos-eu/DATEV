# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from datev.datev.report.datev.datev import (
	create_datev_export,
	get_datev_connection_counts,
	get_existing_datev_export,
	get_overlapping_datev_exports,
	get_recent_datev_exports,
)


class TestDATEVExportAPI(TestCase):
	def test_get_existing_datev_export_returns_generated_record(self):
		with patch(
			"datev.datev.report.datev.datev.frappe.db.get_value",
			return_value={
				"name": "DATEV-EXP-2026-00001",
				"posting_date": "2026-02-05",
				"exported_by": "Administrator",
			},
		):
			existing = get_existing_datev_export("My Company", "2026-01-01", "2026-01-31")

		self.assertEqual(existing["name"], "DATEV-EXP-2026-00001")

	# DATEV Settings tax fields: tested in test_datev_settings_check (GitLab #114)
	@patch(
		"datev.datev.report.datev.datev.assert_datev_settings_complete",
		new=lambda company: None,
	)
	def test_create_datev_export_returns_duplicate_without_force(self):
		with (
			patch(
				"datev.datev.report.datev.datev.frappe.only_for",
			),
			patch(
				"datev.datev.report.datev.datev.get_existing_datev_export",
				return_value={"name": "DATEV-EXP-2026-00001"},
			),
		):
			result = create_datev_export(
				company="My Company",
				from_date="2026-01-01",
				to_date="2026-01-31",
				force=0,
			)

		self.assertTrue(result["duplicate"])
		self.assertEqual(result["existing"]["name"], "DATEV-EXP-2026-00001")

	# DATEV Settings tax fields: tested in test_datev_settings_check (GitLab #114)
	@patch(
		"datev.datev.report.datev.datev.assert_datev_settings_complete",
		new=lambda company: None,
	)
	def test_create_datev_export_attaches_zip_and_sets_row_count(self):
		export_doc = frappe._dict(name="DATEV-EXP-2026-00002")
		export_doc.insert = MagicMock()
		export_doc.save = MagicMock()
		file_doc = frappe._dict(file_url="/private/files/test-datev.zip", save=MagicMock())

		with (
			patch(
				"datev.datev.report.datev.datev.frappe.only_for",
			),
			patch(
				"datev.datev.report.datev.datev.get_existing_datev_export",
				return_value=None,
			),
			patch(
				"datev.datev.report.datev.datev.get_datev_export_filter_values",
				return_value={
					"invoice_amount_basis": "net",
				},
			),
			patch(
				"datev.datev.report.datev.datev.frappe.get_doc",
			) as get_doc,
			patch(
				"datev.datev.report.datev.datev.build_datev_export_filters",
				return_value={"company": "My Company"},
			),
			patch(
				"datev.datev.report.datev.datev.generate_datev_zip_payload",
				return_value={
					"zip_bytes": b"zip-content",
					"zip_filename": "2026-01-31 DATEV.zip",
					"row_count": 42,
				},
			),
		):
			get_doc.side_effect = [export_doc, file_doc]
			result = create_datev_export(
				company="My Company",
				from_date="2026-01-01",
				to_date="2026-01-31",
				force=1,
			)

		self.assertFalse(result["duplicate"])
		self.assertEqual(result["name"], "DATEV-EXP-2026-00002")
		self.assertEqual(result["row_count"], 42)
		self.assertEqual(export_doc.export_file, "/private/files/test-datev.zip")
		self.assertEqual(export_doc.status, "Generated")
		file_doc.save.assert_called_once()

	def test_get_recent_datev_exports_limits_results(self):
		with (
			patch(
				"datev.datev.report.datev.datev.frappe.only_for",
			),
			patch(
				"datev.datev.report.datev.datev.frappe.get_all",
				return_value=[{"name": "DATEV-EXP-2026-00003"}],
			) as get_all,
		):
			rows = get_recent_datev_exports("My Company", limit=10)

		self.assertEqual(len(rows), 1)
		self.assertEqual(get_all.call_args.kwargs["limit"], 10)

	def test_get_datev_connection_counts(self):
		def mock_count(doctype, filters=None):
			if doctype == "DATEV Mapping":
				return 9
			if doctype == "DATEV Export":
				return 3
			return 0

		with (
			patch(
				"datev.datev.report.datev.datev.frappe.only_for",
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.exists",
				return_value=True,
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.count",
				side_effect=mock_count,
			),
		):
			counts = get_datev_connection_counts("My Company")

		self.assertEqual(counts["DATEV Settings"], 1)
		self.assertEqual(counts["DATEV Mapping"], 9)
		self.assertNotIn("DATEV Unternehmen Online Settings", counts)
		self.assertEqual(counts["DATEV Export"], 3)


class TestDATEVExportAccess(TestCase):
	"""The export reads GL data with raw SQL, so Company access must be checked explicitly."""

	def test_export_is_refused_for_a_company_the_user_cannot_read(self):
		with (
			patch("datev.datev.report.datev.datev.frappe.only_for"),
			patch(
				"datev.datev.report.datev.datev.frappe.has_permission",
				side_effect=frappe.PermissionError,
			) as has_permission,
			patch("datev.datev.report.datev.datev.frappe.get_doc") as get_doc,
		):
			with self.assertRaises(frappe.PermissionError):
				create_datev_export("Other Company", "2026-01-01", "2026-01-31")

		has_permission.assert_called_once_with("Company", "read", doc="Other Company", throw=True)
		get_doc.assert_not_called()

	def test_recent_exports_are_refused_for_a_company_the_user_cannot_read(self):
		with (
			patch("datev.datev.report.datev.datev.frappe.only_for"),
			patch(
				"datev.datev.report.datev.datev.frappe.has_permission",
				side_effect=frappe.PermissionError,
			),
			patch("datev.datev.report.datev.datev.frappe.get_all") as get_all,
		):
			with self.assertRaises(frappe.PermissionError):
				get_recent_datev_exports("Other Company")

		get_all.assert_not_called()


class TestOverlapWithCancelledVouchers(TestCase):
	"""Include Cancelled Vouchers asks before a period overlaps an earlier export (GitLab #76)."""

	def create(self, include_cancelled, overlapping, force=0):
		with (
			patch("datev.datev.report.datev.datev.frappe.only_for"),
			patch("datev.datev.report.datev.datev.assert_datev_settings_complete"),
			patch(
				"datev.datev.report.datev.datev.include_cancelled_vouchers", return_value=include_cancelled
			),
			patch("datev.datev.report.datev.datev.get_overlapping_datev_exports", return_value=overlapping),
			patch("datev.datev.report.datev.datev.get_existing_datev_export", return_value=None),
			patch("datev.datev.report.datev.datev.get_datev_export_filter_values", side_effect=StopIteration),
		):
			try:
				return create_datev_export(
					company="My Company", from_date="2026-02-01", to_date="2026-02-28", force=force
				)
			except StopIteration:
				return "export started"

	def test_overlap_is_returned_when_setting_is_on(self):
		earlier = [{"name": "DATEV-EXP-1", "from_date": "2026-01-01", "to_date": "2026-02-15"}]
		result = self.create(include_cancelled=1, overlapping=earlier)
		self.assertTrue(result["overlap"])
		self.assertEqual(result["overlapping"], earlier)

	def test_no_question_without_the_setting(self):
		earlier = [{"name": "DATEV-EXP-1", "from_date": "2026-01-01", "to_date": "2026-02-15"}]
		self.assertEqual(self.create(include_cancelled=0, overlapping=earlier), "export started")

	def test_force_skips_the_question(self):
		earlier = [{"name": "DATEV-EXP-1", "from_date": "2026-01-01", "to_date": "2026-02-15"}]
		self.assertEqual(self.create(include_cancelled=1, overlapping=earlier, force=1), "export started")


class TestOverlappingExportLookup(TestCase):
	"""Which earlier exports share a day with the period."""

	def setUp(self):
		self.company = frappe.db.get_value("Company", {}, "name")
		self.names = []
		for from_date, to_date, status in (
			("2026-01-01", "2026-01-31", "Generated"),
			("2026-02-01", "2026-02-28", "Generated"),
			("2026-01-15", "2026-02-15", "Failed"),
			("2026-03-01", "2026-03-31", "Generated"),
		):
			doc = frappe.get_doc(
				{
					"doctype": "DATEV Export",
					"company": self.company,
					"from_date": from_date,
					"to_date": to_date,
					"status": status,
				}
			).insert(ignore_permissions=True)
			self.names.append(doc.name)

	def tearDown(self):
		for name in self.names:
			frappe.delete_doc("DATEV Export", name, force=True, ignore_permissions=True)

	def test_finds_generated_exports_sharing_a_day(self):
		found = [
			row.name
			for row in get_overlapping_datev_exports(self.company, "2026-01-31", "2026-02-01")
			if row.name in self.names
		]
		self.assertEqual(found, self.names[:2])
