"""Party-less two-row Journal Entry transfers export as one row (#18)."""

from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev import journal_entry
from datev.datev.report.datev import datev as report


UMSATZ = report.UMSATZ_COLUMN
KONTO = report.KONTO_COLUMN
GEGENKONTO = report.GEGENKONTO_COLUMN

# Synthetic SKR03-style accounts: Bank 1800, Kasse 1600, Erlöse 8400, USt 1776
ACCOUNTS = {
	"Bank - _TG": ("1800", "Asset", "Bank"),
	"Kasse - _TG": ("1600", "Asset", "Cash"),
	"Erloese - _TG": ("8400", "Income", ""),
	"USt - _TG": ("1776", "Liability", "Tax"),
}


def je_row(account, debit=0, credit=0, **values):
	row = frappe._dict(
		account=account,
		debit=debit,
		credit=credit,
		debit_in_account_currency=debit,
		credit_in_account_currency=credit,
	)
	row.update(values)
	return row


def gl_row(konto, indicator, amount):
	return {
		UMSATZ: Decimal(str(amount)),
		"Soll/Haben-Kennzeichen": indicator,
		KONTO: konto,
		GEGENKONTO: "9090",
		"BU-Schlüssel": "",
		"Belegdatum": "2026-11-20",
		"Belegfeld 1": "JV-0001",
		"Buchungstext": "Bareinzahlung",
		"Beleginfo - Art 1": "Journal Entry",
	}


class TransferTestCase(TestCase):
	def setUp(self):
		patches = [
			patch.object(
				report,
				"get_journal_entry_account_root_type",
				side_effect=lambda account: ACCOUNTS[account][1],
			),
			patch.object(
				report, "is_journal_entry_tax_row", side_effect=lambda row: ACCOUNTS[row.account][2] == "Tax"
			),
			patch.object(
				report,
				"get_journal_entry_export_account_number",
				side_effect=lambda row: ACCOUNTS[row.get("account")][0],
			),
		]
		for patcher in patches:
			patcher.start()
			self.addCleanup(patcher.stop)

	def group(self, accounts, voucher_rows):
		doc = frappe._dict(name="JV-0001", company="_Test GmbH", accounts=accounts)
		with patch.object(report, "load_voucher_doc", return_value=doc):
			return report.get_grouped_journal_entry_rows("JV-0001", voucher_rows, {"against_account": "9090"})


class TestJournalEntryTransfer(TransferTestCase):
	def test_bank_an_kasse_becomes_one_soll_row(self):
		# Haben row first: the Soll side must be picked by amount, not by position
		rows = self.group(
			[je_row("Kasse - _TG", credit=50), je_row("Bank - _TG", debit=50)],
			[gl_row("1600", "H", 50), gl_row("1800", "S", 50)],
		)

		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(
			(
				str(row[UMSATZ]),
				row["Soll/Haben-Kennzeichen"],
				row[KONTO],
				row[GEGENKONTO],
				row["BU-Schlüssel"],
			),
			("50.00", "S", "1800", "1600", ""),
		)
		self.assertEqual(row["Buchungstext"], "Bareinzahlung")
		self.assertEqual(row[report.ROW_KIND_KEY], report.ROW_KIND_TRANSFER)

	def test_income_account_keeps_raw_rows(self):
		voucher_rows = [gl_row("1800", "S", 50), gl_row("8400", "H", 50)]
		rows = self.group([je_row("Bank - _TG", debit=50), je_row("Erloese - _TG", credit=50)], voucher_rows)
		self.assertEqual(rows, voucher_rows)

	def test_tax_row_keeps_raw_rows(self):
		voucher_rows = [gl_row("1800", "S", 19), gl_row("1776", "H", 19)]
		rows = self.group([je_row("Bank - _TG", debit=19), je_row("USt - _TG", credit=19)], voucher_rows)
		self.assertEqual(rows, voucher_rows)

	def test_three_rows_keep_raw_rows(self):
		voucher_rows = [gl_row("1800", "S", 50), gl_row("1600", "H", 30), gl_row("1600", "H", 20)]
		rows = self.group(
			[
				je_row("Bank - _TG", debit=50),
				je_row("Kasse - _TG", credit=30),
				je_row("Kasse - _TG", credit=20),
			],
			voucher_rows,
		)
		self.assertEqual(rows, voucher_rows)

	def test_opening_entry_keeps_raw_rows_against_the_opening_account(self):
		doc = frappe._dict(
			is_opening="Yes",
			accounts=[je_row("Bank - _TG", debit=50), je_row("Kasse - _TG", credit=50)],
		)
		self.assertEqual(report.get_journal_entry_transfer_rows(doc), (None, None))

	def test_party_row_is_no_transfer(self):
		doc = frappe._dict(
			accounts=[
				je_row("Bank - _TG", debit=50),
				je_row("Kasse - _TG", credit=50, party_type="Customer", party="_Test Customer"),
			]
		)
		self.assertEqual(report.get_journal_entry_transfer_rows(doc), (None, None))


class TestTransferMappingRouting(TransferTestCase):
	def test_mapping_never_changes_transfer_accounts_amount_or_bu(self):
		row = {report.ROW_KIND_KEY: report.ROW_KIND_TRANSFER}
		for column in (KONTO, GEGENKONTO, UMSATZ, "BU-Schlüssel"):
			with self.subTest(column=column):
				self.assertIsNone(report.get_mapping_target_column(row, {"map_to_column": column}))
		# A transfer is no open item, so no due date either; other columns pass through
		self.assertIsNone(report.get_mapping_target_column(row, {"map_to_column": "Fälligkeit"}))
		self.assertEqual(
			report.get_mapping_target_column(row, {"map_to_column": "Beleginfo - Inhalt 5"}),
			"Beleginfo - Inhalt 5",
		)

	def test_empty_mapped_account_keeps_the_temporary_account(self):
		row = gl_row("1610", "S", 50)
		mappings = [
			{"map_to_field": "custom_datev_account_no", "map_to_column": KONTO},
			{"map_to_field": "custom_datev_account_no", "map_to_column": GEGENKONTO},
		]
		with (
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "load_voucher_doc", return_value=frappe._dict(custom_datev_account_no="")),
			patch.object(report, "get_voucher_party_account_type", return_value="Both"),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=mappings),
			patch.object(report, "resolve_map_to_value", return_value=""),
		):
			report.apply_buchungsstapel_mapping([row], {"company": "_Test GmbH"})

		self.assertEqual((row[KONTO], row[GEGENKONTO]), ("1610", "9090"))


class TestJournalEntryTransferPreview(TransferTestCase):
	def test_preview_reports_one_grouped_row(self):
		doc = frappe._dict(accounts=[je_row("Bank - _TG", debit=50), je_row("Kasse - _TG", credit=50)])
		preview = journal_entry.get_journal_entry_datev_preview(doc)
		self.assertEqual((preview["grouped"], preview["rows"], preview["transfer"]), (True, 1, True))

	def test_preview_flags_other_party_less_entries(self):
		doc = frappe._dict(
			company="_Test GmbH",
			accounts=[je_row("Bank - _TG", debit=50), je_row("Erloese - _TG", credit=50)],
		)
		with patch.object(journal_entry, "get_journal_entry_datev_direction", return_value=None):
			preview = journal_entry.get_journal_entry_datev_preview(doc)

		self.assertEqual(
			(preview["grouped"], preview["transfer"], preview["party_less"]), (False, False, True)
		)
