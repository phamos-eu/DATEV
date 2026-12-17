# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""DATEV Settings "Opening Entries": leave opening bookings out of the export (GitLab #114)."""

from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import cint, today

from datev.datev.report.datev.datev import (
	OPENING_ENTRIES_EXPORT,
	OPENING_ENTRIES_LEAVE_OUT,
	get_datev_export_filter_values,
	get_opening_entries_filter,
	prepare_buchungsstapel_transactions,
)
from datev.datev.report.datev.test_datev import make_company, make_datev_settings, setup_fiscal_year
from datev.datev.tests import test_cancelled_vouchers
from datev.datev.tests.test_cancelled_vouchers import export_filters


DATEV_MODULE = "datev.datev.report.datev.datev"


class TestOpeningEntriesFilter(TestCase):
	def test_export_adds_no_filter(self):
		self.assertEqual(get_opening_entries_filter({}), "")
		self.assertEqual(get_opening_entries_filter({"opening_entries": OPENING_ENTRIES_EXPORT}), "")

	def test_leave_out_filters_both_kinds(self):
		sql = get_opening_entries_filter({"opening_entries": OPENING_ENTRIES_LEAVE_OUT})

		self.assertIn("IFNULL(gl.is_opening, 'No') != 'Yes'", sql)
		self.assertIn("voucher_type = 'Opening Entry'", sql)

	def test_settings_default_to_export(self):
		for stored, expected in (
			(None, OPENING_ENTRIES_EXPORT),
			("", OPENING_ENTRIES_EXPORT),
			(OPENING_ENTRIES_LEAVE_OUT, OPENING_ENTRIES_LEAVE_OUT),
		):
			settings = frappe._dict(temporary_against_account_number="9090", opening_entries=stored)
			with patch(f"{DATEV_MODULE}.frappe.get_cached_doc", return_value=settings):
				self.assertEqual(get_datev_export_filter_values("_Test GmbH")["opening_entries"], expected)


class TestOpeningEntriesExport(TestCase):
	"""Real Journal Entries between a bank and a cash account of _Test GmbH."""

	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		make_datev_settings(self.company)
		setup_fiscal_year()

		self.accounts = frappe.get_all(
			"Account",
			filters={"company": self.company.name, "is_group": 0, "account_type": ["in", ["Bank", "Cash"]]},
			pluck="name",
			limit=2,
		)
		self.assertEqual(len(self.accounts), 2, "needs a bank and a cash account in _Test GmbH")

		self.normal = self.make_journal_entry()
		self.is_opening = self.make_journal_entry(is_opening="Yes")
		self.opening_entry = self.make_journal_entry(voucher_type="Opening Entry")
		# ERPNext sets Is Opening on an Opening Entry; older or imported data may lack it
		self.opening_entry_without_flag = self.make_journal_entry(voucher_type="Opening Entry")
		frappe.db.set_value("GL Entry", {"voucher_no": self.opening_entry_without_flag}, "is_opening", "No")

	def make_journal_entry(self, voucher_type="Journal Entry", is_opening="No"):
		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"voucher_type": voucher_type,
				"is_opening": is_opening,
				"company": self.company.name,
				"posting_date": today(),
				"accounts": [
					{"account": self.accounts[0], "debit_in_account_currency": 10},
					{"account": self.accounts[1], "credit_in_account_currency": 10},
				],
			}
		)
		journal_entry.insert()
		journal_entry.submit()
		return journal_entry.name

	def exported(self, opening_entries):
		filters = export_filters(self.company.name, include_cancelled=0)
		filters["opening_entries"] = opening_entries
		return {row["Beleginfo - Inhalt 1"] for row in prepare_buchungsstapel_transactions(filters)}

	def test_export_keeps_opening_entries(self):
		exported = self.exported(OPENING_ENTRIES_EXPORT)

		for journal_entry in (
			self.normal,
			self.is_opening,
			self.opening_entry,
			self.opening_entry_without_flag,
		):
			self.assertIn(journal_entry, exported)

	def test_leave_out_drops_opening_entries_only(self):
		exported = self.exported(OPENING_ENTRIES_LEAVE_OUT)

		self.assertIn(self.normal, exported)
		self.assertNotIn(self.is_opening, exported)
		self.assertNotIn(self.opening_entry, exported)
		self.assertNotIn(self.opening_entry_without_flag, exported)


class TestOpeningAccountValidation(TestCase):
	"""The hidden Opening Against Account Number doesn't block saving with leave_out."""

	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		make_datev_settings(self.company)
		self.settings = frappe.get_doc("DATEV Settings", self.company.name)
		self.settings.opening_against_account_number = "9" * (cint(self.settings.account_number_length) + 2)

	def test_export_checks_the_length(self):
		self.settings.opening_entries = OPENING_ENTRIES_EXPORT
		self.assertRaises(frappe.ValidationError, self.settings.validate)

	def test_leave_out_skips_the_length_check(self):
		self.settings.opening_entries = OPENING_ENTRIES_LEAVE_OUT
		self.settings.validate()


class TestDatevExportRecordsOpeningEntries(TestCase):
	@patch(f"{DATEV_MODULE}.assert_datev_settings_complete", new=lambda company: None)
	def test_export_record_copies_the_setting(self):
		# Through the module, so the other TestCase isn't collected here a second time
		values = test_cancelled_vouchers.TestDatevExportRecordsSetting.create(
			self, {"opening_entries": OPENING_ENTRIES_LEAVE_OUT, "include_cancelled": 0}
		)

		self.assertEqual(values["opening_entries"], OPENING_ENTRIES_LEAVE_OUT)
