# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""
One Buchungsstapel row per account and tax rate on an invoice (GitLab #117).

The Steuerberater expects a purchase invoice with 7 % and 19 % goods to show
as two bookings. Items whose tax comes from the invoice's Taxes and Charges
table (no Item Tax Template on the item) were grouped into one row, and on
the gross basis that row carried no VAT. ERPNext v16 keeps each item row's
rate in the invoice's Item Wise Tax Detail table; invoices migrated from v15
have an empty `item_tax_rate` on their items, new v16 invoices copy the
invoice's tax rates into it.
"""

import json
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import today

from datev.datev.report.datev.datev import get_invoice_total_gap_warnings
from datev.datev.tests.test_export_end_to_end import EndToEndCase, make_item
from datev.datev.tests.test_invoice_orientation import (
	DATEV_MODULE,
	GEGENKONTO,
	KREDITOR,
	SH,
	UMSATZ,
	InvoiceExportCase,
)


VST_7 = "1571 - Abziehbare Vorsteuer 7% - _TG"
VST_19 = "1576 - Abziehbare Vorsteuer 19% - _TG"


def item(name, item_code, net, konto="3400", template="", rate=None, bu=""):
	return frappe._dict(
		name=name,
		item_code=item_code,
		custom_datev_account_no=konto,
		custom_bu_schlussel=bu,
		item_tax_template=template,
		item_tax_rate=json.dumps(rate) if rate else "{}",
		base_net_amount=Decimal(net),
	)


def tax_row(name, account, rate, **fields):
	fields.setdefault("charge_type", "On Net Total")
	return frappe._dict(name=name, account_head=account, rate=rate, **fields)


def detail(item_row, tax_row_name, rate, amount):
	# ERPNext v16: one Item Wise Tax Detail row per item row and tax row
	return frappe._dict(item_row=item_row, tax_row=tax_row_name, rate=rate, amount=amount)


def invoice(name, items, taxes, details, grand_total, net_total=None):
	return frappe._dict(
		name=name,
		company="_Test GmbH",
		is_return=0,
		due_date="2026-01-31",
		items=items,
		taxes=taxes,
		item_wise_tax_details=details,
		base_grand_total=Decimal(grand_total),
		base_net_total=Decimal(net_total if net_total is not None else sum(i.base_net_amount for i in items)),
	)


# BU-Schlüssel of the Item Tax Templates per tax account
TEMPLATE_BU = {VST_7: {"8"}, VST_19: {"9"}}


def mixed_invoice(name="ER-2"):
	"""7 % plant and 19 % pot on one account, tax only from the invoice's taxes, as migrated from v15."""
	return invoice(
		name,
		[item("i1", "PFLANZE", "100.00"), item("i2", "TOPF", "50.00")],
		[tax_row("t1", VST_7, 7), tax_row("t2", VST_19, 19)],
		[
			detail("i1", "t1", 7, 7.0),
			detail("i2", "t1", 0, 0),
			detail("i1", "t2", 0, 0),
			detail("i2", "t2", 19, 9.5),
		],
		"166.50",
	)


class TestInvoiceRowsPerTaxRate(InvoiceExportCase):
	template_bu = TEMPLATE_BU

	def setUp(self):
		patcher = patch(
			f"{DATEV_MODULE}.get_item_tax_template_bu_schluessel_by_account",
			side_effect=lambda: self.template_bu,
		)
		patcher.start()
		self.addCleanup(patcher.stop)

	def export_rows(self, voucher, basis="gross", voucher_type="Purchase Invoice"):
		return self.export({(voucher_type, voucher.name): voucher}, invoice_amount_basis=basis)

	def rows(self, voucher, basis="gross"):
		return [
			(row["Konto"], row[GEGENKONTO], row[SH], row["BU-Schlüssel"], row[UMSATZ])
			for row in self.export_rows(voucher, basis)
		]

	def test_item_tax_templates_give_two_rows(self):
		# Works before #117: each item carries its own Item Tax Template
		voucher = invoice(
			"ER-1",
			[
				item("i1", "PFLANZE", "100.00", template="7% Vst", rate={VST_7: 7}, bu="8"),
				item("i2", "TOPF", "50.00", template="19% Vst", rate={VST_19: 19}, bu="9"),
			],
			[tax_row("t1", VST_7, 7), tax_row("t2", VST_19, 19)],
			[detail("i1", "t1", 7, 7.0), detail("i2", "t2", 19, 9.5)],
			"166.50",
		)
		self.assertEqual(
			sorted(self.rows(voucher)),
			[
				(KREDITOR, "3400", "H", "8", Decimal("107.00")),
				(KREDITOR, "3400", "H", "9", Decimal("59.50")),
			],
		)

	def test_invoice_level_taxes_give_one_row_per_rate(self):
		self.assertEqual(
			sorted(self.rows(mixed_invoice())),
			[
				(KREDITOR, "3400", "H", "8", Decimal("107.00")),
				(KREDITOR, "3400", "H", "9", Decimal("59.50")),
			],
		)

	def test_invoice_level_taxes_net_basis(self):
		self.assertEqual(
			sorted(self.rows(mixed_invoice("ER-3"), basis="net")),
			[
				(KREDITOR, "3400", "H", "8", Decimal("100.00")),
				(KREDITOR, "3400", "H", "9", Decimal("50.00")),
			],
		)

	def test_same_rate_items_still_sum(self):
		voucher = invoice(
			"ER-4",
			[item("i1", "PFLANZE", "100.00"), item("i2", "ERDE", "20.00")],
			[tax_row("t1", VST_7, 7)],
			[detail("i1", "t1", 7, 7.0), detail("i2", "t1", 7, 1.4)],
			"128.40",
		)
		self.assertEqual(self.rows(voucher), [(KREDITOR, "3400", "H", "8", Decimal("128.40"))])

	def test_same_item_code_with_two_rates_stays_apart(self):
		# Matched per item row, not per item code
		voucher = invoice(
			"ER-10",
			[item("i1", "MISCH", "100.00"), item("i2", "MISCH", "50.00")],
			[tax_row("t1", VST_7, 7), tax_row("t2", VST_19, 19)],
			[detail("i1", "t1", 7, 7.0), detail("i2", "t2", 19, 9.5)],
			"166.50",
		)
		self.assertEqual(sorted(row[4] for row in self.rows(voucher)), [Decimal("59.50"), Decimal("107.00")])

	def test_ambiguous_template_bu_stays_empty(self):
		# Two templates use the 7 % account with different BU: no guess
		self.template_bu = {VST_7: {"8", "2"}, VST_19: {"9"}}
		self.assertEqual(sorted(row[3] for row in self.rows(mixed_invoice("ER-5"))), ["", "9"])

	def test_item_bu_wins_over_template_bu(self):
		voucher = mixed_invoice("ER-6")
		voucher["items"][0]["custom_bu_schlussel"] = "18"
		self.assertEqual(sorted(row[3] for row in self.rows(voucher)), ["18", "9"])

	def test_valuation_rows_are_not_tax(self):
		voucher = mixed_invoice("ER-7")
		voucher["taxes"].append(tax_row("t3", "Fracht - _TG", 10, category="Valuation"))
		voucher["item_wise_tax_details"] += [detail("i1", "t3", 10, 10.0), detail("i2", "t3", 10, 5.0)]
		self.assertEqual(sorted(row[4] for row in self.rows(voucher)), [Decimal("59.50"), Decimal("107.00")])

	def test_only_net_total_rows_give_a_rate(self):
		# "On Item Quantity" stores an amount per unit, not a percentage
		voucher = mixed_invoice("ER-12")
		voucher["taxes"].append(tax_row("t3", "Abgabe - _TG", 2, charge_type="On Item Quantity"))
		voucher["item_wise_tax_details"].append(detail("i1", "t3", 2, 2.0))
		self.assertEqual(sorted(row[4] for row in self.rows(voucher)), [Decimal("59.50"), Decimal("107.00")])

	def test_v16_item_without_template_gets_the_template_bu(self):
		# New v16 invoice: item_tax_rate holds the invoice's rate, but there is no template BU on the item
		voucher = invoice(
			"ER-13",
			[item("i1", "TOPF", "50.00", rate={VST_19: 19})],
			[tax_row("t1", VST_19, 19)],
			[detail("i1", "t1", 19, 9.5)],
			"59.50",
		)
		self.assertEqual(self.rows(voucher), [(KREDITOR, "3400", "H", "9", Decimal("59.50"))])

	def test_item_tax_template_wins_over_invoice_level_rows(self):
		voucher = invoice(
			"ER-14",
			[item("i1", "PFLANZE", "100.00", template="7% Vst", rate={VST_7: 7}, bu="8")],
			[tax_row("t1", VST_7, 7)],
			# Not what ERPNext would store; shows the template's rate is taken
			[detail("i1", "t1", 19, 19.0)],
			"107.00",
		)
		self.assertEqual(self.rows(voucher), [(KREDITOR, "3400", "H", "8", Decimal("107.00"))])

	def test_deducted_tax_row_lowers_the_rate(self):
		# A withheld tax (Deduct) reduces the item's rate
		voucher = invoice(
			"ER-11",
			[item("i1", "PFLANZE", "100.00")],
			[tax_row("t1", VST_19, 19), tax_row("t2", VST_7, 7, add_deduct_tax="Deduct")],
			[detail("i1", "t1", 19, 19.0), detail("i1", "t2", 7, 7.0)],
			"112.00",
		)
		self.assertEqual([row[4] for row in self.rows(voucher)], [Decimal("112.00")])

	def test_sales_invoice_with_invoice_level_taxes(self):
		ust_7, ust_19 = "3801 - Umsatzsteuer 7% - _TG", "3806 - Umsatzsteuer 19% - _TG"
		self.template_bu = {ust_7: {"2"}, ust_19: {"3"}}
		voucher = invoice(
			"RG-1",
			[item("i1", "PFLANZE", "100.00", konto="8300"), item("i2", "TOPF", "50.00", konto="8400")],
			[tax_row("t1", ust_7, 7), tax_row("t2", ust_19, 19)],
			[detail("i1", "t1", 7, 7.0), detail("i2", "t2", 19, 9.5)],
			"166.50",
		)
		rows = self.export_rows(voucher, voucher_type="Sales Invoice")
		self.assertEqual(
			sorted((row[GEGENKONTO], row["BU-Schlüssel"], row[UMSATZ]) for row in rows),
			[("8300", "2", Decimal("107.00")), ("8400", "3", Decimal("59.50"))],
		)

	def test_no_warning_when_rows_add_up(self):
		self.assertEqual(get_invoice_total_gap_warnings(self.export_rows(mixed_invoice("ER-8"))), [])
		self.assertEqual(get_invoice_total_gap_warnings(self.export_rows(mixed_invoice("ER-8"), "net")), [])

	def test_item_without_account_is_reported(self):
		# The 19 % item has no DATEV account: its row is missing, the export says so
		voucher = mixed_invoice("ER-9")
		voucher["items"][1]["custom_datev_account_no"] = ""
		with patch(
			f"{DATEV_MODULE}.get_invoice_item_konto", side_effect=lambda vt, i, c: i.custom_datev_account_no
		):
			rows = self.export_rows(voucher)

		warnings = get_invoice_total_gap_warnings(rows)
		self.assertEqual(len(warnings), 1)
		self.assertIn("ER-9", warnings[0])
		self.assertIn("107", warnings[0])
		self.assertIn("166", warnings[0])

		# A Storno row copies the flagged row: still one warning per invoice
		self.assertEqual(len(get_invoice_total_gap_warnings([*rows, dict(rows[0])])), 1)


class TestInvoiceLevelTaxEndToEnd(EndToEndCase):
	"""A real v16 invoice: ERPNext's own Item Wise Tax Detail rows are matched per item row."""

	def test_invoice_level_tax_is_in_the_gross_row(self):
		items = [make_item(f"_Test Item {n}", self.company) for n in range(1, 3)]
		tax_account = frappe.db.get_value(
			"Account", {"account_number": "3806", "company": self.company.name}, "name"
		)
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company.name,
				"customer": self.customer.name,
				"posting_date": today(),
				"due_date": today(),
				"debit_to": self.receivable,
				"currency": self.company.default_currency,
				# No Item Tax Template: the tax comes only from the invoice's Taxes and Charges
				"items": [
					{
						"item_code": item.name,
						"qty": 1,
						"rate": rate,
						"income_account": self.income_account,
						"cost_center": self.company.cost_center,
					}
					for item, rate in zip(items, (100, 50), strict=True)
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": tax_account,
						"description": "USt 19 %",
						"rate": 19,
						"cost_center": self.company.cost_center,
					}
				],
			}
		).insert()
		invoice.submit()
		invoice.reload()
		self.assertEqual(
			{detail.item_row for detail in invoice.item_wise_tax_details},
			{item.name for item in invoice.items},
		)

		rows = self.rows_of(invoice.name, amount_basis="gross")

		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(Decimal(str(rows[0][UMSATZ])), Decimal("178.50"))
		self.assertEqual(get_invoice_total_gap_warnings(rows), [])
