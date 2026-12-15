import csv
import json
import zipfile
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import (
	create_sales_invoice,
)
from frappe.utils import cstr, now_datetime, today

from datev.datev.report.datev.datev import (
	apply_buchungsstapel_mapping,
	apply_payment_entry_belegfeld_1,
	build_datev_export_filters,
	clear_automatic_account_bu_schluessel,
	collect_used_master_data,
	download_datev_csv,
	execute,
	get_account_names,
	get_customers,
	get_datev_csv_files,
	get_debtors_creditors,
	get_invoice_item_amount,
	get_invoice_item_tax_rate_total,
	get_journal_entry_party_pair_rows,
	get_mapping_target_column,
	get_payment_entry_params,
	get_purchase_invoice_params,
	get_sales_invoice_params,
	get_suppliers,
	get_transactions,
	group_journal_entry_buchungsstapel,
	group_payment_entry_buchungsstapel,
	group_sales_invoice_buchungsstapel,
	normalize_mapped_value,
	prepare_buchungsstapel_transactions,
	run_query,
)
from datev.utils.datev_constants import (
	AccountNames,
	DebtorsCreditors,
	Transactions,
)
from datev.utils.datev_csv import get_datev_csv, get_header


def make_company(company_name, abbr):
	if not frappe.db.exists("Company", company_name):
		company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": company_name,
				"abbr": abbr,
				"default_currency": "EUR",
				"country": "Germany",
				"create_chart_of_accounts_based_on": "Standard Template",
				"chart_of_accounts": "SKR04 mit Kontonummern",
			}
		)
		company.insert()
	else:
		company = frappe.get_doc("Company", company_name)

	# indempotent
	company.create_default_warehouses()

	if not frappe.db.get_value("Cost Center", {"is_group": 0, "company": company.name}):
		company.create_default_cost_center()

	company.save()
	return company


def setup_fiscal_year():
	# ERPNext has no "default" Fiscal Year any more; the export resolves it from the posting dates.
	year = cstr(now_datetime().year)
	if not frappe.db.get_value("Fiscal Year", {"year": year}, "name"):
		try:
			frappe.get_doc(
				{
					"doctype": "Fiscal Year",
					"year": year,
					"year_start_date": f"{year}-01-01",
					"year_end_date": f"{year}-12-31",
				}
			).insert()
		except frappe.NameError:
			pass


def make_customer_with_account(customer_name, company):
	acc_name = frappe.db.get_value(
		"Account", {"account_name": customer_name, "company": company.name}, "name"
	)

	if not acc_name:
		acc = frappe.get_doc(
			{
				"doctype": "Account",
				"parent_account": "1 - Forderungen aus Lieferungen und Leistungen - _TG",
				"account_name": customer_name,
				"company": company.name,
				"account_type": "Receivable",
				"account_number": "10001",
			}
		)
		acc.insert()
		acc_name = acc.name

	if not frappe.db.exists("Customer", customer_name):
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": customer_name,
				"customer_type": "Company",
				# The site default may be the group "All Customer Groups", which a Customer must not use.
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
				"accounts": [{"company": company.name, "account": acc_name}],
			}
		)
		customer.insert()
	else:
		customer = frappe.get_doc("Customer", customer_name)

	return customer


def make_item(item_code, company):
	warehouse_name = frappe.db.get_value(
		"Warehouse", {"warehouse_name": "Stores", "company": company.name}, "name"
	)

	if not frappe.db.exists("Item", item_code):
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"description": item_code,
				"item_group": "All Item Groups",
				"is_stock_item": 0,
				"is_purchase_item": 0,
				"is_customer_provided_item": 0,
				"item_defaults": [{"default_warehouse": warehouse_name, "company": company.name}],
			}
		)
		item.insert()
	else:
		item = frappe.get_doc("Item", item_code)
	return item


def make_datev_settings(company):
	if not frappe.db.exists("DATEV Settings", company.name):
		frappe.get_doc(
			{
				"doctype": "DATEV Settings",
				"client": company.name,
				"client_number": "12345",
				"consultant_number": "67890",
				"temporary_against_account_number": "9999",
			}
		).insert()


def soll_haben_accounts(row):
	"""(Soll account, Haben account, BU) of a DATEV row; S/H refers to Konto."""
	konto = row["Konto"]
	gegenkonto = row["Gegenkonto (ohne BU-Schlüssel)"]
	if row["Soll/Haben-Kennzeichen"] == "S":
		return konto, gegenkonto, row["BU-Schlüssel"]
	return gegenkonto, konto, row["BU-Schlüssel"]


class TestDatev(TestCase):
	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		self.customer = make_customer_with_account("_Test Kunde GmbH", self.company)
		self.filters = {
			"company": self.company.name,
			"from_date": today(),
			"to_date": today(),
			"temporary_against_account_number": "9999",
			"against_account": "9999",
			"opening_account": "9998",
		}

		make_datev_settings(self.company)
		item = make_item("_Test Item", self.company)
		setup_fiscal_year()

		warehouse = frappe.db.get_value(
			"Item Default",
			{"parent": item.name, "company": self.company.name},
			"default_warehouse",
		)

		income_account = frappe.db.get_value(
			"Account", {"account_number": "4200", "company": self.company.name}, "name"
		)

		tax_account = frappe.db.get_value(
			"Account", {"account_number": "3806", "company": self.company.name}, "name"
		)

		si = create_sales_invoice(
			company=self.company.name,
			customer=self.customer.name,
			currency=self.company.default_currency,
			debit_to=self.customer.accounts[0].account,
			income_account=income_account,
			expense_account="6990 - Herstellungskosten - _TG",
			cost_center=self.company.cost_center,
			warehouse=warehouse,
			item=item.name,
			do_not_save=1,
		)

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": tax_account,
				"description": "Umsatzsteuer 19 %",
				"rate": 19,
				"cost_center": self.company.cost_center,
			},
		)

		si.cost_center = self.company.cost_center

		si.save()
		si.submit()

	def test_columns(self):
		def is_subset(get_data, allowed_keys):
			"""
			Validate that the dict contains only allowed keys.

			Params:
			get_data -- Function that returns a list of dicts.
			allowed_keys -- List of allowed keys
			"""
			data = get_data(self.filters)
			if data == []:
				# No data and, therefore, no columns is okay
				return True
			actual_set = set(data[0].keys())
			# allowed set must be interpreted as unicode to match the actual set
			allowed_set = set({frappe.as_unicode(key) for key in allowed_keys})
			return actual_set.issubset(allowed_set)

		self.assertTrue(is_subset(get_transactions, Transactions.COLUMNS))
		self.assertTrue(is_subset(get_customers, DebtorsCreditors.COLUMNS))
		self.assertTrue(is_subset(get_suppliers, DebtorsCreditors.COLUMNS))
		self.assertTrue(is_subset(get_account_names, AccountNames.COLUMNS))

	def test_header(self):
		self.assertTrue(Transactions.DATA_CATEGORY in get_header(self.filters, Transactions))
		self.assertTrue(AccountNames.DATA_CATEGORY in get_header(self.filters, AccountNames))
		self.assertTrue(DebtorsCreditors.DATA_CATEGORY in get_header(self.filters, DebtorsCreditors))

	def test_csv(self):
		test_data = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100.5,
				"Soll/Haben-Kennzeichen": "H",
				"Kontonummer": "4200",
				"Gegenkonto (ohne BU-Schlüssel)": "10000",
				"Belegdatum": today(),
				"Buchungstext": "No remark",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Inhalt 1": "SINV-0001",
			}
		]
		comma_csv = get_datev_csv(
			data=test_data,
			filters={**self.filters, "umsatz_decimal_separator": ","},
			csv_class=Transactions,
		)
		self.assertIn(b"100,5", comma_csv)

	# DATEV Settings tax fields: tested in test_datev_settings_check (GitLab #114)
	@patch(
		"datev.datev.report.datev.datev.assert_datev_settings_complete",
		new=lambda company: None,
	)
	def test_download(self):
		"""Assert that the returned file is a ZIP file."""
		download_datev_csv(self.filters)

		# zipfile.is_zipfile() expects a file-like object
		zip_buffer = BytesIO()
		zip_buffer.write(frappe.response["filecontent"])

		self.assertTrue(zipfile.is_zipfile(zip_buffer))

	def test_master_data_comes_from_the_buchungsstapel(self):
		"""Master-data files hold what the Buchungsstapel uses, nothing else (GitLab #76)."""
		set_debtor_creditor_number(self.customer.name, self.company.name, "10001")
		unused = make_customer_without_bookings("_Test Kunde ohne Buchung", self.company.name, "10002")

		filters = build_datev_export_filters(self.company.name, today(), today())
		files = {
			csv_file["file_name"]: read_datev_csv(csv_file["csv_data"])
			for csv_file in get_datev_csv_files(filters)["csv_files"]
		}

		buchungsstapel = files["EXTF_Buchungsstapel.csv"]
		used_numbers = {row["Konto"] for row in buchungsstapel} | {
			row["Gegenkonto (ohne BU-Schlüssel)"] for row in buchungsstapel
		}
		kunden = {row["Konto"]: row for row in files["EXTF_Kunden.csv"]}
		konten = {row["Konto"] for row in files["EXTF_Kontenbeschriftungen.csv"]}

		# The customer has no address and is still exported
		self.assertIn("10001", used_numbers)
		self.assertEqual(kunden["10001"]["Name (Adressatentyp Unternehmen)"], self.customer.customer_name)
		# A customer without bookings in the period is left out
		self.assertNotIn("10002", kunden, unused.name)
		# Every Sachkonto of the Buchungsstapel is labelled, and only those
		existing = set(
			frappe.get_all(
				"Account", filters={"company": self.company.name, "is_group": 0}, pluck="account_number"
			)
		)
		self.assertEqual(konten, (used_numbers & existing) - set(kunden))
		self.assertNotIn("10001", konten)


class TestCollectUsedMasterData(TestCase):
	"""Edge cases of collect_used_master_data (GitLab #76)."""

	def collect(self, transactions, personenkonten, disabled_party_mode="export"):
		rows = [
			frappe._dict(
				party_type=row[0], party=row[1], number=row[2], disabled=row[3] if len(row) > 3 else 0
			)
			for row in personenkonten
		]
		filters = {"company": "X", "account_number_length": 4, "disabled_party_mode": disabled_party_mode}
		with patch("datev.datev.report.datev.datev.get_personenkonten", return_value=rows):
			return collect_used_master_data(transactions, filters)

	def test_disabled_party_is_exported_by_default(self):
		used = self.collect([{"Konto": "70003"}], [("Supplier", "Rufus", "70003", 1)])
		self.assertEqual(used["parties"]["Supplier"], ["Rufus"])
		self.assertEqual(used["warnings"], [])

	def test_disabled_party_left_out_when_set(self):
		"""Left out with a warning; its number is neither a Sachkonto nor an orphan."""
		used = self.collect(
			[{"Konto": "70003", "Gegenkonto (ohne BU-Schlüssel)": "1800"}],
			[("Supplier", "Rufus", "70003", 1)],
			disabled_party_mode="leave_out",
		)
		self.assertEqual(used["parties"]["Supplier"], [])
		self.assertEqual(used["account_numbers"], ["1800"])
		self.assertEqual(len(used["warnings"]), 1)
		self.assertIn("disabled", used["warnings"][0])

	def test_party_found_by_number_only(self):
		"""A Personenkonto a DATEV Mapping put on Konto, without Beleginfo 3."""
		used = self.collect(
			[{"Konto": "70003", "Gegenkonto (ohne BU-Schlüssel)": "1800"}],
			[("Supplier", "Rufus", "70003")],
		)
		self.assertEqual(used["parties"]["Supplier"], ["Rufus"])
		self.assertEqual(used["account_numbers"], ["1800"])
		self.assertEqual(used["warnings"], [])

	def test_party_without_number_is_reported(self):
		used = self.collect(
			[
				{
					"Konto": "1200",
					"Gegenkonto (ohne BU-Schlüssel)": "4400",
					"Beleginfo - Art 3": "Customer",
					"Beleginfo - Inhalt 3": "<b>Kunde</b>",
				}
			],
			[("Customer", "<b>Kunde</b>", None)],
		)
		self.assertEqual(used["parties"]["Customer"], [])
		self.assertEqual(used["account_numbers"], ["1200", "4400"])
		self.assertEqual(len(used["warnings"]), 1)
		# Shown as HTML on the DATEV Export form
		self.assertIn("&lt;b&gt;Kunde&lt;/b&gt;", used["warnings"][0])

	def test_orphan_personenkonto_is_reported_not_labelled(self):
		"""A 5-digit number no party owns never goes to Kontenbeschriftungen."""
		used = self.collect([{"Konto": "10999", "Gegenkonto (ohne BU-Schlüssel)": "4400"}], [])
		self.assertEqual(used["account_numbers"], ["4400"])
		self.assertEqual(len(used["warnings"]), 1)
		self.assertIn("10999", used["warnings"][0])


