# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Account Number Length guards (GitLab #95)."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev.datev import (
	get_account_numbers_with_wrong_length,
	get_datev_csv_files,
)


DATEV = "datev.datev.report.datev.datev"
SETTINGS = "datev.datev.doctype.datev_settings.datev_settings"
GEGENKONTO = "Gegenkonto (ohne BU-Schlüssel)"


def settings_doc(length):
	return frappe.get_doc(
		{"doctype": "DATEV Settings", "client": "Length Test GmbH", "account_number_length": length}
	)


class TestLengthCheck(TestCase):
	def test_sachkonten_and_personenkonten_pass(self):
		rows = [{"Konto": "10001", GEGENKONTO: "4400"}, {"Konto": "1800", GEGENKONTO: "70002"}]
		self.assertEqual(get_account_numbers_with_wrong_length(rows, 4), [])

	def test_other_lengths_are_listed_once(self):
		rows = [
			{"Konto": "120000", GEGENKONTO: "4400"},
			{"Konto": "120000", GEGENKONTO: "123"},
			{"Konto": "", GEGENKONTO: "9090"},
		]
		self.assertEqual(get_account_numbers_with_wrong_length(rows, 4), ["120000", "123"])

	def test_export_stops_on_wrong_length(self):
		rows = [{"Konto": "10001", GEGENKONTO: "44000"}, {"Konto": "10001", GEGENKONTO: "440000"}]
		with patch(f"{DATEV}.prepare_buchungsstapel_transactions", return_value=rows):
			with self.assertRaises(frappe.ValidationError) as raised:
				get_datev_csv_files(frappe._dict(company="Length Test GmbH", account_number_length=4))
		self.assertIn("440000", str(raised.exception))


class TestLengthLock(TestCase):
	def change(self, has_gl_entries, before=4, after=5):
		doc = settings_doc(after)
		with (
			patch.object(
				type(doc), "get_doc_before_save", return_value=frappe._dict(account_number_length=before)
			),
			patch(f"{SETTINGS}.company_has_gl_entries", return_value=has_gl_entries),
		):
			doc.validate_account_number_length_change()

	def test_locked_with_bookings(self):
		with self.assertRaises(frappe.ValidationError):
			self.change(has_gl_entries=True)

	def test_free_without_bookings(self):
		self.change(has_gl_entries=False)

	def test_unchanged_length_passes_with_bookings(self):
		self.change(has_gl_entries=True, before=4, after=4)

	def test_personenkonto_length_follows(self):
		self.assertEqual(settings_doc(4).personenkonto_length, 5)
		self.assertEqual(settings_doc(6).personenkonto_length, 7)
