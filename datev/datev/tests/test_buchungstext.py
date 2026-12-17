# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Buchungstext from party and document instead of ERPNext's own remarks (GitLab #116)."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev.datev import (
	is_erpnext_default_remark,
	make_buchungstext,
	prepare_buchungsstapel_transactions,
	replace_default_buchungstext,
)


DATEV_MODULE = "datev.datev.report.datev.datev"

NAMES = {
	("Customer", "K-0308"): "Blumen Meyer GmbH",
	("Supplier", "L-0236"): "Hako Paxan",
	("Supplier", "L-0255"): "Tankstelle",
}
BILLS = {"ACC-PINV-2026-00040": "RE 4711"}


def row(voucher_type, voucher_no, text, party_type=None, party=None, **fields):
	return {
		"Buchungstext": text,
		"Belegfeld 1": voucher_no,
		"Beleginfo - Art 1": voucher_type,
		"Beleginfo - Inhalt 1": voucher_no,
		"Beleginfo - Art 3": party_type,
		"Beleginfo - Inhalt 3": party,
		**fields,
	}


def fake_get_all(doctype, filters, fields):
	names = filters["name"][1]
	if doctype == "Purchase Invoice":
		return [frappe._dict(name=n, bill_no=BILLS.get(n)) for n in names]
	field = fields[1]
	return [frappe._dict({"name": n, field: NAMES.get((doctype, n))}) for n in names]


class TestDefaultRemark(TestCase):
	def test_erpnext_remarks_are_recognised(self):
		for text in (
			"No Remarks",
			"Keine Anmerkungen",
			"",
			"  ",
			None,
			"Amount EUR 169.5 paid to L-0032 Transaction reference no d60b66f8",
			"Amount EUR 799.6099999999999 paid to L-0236 Transaction reference",
			"Amount EUR 28.0 received from K-0108 Transaction reference n",
			"Betrag EUR 6.99 bezahlt an L-0251 Transaktion Referenznummer 3",
			"Amount EUR 500.0 transferred from 1200 - Bank to 1000 - Kasse",
			"Against Supplier Invoice 2511392 dated 01.01.2026",
			"Gegen Lieferantenrechnung 4849 von 08.01.2026",
		):
			self.assertTrue(is_erpnext_default_remark(text), text)

	def test_user_remarks_stay(self):
		for text in ("Fleurop 12/25", "Miete Januar", "EB-Wert", "Amount due for plants", "No Remarks here"):
			self.assertFalse(is_erpnext_default_remark(text), text)


class TestMakeBuchungstext(TestCase):
	def test_name_and_document_joined_by_a_space(self):
		self.assertEqual(make_buchungstext("Hako Paxan", "RE 4711"), "Hako Paxan RE 4711")

	def test_line_breaks_and_double_spaces_go(self):
		self.assertEqual(make_buchungstext("Hako\nPaxan  GmbH", " RE 4711\r\n"), "Hako Paxan GmbH RE 4711")

	def test_long_name_is_shortened_and_document_kept(self):
		text = make_buchungstext("N" * 70, "RE-2026-0815")
		self.assertEqual(len(text), 60)
		self.assertTrue(text.endswith(" RE-2026-0815"))

	def test_document_longer_than_the_field_is_cut(self):
		text = make_buchungstext("Hako Paxan", "9" * 70)
		self.assertEqual(text, "9" * 60)

	def test_name_alone_is_cut(self):
		self.assertEqual(make_buchungstext("N" * 70, None), "N" * 60)