class TestDebtorsCreditorsRows(TestCase):
	"""Konto and address of a Debitoren/Kreditoren row (GitLab #76)."""

	def setUp(self):
		self.company = make_company("_Test GmbH", "_TG")
		self.filters = {"company": self.company.name, "account_number_length": 4}

	def test_billing_address_when_no_primary_address(self):
		customer = make_customer_without_bookings("_Test Kunde Rechnungsadresse", self.company.name, "10003")
		make_address(customer.name, "Shipping", "Lagerweg 1")
		make_address(customer.name, "Billing", "Rechnungsweg 2")

		(row,) = get_debtors_creditors(self.filters, "Customer", [customer.name])

		self.assertEqual(row["Konto"], "10003")
		self.assertEqual(row["Straße"], "Rechnungsweg 2")

	def test_primary_address_wins_over_billing_address(self):
		customer = make_customer_without_bookings("_Test Kunde Hauptadresse", self.company.name, "10004")
		make_address(customer.name, "Billing", "Rechnungsweg 2")
		make_address(customer.name, "Shipping", "Hauptweg 3", is_primary_address=1)

		(row,) = get_debtors_creditors(self.filters, "Customer", [customer.name])

		self.assertEqual(row["Straße"], "Hauptweg 3")

	def test_disabled_party_marked_inactive_when_set(self):
		"""DATEV Status #245 = 1, unquoted; active parties get no Status."""
		active = make_customer_without_bookings("_Test Kunde aktiv", self.company.name, "10008")
		disabled = make_customer_without_bookings("_Test Kunde gesperrt", self.company.name, "10009")
		frappe.db.set_value("Customer", disabled.name, "disabled", 1)
		filters = {**self.filters, "disabled_party_mode": "export_inactive"}

		rows = {
			row["Konto"]: row
			for row in get_debtors_creditors(filters, "Customer", [active.name, disabled.name])
		}
		self.assertEqual(rows["10009"]["Status"], "1")
		self.assertIsNone(rows["10008"]["Status"])

		csv_rows = {
			line.split(";")[0]: line.split(";")
			for line in get_datev_csv(
				list(rows.values()), {**filters, "fiscal_year_start": today()}, DebtorsCreditors
			)
			.decode("cp1252")
			.split("\r\n")[2:]
			if line
		}
		status_index = DebtorsCreditors.COLUMNS.index("Status")
		self.assertEqual(csv_rows["10009"][status_index], "1")
		self.assertEqual(csv_rows["10008"][status_index], "")

	def test_disabled_party_without_status_by_default(self):
		disabled = make_customer_without_bookings("_Test Kunde gesperrt", self.company.name, "10009")
		frappe.db.set_value("Customer", disabled.name, "disabled", 1)

		(row,) = get_debtors_creditors(self.filters, "Customer", [disabled.name])

		self.assertNotIn("Status", row)

	def test_debtor_creditor_number_wins_over_own_account(self):
		"""Same rule as get_party_account_number in the Buchungsstapel."""
		customer = make_customer_with_own_account(
			"_Test Kunde zwei Nummern", self.company, account_number="10006", debtor_number="10005"
		)

		(row,) = get_debtors_creditors(self.filters, "Customer", [customer.name])

		self.assertEqual(row["Konto"], "10005")

	def test_own_account_number_without_debtor_creditor_number(self):
		"""The GitLab #53 setup: a Personenkonto per customer in the chart."""
		customer = make_customer_with_own_account(
			"_Test Kunde eigenes Konto", self.company, account_number="10007", debtor_number=""
		)

		(row,) = get_debtors_creditors(self.filters, "Customer", [customer.name])

		self.assertEqual(row["Konto"], "10007")


def make_address(customer, address_type, street, is_primary_address=0):
	if frappe.db.exists("Address", {"address_line1": street, "address_title": customer}):
		return
	frappe.get_doc(
		{
			"doctype": "Address",
			"address_title": customer,
			"address_type": address_type,
			"address_line1": street,
			"city": "Berlin",
			"country": "Germany",
			"is_primary_address": is_primary_address,
			"links": [{"link_doctype": "Customer", "link_name": customer}],
		}
	).insert()


def make_customer_with_own_account(customer_name, company, account_number, debtor_number):
	"""Customer whose Party Account points to its own receivable account."""
	if frappe.db.exists("Customer", customer_name):
		return frappe.get_doc("Customer", customer_name)

	account = frappe.db.get_value("Account", {"account_number": account_number, "company": company.name})
	if not account:
		account = (
			frappe.get_doc(
				{
					"doctype": "Account",
					"parent_account": "1 - Forderungen aus Lieferungen und Leistungen - _TG",
					"account_name": customer_name,
					"account_number": account_number,
					"company": company.name,
					"account_type": "Receivable",
				}
			)
			.insert()
			.name
		)

	return frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_type": "Company",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			"accounts": [
				{"company": company.name, "account": account, "debtor_creditor_number": debtor_number}
			],
		}
	).insert()


def set_debtor_creditor_number(customer, company, number):
	party_account = frappe.db.get_value(
		"Party Account", {"parent": customer, "parenttype": "Customer", "company": company}
	)
	frappe.db.set_value("Party Account", party_account, "debtor_creditor_number", number)


def make_customer_without_bookings(customer_name, company, number):
	if frappe.db.exists("Customer", customer_name):
		return frappe.get_doc("Customer", customer_name)

	return frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_type": "Company",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			"accounts": [{"company": company, "debtor_creditor_number": number}],
		}
	).insert()


def read_datev_csv(csv_data):
	"""Rows of an EXTF file as dicts; line 1 is the DATEV header."""
	lines = csv_data.decode("cp1252").split("\r\n")[1:]
	return list(csv.DictReader(lines, delimiter=";"))


