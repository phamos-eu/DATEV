# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Party-less multi-row Journal Entries split around one anchor row (GitLab #108)."""

from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import today

from datev.datev.journal_entry import get_journal_entry_datev_preview
from datev.datev.kost import apply_kost_columns
from datev.datev.report.datev.datev import (
	clear_automatic_account_bu_schluessel,
	get_mapping_target_column,
	group_journal_entry_buchungsstapel,
)


KOST1 = "KOST1 - Kostenstelle"
GEGENKONTO = "Gegenkonto (ohne BU-Schlüssel)"
UMSATZ = "Umsatz (ohne Soll/Haben-Kz)"
FILTERS = {"company": "_Test GmbH", "against_account": "9090"}

ACCOUNTS = {
	# account: (number, root type)
	"Bank - _TG": ("1800", "Asset"),
	"SumUp Clearing - _TG": ("1361", "Asset"),
	"Cash - _TG": ("1600", "Asset"),
	"Fees - _TG": ("4970", "Expense"),
	"Erlöse 19 % - _TG": ("4400", "Income"),
	"Spenden - _TG": ("4100", "Income"),
	"USt 19 % - _TG": ("3806", "Liability"),
}
TAX_ACCOUNTS = {"USt 19 % - _TG"}


def je_row(account, debit=0, credit=0, **fields):
	return frappe._dict(
		account=account, debit_in_account_currency=debit, credit_in_account_currency=credit, **fields
	)


def make_journal_entry(voucher_no, rows):
	for idx, row in enumerate(rows, start=1):
		row.idx = idx
	return frappe._dict(name=voucher_no, company="_Test GmbH", accounts=rows)


def raw_gl_rows(journal_entry):
	"""What the query returns: one row per JE row against the temporary account."""
	return [
		{
			UMSATZ: row.debit_in_account_currency or row.credit_in_account_currency,
			"Soll/Haben-Kennzeichen": "S" if row.debit_in_account_currency else "H",
			"Konto": ACCOUNTS[row.account][0],
			GEGENKONTO: "9090",
			"BU-Schlüssel": "",
			"Belegdatum": today(),
			"Belegfeld 1": journal_entry.name,
			"Buchungstext": "SumUp",
			"Beleginfo - Art 1": "Journal Entry",
			"Beleginfo - Inhalt 1": journal_entry.name,
		}
		for row in journal_entry.accounts
	]


def summary(rows):
	return sorted(
		(row["Konto"], row[GEGENKONTO], row["Soll/Haben-Kennzeichen"], str(row[UMSATZ]), row["BU-Schlüssel"])
		for row in rows
	)


def balances(rows):
	"""Per account: Soll minus Haben of the exported rows."""
	totals = {}
	for row in rows:
		amount = Decimal(str(row[UMSATZ]))
		if row["Soll/Haben-Kennzeichen"] == "H":
			amount = -amount
		totals[row["Konto"]] = totals.get(row["Konto"], 0) + amount
		totals[row[GEGENKONTO]] = totals.get(row[GEGENKONTO], 0) - amount
	return {number: total for number, total in totals.items() if total}


