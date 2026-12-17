# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
Gross invoice rows add up to the invoice's grand total (GitLab #115).

Each item group is rounded to gross on its own, while ERPNext rounds the tax
once per tax row. Without a fix, two groups can miss base_grand_total by a
cent, and an Is Paid row (or a payment) for the grand total leaves 0,01 open
in DATEV OPOS.
"""

import json
from decimal import Decimal
from unittest.mock import patch

import frappe

from datev.datev.tests.test_invoice_orientation import (
	DEBITOR,
	GEGENKONTO,
	KREDITOR,
	SH,
	UMSATZ,
	InvoiceExportCase,
)


VORSTEUER = "1576 - Vorsteuer 19% - _TG"
UMSATZSTEUER = "3806 - Umsatzsteuer 19% - _TG"
KOST1 = "KOST1 - Kostenstelle"


def item(konto, net, tax_account, sign=1, **fields):
	return frappe._dict(
		custom_datev_account_no=konto,
		custom_bu_schlussel="9",
		item_tax_rate=json.dumps({tax_account: 19}),
		base_net_amount=Decimal(net) * sign,
		**fields,
	)


def purchase_invoice(voucher_no, items, grand_total, sign=1, is_paid=1):
	return frappe._dict(
		name=voucher_no,
		company="_Test GmbH",
		is_return=1 if sign < 0 else 0,
		due_date="2026-12-31",
		items=items,
		taxes=[frappe._dict(account_head=VORSTEUER)],
		base_grand_total=Decimal(grand_total) * sign,
		is_paid=is_paid,
		cash_bank_account="Kasse - _TG",
		base_paid_amount=Decimal(grand_total) * sign if is_paid else 0,
	)


def signed_total(rows):
	"""Item rows of a Purchase Invoice with their sign: Kreditor Haben is the invoice side."""
	return sum(
		(row[UMSATZ] if row[SH] == "H" else -row[UMSATZ]) for row in rows if row.get("_datev_invoice_row")
	)


class TestGrossRowsMatchGrandTotal(InvoiceExportCase):
	def amounts(self, rows):
		return [(row["Konto"], row[GEGENKONTO], row[SH], row[UMSATZ]) for row in rows]

	def test_is_paid_invoice_nets_to_zero(self):
		# 11,92 + 11,92 = 23,84 gross per group, but ERPNext: 20,04 + 3,81 = 23,85
		voucher = purchase_invoice(
			"ER-1", [item("4530", "10.02", VORSTEUER), item("4805", "10.02", VORSTEUER)], "23.85"
		)
		rows = self.export({("Purchase Invoice", "ER-1"): voucher}, invoice_amount_basis="gross")
		self.assertEqual(
			self.amounts(rows),
			[
				# Equal rows: the cent goes to the first
				(KREDITOR, "4530", "H", Decimal("11.93")),
				(KREDITOR, "4805", "H", Decimal("11.92")),
				(KREDITOR, "1600", "S", Decimal("23.85")),
			],
		)

	def test_gap_goes_to_largest_row(self):
		# 11,92 + 23,82 = 35,74 gross; ERPNext: 30,04 + 5,71 = 35,75
		voucher = purchase_invoice(
			"ER-2", [item("4530", "10.02", VORSTEUER), item("4805", "20.02", VORSTEUER)], "35.75"
		)
		rows = self.export({("Purchase Invoice", "ER-2"): voucher}, invoice_amount_basis="gross")
		self.assertEqual(
			[(row[GEGENKONTO], row[UMSATZ]) for row in rows[:2]],
			[("4530", Decimal("11.92")), ("4805", Decimal("23.83"))],
		)

	def test_sales_invoice_with_two_kost_groups_matches(self):
		voucher = frappe._dict(
			name="RG-1",
			company="_Test GmbH",
			is_return=0,
			due_date="2026-12-31",
			items=[
				item("8400", "10.02", UMSATZSTEUER, sphere="Zweckbetrieb"),
				item("8400", "10.02", UMSATZSTEUER, sphere="Wirtschaftlicher Geschäftsbetrieb"),
			],
			taxes=[frappe._dict(account_head=UMSATZSTEUER)],
			base_grand_total=Decimal("23.85"),
		)
		kost_config = {KOST1: ("sphere", {})}
		with patch("datev.datev.kost.get_kost_config", return_value=kost_config):
			rows = self.export({("Sales Invoice", "RG-1"): voucher}, invoice_amount_basis="gross")
		self.assertEqual(
			[(row["Konto"], row[SH], row[UMSATZ]) for row in rows],
			[(DEBITOR, "S", Decimal("11.93")), (DEBITOR, "S", Decimal("11.92"))],
		)

	def test_return_matches_negative_grand_total(self):
		voucher = purchase_invoice(
			"ER-3", [item("4530", "10.02", VORSTEUER, -1), item("4805", "10.02", VORSTEUER, -1)], "23.85", -1
		)
		rows = self.export({("Purchase Invoice", "ER-3"): voucher}, invoice_amount_basis="gross")
		self.assertEqual([row[SH] for row in rows], ["S", "S", "H"])
		self.assertEqual(signed_total(rows), Decimal("-23.85"))
		self.assertEqual(rows[2][UMSATZ], Decimal("23.85"))

	def test_return_with_two_lines_on_one_account_adds_up(self):
		# Both lines negative: -10,02 + -10,02, not -10,02 + 10,02 = 0
		voucher = purchase_invoice(
			"ER-4",
			[item("4530", "10.02", VORSTEUER, -1), item("4530", "10.02", VORSTEUER, -1)],
			"23.85",
			-1,
			is_paid=0,
		)
		rows = self.export({("Purchase Invoice", "ER-4"): voucher}, invoice_amount_basis="net")
		self.assertEqual(self.amounts(rows), [(KREDITOR, "4530", "S", Decimal("20.04"))])

	def test_negative_line_before_positive_line_on_one_account(self):
		# A discount line first: -2,00 + 10,02 = 8,02, not 2,00 + 10,02
		voucher = purchase_invoice(
			"ER-5",
			[item("4530", "2.00", VORSTEUER, -1), item("4530", "10.02", VORSTEUER)],
			"9.54",
			is_paid=0,
		)
		rows = self.export({("Purchase Invoice", "ER-5"): voucher}, invoice_amount_basis="net")
		self.assertEqual(self.amounts(rows), [(KREDITOR, "4530", "H", Decimal("8.02"))])

	def test_large_gap_is_left_alone(self):
		# A charge without item account is no rounding difference
		voucher = purchase_invoice(
			"ER-6", [item("4530", "10.02", VORSTEUER), item("4805", "10.02", VORSTEUER)], "30.00"
		)
		rows = self.export({("Purchase Invoice", "ER-6"): voucher}, invoice_amount_basis="gross")
		self.assertEqual([row[UMSATZ] for row in rows[:2]], [Decimal("11.92"), Decimal("11.92")])

	def test_gap_limit_is_one_cent_per_item(self):
		# Three items: up to 0,03 is a rounding difference, 0,04 is not
		items = [item(konto, "10.02", VORSTEUER) for konto in ("4530", "4805", "4900")]
		matched = self.export(
			{("Purchase Invoice", "ER-7"): purchase_invoice("ER-7", items, "35.79", is_paid=0)},
			invoice_amount_basis="gross",
		)
		self.assertEqual(signed_total(matched), Decimal("35.79"))
		left = self.export(
			{("Purchase Invoice", "ER-8"): purchase_invoice("ER-8", items, "35.80", is_paid=0)},
			invoice_amount_basis="gross",
		)
		self.assertEqual(signed_total(left), Decimal("35.76"))

	def test_net_basis_is_unchanged(self):
		voucher = purchase_invoice(
			"ER-9", [item("4530", "10.02", VORSTEUER), item("4805", "10.02", VORSTEUER)], "23.85"
		)
		rows = self.export({("Purchase Invoice", "ER-9"): voucher}, invoice_amount_basis="net")
		self.assertEqual([row[UMSATZ] for row in rows[:2]], [Decimal("10.02"), Decimal("10.02")])