class TestDatevSalesInvoiceGrouping(TestCase):
	def setUp(self):
		# These tests count frappe.db calls through mocks; KOST (GitLab #83) has its own tests
		patcher = patch("datev.datev.kost.get_kost_config", return_value={})
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_execute_applies_grouping_and_mapping_before_returning_rows(self):
		raw_transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10483",
				"BU-Schlüssel": "7",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-2026-00010",
				"Beleginfo - Art 1": "Sales Invoice",
			}
		]
		grouped_transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10483",
				"BU-Schlüssel": "7",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-2026-00010",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "6990",
				"Gegenkonto (ohne BU-Schlüssel)": "10483",
				"BU-Schlüssel": "7",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-2026-00010",
				"Beleginfo - Art 1": "Sales Invoice",
			},
		]
		payment_grouped_transactions = list(grouped_transactions)
		journal_grouped_transactions = list(payment_grouped_transactions)
		mapped_transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "4300",
				"BU-Schlüssel": "7",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-2026-00010",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "6990",
				"Gegenkonto (ohne BU-Schlüssel)": "6990",
				"BU-Schlüssel": "7",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-2026-00010",
				"Beleginfo - Art 1": "Sales Invoice",
			},
		]
		filters = {
			"company": "_Test GmbH",
			"from_date": today(),
			"to_date": today(),
			"voucher_type": "Sales Invoice",
		}

		with (
			patch("datev.datev.report.datev.datev.validate", return_value=True),
			patch(
				"datev.datev.report.datev.datev.get_datev_export_filter_values",
				return_value={
					"against_account": "9999",
					"opening_account": "9998",
					"invoice_amount_basis": "net",
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_transactions",
				return_value=raw_transactions,
			) as get_transactions_mock,
			patch(
				"datev.datev.report.datev.datev.group_sales_invoice_buchungsstapel",
				return_value=grouped_transactions,
			) as group_mock,
			patch(
				"datev.datev.report.datev.datev.group_payment_entry_buchungsstapel",
				return_value=payment_grouped_transactions,
			) as payment_group_mock,
			patch(
				"datev.datev.report.datev.datev.group_journal_entry_buchungsstapel",
				return_value=journal_grouped_transactions,
			) as journal_group_mock,
			patch(
				"datev.datev.report.datev.datev.apply_buchungsstapel_mapping",
				return_value=mapped_transactions,
			) as map_mock,
		):
			columns, data = execute(filters)[:2]

		self.assertEqual(
			[column["fieldname"] for column in columns[:5]],
			[
				"Umsatz (ohne Soll/Haben-Kz)",
				"Soll/Haben-Kennzeichen",
				"Konto",
				"Gegenkonto (ohne BU-Schlüssel)",
				"BU-Schlüssel",
			],
		)
		self.assertEqual(
			[data_row[2:5] for data_row in data],
			[["4300", "4300", "7"], ["6990", "6990", "7"]],
		)
		self.assertEqual(get_transactions_mock.call_args.args[0]["against_account"], "9999")
		self.assertEqual(get_transactions_mock.call_args.args[0]["opening_account"], "9998")
		group_mock.assert_called_once_with(raw_transactions, get_transactions_mock.call_args.args[0])
		payment_group_mock.assert_called_once_with(
			grouped_transactions, get_transactions_mock.call_args.args[0]
		)
		journal_group_mock.assert_called_once_with(
			payment_grouped_transactions, get_transactions_mock.call_args.args[0]
		)
		map_mock.assert_called_once_with(
			journal_grouped_transactions, get_transactions_mock.call_args.args[0]
		)

	# DATEV Settings tax fields: tested in test_datev_settings_check (GitLab #114)
	@patch(
		"datev.datev.report.datev.datev.assert_datev_settings_complete",
		new=lambda company: None,
	)
	def test_download_applies_journal_entry_grouping_before_csv_export(self):
		raw_transactions = [
			{
				"Konto": "4400",
				"Gegenkonto (ohne BU-Schlüssel)": "10483",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00003",
				"Beleginfo - Art 1": "Journal Entry",
			}
		]
		sales_grouped_transactions = list(raw_transactions)
		payment_grouped_transactions = list(sales_grouped_transactions)
		journal_grouped_transactions = [
			{
				"Konto": "4400",
				"Gegenkonto (ohne BU-Schlüssel)": "10483",
				"BU-Schlüssel": "19",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00003",
				"Beleginfo - Art 1": "Journal Entry",
			}
		]
		mapped_transactions = list(journal_grouped_transactions)
		filters = {
			"company": "_Test GmbH",
			"from_date": today(),
			"to_date": today(),
			"voucher_type": "Journal Entry",
		}
		datev_settings = frappe._dict(
			{
				"account_number_length": 4,
				"temporary_against_account_number": "9999",
				"opening_against_account_number": "9998",
				"invoice_amount_basis": "net",
			}
		)

		with (
			patch("datev.datev.report.datev.datev.frappe.only_for"),
			patch("datev.datev.report.datev.datev.validate"),
			patch(
				"datev.datev.report.datev.datev.get_fiscal_year",
				return_value=("2026", today()),
			),
			patch(
				"datev.datev.report.datev.datev.frappe.get_value",
				return_value="SKR04 mit Kontonummern",
			),
			patch(
				"datev.datev.report.datev.datev.frappe.get_doc",
				return_value=datev_settings,
			),
			patch(
				"datev.datev.report.datev.datev.get_datev_export_filter_values",
				return_value={
					"against_account": "9999",
					"opening_account": "9998",
					"invoice_amount_basis": "net",
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_transactions",
				return_value=raw_transactions,
			) as get_transactions_mock,
			patch(
				"datev.datev.report.datev.datev.group_sales_invoice_buchungsstapel",
				return_value=sales_grouped_transactions,
			) as sales_group_mock,
			patch(
				"datev.datev.report.datev.datev.group_payment_entry_buchungsstapel",
				return_value=payment_grouped_transactions,
			) as payment_group_mock,
			patch(
				"datev.datev.report.datev.datev.group_journal_entry_buchungsstapel",
				return_value=journal_grouped_transactions,
			) as journal_group_mock,
			patch(
				"datev.datev.report.datev.datev.apply_buchungsstapel_mapping",
				return_value=mapped_transactions,
			) as map_mock,
			patch(
				"datev.datev.report.datev.datev.get_account_names",
				return_value=[],
			),
			patch(
				"datev.datev.report.datev.datev.get_customers",
				return_value=[],
			),
			patch(
				"datev.datev.report.datev.datev.get_suppliers",
				return_value=[],
			),
			patch(
				"datev.datev.report.datev.datev.get_datev_csv",
				return_value="csv-data",
			),
			patch(
				"datev.datev.report.datev.datev.zip_and_download",
			) as zip_mock,
		):
			download_datev_csv(filters)

		self.assertEqual(get_transactions_mock.call_args.args[0]["against_account"], "9999")
		self.assertEqual(get_transactions_mock.call_args.args[0]["opening_account"], "9998")
		sales_group_mock.assert_called_once_with(raw_transactions, get_transactions_mock.call_args.args[0])
		payment_group_mock.assert_called_once_with(
			sales_grouped_transactions, get_transactions_mock.call_args.args[0]
		)
		journal_group_mock.assert_called_once_with(
			payment_grouped_transactions, get_transactions_mock.call_args.args[0]
		)
		map_mock.assert_called_once_with(
			journal_grouped_transactions, get_transactions_mock.call_args.args[0]
		)
		self.assertTrue(zip_mock.called)

	def test_groups_sales_invoice_rows_only_when_account_and_tax_match(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 42,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1200",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "RG-260007",
				"Buchungstext": "Accounting Entry for Sales Invoice",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Inhalt 1": "RG-260007",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 10,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "RG-260007",
				"Buchungstext": "Accounting Entry for Sales Invoice",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Inhalt 1": "RG-260007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 7.5,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "RG-260007",
				"Buchungstext": "Accounting Entry for Sales Invoice",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Inhalt 1": "RG-260007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 5,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1776",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-0001",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-0001",
			},
		]
		sales_invoice = frappe._dict(
			{
				"name": "RG-260007",
				"company": "_Test GmbH",
				"customer": "Test Customer",
				"debit_to": "Debtors - _TG",
				"items": [
					frappe._dict(
						{
							"custom_datev_account_no": "8400",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 10,
						}
					),
					frappe._dict(
						{
							"custom_datev_account_no": "8400",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 15,
						}
					),
					frappe._dict(
						{
							"custom_datev_account_no": "8400",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Reduced 7",
							"base_net_amount": 7,
						}
					),
					frappe._dict(
						{
							"custom_datev_account_no": "8300",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 9,
						}
					),
					frappe._dict(
						{
							"custom_datev_account_no": "4400",
							"custom_bu_schlussel": "",
							"item_tax_template": "EU Reverse Charge",
							"base_net_amount": 11,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=sales_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.get_value",
				side_effect=["10001"],
			),
		):
			grouped = group_sales_invoice_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		sales_rows = [row for row in grouped if row["Beleginfo - Art 1"] == "Sales Invoice"]
		self.assertEqual(len(sales_rows), 4)
		self.assertEqual(
			{
				(row["Gegenkonto (ohne BU-Schlüssel)"], float(row["Umsatz (ohne Soll/Haben-Kz)"]))
				for row in sales_rows
			},
			{("8400", 25.0), ("8400", 7.0), ("8300", 9.0), ("4400", 11.0)},
		)
		self.assertEqual({row["Konto"] for row in sales_rows}, {"10001"})
		self.assertEqual({row["Soll/Haben-Kennzeichen"] for row in sales_rows}, {"S"})

		other_rows = [row for row in grouped if row["Beleginfo - Art 1"] != "Sales Invoice"]
		self.assertEqual(len(other_rows), 1)
		self.assertEqual(other_rows[0]["Belegfeld 1"], "ACC-PAY-0001")

	def test_groups_purchase_invoice_rows_by_expense_account_and_tax_match(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 42,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "70000",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "PINV-260007",
				"Buchungstext": "Accounting Entry for Purchase Invoice",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Inhalt 1": "PINV-260007",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 10,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "3400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "PINV-260007",
				"Buchungstext": "Accounting Entry for Purchase Invoice",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Inhalt 1": "PINV-260007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 7.5,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1406",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "PINV-260007",
				"Buchungstext": "Accounting Entry for Purchase Invoice",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Inhalt 1": "PINV-260007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 5,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1776",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-0001",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-0001",
			},
		]
		purchase_invoice = frappe._dict(
			{
				"name": "PINV-260007",
				"company": "_Test GmbH",
				"supplier": "Test Supplier",
				"credit_to": "Creditors - _TG",
				"items": [
					frappe._dict(
						{
							"expense_account": "Expense A",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 10,
						}
					),
					frappe._dict(
						{
							"expense_account": "Expense A",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 15,
						}
					),
					frappe._dict(
						{
							"expense_account": "Expense A",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Reduced 7",
							"base_net_amount": 7,
						}
					),
					frappe._dict(
						{
							"expense_account": "Expense B",
							"custom_bu_schlussel": "",
							"item_tax_template": "DE Standard 19",
							"base_net_amount": 9,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=purchase_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.get_value",
				side_effect=["70001", "3400", "3400", "3400", "3300"],
			),
		):
			grouped = group_sales_invoice_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		purchase_rows = [row for row in grouped if row["Beleginfo - Art 1"] == "Purchase Invoice"]
		self.assertEqual(len(purchase_rows), 3)
		self.assertEqual(
			{
				(row["Gegenkonto (ohne BU-Schlüssel)"], float(row["Umsatz (ohne Soll/Haben-Kz)"]))
				for row in purchase_rows
			},
			{("3400", 25.0), ("3400", 7.0), ("3300", 9.0)},
		)
		self.assertEqual({row["Konto"] for row in purchase_rows}, {"70001"})
		self.assertEqual(
			{(row["Gegenkonto (ohne BU-Schlüssel)"], row["Soll/Haben-Kennzeichen"]) for row in purchase_rows},
			{("3400", "H"), ("3300", "H")},
		)

		other_rows = [row for row in grouped if row["Beleginfo - Art 1"] != "Purchase Invoice"]
		self.assertEqual(len(other_rows), 1)
		self.assertEqual(other_rows[0]["Belegfeld 1"], "ACC-PAY-0001")

	def make_paid_purchase_invoice_transactions(self, sign=1):
		"""GL rows of a PI with Is Paid: Kreditor H, expense S, then Kreditor S / Kasse H."""

		def gl_row(amount, indicator, konto, party=False):
			row = {
				"Umsatz (ohne Soll/Haben-Kz)": amount,
				"Soll/Haben-Kennzeichen": indicator,
				"Konto": konto,
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "PINV-260020",
				"Buchungstext": "Against Supplier Invoice RE-1",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Inhalt 1": "PINV-260020",
			}
			if party:
				row["Beleginfo - Art 3"] = "Supplier"
				row["Beleginfo - Inhalt 3"] = "Test Supplier"
			return row

		invoice, payment = ("H", "S") if sign > 0 else ("S", "H")
		return [
			gl_row(119, invoice, "70000", party=True),
			gl_row(100, payment, "3400"),
			gl_row(19, payment, "1576"),
			gl_row(119, payment, "70000", party=True),
			gl_row(119, invoice, "1000"),
		]

	def make_paid_purchase_invoice(self, sign=1, **values):
		purchase_invoice = frappe._dict(
			{
				"name": "PINV-260020",
				"company": "_Test GmbH",
				"supplier": "Test Supplier",
				"credit_to": "Creditors - _TG",
				"is_paid": 1,
				"cash_bank_account": "Kasse - _TG",
				"paid_amount": sign * 119,
				"base_paid_amount": sign * 119,
				"items": [
					frappe._dict(
						{
							"expense_account": "Expense A",
							"custom_datev_account_no": "3400",
							"custom_bu_schlussel": "9",
							"item_tax_template": "DE Standard 19 Vorsteuer",
							"base_net_amount": sign * 100,
						}
					),
				],
			}
		)
		purchase_invoice.update(values)
		return purchase_invoice

	def group_paid_purchase_invoice(self, purchase_invoice, transactions, bank_account_number="1000"):
		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=purchase_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70001",
			),
			patch(
				"datev.datev.report.datev.datev.get_payment_entry_account_number",
				side_effect=lambda account_name, fallback_row: {
					"Kasse - _TG": bank_account_number,
					"Write Off - _TG": "4980",
				}.get(account_name, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_settings_bu_schluessel",
				return_value="90",
			),
		):
			return group_sales_invoice_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

	@staticmethod
	def summarize_rows(rows):
		return sorted(
			(
				row["Konto"],
				row["Gegenkonto (ohne BU-Schlüssel)"],
				float(row["Umsatz (ohne Soll/Haben-Kz)"]),
				row["Soll/Haben-Kennzeichen"],
				row["BU-Schlüssel"],
			)
			for row in rows
		)

	def test_paid_purchase_invoice_exports_payment_row(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(), self.make_paid_purchase_invoice_transactions()
		)

		self.assertEqual(
			self.summarize_rows(grouped),
			[
				("70001", "1000", 119.0, "S", "90"),
				("70001", "3400", 100.0, "H", "9"),
			],
		)
		self.assertEqual({row["Belegfeld 1"] for row in grouped}, {"PINV-260020"})
		# Same Decimal formatting as item rows in the CSV
		self.assertEqual(
			sorted(str(row["Umsatz (ohne Soll/Haben-Kz)"]) for row in grouped),
			["100.00", "119.00"],
		)

	def test_partially_paid_purchase_invoice_exports_paid_amount(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(paid_amount=50, base_paid_amount=50),
			self.make_paid_purchase_invoice_transactions(),
		)

		self.assertIn(("70001", "1000", 50.0, "S", "90"), self.summarize_rows(grouped))
		self.assertEqual(len(grouped), 2)

	def test_unpaid_purchase_invoice_has_no_payment_row(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(is_paid=0),
			self.make_paid_purchase_invoice_transactions(),
		)

		self.assertEqual(self.summarize_rows(grouped), [("70001", "3400", 100.0, "H", "9")])

	def test_paid_purchase_return_exports_refund_as_haben(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(sign=-1, is_return=1),
			self.make_paid_purchase_invoice_transactions(sign=-1),
		)

		self.assertEqual(
			self.summarize_rows(grouped),
			[
				("70001", "1000", 119.0, "H", "90"),
				("70001", "3400", 100.0, "S", "9"),
			],
		)

	def test_purchase_invoice_write_off_exports_write_off_row(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(
				paid_amount=118,
				base_paid_amount=118,
				write_off_account="Write Off - _TG",
				write_off_amount=1,
				base_write_off_amount=1,
			),
			self.make_paid_purchase_invoice_transactions(),
		)

		self.assertEqual(
			self.summarize_rows(grouped),
			[
				("70001", "1000", 118.0, "S", "90"),
				("70001", "3400", 100.0, "H", "9"),
				("70001", "4980", 1.0, "S", ""),
			],
		)

	def test_payment_row_falls_back_to_temporary_against_account(self):
		grouped = self.group_paid_purchase_invoice(
			self.make_paid_purchase_invoice(),
			self.make_paid_purchase_invoice_transactions(),
			bank_account_number="",
		)

		self.assertIn(("70001", "9999", 119.0, "S", "90"), self.summarize_rows(grouped))

	def test_purchase_invoice_mapping_cannot_move_invoice_or_settlement_accounts(self):
		"""A PI Mapping that puts header and item accounts elsewhere changes nothing (GitLab #97)."""
		purchase_invoice = self.make_paid_purchase_invoice(
			paid_amount=118,
			base_paid_amount=118,
			write_off_account="Write Off - _TG",
			write_off_amount=1,
			base_write_off_amount=1,
		)
		grouped = self.group_paid_purchase_invoice(
			purchase_invoice, self.make_paid_purchase_invoice_transactions()
		)
		# PI mapping as found on customer sites; the accounts it names are ignored
		mapped_values = {
			"custom_datev_account_no": "3300",
			"items.custom_datev_account_no": "3400",
			"items.custom_bu_schlussel": "9",
			"bill_no": "RE-1",
		}

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Purchase Invoice": [
						frappe._dict({"map_to_field": field, "map_to_column": column})
						for field, column in (
							("custom_datev_account_no", "Gegenkonto (ohne BU-Schlüssel)"),
							("items.custom_datev_account_no", "Konto"),
							("items.custom_bu_schlussel", "BU-Schlüssel"),
							("bill_no", "Beleginfo - Inhalt 5"),
						)
					]
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=purchase_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.resolve_map_to_value",
				side_effect=lambda voucher_doc, map_to_field, **kwargs: mapped_values[map_to_field],
			),
		):
			mapped = apply_buchungsstapel_mapping(grouped, {"company": "_Test GmbH"})

		self.assertEqual(
			self.summarize_rows(mapped),
			[
				("70001", "1000", 118.0, "S", "90"),
				("70001", "3400", 100.0, "H", "9"),
				("70001", "4980", 1.0, "S", ""),
			],
		)
		self.assertEqual({row["Beleginfo - Inhalt 5"] for row in mapped}, {"RE-1"})

	def test_groups_receive_payment_entry_rows_with_blank_bu_schluessel(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00001",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-2026-00001",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1200",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00001",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-2026-00001",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-2026-00001",
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": "Test Customer",
				"company": "_Test GmbH",
				"paid_from": "Debtors - _TG",
				"paid_to": "Bank - _TG",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10001",
			),
			patch(
				"datev.datev.report.datev.datev.get_payment_entry_account_number",
				return_value="1200",
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1200")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "10001")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_groups_pay_payment_entry_rows_with_blank_bu_schluessel(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1600",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "19",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00009",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-2026-00009",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1200",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00009",
				"Buchungstext": "Payment Entry",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Inhalt 1": "ACC-PAY-2026-00009",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-2026-00009",
				"payment_type": "Pay",
				"party_type": "Supplier",
				"party": "Test Supplier",
				"company": "_Test GmbH",
				"paid_from": "Bank - _TG",
				"paid_to": "Creditors - _TG",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70001",
			),
			patch(
				"datev.datev.report.datev.datev.get_payment_entry_account_number",
				return_value="1200",
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "70001")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1200")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_leaves_complex_payment_entry_rows_untouched(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 95,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1200",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 5,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "4970",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
			},
		]

		grouped = group_payment_entry_buchungsstapel(
			transactions, {"company": "_Test GmbH", "against_account": "9999"}
		)

		self.assertEqual(grouped, transactions)

	def make_transfer_journal_entry_transactions(self, voucher_no, soll_konto="1800", haben_konto="1600"):
		# Haben row first on purpose: GL row order within a voucher is not deterministic
		return [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": haben_konto,
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": voucher_no,
				"Buchungstext": "Bank an Kasse",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": voucher_no,
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": soll_konto,
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": voucher_no,
				"Buchungstext": "Bank an Kasse",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": voucher_no,
			},
		]

	def group_transfer_journal_entry(
		self, transactions, journal_entry, root_types, tax_accounts=(), account_types=None
	):
		account_numbers = {
			"Bank - _TG": "1800",
			"Cash - _TG": "1600",
			"Sales - _TG": "4400",
			"Fees - _TG": "4970",
			"VAT 19 - _TG": "3806",
			"Saldo Debitoren - _TG": "9008",
			"Saldo Kreditoren - _TG": "9009",
			"Employees - _TG": "1740",
		}
		account_types = account_types or {}
		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_root_type",
				side_effect=lambda account: root_types.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: "Tax"
				if account in tax_accounts
				else account_types.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account in tax_accounts,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_export_account_number",
				side_effect=lambda row: account_numbers.get(row.account, ""),
			),
		):
			return group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9090"}
			)

	def test_groups_party_less_transfer_journal_entry_into_single_soll_row(self):
		transactions = self.make_transfer_journal_entry_transactions("ACC-JV-2026-00009")
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00009",
				"company": "_Test GmbH",
				"accounts": [
					# Haben row first: Konto must still be the Soll side
					frappe._dict(
						{
							"account": "Cash - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
						}
					),
					frappe._dict(
						{
							"account": "Bank - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
						}
					),
				],
			}
		)

		grouped = self.group_transfer_journal_entry(
			transactions,
			journal_entry,
			root_types={"Bank - _TG": "Asset", "Cash - _TG": "Asset"},
		)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1800")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1600")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(str(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), "100.00")
		self.assertEqual(grouped[0]["Buchungstext"], "Bank an Kasse")

	def test_leaves_party_less_journal_entry_with_income_row_untouched(self):
		# The asset account has no Cash/Bank account type (like 1360 Geldtransit),
		# so the cash rule of GitLab #86 does not apply
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00010", soll_konto="1800", haben_konto="4400"
		)
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00010",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Bank - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "Sales - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
						}
					),
				],
			}
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Bank - _TG": "Asset", "Sales - _TG": "Income"},
		)

		self.assertEqual(len(grouped), 2)
		self.assertEqual(
			sorted((row["Konto"], row["Gegenkonto (ohne BU-Schlüssel)"]) for row in grouped),
			[("1800", "9090"), ("4400", "9090")],
		)

	def make_cash_journal_entry(self, voucher_no, soll, haben, amount=100, **business_fields):
		"""Two-row party-less JE; business_fields go on the row that is not Cash/Bank."""
		rows = []
		for account, debit in ((haben, 0), (soll, amount)):
			row = {
				"account": account,
				"debit_in_account_currency": debit,
				"credit_in_account_currency": amount - debit,
			}
			if account not in {"Cash - _TG", "Bank - _TG"}:
				row.update(business_fields)
			rows.append(frappe._dict(row))
		return frappe._dict({"name": voucher_no, "company": "_Test GmbH", "accounts": rows})

	def test_groups_party_less_cash_sale_into_single_row_with_bu(self):
		# GitLab #86: Kassenbericht 1000 Kasse an 8400 Erlöse 19 %, BU on the Erlös row
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00004-2", soll_konto="1600", haben_konto="4400"
		)
		journal_entry = self.make_cash_journal_entry(
			"ACC-JV-2026-00004-2", soll="Cash - _TG", haben="Sales - _TG", custom_bu_schlussel="3"
		)

		grouped = self.group_transfer_journal_entry(
			transactions,
			journal_entry,
			root_types={"Cash - _TG": "Asset", "Sales - _TG": "Income"},
			account_types={"Cash - _TG": "Cash", "Sales - _TG": "Income Account"},
		)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1600")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "4400")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "3")
		self.assertEqual(str(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), "100.00")

	def test_groups_party_less_expense_paid_by_bank_into_single_row(self):
		# Bank fee: 4970 Nebenkosten des Geldverkehrs an 1800 Bank; Soll side on Konto
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00106", soll_konto="4970", haben_konto="1800"
		)
		journal_entry = self.make_cash_journal_entry(
			"ACC-JV-2026-00106", soll="Fees - _TG", haben="Bank - _TG"
		)

		with patch(
			"datev.datev.report.datev.datev.frappe.db.get_value",
			return_value="9",
		):
			journal_entry.accounts[1].custom_item_tax_template = "19 % Vst Inland - _TG"
			grouped = self.group_transfer_journal_entry(
				transactions,
				journal_entry,
				root_types={"Bank - _TG": "Asset", "Fees - _TG": "Expense"},
				account_types={"Bank - _TG": "Bank", "Fees - _TG": "Expense Account"},
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "4970")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1800")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")
		# No BU on the row: it comes from the row's Item Tax Template
		self.assertEqual(grouped[0]["BU-Schlüssel"], "9")

	def test_cash_sale_on_automatikkonto_exports_without_bu(self):
		journal_entry = self.make_cash_journal_entry(
			"ACC-JV-2026-00004-2", soll="Cash - _TG", haben="Sales - _TG", custom_bu_schlussel="3"
		)
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00004-2", soll_konto="1600", haben_konto="4400"
		)
		grouped = self.group_transfer_journal_entry(
			transactions,
			journal_entry,
			root_types={"Cash - _TG": "Asset", "Sales - _TG": "Income"},
			account_types={"Cash - _TG": "Cash", "Sales - _TG": "Income Account"},
		)

		with patch(
			"datev.datev.report.datev.datev.get_automatic_account_numbers",
			return_value={"4400"},
		):
			rows = clear_automatic_account_bu_schluessel(grouped, {"company": "_Test GmbH"})

		self.assertEqual(rows[0]["Gegenkonto (ohne BU-Schlüssel)"], "4400")
		self.assertEqual(rows[0]["BU-Schlüssel"], "")

	def test_leaves_cash_against_two_income_rows_untouched(self):
		# Only exactly one Kasse/Bank and one Erlös/Aufwand row qualify
		journal_entry = self.make_cash_journal_entry(
			"ACC-JV-2026-00013", soll="Sales - _TG", haben="Fees - _TG"
		)
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00013", soll_konto="4400", haben_konto="4970"
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Sales - _TG": "Income", "Fees - _TG": "Expense"},
			account_types={"Sales - _TG": "Income Account", "Fees - _TG": "Expense Account"},
		)

		self.assertEqual(len(grouped), 2)
		self.assertTrue(all(row["Gegenkonto (ohne BU-Schlüssel)"] == "9090" for row in grouped))

	def make_bank_to_cash_journal_entry(self, voucher_no, **cash_row_fields):
		return frappe._dict(
			{
				"name": voucher_no,
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						dict(
							{
								"account": "Cash - _TG",
								"debit_in_account_currency": 0,
								"credit_in_account_currency": 100,
							},
							**cash_row_fields,
						)
					),
					frappe._dict(
						{
							"account": "Bank - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
						}
					),
				],
			}
		)

	def test_party_type_without_party_still_groups_transfer(self):
		# GitLab #86: "Customer" left in Party Type on a Geldtransit row, Party empty
		transactions = self.make_transfer_journal_entry_transactions("ACC-JV-2026-00099")
		journal_entry = self.make_bank_to_cash_journal_entry(
			"ACC-JV-2026-00099", party_type="Customer", party=""
		)

		grouped = self.group_transfer_journal_entry(
			transactions,
			journal_entry,
			root_types={"Bank - _TG": "Asset", "Cash - _TG": "Asset"},
		)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1800")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1600")

	def test_transfer_on_one_account_against_itself_stays_raw(self):
		# ACC-JV-2026-00044: 1200 Bank an 1200 Bank would export Konto = Gegenkonto
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00044", soll_konto="1800", haben_konto="1800"
		)
		journal_entry = self.make_bank_to_cash_journal_entry(
			"ACC-JV-2026-00044", account="Bank - _TG", party_type="Customer", party=""
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Bank - _TG": "Asset"},
		)

		self.assertEqual(len(grouped), 2)
		self.assertTrue(all(row["Gegenkonto (ohne BU-Schlüssel)"] == "9090" for row in grouped))

	def test_row_with_party_keeps_transfer_raw(self):
		transactions = self.make_transfer_journal_entry_transactions("ACC-JV-2026-00014")
		journal_entry = self.make_bank_to_cash_journal_entry(
			"ACC-JV-2026-00014", party_type="Customer", party="Test Customer"
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Bank - _TG": "Asset", "Cash - _TG": "Asset"},
		)

		self.assertEqual(len(grouped), 2)
		self.assertTrue(all(row["Gegenkonto (ohne BU-Schlüssel)"] == "9090" for row in grouped))

	def make_party_pair_journal_entry(self, voucher_no, party_row, counter_row):
		"""Two-row JE: one party row against one party-less row (GitLab #87)."""
		return frappe._dict(
			{
				"name": voucher_no,
				"company": "_Test GmbH",
				"accounts": [frappe._dict(party_row), frappe._dict(counter_row)],
			}
		)

	def group_party_pair_journal_entry(self, journal_entry, party_no, party_type, party):
		transactions = self.make_transfer_journal_entry_transactions(journal_entry.name)
		# The party's raw GL row carries Beleginfo 3, like the export query
		transactions[0].update({"Beleginfo - Art 3": party_type, "Beleginfo - Inhalt 3": party})
		with patch(
			"datev.datev.report.datev.datev.get_party_account_number",
			return_value=party_no,
		):
			return self.group_transfer_journal_entry(
				transactions,
				journal_entry,
				root_types={
					"Bank - _TG": "Asset",
					"Debtors - _TG": "Asset",
					"Creditors - _TG": "Liability",
					"Employees - _TG": "Liability",
					"Saldo Debitoren - _TG": "Equity",
					"Saldo Kreditoren - _TG": "Equity",
					"Sales - _TG": "Income",
				},
				account_types={
					"Bank - _TG": "Bank",
					"Debtors - _TG": "Receivable",
					"Creditors - _TG": "Payable",
					"Employees - _TG": "Payable",
					"Sales - _TG": "Income Account",
				},
			)

	def test_opening_entry_supplier_against_9009_exports_one_row(self):
		# GitLab #87, ACC-JV-2026-00008: 9009 Saldenvorträge Kreditoren an Kreditor 70091
		journal_entry = self.make_party_pair_journal_entry(
			"ACC-JV-2026-00008",
			{
				"account": "Creditors - _TG",
				"party_type": "Supplier",
				"party": "Gartenbau",
				"debit_in_account_currency": 0,
				"credit_in_account_currency": 1871.56,
			},
			{
				"account": "Saldo Kreditoren - _TG",
				"debit_in_account_currency": 1871.56,
				"credit_in_account_currency": 0,
			},
		)

		grouped = self.group_party_pair_journal_entry(journal_entry, "70091", "Supplier", "Gartenbau")

		self.assertEqual(len(grouped), 1)
		row = grouped[0]
		self.assertEqual(row["Konto"], "70091")
		self.assertEqual(row["Gegenkonto (ohne BU-Schlüssel)"], "9009")
		self.assertEqual(row["Soll/Haben-Kennzeichen"], "H")
		self.assertEqual(str(row["Umsatz (ohne Soll/Haben-Kz)"]), "1871.56")
		self.assertEqual(row["BU-Schlüssel"], "")
		self.assertEqual(row["Beleginfo - Art 3"], "Supplier")
		self.assertEqual(row["_datev_party_column"], "Konto")

	def test_opening_entry_customer_against_9008_exports_one_row(self):
		# ACC-JV-2026-00021: Debitor 10306 an 9008; leftover Party Type on the 9008 row
		journal_entry = self.make_party_pair_journal_entry(
			"ACC-JV-2026-00021",
			{
				"account": "Debtors - _TG",
				"party_type": "Customer",
				"party": "Scheller",
				"debit_in_account_currency": 480.67,
				"credit_in_account_currency": 0,
			},
			{
				"account": "Saldo Debitoren - _TG",
				"party_type": "Customer",
				"party": "",
				"debit_in_account_currency": 0,
				"credit_in_account_currency": 480.67,
			},
		)

		grouped = self.group_party_pair_journal_entry(journal_entry, "10306", "Customer", "Scheller")

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "10306")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "9008")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_employee_paid_by_bank_exports_one_row(self):
		# ACC-JV-2026-00046: Employee on 1740 an 1800 Bank; no Debitor/Kreditor number
		journal_entry = self.make_party_pair_journal_entry(
			"ACC-JV-2026-00046",
			{
				"account": "Employees - _TG",
				"party_type": "Employee",
				"party": "HR-EMP-0001",
				"debit_in_account_currency": 581.29,
				"credit_in_account_currency": 0,
			},
			{"account": "Bank - _TG", "debit_in_account_currency": 0, "credit_in_account_currency": 581.29},
		)

		grouped = self.group_party_pair_journal_entry(journal_entry, "1740", "Employee", "HR-EMP-0001")

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1740")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1800")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_party_pair_on_same_number_stays_raw(self):
		journal_entry = self.make_party_pair_journal_entry(
			"ACC-JV-2026-00099",
			{
				"account": "Employees - _TG",
				"party_type": "Employee",
				"party": "HR-EMP-0001",
				"debit_in_account_currency": 10,
				"credit_in_account_currency": 0,
			},
			{"account": "Bank - _TG", "debit_in_account_currency": 0, "credit_in_account_currency": 10},
		)

		grouped = self.group_party_pair_journal_entry(journal_entry, "1800", "Employee", "HR-EMP-0001")

		self.assertEqual(len(grouped), 2)

	def test_party_against_income_is_no_party_pair(self):
		# Erlös rows go through the party grouping with Item Tax Template instead
		journal_entry = self.make_party_pair_journal_entry(
			"ACC-JV-2026-00098",
			{
				"account": "Debtors - _TG",
				"party_type": "Customer",
				"party": "Scheller",
				"debit_in_account_currency": 10,
				"credit_in_account_currency": 0,
			},
			{"account": "Sales - _TG", "debit_in_account_currency": 0, "credit_in_account_currency": 10},
		)

		root_types = {"Debtors - _TG": "Asset", "Sales - _TG": "Income"}
		account_types = {"Debtors - _TG": "Receivable", "Sales - _TG": "Income Account"}
		with (
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_root_type",
				side_effect=root_types.get,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=account_types.get,
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				return_value=False,
			),
		):
			self.assertEqual(get_journal_entry_party_pair_rows(journal_entry), (None, None))

	def test_mapping_keeps_party_pair_accounts(self):
		# A Mapping writing the header Personenkonto into Gegenkonto would give 70091/70091
		row = {"_datev_party_pair_row": 1}
		self.assertIsNone(get_mapping_target_column(row, "Gegenkonto (ohne BU-Schlüssel)"))
		self.assertIsNone(get_mapping_target_column(row, "Konto"))
		self.assertEqual(get_mapping_target_column(row, "Buchungstext"), "Buchungstext")

	def test_leaves_party_less_journal_entry_with_tax_row_untouched(self):
		transactions = self.make_transfer_journal_entry_transactions(
			"ACC-JV-2026-00011", soll_konto="1800", haben_konto="3806"
		)
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00011",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Bank - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
						}
					),
				],
			}
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Bank - _TG": "Asset", "VAT 19 - _TG": "Liability"},
			tax_accounts={"VAT 19 - _TG"},
		)

		self.assertEqual(len(grouped), 2)
		self.assertTrue(all(row["Gegenkonto (ohne BU-Schlüssel)"] == "9090" for row in grouped))

	def test_leaves_party_less_one_to_many_journal_entry_untouched(self):
		voucher_no = "ACC-JV-2026-00012"
		transactions = self.make_transfer_journal_entry_transactions(voucher_no)
		transactions.append(dict(transactions[0], **{"Konto": "1610"}))
		journal_entry = frappe._dict(
			{
				"name": voucher_no,
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict({"account": "Bank - _TG", "debit_in_account_currency": 100}),
					frappe._dict({"account": "Cash - _TG", "credit_in_account_currency": 50}),
					frappe._dict({"account": "Cash 2 - _TG", "credit_in_account_currency": 50}),
				],
			}
		)

		grouped = self.group_transfer_journal_entry(
			[dict(row) for row in transactions],
			journal_entry,
			root_types={"Bank - _TG": "Asset", "Cash - _TG": "Asset", "Cash 2 - _TG": "Asset"},
		)

		self.assertEqual(len(grouped), 3)

	def test_journal_entry_both_mapping_sets_transfer_accounts_and_never_blanks_9090(self):
		transfer_row = {
			"Umsatz (ohne Soll/Haben-Kz)": 100,
			"Soll/Haben-Kennzeichen": "S",
			"Konto": "1800",
			"Gegenkonto (ohne BU-Schlüssel)": "1600",
			"BU-Schlüssel": "",
			"Belegfeld 1": "ACC-JV-2026-00009",
			"Beleginfo - Art 1": "Journal Entry",
		}
		fallthrough_row = {
			"Umsatz (ohne Soll/Haben-Kz)": 50,
			"Soll/Haben-Kennzeichen": "H",
			"Konto": "1610",
			"Gegenkonto (ohne BU-Schlüssel)": "9090",
			"BU-Schlüssel": "",
			"Belegfeld 1": "ACC-JV-2026-00012",
			"Beleginfo - Art 1": "Journal Entry",
		}
		vouchers = {
			"ACC-JV-2026-00009": frappe._dict(
				{
					"name": "ACC-JV-2026-00009",
					"custom_datev_account_no": "1800",
					"custom_datev_against_account_no": "1600",
				}
			),
			# Ungrouped party-less JE: validate leaves both header fields empty
			"ACC-JV-2026-00012": frappe._dict(
				{
					"name": "ACC-JV-2026-00012",
					"custom_datev_account_no": "",
					"custom_datev_against_account_no": None,
				}
			),
		}
		both_mapping = {
			"Journal Entry": {
				"Both": [
					frappe._dict({"map_to_field": "custom_datev_account_no", "map_to_column": "Konto"}),
					frappe._dict(
						{
							"map_to_field": "custom_datev_against_account_no",
							"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
						}
					),
				]
			}
		}

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value=both_mapping,
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=lambda voucher_type, voucher_no: vouchers.get(voucher_no),
			),
			patch(
				"datev.datev.report.datev.datev.get_voucher_party_account_type",
				return_value="Both",
			),
		):
			mapped = apply_buchungsstapel_mapping([transfer_row, fallthrough_row], {"company": "_Test GmbH"})

		self.assertEqual(mapped[0]["Konto"], "1800")
		self.assertEqual(mapped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1600")
		self.assertEqual(mapped[1]["Konto"], "1610")
		self.assertEqual(mapped[1]["Gegenkonto (ohne BU-Schlüssel)"], "9090")

	def test_groups_sales_journal_entry_into_single_line(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "10001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00003",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00003",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00003",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00003",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00003",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00003",
			},
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00003",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _TG",
							"party_type": "Customer",
							"party": "Test Customer",
							"debit_in_account_currency": 119,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "Sales - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "8400",
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Debtors - _TG": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_bu_schluessel",
				side_effect=lambda row: "19" if row.account == "VAT 19 - _TG" else "",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10001",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "8400")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "10001")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "19")
		self.assertEqual(float(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 100.0)
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "H")

	def test_groups_purchase_journal_entry_into_single_line(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "70001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00004",
				"Buchungstext": "Purchase Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00004",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "3400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00004",
				"Buchungstext": "Purchase Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00004",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1406",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00004",
				"Buchungstext": "Purchase Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00004",
			},
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00004",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Creditors - _TG",
							"party_type": "Supplier",
							"party": "Test Supplier",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 119,
						}
					),
					frappe._dict(
						{
							"account": "Expense - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
							"custom_datev_account_no": "3400",
						}
					),
					frappe._dict(
						{
							"account": "Input VAT 19 - _TG",
							"debit_in_account_currency": 19,
							"credit_in_account_currency": 0,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Creditors - _TG": "Payable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_bu_schluessel",
				side_effect=lambda row: "19" if row.account == "Input VAT 19 - _TG" else "",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "Input VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70001",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "3400")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "70001")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "19")
		self.assertEqual(float(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 100.0)
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_groups_journal_entry_when_tax_account_has_no_unique_bu_schluessel(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "10001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00005",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00005",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00005",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00005",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00005",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00005",
			},
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00005",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _TG",
							"party_type": "Customer",
							"party": "Test Customer",
							"debit_in_account_currency": 119,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "Sales - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "8400",
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Debtors - _TG": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_bu_schluessel",
				return_value="",
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10001",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "8400")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "10001")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(float(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 100.0)
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "H")

	def test_groups_multi_rate_sales_journal_entry_into_multiple_lines(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 47104,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "10483",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00007",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00007",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "K-10483",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 7103,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00007",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 2617,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3801",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00007",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 18692,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00007",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00007",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 18692,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "4400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00007",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00007",
			},
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00007",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "10483 - Reha Plus - GB",
							"party_type": "Customer",
							"party": "K-10483",
							"debit_in_account_currency": 47104,
							"credit_in_account_currency": 0,
							"custom_datev_account_no": "10483",
						}
					),
					frappe._dict(
						{
							"account": "3806 - Umsatzsteuer 19 % - GB",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 7103,
							"custom_datev_account_no": "3806",
						}
					),
					frappe._dict(
						{
							"account": "3801 - Umsatzsteuer 7 % - GB",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 2617,
							"custom_datev_account_no": "3801",
						}
					),
					frappe._dict(
						{
							"account": "4300 - Erlöse 7 % USt - GB",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 18692,
							"custom_datev_account_no": "4300",
						}
					),
					frappe._dict(
						{
							"account": "4400 - Erlöse 19 % USt - GB",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 18692,
							"custom_datev_account_no": "4400",
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"10483 - Reha Plus - GB": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_bu_schluessel",
				side_effect=lambda row: {
					"3806 - Umsatzsteuer 19 % - GB": "19",
					"3801 - Umsatzsteuer 7 % - GB": "7",
				}.get(row.account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: "Umsatzsteuer" in row.account,
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10483",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 2)
		self.assertEqual(
			{
				(
					row["Konto"],
					row["Gegenkonto (ohne BU-Schlüssel)"],
					row["BU-Schlüssel"],
					float(row["Umsatz (ohne Soll/Haben-Kz)"]),
					row["Soll/Haben-Kennzeichen"],
				)
				for row in grouped
			},
			{
				("4300", "10483", "7", 18692.0, "H"),
				("4400", "10483", "19", 18692.0, "H"),
			},
		)

	def test_preserves_multi_rate_journal_entry_when_tax_pairing_is_ambiguous(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 238,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "10001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00008",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00008",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00008",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00008",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3801",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00008",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00008",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00008",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00008",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "8300",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-2026-00008",
				"Buchungstext": "Sales Journal Entry",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Inhalt 1": "ACC-JV-2026-00008",
			},
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-00008",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _TG",
							"party_type": "Customer",
							"party": "Test Customer",
							"debit_in_account_currency": 238,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
					frappe._dict(
						{
							"account": "VAT 7 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
					frappe._dict(
						{
							"account": "Sales Domestic - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "8400",
						}
					),
					frappe._dict(
						{
							"account": "Sales Export - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "8300",
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Debtors - _TG": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account in {"VAT 19 - _TG", "VAT 7 - _TG"},
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(grouped, transactions)

	def test_preserves_grouped_sales_invoice_bu_schluessel_from_mapping_override(self):
		transactions = [
			{
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "19",
				"Belegfeld 1": "ACC-SINV-2026-00011",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "7",
				"Belegfeld 1": "ACC-SINV-2026-00011",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "1776",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-PAY-0001",
				"Beleginfo - Art 1": "Payment Entry",
				"_datev_payment_grouped": True,
			},
		]

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": [
						frappe._dict(
							{
								"map_to_field": "custom_bu_schlussel",
								"map_to_column": "BU-Schlüssel",
							}
						)
					],
					"Payment Entry": [
						frappe._dict(
							{
								"map_to_field": "reference_no",
								"map_to_column": "BU-Schlüssel",
							}
						)
					],
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=[
					frappe._dict({"name": "sales-invoice"}),
					frappe._dict({"name": "payment-entry"}),
				],
			),
			patch(
				"datev.datev.report.datev.datev.resolve_map_to_value",
				return_value="mapped-payment",
			) as resolve_map,
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		sales_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Sales Invoice"]
		self.assertEqual([row["BU-Schlüssel"] for row in sales_rows], ["19", "7"])

		payment_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Payment Entry"]
		self.assertEqual([row["BU-Schlüssel"] for row in payment_rows], ["mapped-payment"])
		self.assertEqual(resolve_map.call_count, 1)

	def test_preserves_purchase_invoice_bu_schluessel_from_mapping_override(self):
		transactions = [
			{
				"Konto": "3400",
				"Gegenkonto (ohne BU-Schlüssel)": "70000",
				"BU-Schlüssel": "9",
				"Belegfeld 1": "ACC-PINV-2026-00011",
				"Beleginfo - Art 1": "Purchase Invoice",
			},
			{
				"Konto": "1576",
				"Gegenkonto (ohne BU-Schlüssel)": "70000",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-PAY-0001",
				"Beleginfo - Art 1": "Payment Entry",
				"_datev_payment_grouped": True,
			},
		]

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Purchase Invoice": [
						frappe._dict(
							{
								"map_to_field": "custom_bu_schlussel",
								"map_to_column": "BU-Schlüssel",
							}
						)
					],
					"Payment Entry": [
						frappe._dict(
							{
								"map_to_field": "reference_no",
								"map_to_column": "BU-Schlüssel",
							}
						)
					],
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=[
					frappe._dict({"name": "purchase-invoice"}),
					frappe._dict({"name": "payment-entry"}),
				],
			),
			patch(
				"datev.datev.report.datev.datev.resolve_map_to_value",
				return_value="mapped-payment",
			) as resolve_map,
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		purchase_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Purchase Invoice"]
		self.assertEqual([row["BU-Schlüssel"] for row in purchase_rows], ["9"])

		payment_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Payment Entry"]
		self.assertEqual([row["BU-Schlüssel"] for row in payment_rows], ["mapped-payment"])
		self.assertEqual(resolve_map.call_count, 1)

	def test_applies_grouped_sales_invoice_konto_from_parent_mapping_override(self):
		transactions = [
			{
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "19",
				"Belegfeld 1": "ACC-SINV-2026-00011",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "8300",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "19",
				"Belegfeld 1": "ACC-SINV-2026-00011",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "1776",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-PAY-0001",
				"Beleginfo - Art 1": "Payment Entry",
				"_datev_payment_grouped": True,
			},
		]

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": [
						frappe._dict(
							{
								"map_to_field": "custom_datev_account_no",
								"map_to_column": "Konto",
							}
						)
					],
					"Payment Entry": [
						frappe._dict(
							{
								"map_to_field": "reference_no",
								"map_to_column": "Konto",
							}
						)
					],
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=[
					frappe._dict({"name": "sales-invoice", "custom_datev_account_no": "9999"}),
					frappe._dict({"name": "payment-entry", "reference_no": "mapped-payment"}),
				],
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		sales_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Sales Invoice"]
		self.assertEqual([row["Konto"] for row in sales_rows], ["9999", "9999"])

		payment_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Payment Entry"]
		self.assertEqual([row["Konto"] for row in payment_rows], ["mapped-payment"])

	def test_applies_grouped_sales_invoice_konto_override_for_non_account_parent_mapping(self):
		transactions = [
			{
				"Konto": "8400",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "19",
				"Belegfeld 1": "ACC-SINV-2026-00012",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "8300",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "19",
				"Belegfeld 1": "ACC-SINV-2026-00012",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "1776",
				"Gegenkonto (ohne BU-Schlüssel)": "10001",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-PAY-0001",
				"Beleginfo - Art 1": "Payment Entry",
				"_datev_payment_grouped": True,
			},
		]

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": [
						frappe._dict(
							{
								"map_to_field": "customer",
								"map_to_column": "Konto",
							}
						)
					],
					"Payment Entry": [
						frappe._dict(
							{
								"map_to_field": "reference_no",
								"map_to_column": "Konto",
							}
						)
					],
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=[
					frappe._dict({"name": "sales-invoice", "customer": "Test Customer"}),
					frappe._dict({"name": "payment-entry", "reference_no": "mapped-payment"}),
				],
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		sales_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Sales Invoice"]
		self.assertEqual([row["Konto"] for row in sales_rows], ["Test Customer", "Test Customer"])

		payment_rows = [row for row in mapped if row["Beleginfo - Art 1"] == "Payment Entry"]
		self.assertEqual([row["Konto"] for row in payment_rows], ["mapped-payment"])

	def test_maps_multi_item_sales_invoice_gegenkonto_per_line(self):
		transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "14",
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Belegfeld 1": "ACC-SINV-2026-00003",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "4185",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "31",
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Belegfeld 1": "ACC-SINV-2026-00003",
				"Beleginfo - Art 1": "Sales Invoice",
			},
		]
		sales_invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": "ACC-SINV-2026-00003",
				"custom_datev_account_no": "10111",
				"items": [
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"net_amount": 100,
						"amount": 100,
					},
					{
						"custom_datev_account_no": "4185",
						"custom_bu_schlussel": "31",
						"net_amount": 100,
						"amount": 100,
					},
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": [
						frappe._dict(
							{
								"map_to_field": "items.amount",
								"map_to_column": "Umsatz (ohne Soll/Haben-Kz)",
							}
						),
						frappe._dict(
							{
								"map_to_field": "custom_datev_account_no",
								"map_to_column": "Konto",
							}
						),
						frappe._dict(
							{
								"map_to_field": "items.custom_datev_account_no",
								"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
							}
						),
						frappe._dict(
							{
								"map_to_field": "items.custom_bu_schlussel",
								"map_to_column": "BU-Schlüssel",
							}
						),
					]
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=sales_invoice,
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "My Company"})

		self.assertEqual(
			[
				(
					row["Konto"],
					row["Gegenkonto (ohne BU-Schlüssel)"],
					row["BU-Schlüssel"],
				)
				for row in mapped
			],
			[
				("10111", "4300", "14"),
				("10111", "4185", "31"),
			],
		)

	def test_preserves_grouped_sales_invoice_umsatz_from_mapping_override(self):
		transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "14",
				"Umsatz (ohne Soll/Haben-Kz)": 300,
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Konto": "4185",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "31",
				"Umsatz (ohne Soll/Haben-Kz)": 300,
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
			},
		]
		sales_invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": "ACC-SINV-2026-00004",
				"custom_datev_account_no": "10111",
				"items": [
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"net_amount": 100,
						"amount": 100,
					},
					{
						"custom_datev_account_no": "4185",
						"custom_bu_schlussel": "31",
						"net_amount": 100,
						"amount": 100,
					},
					{
						"custom_datev_account_no": "4185",
						"custom_bu_schlussel": "31",
						"net_amount": 200,
						"amount": 200,
					},
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"net_amount": 200,
						"amount": 200,
					},
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": [
						frappe._dict(
							{
								"map_to_field": "items.amount",
								"map_to_column": "Umsatz (ohne Soll/Haben-Kz)",
							}
						),
						frappe._dict(
							{
								"map_to_field": "custom_datev_account_no",
								"map_to_column": "Konto",
							}
						),
						frappe._dict(
							{
								"map_to_field": "items.custom_datev_account_no",
								"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
							}
						),
						frappe._dict(
							{
								"map_to_field": "items.custom_bu_schlussel",
								"map_to_column": "BU-Schlüssel",
							}
						),
					]
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=sales_invoice,
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "My Company"})

		self.assertEqual(
			[
				(
					row["Konto"],
					row["Gegenkonto (ohne BU-Schlüssel)"],
					row["BU-Schlüssel"],
					float(row["Umsatz (ohne Soll/Haben-Kz)"]),
				)
				for row in mapped
			],
			[
				("10111", "4300", "14", 300.0),
				("10111", "4185", "31", 300.0),
			],
		)


