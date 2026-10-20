"""Settlement rows of paid Purchase Invoices and the mapping routing for built rows (#17)."""

from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev import datev as report


UMSATZ = report.UMSATZ_COLUMN
KONTO = report.KONTO_COLUMN
GEGENKONTO = report.GEGENKONTO_COLUMN
BU = report.BU_COLUMN

# Synthetic SKR03-style numbers: Aufwand 3400, Kreditor 70000, Kasse 1600, Bank 1800,
# write-off 4980 (no real customer data)
ACCOUNT_NUMBERS = {
	"Kasse - _TG": "1600",
	"Bank - _TG": "1800",
	"Write-off - _TG": "4980",
	"No Number - _TG": None,
}


def gl_row(**values):
	row = {
		UMSATZ: Decimal("116.00"),
		"Soll/Haben-Kennzeichen": "H",
		KONTO: "70000",
		GEGENKONTO: "9090",
		BU: "",
		"Belegdatum": "2026-11-04",
		"Belegfeld 1": "PINV-0001",
		"Beleginfo - Art 1": "Purchase Invoice",
		"Beleginfo - Inhalt 1": "PINV-0001",
		"Beleginfo - Art 3": "Supplier",
		"Fälligkeit": "2026-12-04",
	}
	row.update(values)
	return row


def purchase_invoice(**values):
	doc = frappe._dict(
		{
			"name": "PINV-0001",
			"company": "_Test GmbH",
			"supplier": "_Test Supplier",
			"credit_to": "Kreditoren - _TG",
			"items": [
				frappe._dict(base_net_amount=100, expense_account="Aufwand - _TG", custom_bu_schlussel="9")
			],
			"is_paid": 0,
		}
	)
	doc.update(values)
	return doc


class SettlementRowsTestCase(TestCase):
	@property
	def filters(self):
		return {"company": "_Test GmbH", "against_account": "9090", "invoice_amount_basis": "net"}

	def group(self, voucher_doc, voucher_rows=None):
		with (
			patch.object(report, "load_voucher_doc", return_value=voucher_doc),
			patch.object(report, "get_invoice_item_konto", return_value="3400"),
			patch.object(report, "get_party_account_number", return_value="70000"),
			patch.object(
				report,
				"get_payment_entry_account_number",
				side_effect=lambda account, fallback: ACCOUNT_NUMBERS.get(account) or "",
			),
			patch("datev.datev.payment_entry.get_settings_bu_schluessel", return_value="90"),
		):
			return report.get_grouped_invoice_rows(
				"Purchase Invoice", voucher_doc.name, voucher_rows or [gl_row()], dict(self.filters)
			)

	def summary(self, rows):
		return [
			(str(row[UMSATZ]), row["Soll/Haben-Kennzeichen"], row[KONTO], row[GEGENKONTO], row[BU])
			for row in rows
		]


class TestPurchaseInvoiceSettlementRows(SettlementRowsTestCase):
	def test_unpaid_invoice_has_only_item_rows(self):
		rows = self.group(purchase_invoice())
		self.assertEqual(self.summary(rows), [("100.00", "S", "3400", "70000", "9")])

	def test_paid_invoice_adds_kreditor_an_kasse(self):
		rows = self.group(purchase_invoice(is_paid=1, cash_bank_account="Kasse - _TG", base_paid_amount=119))

		self.assertEqual(
			self.summary(rows),
			[("100.00", "S", "3400", "70000", "9"), ("119.00", "S", "70000", "1600", "90")],
		)
		settlement = rows[1]
		self.assertEqual(settlement[report.ROW_KIND_KEY], report.ROW_KIND_SETTLEMENT)
		self.assertEqual(settlement[report.PARTY_COLUMN_KEY], KONTO)
		# The invoice number stays the OPOS key; the due date stays on the invoice row only
		self.assertEqual(settlement["Belegfeld 1"], "PINV-0001")
		self.assertIsNone(settlement["Fälligkeit"])

	def test_partially_paid_invoice_exports_the_paid_amount(self):
		rows = self.group(purchase_invoice(is_paid=1, cash_bank_account="Bank - _TG", base_paid_amount=50))
		self.assertEqual(self.summary(rows)[1], ("50.00", "S", "70000", "1800", "90"))

	def test_is_paid_without_amount_or_account_adds_nothing(self):
		self.assertEqual(len(self.group(purchase_invoice(is_paid=1, cash_bank_account="Kasse - _TG"))), 1)
		self.assertEqual(len(self.group(purchase_invoice(is_paid=1, base_paid_amount=119))), 1)

	def test_paid_return_flips_to_haben(self):
		doc = purchase_invoice(
			is_paid=1,
			cash_bank_account="Kasse - _TG",
			base_paid_amount=-119,
			items=[
				frappe._dict(base_net_amount=-100, expense_account="Aufwand - _TG", custom_bu_schlussel="9")
			],
		)
		self.assertEqual(
			self.summary(self.group(doc)),
			[("100.00", "H", "3400", "70000", "9"), ("119.00", "H", "70000", "1600", "90")],
		)

	def test_write_off_row_has_no_bu(self):
		doc = purchase_invoice(
			is_paid=1,
			cash_bank_account="Kasse - _TG",
			base_paid_amount=116,
			write_off_account="Write-off - _TG",
			base_write_off_amount=3,
		)
		self.assertEqual(
			self.summary(self.group(doc))[1:],
			[("116.00", "S", "70000", "1600", "90"), ("3.00", "S", "70000", "4980", "")],
		)

	def test_account_without_number_falls_back_to_temporary_account(self):
		doc = purchase_invoice(is_paid=1, cash_bank_account="No Number - _TG", base_paid_amount=119)
		self.assertEqual(self.summary(self.group(doc))[1], ("119.00", "S", "70000", "9090", "90"))

	def test_sales_invoices_get_no_settlement_rows(self):
		self.assertEqual(
			report.get_invoice_settlement_rows(
				"Sales Invoice", frappe._dict(is_paid=1, cash_bank_account="Kasse - _TG"), {}, "10000", {}
			),
			[],
		)