class TestReplaceDefaultBuchungstext(TestCase):
	def replace(self, *rows):
		with patch(f"{DATEV_MODULE}.frappe.get_all", side_effect=fake_get_all):
			return [r["Buchungstext"] for r in replace_default_buchungstext(list(rows))]

	def test_sales_invoice_gets_customer_name(self):
		texts = self.replace(row("Sales Invoice", "ACC-SINV-2026-00021", "No Remarks", "Customer", "K-0308"))
		self.assertEqual(texts, ["Blumen Meyer GmbH"])

	def test_sales_invoice_without_remark_gets_customer_name(self):
		texts = self.replace(row("Sales Invoice", "ACC-SINV-2026-00022", None, "Customer", "K-0308"))
		self.assertEqual(texts, ["Blumen Meyer GmbH"])

	def test_purchase_invoice_gets_supplier_name_and_bill_no(self):
		texts = self.replace(
			row(
				"Purchase Invoice",
				"ACC-PINV-2026-00065",
				"Gegen Lieferantenrechnung 4849 von 08.01.2026",
				"Supplier",
				"L-0255",
				**{"Beleginfo - Inhalt 5": "4849"},
			)
		)
		self.assertEqual(texts, ["Tankstelle 4849"])

	def test_payment_gets_party_and_settled_document(self):
		texts = self.replace(
			row(
				"Payment Entry",
				"ACC-PAY-2026-00090",
				"Amount EUR 424.21 paid to L-0236 Transaction reference no 6d4284c",
				"Supplier",
				"L-0236",
				_datev_payment_reference="ACC-PINV-2026-00040",
			),
			row(
				"Payment Entry",
				"ACC-PAY-2026-00071",
				"Amount EUR 100.0 received from K-0308 Transaction reference",
				"Customer",
				"K-0308",
				**{"Beleginfo - Inhalt 2": "ACC-SINV-2026-00021"},
			),
		)
		self.assertEqual(texts, ["Hako Paxan RE 4711", "Blumen Meyer GmbH ACC-SINV-2026-00021"])

	def test_unallocated_payment_gets_party_only(self):
		texts = self.replace(
			row(
				"Payment Entry",
				"ACC-PAY-2026-00062",
				"Amount EUR 169.5 paid to L-0236 Transaction reference no d60b66f8",
				"Supplier",
				"L-0236",
				**{"Beleginfo - Inhalt 2": "ACC-PAY-2026-00062"},
			)
		)
		self.assertEqual(texts, ["Hako Paxan"])

	def test_journal_entry_with_party_gets_party_name(self):
		texts = self.replace(row("Journal Entry", "ACC-JV-2026-00003", "", "Supplier", "L-0255"))
		self.assertEqual(texts, ["Tankstelle"])

	def test_user_remark_stays(self):
		remark = row("Purchase Invoice", "ACC-PINV-2026-00007", "Heyl b.v. EU", "Supplier", "L-0236")
		self.assertEqual(self.replace(remark), ["Heyl b.v. EU"])

	def test_row_without_party_loses_the_placeholder(self):
		self.assertEqual(self.replace(row("Journal Entry", "ACC-JV-2026-00001", "No Remarks")), [""])

	def test_internal_transfer_keeps_erpnext_text(self):
		# No party: ERPNext's text names the accounts, so it stays
		text = "Amount EUR 500.0 transferred from 1200 - Bank to 1000 - Kasse"
		self.assertEqual(self.replace(row("Payment Entry", "ACC-PAY-2026-00100", text)), [text])

	def test_unknown_party_falls_back_to_id(self):
		texts = self.replace(
			row(
				"Purchase Invoice",
				"X",
				"No Remarks",
				"Supplier",
				"L-9999",
				**{"Beleginfo - Inhalt 5": "RE 1"},
			)
		)
		self.assertEqual(texts, ["L-9999 RE 1"])

	def test_no_lookup_when_every_text_is_a_users(self):
		with patch(f"{DATEV_MODULE}.frappe.get_all") as get_all:
			replace_default_buchungstext([row("Sales Invoice", "S", "Fleurop 12/25", "Customer", "K-0308")])
		get_all.assert_not_called()


class TestBuchungstextInExport(TestCase):
	def prepare(self, rows, mapping=lambda r, _f: r):
		filters = {"company": "_Test GmbH", "against_account": "9090", "invoice_amount_basis": "gross"}
		with (
			patch(f"{DATEV_MODULE}.get_transactions", return_value=rows),
			patch(f"{DATEV_MODULE}.group_sales_invoice_buchungsstapel", side_effect=lambda r, _f: r),
			patch(f"{DATEV_MODULE}.group_payment_entry_buchungsstapel", side_effect=lambda r, _f: r),
			patch(f"{DATEV_MODULE}.group_journal_entry_buchungsstapel", side_effect=lambda r, _f: r),
			patch(f"{DATEV_MODULE}.apply_buchungsstapel_mapping", side_effect=mapping),
			patch(f"{DATEV_MODULE}.get_party_names", return_value=NAMES),
		):
			return prepare_buchungsstapel_transactions(filters)

	def test_export_replaces_erpnext_remark(self):
		rows = self.prepare([row("Sales Invoice", "ACC-SINV-2026-00021", "No Remarks", "Customer", "K-0308")])
		self.assertEqual(rows[0]["Buchungstext"], "Blumen Meyer GmbH")

	def test_text_from_datev_mapping_stays(self):
		def mapping_sets_text(rows, _filters):
			for r in rows:
				r["Buchungstext"] = "Erlöse Markt"
			return rows

		rows = self.prepare(
			[row("Sales Invoice", "ACC-SINV-2026-00021", "No Remarks", "Customer", "K-0308")],
			mapping=mapping_sets_text,
		)
		self.assertEqual(rows[0]["Buchungstext"], "Erlöse Markt")