class TestDatevPaymentEntryGrouping(TestCase):
	def test_groups_receive_payment_entry_into_single_line_with_blank_bu_schluessel(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119.0,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00001",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Art 2": "Sales Invoice",
				"Beleginfo - Inhalt 2": "ACC-SINV-2026-00001",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "DATEV Dummy Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119.0,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "1800",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00001",
				"Beleginfo - Art 1": "Payment Entry",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-2026-00001",
				"payment_type": "Receive",
				"party_type": "Customer",
				"paid_from": "1001 - DATEV Dummy Customer - GB",
				"paid_to": "1800 - Bank - GB",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.get_value",
				side_effect=["1800", "1001"],
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "1800")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1001")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_groups_pay_payment_entry_into_single_line_with_blank_bu_schluessel(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 59.5,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "3001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "DATEV Dummy Supplier",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 59.5,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "1800",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-2026-00002",
				"payment_type": "Pay",
				"party_type": "Supplier",
				"paid_from": "1800 - Bank - GB",
				"paid_to": "3001 - DATEV Dummy Supplier - GB",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.frappe.db.get_value",
				side_effect=["3001", "1800"],
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(grouped[0]["Konto"], "3001")
		self.assertEqual(grouped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1800")
		self.assertEqual(grouped[0]["BU-Schlüssel"], "")
		self.assertEqual(grouped[0]["Soll/Haben-Kennzeichen"], "S")

	def test_mapping_paid_to_account_outputs_short_account_number(self):
		transactions = [
			{
				"Konto": "1001",
				"Gegenkonto (ohne BU-Schlüssel)": "1800",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-PAY-2026-00001",
				"Beleginfo - Art 1": "Payment Entry",
			}
		]
		voucher_doc = frappe._dict(
			{
				"name": "payment-entry",
				"paid_to": "1800 - Bank - GB",
			}
		)
		voucher_doc.meta = Mock()
		voucher_doc.meta.get_field.return_value = frappe._dict({"fieldtype": "Link", "options": "Account"})

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Payment Entry": [
						frappe._dict(
							{
								"map_to_field": "paid_to",
								"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
							}
						)
					]
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {"1800 - Bank - GB": "1800"}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=voucher_doc,
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		self.assertEqual(mapped[0]["Gegenkonto (ohne BU-Schlüssel)"], "1800")