class TestJournalEntryAnchorSplit(TestCase):
	def setUp(self):
		patches = [
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_root_type",
				side_effect=lambda account: ACCOUNTS.get(account, ("", ""))[1],
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: "Tax" if account in TAX_ACCOUNTS else "",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account in TAX_ACCOUNTS,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_export_account_number",
				side_effect=lambda row: ACCOUNTS.get(row.account, ("", ""))[0],
			),
			patch(
				"datev.datev.report.datev.datev.get_automatic_account_numbers",
				return_value={"4400"},
			),
			patch(
				"datev.datev.kost.get_kost_config",
				return_value={KOST1: ("sphere", {"Zweckbetrieb": "3"})},
			),
		]
		for patcher in patches:
			patcher.start()
			self.addCleanup(patcher.stop)

	def export(self, journal_entry):
		with patch("datev.datev.report.datev.datev.load_voucher_doc", return_value=journal_entry):
			rows = group_journal_entry_buchungsstapel(raw_gl_rows(journal_entry), FILTERS)
		rows = apply_kost_columns(rows, FILTERS)
		return clear_automatic_account_bu_schluessel(rows, FILTERS)

	def test_sumup_sale_books_every_row_against_the_clearing_account(self):
		# Card 100 minus fee 2, cash 19; Erlös 100 at 19 % in two spheres, one VAT row
		journal_entry = make_journal_entry(
			"ACC-JV-2026-10801",
			[
				je_row("SumUp Clearing - _TG", debit=98),
				je_row("Cash - _TG", debit=19, cost_center="Werkstatt - _TG"),
				je_row("Erlöse 19 % - _TG", credit=60, sphere="Zweckbetrieb"),
				je_row("Erlöse 19 % - _TG", credit=40, sphere="Wirtschaftlicher Geschäftsbetrieb"),
				je_row("USt 19 % - _TG", credit=19),
				je_row("Fees - _TG", debit=2),
			],
		)

		rows = self.export(journal_entry)

		self.assertEqual(
			summary(rows),
			[
				("1361", "4400", "S", "47.60", ""),
				("1361", "4400", "S", "71.40", ""),
				("1600", "1361", "S", "19.00", ""),
				("4970", "1361", "S", "2.00", ""),
			],
		)
		self.assertFalse(any("9090" in (row["Konto"], row[GEGENKONTO]) for row in rows))
		kost_by_amount = {str(row[UMSATZ]): row.get(KOST1) for row in rows}
		self.assertEqual(kost_by_amount["71.40"], "3")
		self.assertEqual(kost_by_amount["47.60"], "Wirtschaftlicher Geschäftsbetrieb")
		self.assertEqual(kost_by_amount["19.00"], "")
		# Erlös 100 + VAT 19 go to DATEV as 119 gross on the Automatikkonto
		self.assertEqual(
			balances(rows),
			{"1361": Decimal("98"), "1600": Decimal("19"), "4970": Decimal("2"), "4400": Decimal("-119")},
		)

	def test_issue_example_with_bu_on_the_erloes_row(self):
		journal_entry = make_journal_entry(
			"ACC-JV-2026-10802",
			[
				je_row("SumUp Clearing - _TG", debit=98),
				je_row("Fees - _TG", debit=2),
				je_row("Cash - _TG", debit=19),
				je_row("Spenden - _TG", credit=100, custom_bu_schlussel="3"),
				je_row("USt 19 % - _TG", credit=19),
			],
		)

		rows = self.export(journal_entry)

		self.assertEqual(
			summary(rows),
			[
				("1361", "4100", "S", "119.00", "3"),
				("1600", "1361", "S", "19.00", ""),
				("4970", "1361", "S", "2.00", ""),
			],
		)
		self.assertEqual(
			balances(rows),
			{"1361": Decimal("98"), "1600": Decimal("19"), "4970": Decimal("2"), "4100": Decimal("-119")},
		)

	def test_payout_books_clearing_and_fee_against_the_bank(self):
		# SumUp paid out more than expected: the difference reduces the fees
		journal_entry = make_journal_entry(
			"ACC-JV-2026-10803",
			[
				je_row("Bank - _TG", debit=99),
				je_row("SumUp Clearing - _TG", credit=98),
				je_row("Fees - _TG", credit=1),
			],
		)

		rows = self.export(journal_entry)

		self.assertEqual(
			summary(rows),
			[("1800", "1361", "S", "98.00", ""), ("1800", "4970", "S", "1.00", "")],
		)
		self.assertEqual(
			balances(rows), {"1800": Decimal("99"), "1361": Decimal("-98"), "4970": Decimal("-1")}
		)

	def test_unmatched_vat_row_exports_on_its_own_with_a_warning(self):
		# The Erlös row carries no tax (no BU, no Item Tax Template, no Automatikkonto)
		journal_entry = make_journal_entry(
			"ACC-JV-2026-10804",
			[
				je_row("SumUp Clearing - _TG", debit=119),
				je_row("Spenden - _TG", credit=100),
				je_row("USt 19 % - _TG", credit=19),
			],
		)

		rows = self.export(journal_entry)
		preview = get_journal_entry_datev_preview(journal_entry)

		self.assertEqual(
			summary(rows),
			[("1361", "3806", "S", "19.00", ""), ("1361", "4100", "S", "100.00", "")],
		)
		self.assertTrue(preview["grouped"])
		self.assertEqual(preview["warnings"], ["VAT row 3 could not be matched to a revenue or expense row"])

	def test_largest_asset_row_is_the_anchor_first_on_a_tie(self):
		journal_entry = make_journal_entry(
			"ACC-JV-2026-10805",
			[
				je_row("Cash - _TG", debit=60),
				je_row("Bank - _TG", credit=60),
				je_row("Fees - _TG", debit=5),
				je_row("SumUp Clearing - _TG", credit=5),
			],
		)

		rows = self.export(journal_entry)

		self.assertEqual(
			summary(rows),
			[
				("1600", "1361", "S", "5.00", ""),
				("1600", "1800", "S", "60.00", ""),
				("4970", "1600", "S", "5.00", ""),
			],
		)

	def test_mapping_keeps_the_accounts_of_anchor_rows(self):
		row = {"Beleginfo - Art 1": "Journal Entry", "_datev_anchor_row": 1}
		self.assertIsNone(get_mapping_target_column(row, "Konto"))
		self.assertIsNone(get_mapping_target_column(row, GEGENKONTO))
		self.assertEqual(get_mapping_target_column(row, "Buchungstext"), "Buchungstext")
