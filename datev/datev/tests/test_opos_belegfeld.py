# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Belegfeld 1 that lets DATEV OPOS match reconciled payments and credit notes (GitLab #113)."""

from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

from datev.datev.duo import get_settled_document
from datev.datev.report.datev import test_datev
from datev.datev.report.datev.datev import (
	apply_payment_entry_belegfeld_1,
	get_datev_export_filter_values,
	set_credit_note_offset_invoice,
	split_unreferenced_party_row,
)
from datev.datev.tests import test_leistungsdatum


DATEV_MODULE = "datev.datev.report.datev.datev"
SH = "Soll/Haben-Kennzeichen"
UMSATZ = "Umsatz (ohne Soll/Haben-Kz)"
INHALT_2 = "Beleginfo - Inhalt 2"
INVOICE_DATE = date(2026, 11, 2)
INVOICE_SETTINGS = {"payment_belegfeld_1": "invoice"}


# Helpers are borrowed through their modules: a TestCase class bound in this
# module's namespace, or subclassed, would run its tests here again
class TestReconciledPayment(TestCase):
	"""
	A payment matched to its invoice afterwards (Payment Reconciliation).

	ERPNext updates the Payment Entry references, not its GL: the party GL row
	names no invoice, so DATEV OPOS never matched the payment.
	"""

	PAYMENT = test_datev.TestDatevPaymentEntryMultiInvoice.PAYMENT
	setUp = test_datev.TestDatevPaymentEntryMultiInvoice.setUp
	gl_row = test_datev.TestDatevPaymentEntryMultiInvoice.gl_row
	payment_doc = test_datev.TestDatevPaymentEntryMultiInvoice.payment_doc
	summary = test_datev.TestDatevPaymentEntryMultiInvoice.summary

	def reconciled_doc(self, payment_type, *references, currency="EUR"):
		doc = self.payment_doc(payment_type)
		doc["party_account_currency"] = currency
		doc["references"] = [
			frappe._dict(reference_doctype=doctype, reference_name=name, allocated_amount=amount)
			for doctype, name, amount in references
		]
		return doc

	def cached_value(self, doctype, name, field):
		if doctype == "Party Type":
			return "Receivable" if name == "Customer" else "Payable"
		return "EUR"

	def patched(self):
		return (
			patch(f"{DATEV_MODULE}.frappe.get_cached_value", side_effect=self.cached_value),
			patch(f"{DATEV_MODULE}.get_reference_invoice_date", side_effect=self.invoice_date),
		)

	def invoice_date(self, reference):
		if reference and reference.reference_doctype in ("Sales Invoice", "Purchase Invoice"):
			return INVOICE_DATE
		return None

	def group(self, rows, payment_doc, **filters):
		cached, dates = self.patched()
		with cached, dates:
			return test_datev.TestDatevPaymentEntryMultiInvoice.group(self, rows, payment_doc, **filters)

	def split(self, doc, party_rows):
		cached, dates = self.patched()
		with cached, dates:
			return split_unreferenced_party_row(doc, party_rows)

	def test_reconciled_payment_gets_the_settled_document(self):
		self.party_type, self.invoice_doctype = "Supplier", "Purchase Invoice"
		rows = [self.gl_row(169.50, "H", "1820", party=False), self.gl_row(169.50, "S", "70032")]
		doc = self.reconciled_doc("Pay", ("Journal Entry", "ACC-JV-2026-00013", 169.50))
		grouped = apply_payment_entry_belegfeld_1(self.group(rows, doc), INVOICE_SETTINGS)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Belegfeld 1"], "ACC-JV-2026-00013")
		self.assertEqual(grouped[0]["Beleginfo - Inhalt 1"], self.PAYMENT)
		# A Journal Entry has no invoice date and no Beleg to borrow
		self.assertIsNone(grouped[0]["Leistungsdatum"])
		self.assertIsNone(get_settled_document(grouped[0]))

	def test_reconciled_invoice_gives_date_beleglink_and_keeps_kost(self):
		party_row = self.gl_row(100, "H", "10318")
		party_row["_datev_kost1"] = "Main - TC"
		rows = [self.gl_row(100, "S", "1820", party=False), party_row]
		doc = self.reconciled_doc("Receive", ("Sales Invoice", "ACC-SINV-1", 100))

		(row,) = self.group(rows, doc)

		self.assertEqual(row["Beleginfo - Art 2"], "Sales Invoice")
		self.assertEqual(row[INHALT_2], "ACC-SINV-1")
		self.assertEqual(row["Leistungsdatum"], INVOICE_DATE)
		self.assertEqual(row["Datum Zuord. Steuerperiode"], INVOICE_DATE)
		self.assertEqual(row["_datev_kost1"], "Main - TC")
		# The Beleglink of the invoice (GitLab #110)
		self.assertEqual(get_settled_document(row), ("Sales Invoice", "ACC-SINV-1"))

	def test_reconciled_against_two_invoices_and_a_rest(self):
		rows = [self.gl_row(250, "S", "1820", party=False), self.gl_row(250, "H", "10318")]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 100),
			("Sales Invoice", "ACC-SINV-2", 120),
		)
		grouped = self.group(rows, doc, payment_line_mode="per_invoice")

		self.assertEqual(
			[(r[0], r[1], r[4]) for r in self.summary(grouped)],
			[
				(Decimal("100.00"), "S", "ACC-SINV-1"),
				(Decimal("120.00"), "S", "ACC-SINV-2"),
				(Decimal("30.00"), "S", None),
			],
		)
		# The rest has no invoice: no date, Belegfeld 1 keeps the Payment Entry
		self.assertIsNone(grouped[2]["Leistungsdatum"])
		switched = apply_payment_entry_belegfeld_1(grouped, INVOICE_SETTINGS)
		self.assertEqual([row["Belegfeld 1"] for row in switched], ["ACC-SINV-1", "ACC-SINV-2", self.PAYMENT])

	def test_per_payment_keeps_one_net_line(self):
		rows = [self.gl_row(250, "S", "1820", party=False), self.gl_row(250, "H", "10318")]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 100),
			("Sales Invoice", "ACC-SINV-2", 120),
		)
		grouped = self.group(rows, doc, payment_line_mode="per_payment")
		self.assertEqual(
			[(r[0], r[1], r[4]) for r in self.summary(grouped)], [(Decimal("250.00"), "S", None)]
		)

	def test_reconciled_with_credit_note_flips_its_line(self):
		rows = [self.gl_row(80, "S", "1820", party=False), self.gl_row(80, "H", "10318")]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 100),
			("Sales Invoice", "ACC-SINV-3", -20),
		)
		grouped = self.group(rows, doc, payment_line_mode="per_invoice")
		self.assertEqual(
			[(r[0], r[1], r[4]) for r in self.summary(grouped)],
			[(Decimal("100.00"), "S", "ACC-SINV-1"), (Decimal("20.00"), "H", "ACC-SINV-3")],
		)

	def test_partly_allocated_payment_splits_only_its_rest(self):
		"""Allocated to one invoice when made, the rest reconciled to a second one later."""
		rows = [
			self.gl_row(100, "S", "1820", party=False),
			self.gl_row(60, "H", "10318", against="ACC-SINV-1"),
			self.gl_row(40, "H", "10318"),
		]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 60),
			("Sales Invoice", "ACC-SINV-2", 40),
		)
		grouped = self.group(rows, doc, payment_line_mode="per_invoice")
		self.assertEqual(
			[(r[0], r[1], r[4]) for r in self.summary(grouped)],
			[(Decimal("60.00"), "S", "ACC-SINV-1"), (Decimal("40.00"), "S", "ACC-SINV-2")],
		)

	def test_rest_reconciled_with_the_same_invoice_splits(self):
		"""Allocated 60 to an invoice when made, the rest reconciled to that invoice later."""
		party_rows = [self.gl_row(60, "H", "10318", against="ACC-SINV-1"), self.gl_row(40, "H", "10318")]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 60),
			("Sales Invoice", "ACC-SINV-1", 40),
		)
		rows = self.split(doc, party_rows)
		self.assertEqual(
			[(r[UMSATZ], r[SH], r[INHALT_2]) for r in rows],
			[(Decimal("60"), "H", "ACC-SINV-1"), (Decimal("40.00"), "H", "ACC-SINV-1")],
		)

	def test_refund_to_customer_against_credit_note(self):
		"""ERPNext books a refund in the payment's direction: one line, no rest."""
		party_rows = [self.gl_row(100, "S", "10318")]
		doc = self.reconciled_doc("Pay", ("Sales Invoice", "ACC-SINV-3", -100))
		rows = self.split(doc, party_rows)
		self.assertEqual(
			[(r[UMSATZ], r[SH], r[INHALT_2]) for r in rows],
			[(Decimal("100.00"), "S", "ACC-SINV-3")],
		)

	def test_cent_rounding_gives_no_rest_row(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		doc = self.reconciled_doc(
			"Receive",
			("Sales Invoice", "ACC-SINV-1", 33.33),
			("Sales Invoice", "ACC-SINV-2", 33.33),
			("Sales Invoice", "ACC-SINV-3", 33.33),
		)
		rows = self.split(doc, party_rows)
		# The cent goes to the last line, so the lines still add up to the bank amount
		self.assertEqual([r[UMSATZ] for r in rows], [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])

	def test_sales_order_advance_stays(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		doc = self.reconciled_doc("Receive", ("Sales Order", "SAL-ORD-1", 100))
		self.assertIs(self.split(doc, party_rows), party_rows)

	def test_separate_advance_account_stays(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		doc = self.reconciled_doc("Receive", ("Sales Invoice", "ACC-SINV-1", 100))
		doc["book_advance_payments_in_separate_party_account"] = 1
		self.assertIs(self.split(doc, party_rows), party_rows)

	def test_gl_reference_wins(self):
		party_rows = [self.gl_row(100, "H", "10318", against="ACC-SINV-1")]
		doc = self.reconciled_doc("Receive", ("Sales Invoice", "ACC-SINV-9", 100))
		self.assertIs(self.split(doc, party_rows), party_rows)

	def test_unallocated_payment_stays(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		self.assertIs(self.split(self.reconciled_doc("Receive"), party_rows), party_rows)

	def test_references_larger_than_payment_stay(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		doc = self.reconciled_doc("Receive", ("Sales Invoice", "ACC-SINV-1", 150))
		self.assertIs(self.split(doc, party_rows), party_rows)

	def test_foreign_party_currency_stays(self):
		party_rows = [self.gl_row(100, "H", "10318")]
		doc = self.reconciled_doc("Receive", ("Sales Invoice", "ACC-SINV-1", 100), currency="USD")
		self.assertIs(self.split(doc, party_rows), party_rows)


class TestCreditNoteBelegfeld(TestCase):
	def rows(self, is_return, against):
		doc = frappe._dict(name="ACC-PINV-2026-00085", is_return=is_return)
		base_row = {INHALT_2: against}
		rows = [{"Belegfeld 1": doc.name, "Beleginfo - Inhalt 1": doc.name}]
		return set_credit_note_offset_invoice(doc, base_row, rows)

	def belegfeld(self, rows, setting, **filters):
		filters = {"credit_note_belegfeld_1": setting, **filters}
		return apply_payment_entry_belegfeld_1(rows, filters)[0]["Belegfeld 1"]

	def test_default_keeps_credit_note_number(self):
		rows = self.rows(1, "ACC-PINV-2026-00083")
		self.assertEqual(self.belegfeld(rows, "credit_note"), "ACC-PINV-2026-00085")

	def test_setting_uses_original_invoice(self):
		rows = self.rows(1, "ACC-PINV-2026-00083")
		self.assertEqual(self.belegfeld(rows, "original_invoice"), "ACC-PINV-2026-00083")
		self.assertEqual(rows[0]["Beleginfo - Inhalt 1"], "ACC-PINV-2026-00085")

	def test_independent_of_payment_setting(self):
		rows = self.rows(1, "ACC-PINV-2026-00083")
		belegfeld = self.belegfeld(rows, "original_invoice", payment_belegfeld_1="payment_entry")
		self.assertEqual(belegfeld, "ACC-PINV-2026-00083")

	def test_credit_note_with_own_outstanding_keeps_its_number(self):
		rows = self.rows(1, "ACC-PINV-2026-00085")
		self.assertEqual(self.belegfeld(rows, "original_invoice"), "ACC-PINV-2026-00085")

	def test_normal_invoice_is_untouched(self):
		rows = self.rows(0, "ACC-PINV-2026-00083")
		self.assertEqual(self.belegfeld(rows, "original_invoice"), "ACC-PINV-2026-00085")


class TestOposBelegfeldExport(TestCase):
	"""End to end: real vouchers through prepare_buchungsstapel_transactions."""

	setUp = test_leistungsdatum.TestLeistungsdatum.setUp
	account = test_leistungsdatum.TestLeistungsdatum.account
	export = test_leistungsdatum.TestLeistungsdatum.export
	rows_of = test_leistungsdatum.TestLeistungsdatum.rows_of
	make_sales_invoice = test_leistungsdatum.TestLeistungsdatum.make_sales_invoice

	def tearDown(self):
		frappe.db.rollback()

	def make_unallocated_payment(self, amount):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"company": self.company.name,
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": self.customer.name,
				"posting_date": self.payment_date,
				"paid_from": self.receivable,
				"paid_to": self.bank,
				"paid_amount": amount,
				"received_amount": amount,
				"reference_no": "_Test #113",
				"reference_date": self.payment_date,
			}
		).insert()
		payment.submit()
		return payment

	def reconcile(self, payment, invoice, amount):
		reconciliation = frappe.new_doc("Payment Reconciliation")
		reconciliation.company = self.company.name
		reconciliation.party_type = "Customer"
		reconciliation.party = self.customer.name
		reconciliation.receivable_payable_account = self.receivable
		reconciliation.from_invoice_date = reconciliation.from_payment_date = self.invoice_date
		reconciliation.to_invoice_date = reconciliation.to_payment_date = self.payment_date
		reconciliation.get_unreconciled_entries()
		invoices = [row.as_dict() for row in reconciliation.invoices if row.invoice_number == invoice.name]
		payments = [row.as_dict() for row in reconciliation.payments if row.reference_name == payment.name]
		reconciliation.allocate_entries({"invoices": invoices, "payments": payments})
		for allocation in reconciliation.allocation:
			allocation.allocated_amount = amount
		reconciliation.reconcile()

	def test_reconciled_payment_names_the_invoice(self):
		invoice = self.make_sales_invoice(self.invoice_date, rate=100)
		payment = self.make_unallocated_payment(130)
		self.reconcile(payment, invoice, 100)
		# The GL still names only the payment itself
		self.assertFalse(
			frappe.db.exists(
				"GL Entry", {"voucher_no": payment.name, "against_voucher": invoice.name, "is_cancelled": 0}
			)
		)

		rows = self.rows_of(payment.name, payment_belegfeld_1="invoice")

		self.assertEqual(
			[(row["Belegfeld 1"], row["Umsatz (ohne Soll/Haben-Kz)"], row.get(INHALT_2)) for row in rows],
			[(invoice.name, Decimal("100.00"), invoice.name), (payment.name, Decimal("30.00"), None)],
		)
		self.assertEqual(rows[0]["Leistungsdatum"], self.invoice_date)
		self.assertTrue(all(row["Beleginfo - Inhalt 1"] == payment.name for row in rows))

	def make_credit_note(self, invoice, update_outstanding_for_self):
		credit_note = make_sales_return(invoice.name)
		credit_note.posting_date = self.payment_date
		credit_note.set_posting_time = 1
		credit_note.update_outstanding_for_self = update_outstanding_for_self
		credit_note.insert()
		credit_note.submit()
		return credit_note

	def test_sales_return_carries_the_original_invoice(self):
		invoice = self.make_sales_invoice(self.invoice_date, rate=100)
		# Booked against the invoice: "Update Outstanding for Self" off
		credit_note = self.make_credit_note(invoice, update_outstanding_for_self=0)

		default_rows = self.rows_of(credit_note.name)
		offset_rows = self.rows_of(credit_note.name, credit_note_belegfeld_1="original_invoice")

		self.assertTrue(all(row["Belegfeld 1"] == credit_note.name for row in default_rows), default_rows)
		self.assertTrue(all(row["Belegfeld 1"] == invoice.name for row in offset_rows), offset_rows)
		self.assertTrue(all(row["Beleginfo - Inhalt 1"] == credit_note.name for row in offset_rows))

	def test_sales_return_with_own_outstanding_keeps_its_number(self):
		"""ERPNext v16's default for a return: it keeps an outstanding amount of its own."""
		invoice = self.make_sales_invoice(self.invoice_date, rate=100)
		credit_note = self.make_credit_note(invoice, update_outstanding_for_self=1)

		rows = self.rows_of(credit_note.name, credit_note_belegfeld_1="original_invoice")

		self.assertTrue(all(row["Belegfeld 1"] == credit_note.name for row in rows), rows)

	def test_settings_default_and_validation(self):
		self.assertEqual(
			get_datev_export_filter_values(self.company.name)["credit_note_belegfeld_1"], "credit_note"
		)
		settings = frappe.get_doc("DATEV Settings", self.company.name)
		settings.credit_note_belegfeld_1 = "invoice"
		self.assertRaisesRegex(frappe.ValidationError, "Belegfeld 1 on Credit Notes", settings.validate)