class TestDatevConsultantBooking(TestCase):
	def setUp(self):
		# These tests count frappe.db calls through mocks; KOST (GitLab #83) has its own tests
		patcher = patch("datev.datev.kost.get_kost_config", return_value={})
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_stored_gl_mirror_value_still_groups(self):
		# A DATEV Settings value left from the removed gl_mirror mode changes nothing (GitLab #117)
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "10111",
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 19,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "3806",
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
			},
		]
		filters = {
			"company": "_Test GmbH",
			"against_account": "9090",
			"opening_account": "9090",
			"buchungsstapel_export_mode": "gl_mirror",
			"invoice_amount_basis": "net",
		}

		with (
			patch(
				"datev.datev.report.datev.datev.get_transactions",
				return_value=transactions,
			),
			patch(
				"datev.datev.report.datev.datev.group_sales_invoice_buchungsstapel",
				side_effect=lambda rows, _filters: rows,
			) as group_mock,
			patch(
				"datev.datev.report.datev.datev.group_payment_entry_buchungsstapel",
				side_effect=lambda rows, _filters: rows,
			) as payment_group_mock,
			patch(
				"datev.datev.report.datev.datev.group_journal_entry_buchungsstapel",
				side_effect=lambda rows, _filters: rows,
			) as journal_group_mock,
			patch(
				"datev.datev.report.datev.datev.apply_buchungsstapel_mapping",
				side_effect=lambda rows, _filters: rows,
			),
		):
			result = prepare_buchungsstapel_transactions(filters)

		self.assertEqual(len(result), 3)
		group_mock.assert_called_once()
		payment_group_mock.assert_called_once()
		journal_group_mock.assert_called_once()

	def test_consultant_mode_gross_amount_basis(self):
		item = {
			"base_net_amount": 100,
			"item_tax_rate": '{"3806 - Umsatzsteuer 19 % - MC": 19.0}',
		}
		net_filters = {"invoice_amount_basis": "net"}
		gross_filters = {"invoice_amount_basis": "gross"}

		self.assertEqual(float(get_invoice_item_amount(item, net_filters)), 100.0)
		self.assertEqual(float(get_invoice_item_amount(item, gross_filters)), 119.0)

	def test_gross_counts_only_the_invoice_tax_account(self):
		# GitLab #85: one template for Sales and Purchase lists Vorsteuer and USt at 7 %
		item = {
			"base_net_amount": 298.87,
			"item_tax_rate": '{"1401 - Vorsteuer 7 % - MC": 7.0, "3801 - Umsatzsteuer 7 % - MC": 7.0}',
		}
		gross_filters = {"invoice_amount_basis": "gross"}

		self.assertEqual(
			float(get_invoice_item_amount(item, gross_filters, {"1401 - Vorsteuer 7 % - MC"})), 319.79
		)
		# Invoice without taxes (e.g. innergemeinschaftlicher Erwerb at 0 %) stays net
		self.assertEqual(float(get_invoice_item_amount(item, gross_filters, set())), 298.87)

	def test_grouped_purchase_invoice_gross_with_shared_template(self):
		purchase_invoice = frappe._dict(
			{
				"name": "ACC-PINV-2026-00001-1",
				"company": "_Test GmbH",
				"supplier": "Elsner PAC",
				"credit_to": "Creditors - _TG",
				"taxes": [frappe._dict({"account_head": "1401 - Vorsteuer 7 % - _TG"})],
				"items": [
					frappe._dict(
						{
							"custom_datev_account_no": "3300",
							"custom_bu_schlussel": "8",
							"item_tax_template": "7 % Vst Inland - GB",
							"item_tax_rate": json.dumps(
								{"1401 - Vorsteuer 7 % - _TG": 7.0, "3801 - Umsatzsteuer 7 % - _TG": 7.0}
							),
							"base_net_amount": 298.87,
						}
					),
				],
			}
		)
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 319.79,
				"Soll/Haben-Kennzeichen": "H",
				"Konto": "70065",
				"Gegenkonto (ohne BU-Schlüssel)": "9090",
				"BU-Schlüssel": "",
				"Belegdatum": "2026-01-25",
				"Belegfeld 1": "ACC-PINV-2026-00001-1",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Art 3": "Supplier",
			}
		]
		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=purchase_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70065",
			),
		):
			rows = group_sales_invoice_buchungsstapel(
				transactions,
				{"company": "_Test GmbH", "against_account": "9090", "invoice_amount_basis": "gross"},
			)

		self.assertEqual(len(rows), 1)
		self.assertEqual(float(rows[0]["Umsatz (ohne Soll/Haben-Kz)"]), 319.79)

	def test_consultant_mode_groups_si_gross_amounts(self):
		transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "14",
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Belegfeld 1": "ACC-SINV-2026-00004",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "111 Customer",
			},
		]
		sales_invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": "ACC-SINV-2026-00004",
				"company": "_Test GmbH",
				"customer": "111 Customer",
				"debit_to": "10111 - Customer - MC",
				"custom_datev_account_no": "10111",
				"taxes": [{"account_head": "3801 - Umsatzsteuer 7 % - MC"}],
				"items": [
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"item_tax_template": "7 % - MC",
						"item_tax_rate": '{"3801 - Umsatzsteuer 7 % - MC": 7.0}',
						"base_net_amount": 100,
						"net_amount": 100,
					},
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"item_tax_template": "7 % - MC",
						"item_tax_rate": '{"3801 - Umsatzsteuer 7 % - MC": 7.0}',
						"base_net_amount": 200,
						"net_amount": 200,
					},
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=sales_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_invoice_party_konto",
				return_value="10111",
			),
		):
			grouped = group_sales_invoice_buchungsstapel(
				transactions,
				{
					"company": "_Test GmbH",
					"against_account": "9090",
					"invoice_amount_basis": "gross",
				},
			)

		self.assertEqual(len(grouped), 1)
		self.assertEqual(float(grouped[0]["Umsatz (ohne Soll/Haben-Kz)"]), 321.0)

	def test_run_query_excludes_cancelled_gl_entries(self):
		captured = {}

		def fake_sql(query, filters, as_dict=1):
			captured["query"] = query
			return []

		with patch(
			"datev.datev.report.datev.datev.frappe.db.sql",
			side_effect=fake_sql,
		):
			run_query(
				{
					"company": "_Test GmbH",
					"from_date": "2026-01-01",
					"to_date": "2026-01-31",
					"opening_account": "9000",
					"against_account": "9090",
				},
				"",
				"",
				"",
			)

		self.assertIn("IFNULL(gl.is_cancelled, 0) = 0", captured["query"])

	def test_voucher_params_require_submitted_docstatus(self):
		_, _, pe_filters = get_payment_entry_params({})
		_, _, si_filters = get_sales_invoice_params({})
		_, _, pi_filters = get_purchase_invoice_params({})

		self.assertIn("pe.docstatus = 1", pe_filters)
		self.assertIn("si.docstatus = 1", si_filters)
		self.assertIn("pi.docstatus = 1", pi_filters)

	def test_journal_entry_export_matches_sales_invoice_konto_orientation(self):
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-2026-PARITY",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _TG",
							"party_type": "Customer",
							"party": "Test Customer",
							"debit_in_account_currency": 119,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "Sales - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "4300",
							"custom_bu_schlussel": "14",
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
				],
			}
		)
		sales_invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": "ACC-SINV-2026-PARITY",
				"company": "_Test GmbH",
				"customer": "Test Customer",
				"custom_datev_account_no": "10111",
				"items": [
					{
						"custom_datev_account_no": "4300",
						"custom_bu_schlussel": "14",
						"net_amount": 100,
						"amount": 100,
					},
				],
			}
		)
		je_transactions = [
			{
				"Belegfeld 1": "ACC-JV-2026-PARITY",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
				"Belegdatum": today(),
			}
		]
		si_transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "10111",
				"BU-Schlüssel": "14",
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Belegfeld 1": "ACC-SINV-2026-PARITY",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			}
		]

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=lambda voucher_type, voucher_no: journal_entry
				if voucher_type == "Journal Entry"
				else sales_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Debtors - _TG": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10111",
			),
			patch(
				"datev.datev.report.datev.datev.get_invoice_party_konto",
				return_value="10111",
			),
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Sales Invoice": {
						"Both": [
							frappe._dict(
								{
									"map_to_field": "due_date",
									"map_to_column": "Fälligkeit",
								}
							),
						]
					}
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
		):
			je_grouped = group_journal_entry_buchungsstapel(
				je_transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)
			si_grouped = apply_buchungsstapel_mapping(
				group_sales_invoice_buchungsstapel(
					si_transactions,
					{"company": "_Test GmbH", "against_account": "9999", "invoice_amount_basis": "net"},
				),
				{"company": "_Test GmbH"},
			)

		# Same booking in DATEV: Debitor 10111 Soll, Erlös 4300 Haben, BU 14.
		# JE keeps Erlös on Konto, SI puts the Debitor on Konto (GitLab #97).
		self.assertEqual(soll_haben_accounts(je_grouped[0]), ("10111", "4300", "14"))
		self.assertEqual(soll_haben_accounts(si_grouped[0]), ("10111", "4300", "14"))
		self.assertEqual(
			(si_grouped[0]["Konto"], si_grouped[0]["Soll/Haben-Kennzeichen"]),
			("10111", "S"),
		)

	def test_selects_receivable_mapping_over_both_for_payment_entry(self):
		from datev.datev.report.datev.datev import (
			get_voucher_party_account_type,
			select_buchungsstapel_field_mappings,
		)

		receivable_row = frappe._dict({"map_to_field": "custom_datev_account_no", "map_to_column": "Konto"})
		both_row = frappe._dict(
			{"map_to_field": "paid_amount", "map_to_column": "Umsatz (ohne Soll/Haben-Kz)"}
		)
		mappings = {
			"Payment Entry": {
				"Receivable": [receivable_row],
				"Both": [both_row],
			}
		}

		pe = frappe._dict({"payment_type": "Receive"})
		self.assertEqual(get_voucher_party_account_type("Payment Entry", pe), "Receivable")
		selected = select_buchungsstapel_field_mappings(mappings, "Payment Entry", "Receivable")
		self.assertEqual(selected, [receivable_row])

		pe_pay = frappe._dict({"payment_type": "Pay"})
		self.assertEqual(get_voucher_party_account_type("Payment Entry", pe_pay), "Payable")
		self.assertEqual(
			select_buchungsstapel_field_mappings(mappings, "Payment Entry", "Payable"),
			[both_row],
		)

	def test_journal_entry_direction_maps_to_party_account_type(self):
		from datev.datev.report.datev.datev import get_voucher_party_account_type

		with patch(
			"datev.datev.journal_entry.get_journal_entry_datev_direction",
			return_value="purchase",
		):
			self.assertEqual(
				get_voucher_party_account_type("Journal Entry", frappe._dict()),
				"Payable",
			)

		with patch(
			"datev.datev.journal_entry.get_journal_entry_datev_direction",
			return_value="sales",
		):
			self.assertEqual(
				get_voucher_party_account_type("Journal Entry", frappe._dict()),
				"Receivable",
			)


