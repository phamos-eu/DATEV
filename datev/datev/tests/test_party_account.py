# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Personenkonten for Customers and Suppliers (GitLab #42, #43)."""

from unittest import TestCase

import frappe
from frappe.utils import random_string, today

from datev.datev.party_account import (
	NumberRangeUsedUpError,
	assign_personenkonten,
	create_personenkonto,
	get_account_name,
	get_companies_without_personenkonto,
	get_next_free_number,
)
from datev.datev.report.datev.test_datev import make_company, make_datev_settings, setup_fiscal_year


COMPANY = "_Test Personenkonten GmbH"
ABBR = "_TPK"


class PersonenkontoCase(TestCase):
	"""Own company, so the other tests' customers never get Personenkonten."""

	def setUp(self):
		self.company = make_company(COMPANY, ABBR)
		make_datev_settings(self.company)
		setup_fiscal_year()
		self.debtor_parent = self.account("10000")
		self.creditor_parent = self.account("70000")
		frappe.db.commit()

	def tearDown(self):
		frappe.db.rollback()
		self.configure(mode="")

	def account(self, number):
		return frappe.db.get_value("Account", {"account_number": number, "company": COMPANY}, "name")

	def configure(self, mode="number", auto=0, **values):
		settings = frappe.get_doc("DATEV Settings", COMPANY)
		settings.update(
			{
				"personenkonto_mode": mode,
				"auto_create_debtor_account": auto,
				"auto_create_creditor_account": auto,
				"debtor_parent_account": self.debtor_parent if mode == "account" else None,
				"creditor_parent_account": self.creditor_parent if mode == "account" else None,
				"debtor_number_start": 10000,
				"debtor_number_end": 69999,
				"creditor_number_start": 70000,
				"creditor_number_end": 99999,
				**values,
			}
		)
		settings.save()
		frappe.db.commit()
		return settings

	def make_party(self, party_type, name=None):
		name = name or f"_Test PK {party_type} {random_string(6)}"
		values = {"doctype": party_type}
		if party_type == "Customer":
			values.update(
				customer_name=name,
				customer_type="Company",
				customer_group=frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			)
		else:
			values.update(
				supplier_name=name,
				supplier_group=frappe.db.get_value("Supplier Group", {"is_group": 0}, "name"),
			)
		return frappe.get_doc(values).insert()

	def party_row(self, doc):
		doc.reload()
		return next((row for row in doc.accounts if row.company == COMPANY), None)

	def next_free(self, start, end):
		return get_next_free_number(COMPANY, start, end, for_update=False)


class TestSettings(PersonenkontoCase):
	def test_valid_settings_save(self):
		self.configure(mode="number")
		self.configure(mode="account")

	def test_numbers_need_one_digit_more_than_the_account_length(self):
		with self.assertRaisesRegex(frappe.ValidationError, "5 digits"):
			self.configure(debtor_number_start=1000, debtor_number_end=6999)

	def test_ranges_must_not_overlap(self):
		with self.assertRaisesRegex(frappe.ValidationError, "overlap"):
			self.configure(creditor_number_start=60000)

	def test_parent_account_needs_the_right_root_type(self):
		with self.assertRaisesRegex(frappe.ValidationError, "root type"):
			self.configure(mode="account", debtor_parent_account=self.creditor_parent)


class TestNumberMode(PersonenkontoCase):
	def test_new_customer_gets_the_next_number_and_keeps_no_own_account(self):
		self.configure(mode="number", auto=1)
		expected = self.next_free(10000, 69999)
		accounts_before = frappe.db.count("Account", {"company": COMPANY})

		row = self.party_row(self.make_party("Customer"))

		self.assertEqual(row.debtor_creditor_number, str(expected))
		self.assertFalse(row.account)
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY}), accounts_before)

	def test_a_number_typed_on_another_party_is_never_reused(self):
		self.configure(mode="number", auto=0)
		typed = self.next_free(10000, 69999)
		other = self.make_party("Customer")
		other.append("accounts", {"company": COMPANY, "debtor_creditor_number": str(typed)})
		other.save()

		customer = self.make_party("Customer")
		result = create_personenkonto("Customer", customer.name, COMPANY)

		self.assertEqual(result["number"], str(typed + 1))

	def test_supplier_uses_the_kreditor_range(self):
		self.configure(mode="number", auto=1)
		row = self.party_row(self.make_party("Supplier"))
		self.assertGreaterEqual(int(row.debtor_creditor_number), 70000)

	def test_used_up_range_stops_the_save(self):
		used = self.next_free(10000, 69999) - 1
		self.configure(mode="number", auto=1, debtor_number_start=used, debtor_number_end=used)
		with self.assertRaises(NumberRangeUsedUpError):
			self.make_party("Customer")