class TestMappingRouting(SettlementRowsTestCase):
	def test_settlement_row_routing(self):
		row = {report.ROW_KIND_KEY: report.ROW_KIND_SETTLEMENT, report.PARTY_COLUMN_KEY: KONTO}
		expected = {
			GEGENKONTO: KONTO,
			KONTO: None,
			BU: None,
			UMSATZ: None,
			"Fälligkeit": None,
			"Beleginfo - Inhalt 5": "Beleginfo - Inhalt 5",
		}
		for column, target in expected.items():
			with self.subTest(column=column):
				self.assertEqual(report.get_mapping_target_column(row, {"map_to_column": column}), target)

	def test_item_rows_keep_their_bu_and_amount(self):
		row = {"Beleginfo - Art 1": "Purchase Invoice", BU: "9", UMSATZ: Decimal("100.00")}
		self.assertIsNone(report.get_mapping_target_column(row, {"map_to_column": BU}))
		self.assertIsNone(report.get_mapping_target_column(row, {"map_to_column": UMSATZ}))
		self.assertEqual(report.get_mapping_target_column(row, {"map_to_column": KONTO}), KONTO)

	def test_payment_rows_take_every_mapped_column(self):
		row = {"Beleginfo - Art 1": "Payment Entry", report.ROW_KIND_KEY: report.ROW_KIND_PAYMENT}
		for column in (KONTO, GEGENKONTO, BU, UMSATZ):
			with self.subTest(column=column):
				self.assertEqual(report.get_mapping_target_column(row, {"map_to_column": column}), column)

	def test_purchase_mapping_keeps_settlement_accounts_and_shares_the_kreditor(self):
		"""A mapping that sets Konto/BU from items and Gegenkonto from the header must not break settlement rows."""
		doc = purchase_invoice(
			is_paid=1,
			cash_bank_account="Kasse - _TG",
			base_paid_amount=119,
			custom_datev_account_no="70001",
			bill_no="LR-1",
		)
		rows = self.group(doc)
		mappings = [
			{"map_to_field": "items.custom_datev_account_no", "map_to_column": KONTO},
			{"map_to_field": "custom_datev_account_no", "map_to_column": GEGENKONTO},
			{"map_to_field": "items.custom_bu_schlussel", "map_to_column": BU},
			{"map_to_field": "bill_no", "map_to_column": "Beleginfo - Inhalt 5"},
		]

		def resolve(voucher_doc, map_to_field, **kwargs):
			return {
				"items.custom_datev_account_no": "3400",
				"custom_datev_account_no": "70001",
				"items.custom_bu_schlussel": "9",
				"bill_no": "LR-1",
			}[map_to_field]

		with (
			patch.object(report, "get_buchungsstapel_mappings", return_value=["mapping"]),
			patch.object(report, "get_account_maps", return_value=({}, {})),
			patch.object(report, "load_voucher_doc", return_value=doc),
			patch.object(report, "select_buchungsstapel_field_mappings", return_value=mappings),
			patch.object(report, "resolve_map_to_value", side_effect=resolve),
		):
			report.apply_buchungsstapel_mapping(rows, dict(self.filters))

		self.assertEqual(
			self.summary(rows),
			[("100.00", "S", "3400", "70001", "9"), ("119.00", "S", "70001", "1600", "90")],
		)
		self.assertEqual([row["Beleginfo - Inhalt 5"] for row in rows], ["LR-1", "LR-1"])


class TestSettingsBuSchluessel(TestCase):
	def test_blank_without_company_or_settings(self):
		from datev.datev import payment_entry

		self.assertEqual(payment_entry.get_settings_bu_schluessel(None, "pay_bu_schluessel"), "")
		with patch.object(payment_entry.frappe.db, "exists", return_value=False):
			self.assertEqual(payment_entry.get_settings_bu_schluessel("_Test GmbH", "pay_bu_schluessel"), "")