class TestDatevFrozenExportContract(TestCase):
	"""Six golden rows locking the v1 Consultant Booking orientation contract."""

	def _assert_orientation(self, row, konto, gegenkonto, bu, sh):
		self.assertEqual(row["Konto"], konto)
		self.assertEqual(row["Gegenkonto (ohne BU-Schlüssel)"], gegenkonto)
		self.assertEqual(row["BU-Schlüssel"], bu)
		self.assertEqual(row["Soll/Haben-Kennzeichen"], sh)

	def test_golden_sales_invoice_debitor_to_erloes(self):
		transactions = [
			{
				"Konto": "4300",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "H",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-SINV-GOLDEN",
				"Beleginfo - Art 1": "Sales Invoice",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			}
		]
		sales_invoice = frappe._dict(
			{
				"name": "ACC-SINV-GOLDEN",
				"company": "_Test GmbH",
				"customer": "Test Customer",
				"items": [
					frappe._dict(
						{
							"custom_datev_account_no": "4300",
							"custom_bu_schlussel": "14",
							"net_amount": 100,
							"amount": 100,
						}
					)
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=sales_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_invoice_party_konto",
				return_value="10111",
			),
		):
			grouped = group_sales_invoice_buchungsstapel(
				transactions,
				{"company": "_Test GmbH", "against_account": "9999", "invoice_amount_basis": "net"},
			)

		self.assertEqual(len(grouped), 1)
		self._assert_orientation(grouped[0], "10111", "4300", "14", "S")

	def test_golden_purchase_invoice_kreditor_to_aufwand(self):
		transactions = [
			{
				"Konto": "5300",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Umsatz (ohne Soll/Haben-Kz)": 100,
				"Soll/Haben-Kennzeichen": "S",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PINV-GOLDEN",
				"Beleginfo - Art 1": "Purchase Invoice",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			}
		]
		purchase_invoice = frappe._dict(
			{
				"name": "ACC-PINV-GOLDEN",
				"company": "_Test GmbH",
				"supplier": "Test Supplier",
				"items": [
					frappe._dict(
						{
							"custom_datev_account_no": "5300",
							"custom_bu_schlussel": "8",
							"net_amount": 100,
							"amount": 100,
						}
					)
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=purchase_invoice,
			),
			patch(
				"datev.datev.report.datev.datev.get_invoice_party_konto",
				return_value="70001",
			),
		):
			grouped = group_sales_invoice_buchungsstapel(
				transactions,
				{"company": "_Test GmbH", "against_account": "9999", "invoice_amount_basis": "net"},
			)

		self.assertEqual(len(grouped), 1)
		self._assert_orientation(grouped[0], "70001", "5300", "8", "H")

	def test_golden_payment_entry_receive_bank_to_personenkonto(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "9999",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-GOLDEN-R",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "9999",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-GOLDEN-R",
				"Beleginfo - Art 1": "Payment Entry",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-GOLDEN-R",
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": "Test Customer",
				"company": "_Test GmbH",
				"custom_datev_account_no": "1820",
				"custom_datev_against_account_no": "10318",
				"custom_bu_schlussel": "80",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Payment Entry": {
						"Receivable": [
							frappe._dict(
								{"map_to_field": "custom_datev_account_no", "map_to_column": "Konto"}
							),
							frappe._dict(
								{
									"map_to_field": "custom_datev_against_account_no",
									"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
								}
							),
							frappe._dict(
								{"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"}
							),
						]
					}
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)
			mapped = apply_buchungsstapel_mapping(grouped, {"company": "_Test GmbH"})

		self.assertEqual(len(mapped), 1)
		self._assert_orientation(mapped[0], "1820", "10318", "80", "S")

	def test_golden_payment_entry_pay_personenkonto_to_bank(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "9999",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-GOLDEN-P",
				"Beleginfo - Art 1": "Payment Entry",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			},
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "9999",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-GOLDEN-P",
				"Beleginfo - Art 1": "Payment Entry",
			},
		]
		payment_entry = frappe._dict(
			{
				"name": "ACC-PAY-GOLDEN-P",
				"payment_type": "Pay",
				"party_type": "Supplier",
				"party": "Test Supplier",
				"company": "_Test GmbH",
				"custom_datev_account_no": "70217",
				"custom_datev_against_account_no": "1800",
				"custom_bu_schlussel": "90",
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value={
					"Payment Entry": {
						"Payable": [
							frappe._dict(
								{"map_to_field": "custom_datev_account_no", "map_to_column": "Konto"}
							),
							frappe._dict(
								{
									"map_to_field": "custom_datev_against_account_no",
									"map_to_column": "Gegenkonto (ohne BU-Schlüssel)",
								}
							),
							frappe._dict(
								{"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"}
							),
						]
					}
				},
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
		):
			grouped = group_payment_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)
			mapped = apply_buchungsstapel_mapping(grouped, {"company": "_Test GmbH"})

		self.assertEqual(len(mapped), 1)
		self._assert_orientation(mapped[0], "70217", "1800", "90", "S")

	def test_golden_journal_entry_sales_erloes_to_debitor(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "10111",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-GOLDEN-S",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Art 3": "Customer",
				"Beleginfo - Inhalt 3": "Test Customer",
			}
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-GOLDEN-S",
				"company": "_Test GmbH",
				"accounts": [
					frappe._dict(
						{
							"account": "Debtors - _TG",
							"party_type": "Customer",
							"party": "Test Customer",
							"debit_in_account_currency": 119,
							"credit_in_account_currency": 0,
						}
					),
					frappe._dict(
						{
							"account": "Sales - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 100,
							"custom_datev_account_no": "4300",
							"custom_bu_schlussel": "14",
						}
					),
					frappe._dict(
						{
							"account": "VAT 19 - _TG",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 19,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Debtors - _TG": "Receivable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="10111",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self._assert_orientation(grouped[0], "4300", "10111", "14", "H")

	def test_golden_journal_entry_purchase_aufwand_to_kreditor(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 119,
				"Konto": "70001",
				"Gegenkonto (ohne BU-Schlüssel)": "9999",
				"BU-Schlüssel": "",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-JV-GOLDEN-P",
				"Beleginfo - Art 1": "Journal Entry",
				"Beleginfo - Art 3": "Supplier",
				"Beleginfo - Inhalt 3": "Test Supplier",
			}
		]
		journal_entry = frappe._dict(
			{
				"name": "ACC-JV-GOLDEN-P",
				"company": "_Test GmbH",
				"custom_datev_account_no": "70001",
				"accounts": [
					frappe._dict(
						{
							"account": "Creditors - _TG",
							"party_type": "Supplier",
							"party": "Test Supplier",
							"debit_in_account_currency": 0,
							"credit_in_account_currency": 119,
						}
					),
					frappe._dict(
						{
							"account": "Expense - _TG",
							"debit_in_account_currency": 100,
							"credit_in_account_currency": 0,
							"custom_datev_account_no": "5300",
							"custom_bu_schlussel": "8",
						}
					),
					frappe._dict(
						{
							"account": "Input VAT 19 - _TG",
							"debit_in_account_currency": 19,
							"credit_in_account_currency": 0,
						}
					),
				],
			}
		)

		with (
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=journal_entry,
			),
			patch(
				"datev.datev.report.datev.datev.get_journal_entry_account_type",
				side_effect=lambda account: {"Creditors - _TG": "Payable"}.get(account, ""),
			),
			patch(
				"datev.datev.report.datev.datev.is_journal_entry_tax_row",
				side_effect=lambda row: row.account == "Input VAT 19 - _TG",
			),
			patch(
				"datev.datev.report.datev.datev.get_party_account_number",
				return_value="70001",
			),
		):
			grouped = group_journal_entry_buchungsstapel(
				transactions, {"company": "_Test GmbH", "against_account": "9999"}
			)

		self.assertEqual(len(grouped), 1)
		self._assert_orientation(grouped[0], "5300", "70001", "8", "S")


class TestDatevCsvUmsatzFormat(TestCase):
	"""Umsatz must use a decimal comma whatever type the grouping step produced."""

	def _render_umsatz_lines(self, amounts):
		rows = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": amount,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "5300",
				"Gegenkonto (ohne BU-Schlüssel)": "70217",
				"Belegdatum": "2026-08-01",
				"Belegfeld 1": f"VOUCHER-{index}",
			}
			for index, amount in enumerate(amounts)
		]
		with patch("datev.utils.datev_csv.get_header", return_value=['"EXTF"']):
			csv_data = get_datev_csv(
				data=rows,
				filters={"umsatz_decimal_separator": ","},
				csv_class=Transactions,
			)

		# Skip the meta header and the column heading.
		return [line.split(";")[0] for line in csv_data.decode("latin_1").split("\r\n")[2:] if line]

	def test_umsatz_uses_comma_for_decimal_float_and_str(self):
		self.assertEqual(
			self._render_umsatz_lines([Decimal("100.00"), 100.0, "100.0", 100]),
			["100,00", "100,00", "100,00", "100,00"],
		)

	def test_umsatz_has_two_decimals_and_no_thousands_separator(self):
		self.assertEqual(
			self._render_umsatz_lines([Decimal("1234.5"), 47104.0, "303.405", Decimal("0.1")]),
			["1234,50", "47104,00", "303,41", "0,10"],
		)

	def test_missing_umsatz_stays_empty(self):
		self.assertEqual(self._render_umsatz_lines([None, ""]), ['""', '""'])