class TestAccountMode(PersonenkontoCase):
	def test_new_supplier_gets_its_own_account(self):
		self.configure(mode="account", auto=1)
		expected = self.next_free(70000, 99999)
		supplier = self.make_party("Supplier")

		row = self.party_row(supplier)
		account = frappe.get_doc("Account", row.account)
		self.assertEqual(row.debtor_creditor_number, str(expected))
		self.assertEqual(account.account_number, str(expected))
		self.assertEqual(account.parent_account, self.creditor_parent)
		self.assertEqual(account.account_type, "Payable")
		self.assertEqual(account.account_name, supplier.supplier_name)

	def test_button_creates_it_once(self):
		self.configure(mode="account", auto=0)
		customer = self.make_party("Customer")
		self.assertEqual(get_companies_without_personenkonto("Customer", customer.name), [COMPANY])

		result = create_personenkonto("Customer", customer.name, COMPANY)

		self.assertEqual(self.party_row(customer).account, result["account"])
		self.assertEqual(get_companies_without_personenkonto("Customer", customer.name), [])
		with self.assertRaisesRegex(frappe.ValidationError, "already has"):
			create_personenkonto("Customer", customer.name, COMPANY)

	def test_own_account_without_number_only_gets_the_number_copied(self):
		self.configure(mode="account", auto=0)
		customer = self.make_party("Customer")
		create_personenkonto("Customer", customer.name, COMPANY)
		row = self.party_row(customer)
		frappe.db.set_value(row.doctype, row.name, "debtor_creditor_number", "")
		accounts_before = frappe.db.count("Account", {"company": COMPANY})

		result = create_personenkonto("Customer", customer.name, COMPANY)

		self.assertEqual(result["action"], "copy")
		self.assertEqual(result["account"], row.account)
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY}), accounts_before)

	def test_account_name_is_cleaned_and_shortened(self):
		name = get_account_name("A <b>" + "x" * 200, 10001, COMPANY, "CUST-1")
		self.assertNotIn("<", name)
		self.assertLessEqual(len(f"10001 - {name} - {ABBR}"), 140)
		self.assertEqual(get_account_name("<>", 10001, COMPANY, "CUST-1"), "CUST-1")


class TestAssignExisting(PersonenkontoCase):
	def make_booking(self, customer):
		receivable = frappe.get_cached_value("Company", COMPANY, "default_receivable_account")
		income = self.account("4200")
		journal_entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": COMPANY,
				"posting_date": today(),
				"accounts": [
					{
						"account": receivable,
						"party_type": "Customer",
						"party": customer,
						"debit_in_account_currency": 10,
						"cost_center": self.company.cost_center,
					},
					{
						"account": income,
						"credit_in_account_currency": 10,
						"cost_center": self.company.cost_center,
						"custom_bu_schlussel": "3",
					},
				],
			}
		).insert()
		journal_entry.submit()

	def test_preview_changes_nothing_and_run_assigns_only_booked_parties(self):
		self.configure(mode="number", auto=0)
		booked = self.make_party("Customer")
		unbooked = self.make_party("Customer")
		self.make_booking(booked.name)
		frappe.db.commit()

		preview = assign_personenkonten(COMPANY, party_type="Customer", only_used=1, apply=0)
		parties = [row["party"] for row in preview["rows"]]
		self.assertIn(booked.name, parties)
		self.assertNotIn(unbooked.name, parties)
		self.assertIsNone(self.party_row(booked))

		all_parties = assign_personenkonten(COMPANY, party_type="Customer", only_used=0, apply=0)
		self.assertIn(unbooked.name, [row["party"] for row in all_parties["rows"]])

		expected = next(row["number"] for row in preview["rows"] if row["party"] == booked.name)
		assign_personenkonten(COMPANY, party_type="Customer", only_used=1, apply=1)
		self.assertEqual(self.party_row(booked).debtor_creditor_number, expected)
		self.assertIsNone(self.party_row(unbooked))

		again = assign_personenkonten(COMPANY, party_type="Customer", only_used=1, apply=0)
		self.assertNotIn(booked.name, [row["party"] for row in again["rows"]])

	def test_used_up_range_lists_the_parties_left(self):
		used = self.next_free(10000, 69999) - 1
		self.configure(mode="number", auto=0, debtor_number_start=used, debtor_number_end=used)
		customer = self.make_party("Customer")
		frappe.db.commit()

		result = assign_personenkonten(COMPANY, party_type="Customer", only_used=0, apply=1)

		self.assertTrue(result["stopped"])
		self.assertIn(customer.name, result["stopped"][0]["parties"])
		self.assertIsNone(self.party_row(customer))