class TestDatevMappedUmsatz(TestCase):
	"""GitLab #103: a mapped Umsatz must stay numeric, never a dot-decimal string."""

	def test_normalize_mapped_umsatz_returns_two_decimal_number(self):
		umsatz = "Umsatz (ohne Soll/Haben-Kz)"
		self.assertEqual(normalize_mapped_value(303.41, map_to_column=umsatz), Decimal("303.41"))
		self.assertEqual(normalize_mapped_value(30.0, map_to_column=umsatz), Decimal("30.00"))
		self.assertEqual(normalize_mapped_value("1234.5", map_to_column=umsatz), Decimal("1234.50"))
		self.assertEqual(normalize_mapped_value("1.234,56", map_to_column=umsatz), Decimal("1234.56"))

	def test_other_mapped_columns_stay_strings(self):
		self.assertEqual(normalize_mapped_value(70217, map_to_column="Konto"), "70217")
		self.assertEqual(normalize_mapped_value("Zahlung", map_to_column="Buchungstext"), "Zahlung")

	def test_mapped_payment_entry_umsatz_is_numeric(self):
		transactions = [
			{
				"Umsatz (ohne Soll/Haben-Kz)": 303.41,
				"Soll/Haben-Kennzeichen": "S",
				"Konto": "70217",
				"Gegenkonto (ohne BU-Schlüssel)": "1800",
				"Belegdatum": today(),
				"Belegfeld 1": "ACC-PAY-2026-00002",
				"Beleginfo - Art 1": "Payment Entry",
				"_datev_payment_grouped": True,
			}
		]
		mappings = {
			"Payment Entry": [
				{"map_to_column": "Umsatz (ohne Soll/Haben-Kz)", "map_to_field": "paid_amount"},
			]
		}

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value=mappings,
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=frappe._dict(name="ACC-PAY-2026-00002", payment_type="Pay"),
			),
			patch(
				"datev.datev.report.datev.datev.resolve_map_to_value",
				return_value=303.41,
			),
		):
			mapped = apply_buchungsstapel_mapping(transactions, {"company": "_Test GmbH"})

		self.assertEqual(mapped[0]["Umsatz (ohne Soll/Haben-Kz)"], Decimal("303.41"))


class TestDatevPaymentEntryMultiInvoice(TestCase):
	"""One payment settling several invoices / credit notes (GitLab #104)."""

	PAYMENT = "ACC-PAY-2026-00010"

	def setUp(self):
		self.party_type, self.invoice_doctype = "Customer", "Sales Invoice"

	def gl_row(self, amount, indicator, konto, against=None, party=True):
		row = {
			"Umsatz (ohne Soll/Haben-Kz)": Decimal(str(amount)),
			"Soll/Haben-Kennzeichen": indicator,
			"Konto": konto,
			"Gegenkonto (ohne BU-Schlüssel)": "9090",
			"BU-Schlüssel": "",
			"Belegdatum": today(),
			"Belegfeld 1": self.PAYMENT,
			"Buchungstext": "Payment Entry",
			"Beleginfo - Art 1": "Payment Entry",
			"Beleginfo - Inhalt 1": self.PAYMENT,
		}
		if party:
			row["Beleginfo - Art 3"] = self.party_type
			row["Beleginfo - Inhalt 3"] = "Wiemer Ivonne"
		if against:
			row["Beleginfo - Art 2"] = self.invoice_doctype
			row["Beleginfo - Inhalt 2"] = against
		return row

	def payment_doc(self, payment_type):
		return frappe._dict(
			{
				"name": self.PAYMENT,
				"payment_type": payment_type,
				"party_type": self.party_type,
				"party": "Wiemer Ivonne",
				"company": "My Company",
				"paid_amount": 117.8,
				"custom_datev_account_no": "1820" if payment_type == "Receive" else "70001",
				"custom_datev_against_account_no": "10318" if payment_type == "Receive" else "1820",
				"custom_bu_schlussel": "80" if payment_type == "Receive" else "90",
			}
		)

	def receive_rows(self):
		self.party_type, self.invoice_doctype = "Customer", "Sales Invoice"
		return [
			self.gl_row(117.80, "S", "1820", party=False),
			self.gl_row(34.50, "S", "10318", against="ACC-SINV-2026-00018"),
			self.gl_row(152.30, "H", "10318", against="ACC-SINV-2026-00017"),
		]

	def group(self, rows, payment_doc, **filters):
		with patch(
			"datev.datev.report.datev.datev.load_voucher_doc",
			return_value=payment_doc,
		):
			return group_payment_entry_buchungsstapel(
				rows, {"company": "My Company", "against_account": "9090", **filters}
			)

	def summary(self, rows):
		return [
			(
				row["Umsatz (ohne Soll/Haben-Kz)"],
				row["Soll/Haben-Kennzeichen"],
				row["Konto"],
				row["Gegenkonto (ohne BU-Schlüssel)"],
				row.get("Beleginfo - Inhalt 2"),
			)
			for row in rows
		]

	def test_invoice_and_credit_note_export_one_line_each(self):
		rows = self.receive_rows()
		grouped = self.group(rows, self.payment_doc("Receive"), payment_line_mode="per_invoice")

		self.assertEqual(
			sorted(self.summary(grouped), key=lambda r: r[4]),
			[
				(Decimal("152.30"), "S", "1820", "10318", "ACC-SINV-2026-00017"),
				(Decimal("34.50"), "H", "1820", "10318", "ACC-SINV-2026-00018"),
			],
		)

	def test_per_invoice_is_the_default(self):
		grouped = self.group(self.receive_rows(), self.payment_doc("Receive"))
		self.assertEqual(len(grouped), 2)

	def test_per_payment_exports_one_net_line(self):
		grouped = self.group(
			self.receive_rows(), self.payment_doc("Receive"), payment_line_mode="per_payment"
		)

		self.assertEqual(self.summary(grouped), [(Decimal("117.80"), "S", "1820", "10318", None)])
		self.assertNotIn("_datev_payment_reference", grouped[0])

	def test_two_invoices_and_unallocated_amount(self):
		self.party_type, self.invoice_doctype = "Customer", "Sales Invoice"
		rows = [
			self.gl_row(250, "S", "1820", party=False),
			self.gl_row(100, "H", "10318", against="ACC-SINV-1"),
			self.gl_row(120, "H", "10318", against="ACC-SINV-2"),
			self.gl_row(30, "H", "10318"),
		]
		grouped = self.group(rows, self.payment_doc("Receive"))

		self.assertEqual(
			[(r[0], r[1], r[4]) for r in self.summary(grouped)],
			[
				(Decimal("100.00"), "S", "ACC-SINV-1"),
				(Decimal("120.00"), "S", "ACC-SINV-2"),
				(Decimal("30.00"), "S", None),
			],
		)
		self.assertNotIn("_datev_payment_reference", grouped[2])

	def test_pay_with_debit_note_mirrors_receive(self):
		self.party_type, self.invoice_doctype = "Supplier", "Purchase Invoice"
		rows = [
			self.gl_row(80, "H", "1820", party=False),
			self.gl_row(100, "S", "70001", against="ACC-PINV-1"),
			self.gl_row(20, "H", "70001", against="ACC-PINV-2"),
		]
		grouped = self.group(rows, self.payment_doc("Pay"))

		self.assertEqual(
			self.summary(grouped),
			[
				(Decimal("100.00"), "S", "70001", "1820", "ACC-PINV-1"),
				(Decimal("20.00"), "H", "70001", "1820", "ACC-PINV-2"),
			],
		)

	def test_party_rows_not_matching_bank_stay_raw(self):
		rows = self.receive_rows()
		rows[0]["Umsatz (ohne Soll/Haben-Kz)"] = Decimal("110.00")
		grouped = self.group(rows, self.payment_doc("Receive"))
		self.assertEqual(grouped, rows)

	def test_mapping_keeps_allocated_amount_on_invoice_lines(self):
		payment_doc = self.payment_doc("Receive")
		grouped = self.group(self.receive_rows(), payment_doc)
		mappings = {
			"Payment Entry": {
				"Receivable": [
					frappe._dict(
						{"map_to_field": "paid_amount", "map_to_column": "Umsatz (ohne Soll/Haben-Kz)"}
					),
					frappe._dict({"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"}),
				]
			}
		}

		with (
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value=mappings,
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				return_value=payment_doc,
			),
		):
			mapped = apply_buchungsstapel_mapping(grouped, {"company": "My Company"})

		self.assertEqual(
			sorted((r["Umsatz (ohne Soll/Haben-Kz)"], r["BU-Schlüssel"]) for r in mapped),
			[(Decimal("34.50"), "80"), (Decimal("152.30"), "80")],
		)

	def test_belegfeld_1_setting_uses_invoice_number(self):
		grouped = self.group(self.receive_rows(), self.payment_doc("Receive"))

		unchanged = apply_payment_entry_belegfeld_1(
			[dict(row) for row in grouped], {"payment_belegfeld_1": "payment_entry"}
		)
		self.assertEqual({row["Belegfeld 1"] for row in unchanged}, {self.PAYMENT})

		switched = apply_payment_entry_belegfeld_1(grouped, {"payment_belegfeld_1": "invoice"})
		self.assertEqual(
			sorted(row["Belegfeld 1"] for row in switched),
			["ACC-SINV-2026-00017", "ACC-SINV-2026-00018"],
		)
		self.assertEqual({row["Beleginfo - Inhalt 1"] for row in switched}, {self.PAYMENT})

	def test_single_invoice_payment_gets_invoice_number_too(self):
		self.party_type, self.invoice_doctype = "Customer", "Sales Invoice"
		rows = [
			self.gl_row(119, "S", "1820", party=False),
			self.gl_row(119, "H", "10318", against="ACC-SINV-1"),
		]
		grouped = self.group(rows, self.payment_doc("Receive"))
		self.assertEqual(len(grouped), 1)
		self.assertNotIn("_datev_payment_line", grouped[0])

		switched = apply_payment_entry_belegfeld_1(grouped, {"payment_belegfeld_1": "invoice"})
		self.assertEqual(switched[0]["Belegfeld 1"], "ACC-SINV-1")

	def test_pipeline_maps_before_switching_belegfeld_1(self):
		"""Mapping loads the Payment Entry by Belegfeld 1, so the switch must come last."""
		payment_doc = self.payment_doc("Receive")
		mappings = {
			"Payment Entry": {
				"Receivable": [
					frappe._dict(
						{"map_to_field": "paid_amount", "map_to_column": "Umsatz (ohne Soll/Haben-Kz)"}
					),
					frappe._dict({"map_to_field": "custom_bu_schlussel", "map_to_column": "BU-Schlüssel"}),
				]
			}
		}

		def load_payment_only(voucher_type, voucher_no):
			# An invoice number in Belegfeld 1 finds no Payment Entry
			return payment_doc if (voucher_type, voucher_no) == ("Payment Entry", self.PAYMENT) else None

		with (
			patch(
				"datev.datev.report.datev.datev.get_transactions",
				return_value=self.receive_rows(),
			),
			patch(
				"datev.datev.report.datev.datev.load_voucher_doc",
				side_effect=load_payment_only,
			),
			patch(
				"datev.datev.report.datev.datev.get_buchungsstapel_mappings",
				return_value=mappings,
			),
			patch(
				"datev.datev.report.datev.datev.get_account_maps",
				return_value=({}, {}),
			),
		):
			rows = prepare_buchungsstapel_transactions(
				{
					"company": "My Company",
					"against_account": "9090",
					"payment_line_mode": "per_invoice",
					"payment_belegfeld_1": "invoice",
				}
			)

		self.assertEqual(
			sorted(
				(
					r["Belegfeld 1"],
					r["Umsatz (ohne Soll/Haben-Kz)"],
					r["Soll/Haben-Kennzeichen"],
					r["BU-Schlüssel"],
				)
				for r in rows
			),
			[
				("ACC-SINV-2026-00017", Decimal("152.30"), "S", "80"),
				("ACC-SINV-2026-00018", Decimal("34.50"), "H", "80"),
			],
		)


class TestInvoiceItemTaxRateTotal(TestCase):
	def test_not_applicable_rates_are_skipped(self):
		# ERPNext v16 writes "N/A" for tax accounts the Item Tax Template does not apply to.
		item = frappe._dict(item_tax_rate='{"Umsatzsteuer 19 %": 19.0, "Umsatzsteuer 7 %": "N/A"}')

		self.assertEqual(get_invoice_item_tax_rate_total(item), Decimal("19"))
