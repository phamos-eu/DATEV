# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Chart of Accounts Switch (GitLab #84): mapping overview (#88), dry run, run, length (#99)."""

import io
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import today

from datev.datev import coa_switch, coa_switch_length
from datev.datev.report.datev.test_datev import make_company, setup_fiscal_year


COMPANY = "_Test CoA Switch GmbH"
ABBR = "_TCS"
SKR42 = "SKR42 mit Kontonummern"
SKR04 = "SKR04 mit Kontonummern"
# an income account with entries that has no counterpart in SKR42, by number or by name
ODD_ACCOUNT = ("4998", "Testerlöse ohne Gegenstück")
# an unused account without counterpart
UNUSED_ACCOUNT = ("4997", "Ungenutztes Testkonto ohne Gegenstück")


def account(number):
	return frappe.db.get_value("Account", {"account_number": number, "company": COMPANY}, "name")


def make_ledger(number, name, parent_number):
	if not account(number):
		frappe.get_doc(
			{
				"doctype": "Account",
				"company": COMPANY,
				"account_number": number,
				"account_name": name,
				"parent_account": frappe.db.get_value("Account", account(parent_number), "parent_account"),
			}
		).insert()
	return account(number)


def post(debit_account, credit_account, amount=100):
	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"company": COMPANY,
			"posting_date": today(),
			"accounts": [
				{"account": debit_account, "debit_in_account_currency": amount},
				{"account": credit_account, "credit_in_account_currency": amount},
			],
		}
	)
	je.insert()
	je.submit()
	return je


def setup_company():
	"""SKR04 company with postings on 4400, 1800 and an account SKR42 does not know; committed once."""
	if frappe.db.exists("Company", COMPANY) and frappe.db.count("GL Entry", {"company": COMPANY}):
		return
	make_company(COMPANY, ABBR)
	setup_fiscal_year()
	odd = make_ledger(*ODD_ACCOUNT, parent_number="4400")
	make_ledger(*UNUSED_ACCOUNT, parent_number="4400")
	post(account("1800"), account("4400"), 119)
	post(account("1800"), odd, 50)
	frappe.db.commit()


def drop_switches(company):
	"""Remove switches a failed test run may have committed; they would block the next one."""
	for name in frappe.get_all("Chart of Accounts Switch", filters={"company": company}, pluck="name"):
		frappe.delete_doc("Chart of Accounts Switch", name, force=True)
	frappe.db.commit()


def make_switch(target=SKR42):
	return frappe.get_doc(
		{"doctype": "Chart of Accounts Switch", "company": COMPANY, "target_chart": target}
	).insert()


def accept_all(doc):
	"""What a person does in the wizard: accept the two bulk steps, confirm each warning row."""
	for step in coa_switch.BULK_STEPS:
		coa_switch.accept_step(doc.name, step)
	doc.reload()
	for row in doc.accounts:
		if row.warning and row.action:
			row.confirmed = 1
	doc.save()


class CoASwitchCase(TestCase):
	@classmethod
	def setUpClass(cls):
		setup_company()
		drop_switches(COMPANY)

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def row(self, doc, number):
		return next(r for r in doc.accounts if r.account_number == number)


class TestTargetChart(CoASwitchCase):
	def test_target_accounts_carry_root_type_and_groups(self):
		targets = coa_switch.get_target_accounts(SKR42)
		self.assertEqual(targets["4400"]["root_type"], "Income")
		self.assertEqual(targets["1200"]["account_type"], "Receivable")
		self.assertEqual(targets["1800"]["groups"][0], "Aktiva")
		self.assertIn("Bank (Gruppe)", targets["1800"]["groups"])

	def test_parse_target_number(self):
		self.assertEqual(coa_switch.parse_target_number("4400 - Erlöse 19 % USt"), "4400")
		self.assertEqual(coa_switch.parse_target_number(" 4400 "), "4400")

	def test_unknown_template_raises(self):
		with self.assertRaises(frappe.ValidationError):
			make_switch("No such chart")


class TestMappingOverview(CoASwitchCase):
	def test_rows_cover_every_ledger_account(self):
		doc = make_switch()
		self.assertEqual(doc.source_chart, SKR04)
		self.assertEqual(len(doc.accounts), frappe.db.count("Account", {"company": COMPANY, "is_group": 0}))
		row = self.row(doc, "4400")
		self.assertEqual(row.gl_entries, 1)
		self.assertEqual(row.balance, -119)

	def test_proposals(self):
		doc = make_switch()
		same = self.row(doc, "4400")
		self.assertEqual(
			(same.action, same.proposal, same.confirmed), ("Map to Target", "Shipped mapping", 0)
		)
		self.assertEqual(same.target_account, "4400 - Erlöse 19 % USt")
		self.assertEqual(same.target_number, "4400")

		odd = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((odd.action, odd.target_account), ("", ""))

		unused = self.row(doc, UNUSED_ACCOUNT[0])
		self.assertEqual((unused.action, unused.proposal), ("Remove", "Unused account"))

	def test_same_number_with_another_meaning_is_not_proposed(self):
		# SKR04 6150 is "Aufwendungen f. Altersversorgung", SKR42 6150 is "Versorgungskassen"
		doc = make_switch()
		row = self.row(doc, "6150")
		self.assertNotEqual(row.proposal, "Same number")
		self.assertNotEqual(row.target_number, "6150")

	def test_longer_numbers_are_kept_as_personenkonten(self):
		proposer = coa_switch.Proposer(coa_switch.get_target_accounts(SKR42))
		party = frappe._dict(account_number="10001", account_name="Kunde A", root_type="Asset", gl_entries=4)
		self.assertEqual(proposer.propose(party), ("Keep", "", "Personenkonto"))

	def test_summary_counts_open_decisions(self):
		doc = make_switch()
		summary = coa_switch.get_summary(doc)
		# 4400, 1800 and the odd account have entries; none is confirmed yet
		self.assertEqual(summary["with_entries"], 3)
		self.assertEqual(summary["open"], 3)

	def test_accept_step_confirms_only_rows_of_that_step(self):
		doc = make_switch()
		# 4400 and 1800; the odd account has no action yet
		self.assertEqual(coa_switch.accept_step(doc.name, "bookings"), 2)
		doc.reload()
		self.assertTrue(self.row(doc, "4400").confirmed)
		self.assertFalse(self.row(doc, ODD_ACCOUNT[0]).confirmed)
		self.assertEqual(coa_switch.get_summary(doc)["open"], 1)
		warnings = [r for r in doc.accounts if r.warning]
		self.assertTrue(warnings)
		self.assertFalse(any(r.confirmed for r in warnings))
		unused = [r for r in doc.accounts if not r.gl_entries and not r.warning]
		self.assertFalse(any(r.confirmed for r in unused))

	def test_confirm_warning_confirms_only_rows_with_that_warning(self):
		doc = make_switch()
		rows = [r for r in doc.accounts if r.warning and r.action]
		self.assertTrue(rows)
		warning = rows[0].warning
		same = {r.name for r in rows if r.warning == warning}
		self.assertEqual(coa_switch.confirm_warning(doc.name, warning), len(same))
		doc.reload()
		for row in doc.accounts:
			if row.warning:
				self.assertEqual(bool(row.confirmed), row.name in same, row.account)

	def test_warnings_are_stored_in_english_and_shown_translated(self):
		frappe.local.lang = "de"
		try:
			doc = make_switch()
			row = next(r for r in doc.accounts if r.warning.startswith("Account type changes"))
			self.assertNotIn("<", row.warning)
			translated = coa_switch.translated_warnings(doc)[row.name]
			self.assertTrue(translated.startswith("Kontotyp ändert sich"), translated)
			# ERPNext's names unless DATEV Settings asks for the accounting terms
			self.assertEqual(coa_switch.account_type_label("Payable"), frappe._("Payable"))
			self.assertEqual(coa_switch.account_type_label("Payable", accounting_terms=True), "Kreditoren")
			self.assertEqual(coa_switch.account_type_label("", accounting_terms=True), "ohne")
			typed = next(r for r in doc.accounts if r.account_type and r.warning.startswith("Account type"))
			for accounting_terms in (False, True):
				with patch.object(coa_switch, "uses_accounting_terms", return_value=accounting_terms):
					label = coa_switch.account_type_label(typed.account_type, frappe._, accounting_terms)
					self.assertIn(label, coa_switch.translated_warnings(doc)[typed.name])
		finally:
			frappe.local.lang = "en"
		self.assertEqual(coa_switch.translated_warnings(doc), {})

	def test_warnings_are_not_accepted_in_bulk(self):
		doc = make_switch()
		with self.assertRaises(frappe.ValidationError):
			coa_switch.accept_step(doc.name, "warnings")

	def test_row_step(self):
		row = frappe._dict
		self.assertEqual(coa_switch.row_step(row(warning="x", gl_entries=3)), "warnings")
		self.assertEqual(coa_switch.row_step(row(warning="", gl_entries=3)), "bookings")
		self.assertEqual(coa_switch.row_step(row(warning="", gl_entries=0)), "unused")

	def test_reload_keeps_decisions(self):
		doc = make_switch()
		row = self.row(doc, ODD_ACCOUNT[0])
		row.update(
			{"action": "Map to Target", "target_account": "4200", "confirmed": 1, "proposal": "Manual"}
		)
		doc.save()
		coa_switch.reload_accounts(doc.name)
		doc.reload()
		row = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((row.target_account, row.confirmed, row.proposal), ("4200 - Erlöse", 1, "Manual"))

	def test_export_in_german_imports_again(self):
		from openpyxl import Workbook, load_workbook

		doc = make_switch()
		frappe.local.lang = "de"
		try:
			coa_switch.export_mapping(doc.name)
			rows = list(
				load_workbook(io.BytesIO(frappe.response["filecontent"])).active.iter_rows(values_only=True)
			)
			header = list(rows[0])
			warnings = [v[header.index("Warnung")] for v in rows[1:] if v[header.index("Warnung")]]
			self.assertTrue(any(w.startswith("Kontotyp ändert sich") for w in warnings), warnings[:3])
			self.assertFalse(any(w.startswith("Account type") for w in warnings))

			# the Steuerberater writes the action as the German file shows it
			out = Workbook()
			out.active.append(header)
			for values in rows[1:]:
				values = list(values)
				if values[header.index("Nummer")] == ODD_ACCOUNT[0]:
					values[header.index("Aktion")] = frappe._(coa_switch.ACTION_MAP)
					values[header.index("Zielkonto")] = "4200"
				out.active.append(values)
			buffer = io.BytesIO()
			out.save(buffer)
			file = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "zuordnung.xlsx",
					"content": buffer.getvalue(),
					"is_private": 1,
				}
			).insert()
			coa_switch.import_mapping(doc.name, file.file_url)
		finally:
			frappe.local.lang = "en"
		doc.reload()
		row = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((row.action, row.target_account), (coa_switch.ACTION_MAP, "4200 - Erlöse"))

	def test_one_open_switch_per_company(self):
		make_switch()
		with self.assertRaises(frappe.ValidationError):
			make_switch()


class TestRowChecks(CoASwitchCase):
	def test_target_of_another_root_type_is_refused(self):
		doc = make_switch()
		self.row(doc, "4400").target_account = "1200"
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_unknown_target_is_refused(self):
		doc = make_switch()
		self.row(doc, "4400").target_account = "0001 - Gibt es nicht"
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_account_with_entries_cannot_be_removed(self):
		doc = make_switch()
		self.row(doc, "4400").action = "Remove"
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_account_type_change_is_a_warning(self):
		doc = make_switch()
		row = self.row(doc, ODD_ACCOUNT[0])
		row.update({"action": "Map to Target", "target_account": "4200"})
		doc.save()
		self.assertEqual(self.row(doc, ODD_ACCOUNT[0]).target_account_type, "Income Account")
		self.assertIn("Income Account", self.row(doc, ODD_ACCOUNT[0]).warning)

	def test_protected_type_is_kept(self):
		doc = make_switch()
		receivable = next(r for r in doc.accounts if r.account_type == "Receivable")
		receivable.update({"action": "Map to Target", "target_account": "1300", "gl_entries": 3})
		coa_switch.validate_rows(doc)
		self.assertIn("Receivable", receivable.warning)

	def test_keep_warns_on_number_used_in_target(self):
		doc = make_switch()
		row = self.row(doc, "4400")
		row.action = "Keep"
		doc.save()
		self.assertIn("4400", self.row(doc, "4400").warning)
		self.assertEqual(self.row(doc, "4400").target_account, "")


class TestTargetPicker(CoASwitchCase):
	def test_only_accounts_of_the_root_type(self):
		doc = make_switch()
		labels = coa_switch.get_target_account_labels(doc.name, "erlöse 19", "Income")
		self.assertIn("4400 - Erlöse 19 % USt", labels)
		self.assertFalse(coa_switch.get_target_account_labels(doc.name, "4400", "Asset"))


class TestExcel(CoASwitchCase):
	def test_export_and_import(self):
		from openpyxl import Workbook, load_workbook

		doc = make_switch()
		coa_switch.export_mapping(doc.name)
		workbook = load_workbook(io.BytesIO(frappe.response["filecontent"]))
		rows = list(workbook.active.iter_rows(values_only=True))
		header = list(rows[0])
		self.assertEqual(len(rows) - 1, len(doc.accounts))

		# the Steuerberater maps the odd account to 4200 and confirms it
		out = Workbook()
		sheet = out.active
		sheet.append(header)
		for values in rows[1:]:
			values = list(values)
			if values[header.index("Number")] == ODD_ACCOUNT[0]:
				values[header.index("Action")] = "Map to Target"
				values[header.index("Target Account")] = "4200"
				values[header.index("Confirmed")] = 1
			sheet.append(values)
		buffer = io.BytesIO()
		out.save(buffer)
		file = frappe.get_doc(
			{"doctype": "File", "file_name": "mapping.xlsx", "content": buffer.getvalue(), "is_private": 1}
		).insert()

		self.assertEqual(coa_switch.import_mapping(doc.name, file.file_url), 1)
		doc.reload()
		row = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((row.target_account, row.confirmed, row.proposal), ("4200 - Erlöse", 1, "Manual"))

	def test_export_in_german_imports_again(self):
		from openpyxl import Workbook, load_workbook

		doc = make_switch()
		frappe.local.lang = "de"
		try:
			coa_switch.export_mapping(doc.name)
			rows = list(
				load_workbook(io.BytesIO(frappe.response["filecontent"])).active.iter_rows(values_only=True)
			)
			header = list(rows[0])
			warnings = [v[header.index("Warnung")] for v in rows[1:] if v[header.index("Warnung")]]
			self.assertTrue(any(w.startswith("Kontotyp ändert sich") for w in warnings), warnings[:3])
			self.assertFalse(any(w.startswith("Account type") for w in warnings))

			# the Steuerberater writes the action as the German file shows it
			out = Workbook()
			out.active.append(header)
			for values in rows[1:]:
				values = list(values)
				if values[header.index("Nummer")] == ODD_ACCOUNT[0]:
					values[header.index("Aktion")] = frappe._(coa_switch.ACTION_MAP)
					values[header.index("Zielkonto")] = "4200"
				out.active.append(values)
			buffer = io.BytesIO()
			out.save(buffer)
			file = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "zuordnung.xlsx",
					"content": buffer.getvalue(),
					"is_private": 1,
				}
			).insert()
			coa_switch.import_mapping(doc.name, file.file_url)
		finally:
			frappe.local.lang = "en"
		doc.reload()
		row = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((row.action, row.target_account), (coa_switch.ACTION_MAP, "4200 - Erlöse"))


class TestPermissions(CoASwitchCase):
	def test_accounts_user_has_no_access(self):
		user = "test_coa_switch_user@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "CoA", "roles": [{"role": "Accounts User"}]}
			).insert()
		doc = make_switch()
		frappe.set_user(user)
		self.assertFalse(frappe.has_permission("Chart of Accounts Switch", "read", doc))
		with self.assertRaises(frappe.PermissionError):
			coa_switch.accept_step(doc.name, "bookings")


class TestDryRun(CoASwitchCase):
	"""Dry run (#89): the plan the run will execute; nothing is changed."""

	def ready_switch(self):
		doc = make_switch()
		accept_all(doc)
		self.row(doc, ODD_ACCOUNT[0]).update(
			{"action": "Map to Target", "target_account": "4200", "confirmed": 1}
		)
		doc.save()
		# unused accounts still referenced elsewhere (Company defaults, templates) cannot be removed
		for blocker in coa_switch.build_plan(doc)["blockers"]:
			row = next(r for r in doc.accounts if r.account == blocker["account"])
			self.assertEqual(row.action, "Remove", blocker)
			row.update({"action": "Keep", "confirmed": 1})
		doc.save()
		return doc

	def test_unconfirmed_accounts_with_entries_block(self):
		plan = coa_switch.build_plan(make_switch())
		blocked = {b["account"] for b in plan["blockers"]}
		self.assertIn(account("4400"), blocked)
		self.assertIn(account(ODD_ACCOUNT[0]), blocked)

	def test_unconfirmed_warning_blocks(self):
		doc = self.ready_switch()
		row = next(r for r in doc.accounts if r.warning and r.action)
		row.confirmed = 0
		doc.save()
		blocked = {b["account"] for b in coa_switch.build_plan(doc)["blockers"]}
		self.assertEqual(blocked, {row.account})

	def test_accounts_in_use_are_kept_on_request(self):
		doc = make_switch()
		accept_all(doc)
		in_use = [b["account"] for b in coa_switch.build_plan(doc)["blockers"] if b["kind"] == "in_use"]
		self.assertTrue(in_use)  # Company defaults and templates point to unused SKR04 accounts
		self.assertEqual(coa_switch.keep_accounts_in_use(doc.name), len(in_use))
		doc.reload()
		self.assertEqual({self.row_by_account(doc, a).action for a in in_use}, {"Keep"})
		kinds = {b["kind"] for b in coa_switch.build_plan(doc)["blockers"]}
		self.assertNotIn("in_use", kinds)

	def row_by_account(self, doc, name):
		return next(r for r in doc.accounts if r.account == name)

	def test_ready_mapping_has_no_blockers(self):
		before = frappe.db.count("Account", {"company": COMPANY})
		plan = coa_switch.dry_run(self.ready_switch().name)
		self.assertEqual(plan["blockers"], [])
		renumbered = {item["account"]: item for item in plan["renumber"]}
		self.assertEqual(renumbered[account("4400")]["new_docname"], f"4400 - Erlöse 19 % USt - {ABBR}")
		self.assertIn("4200", [item["number"] for item in plan["renumber"]])
		self.assertTrue(plan["create"])
		self.assertTrue(plan["groups"])
		self.assertEqual(plan["totals"]["before"], plan["totals"]["after"])
		self.assertEqual(plan["totals"]["by_account"]["4400"], -119)
		self.assertEqual(frappe.db.count("Account", {"company": COMPANY}), before)  # nothing changed
		self.assertEqual(plan["counts"]["replace"], len(plan["replace"]))

	def test_several_sources_are_merged_into_one_target(self):
		doc = self.ready_switch()
		self.row(doc, ODD_ACCOUNT[0]).target_account = "4400"
		doc.save()
		plan = coa_switch.build_plan(doc)
		self.assertIn({"account": account(ODD_ACCOUNT[0]), "number": "4400"}, plan["merge"])
		# the account that already has the number stays the main one
		self.assertIn(account("4400"), [item["account"] for item in plan["renumber"]])
		self.assertEqual(plan["totals"]["by_account"]["4400"], -169)

	def test_taken_numbers_need_temporary_numbers(self):
		"""A target number still held by an account that moves later needs a temporary number."""
		plan = {
			"renumber": [
				{"account": account("4400"), "number": "4300", "temporary": 0},
				{"account": account("4300"), "number": "4400", "temporary": 0},
				{"account": account("1800"), "number": "1810", "temporary": 0},
			],
			"merge": [],
			"remove": [],
			"replace": [],
		}
		coa_switch._mark_temporary_numbers(COMPANY, plan)
		flags = {item["account"]: item["temporary"] for item in plan["renumber"]}
		self.assertEqual(flags[account("4400")], 1)  # 4300 is held by an account that moves later
		self.assertEqual(flags[account("4300")], 1)
		self.assertEqual(flags[account("1800")], 0)  # 1810 is held by an account that stays

	def test_kept_account_with_a_needed_number_blocks(self):
		doc = self.ready_switch()
		self.row(doc, "4400").action = "Keep"
		doc.save()
		plan = coa_switch.build_plan(doc)
		self.assertIn(account("4400"), {b["account"] for b in plan["blockers"]})

	def test_account_in_use_cannot_be_removed(self):
		doc = self.ready_switch()
		frappe.db.set_value("Company", COMPANY, "write_off_account", account(UNUSED_ACCOUNT[0]))
		plan = coa_switch.build_plan(doc)
		self.assertIn(account(UNUSED_ACCOUNT[0]), {b["account"] for b in plan["blockers"]})

	def test_different_currencies_cannot_be_merged(self):
		doc = self.ready_switch()
		self.row(doc, ODD_ACCOUNT[0]).target_account = "4400"
		doc.save()
		self.row(doc, ODD_ACCOUNT[0]).account_currency = "USD"
		plan = coa_switch.build_plan(doc)
		self.assertTrue(any("currencies" in b["message"] for b in plan["blockers"]))

	def test_receivable_kept_type_in_plan(self):
		doc = self.ready_switch()
		receivable = next(
			r for r in doc.accounts if r.account_type == "Receivable" and r.action == "Map to Target"
		)
		receivable.gl_entries = 2
		plan = coa_switch.build_plan(doc)
		item = next(i for i in plan["renumber"] if i["account"] == receivable.account)
		self.assertEqual(item["account_type"], "Receivable")


STD_COMPANY = "_Test CoA Switch Std"
STD_ABBR = "_TCSS"


def std_account(account_name):
	return frappe.db.get_value("Account", {"account_name": account_name, "company": STD_COMPANY}, "name")


def setup_std_company():
	"""Small company on ERPNext's "Standard" chart with two postings; committed once.

	Switching it to SKR42 creates the whole SKR42 tree but renames only a few accounts, so the run
	stays fast enough for a unit test.
	"""
	if frappe.db.exists("Company", STD_COMPANY) and frappe.db.count("GL Entry", {"company": STD_COMPANY}):
		return
	if not frappe.db.exists("Company", STD_COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": STD_COMPANY,
				"abbr": STD_ABBR,
				"default_currency": "EUR",
				"country": "Germany",
				"create_chart_of_accounts_based_on": "Standard Template",
				"chart_of_accounts": "Standard",
			}
		).insert()
	setup_fiscal_year()
	for debit, credit, amount in (("Cash", "Sales", 119), ("Cash", "Service", 40)):
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": STD_COMPANY,
				"posting_date": today(),
				"accounts": [
					{"account": std_account(debit), "debit_in_account_currency": amount},
					{"account": std_account(credit), "credit_in_account_currency": amount},
				],
			}
		)
		je.insert()
		je.submit()
	frappe.db.commit()


class StdCompanyCase(TestCase):
	"""Small company on the Standard chart, ready to switch to SKR42."""

	@classmethod
	def setUpClass(cls):
		setup_std_company()
		drop_switches(STD_COMPANY)

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def ready_switch(self):
		doc = frappe.get_doc(
			{"doctype": "Chart of Accounts Switch", "company": STD_COMPANY, "target_chart": SKR42}
		).insert()
		by_name = {row.account_name: row for row in doc.accounts}
		# Sales and Service both become 4400 (merged), Cash becomes 1600
		by_name["Sales"].update({"action": "Map to Target", "target_account": "4400", "confirmed": 1})
		by_name["Service"].update({"action": "Map to Target", "target_account": "4400", "confirmed": 1})
		by_name["Cash"].update({"action": "Map to Target", "target_account": "1600", "confirmed": 1})
		doc.save()
		accept_all(doc)
		# unused accounts still referenced (Company defaults, templates) stay as they are
		for blocker in coa_switch.build_plan(doc)["blockers"]:
			row = next(r for r in doc.accounts if r.account == blocker["account"])
			row.update({"action": "Keep", "confirmed": 1})
		doc.save()
		self.assertEqual(coa_switch.build_plan(doc)["blockers"], [])
		return doc


class TestRun(StdCompanyCase):
	"""Run (#90): one transaction, balances unchanged, rolled back on any problem."""

	def test_switch_moves_entries_and_builds_the_target_chart(self):
		doc = self.ready_switch()
		gl_before = frappe.db.count("GL Entry", {"company": STD_COMPANY})
		log = coa_switch.execute_switch(doc)

		sales = frappe.get_doc("Account", f"4400 - Erlöse 19 % USt - {STD_ABBR}")
		self.assertEqual(sales.account_number, "4400")
		self.assertEqual(sales.root_type, "Income")
		self.assertEqual(sales.parent_account, f"Umsatzerlöse - {STD_ABBR}")
		balance = frappe.db.sql(
			"select sum(credit) - sum(debit) from `tabGL Entry` where account = %s and is_cancelled = 0",
			sales.name,
		)[0][0]
		self.assertEqual(balance, 159)  # Sales 119 + Service 40, merged
		self.assertFalse(std_account("Sales"))
		self.assertFalse(std_account("Service"))

		cash = frappe.db.get_value(
			"Account", {"company": STD_COMPANY, "account_number": "1600"}, ["name", "account_type"]
		)
		self.assertEqual(cash, (f"1600 - Kasse - {STD_ABBR}", "Cash"))
		self.assertEqual(frappe.db.count("GL Entry", {"company": STD_COMPANY}), gl_before)

		# every SKR42 account exists; the old Standard groups are gone
		targets = coa_switch.get_target_accounts(SKR42)
		numbers = set(
			frappe.get_all("Account", filters={"company": STD_COMPANY, "is_group": 0}, pluck="account_number")
		)
		self.assertTrue(set(targets) <= numbers)
		self.assertFalse(frappe.db.exists("Account", f"Income - {STD_ABBR}"))
		self.assertTrue(frappe.db.exists("Account", f"Aktiva - {STD_ABBR}"))
		self.assertEqual(frappe.get_cached_value("Company", STD_COMPANY, "chart_of_accounts"), SKR42)
		self.assertTrue(any("Balances checked" in line for line in log))

	def test_tree_is_consistent(self):
		doc = self.ready_switch()
		coa_switch.execute_switch(doc)
		broken = frappe.db.sql(
			"""select c.name from `tabAccount` c join `tabAccount` p on p.name = c.parent_account
			where c.company = %s and not (c.lft > p.lft and c.rgt < p.rgt)""",
			STD_COMPANY,
		)
		self.assertEqual(broken, ())

	def test_failed_job_rolls_back_and_marks_the_switch(self):
		doc = self.ready_switch()
		frappe.db.commit()
		original = coa_switch._check_balances
		try:
			coa_switch._check_balances = lambda *args: frappe.throw("forced difference")
			coa_switch.execute_switch_job(doc.name)
			doc.reload()
			self.assertEqual(doc.status, "Failed")
			self.assertIn("forced difference", doc.log)
			self.assertTrue(std_account("Sales"))  # nothing changed
			self.assertFalse(frappe.db.exists("Account", f"Aktiva - {STD_ABBR}"))
		finally:
			coa_switch._check_balances = original
			drop_switches(STD_COMPANY)

	def test_a_commit_during_the_run_is_refused(self):
		"""Frappe's rebuild_tree commits on its own above the write limit; the switch must not."""
		doc = self.ready_switch()
		original = coa_switch._execute_plan
		coa_switch._execute_plan = lambda *args: frappe.db.commit()
		try:
			with self.assertRaises(frappe.ValidationError):
				coa_switch.execute_switch(doc)
		finally:
			coa_switch._execute_plan = original
		self.assertFalse(frappe.local.flags.coa_switch_running)

	def test_write_limit_is_raised_only_during_the_run(self):
		doc = self.ready_switch()
		seen = []
		original = coa_switch._execute_plan
		coa_switch._execute_plan = lambda *args: seen.append(frappe.db.MAX_WRITES_PER_TRANSACTION) or []
		try:
			coa_switch.execute_switch(doc)
		finally:
			coa_switch._execute_plan = original
		self.assertGreaterEqual(seen[0], coa_switch.SWITCH_MAX_WRITES)
		self.assertLess(frappe.db.MAX_WRITES_PER_TRANSACTION, coa_switch.SWITCH_MAX_WRITES)

	def test_unused_unreferenced_accounts_are_replaced_not_renamed(self):
		doc = self.ready_switch()
		plan = coa_switch.build_plan(doc)
		renamed = {item["account"] for item in plan["renumber"]}
		self.assertIn(std_account("Cash"), renamed)
		self.assertNotIn(std_account("Cash"), plan["replace"])
		# every account that is renamed has ledger entries or is linked somewhere
		referenced = coa_switch.get_referenced_accounts(renamed)
		rows = {row.account: row for row in doc.accounts}
		self.assertTrue(all(rows[a].gl_entries or a in referenced for a in renamed))

	def test_run_needs_backup_confirmation_and_no_blockers(self):
		doc = self.ready_switch()
		with self.assertRaises(frappe.ValidationError):
			coa_switch.run_switch(doc.name, backup_confirmed=0)
		next(r for r in doc.accounts if r.account_name == "Cash").confirmed = 0
		doc.save()
		with self.assertRaises(frappe.ValidationError):
			coa_switch.run_switch(doc.name, backup_confirmed=1)


class TestShippedMapping(TestCase):
	"""SKR04 -> SKR42 mapping shipped with the app (#91)."""

	def test_mapping_fits_both_charts(self):
		import json
		import os

		from frappe.utils import get_bench_path

		mapping = coa_switch.load_shipped_mapping(SKR04, SKR42)
		self.assertGreater(len(mapping), 700)
		skr42 = coa_switch.get_target_accounts(SKR42)
		path = os.path.join(
			get_bench_path(),
			"apps/erpnext/erpnext/accounts/doctype/account/chart_of_accounts/verified/de_kontenplan_SKR04.json",
		)
		skr04 = {}

		def walk(node, root_type):
			for child in node.values():
				if isinstance(child, dict):
					rt = child.get("root_type") or root_type
					if child.get("account_number"):
						skr04[str(child["account_number"])] = rt
					walk(child, rt)

		walk(json.load(open(path, encoding="utf-8"))["tree"], None)
		for source, target in mapping.items():
			with self.subTest(source=source):
				self.assertIn(source, skr04)
				self.assertIn(target, skr42)
				self.assertEqual(skr04[source], skr42[target]["root_type"])

	def test_tax_accounts_keep_their_rate_and_side(self):
		mapping = coa_switch.load_shipped_mapping(SKR04, SKR42)
		skr42 = coa_switch.get_target_accounts(SKR42)
		self.assertEqual(skr42[mapping["1406"]]["name"], "Abziehbare Vorsteuer 19 %")
		self.assertEqual(skr42[mapping["3806"]]["name"], "Umsatzsteuer 19 %")
		# SKR04 6150 (Altersversorgung) must not land on SKR42 6150 (Versorgungskassen) by number alone
		self.assertNotEqual(mapping.get("6150"), "6150")

	def test_review_decisions(self):
		"""DATEV review of 2026-12-11 (#91): corrected pairs, dropped pairs, never many-to-one."""
		mapping = coa_switch.load_shipped_mapping(SKR04, SKR42)
		self.assertEqual(mapping["3810"], "3820")  # Umsatzsteuer nicht fällig
		self.assertEqual(mapping["3820"], "3840")  # Umsatzsteuer-Vorauszahlungen
		self.assertEqual(mapping["1248"], "1246")  # Einzel-, not Pauschalwertberichtigung
		for dropped in ("3850", "1420", "3030", "4837", "4928", "4136"):
			self.assertNotIn(dropped, mapping)
		targets = list(mapping.values())
		self.assertEqual(len(targets), len(set(targets)))

	def test_shipped_mapping_is_the_only_source_for_source_chart_accounts(self):
		targets = coa_switch.get_target_accounts(SKR42)
		proposer = coa_switch.Proposer(
			targets,
			coa_switch.load_shipped_mapping(SKR04, SKR42),
			coa_switch.get_target_accounts(SKR04).keys(),
		)
		# 4837 (betriebsfremd) was dropped: no guess by number or name, a person decides
		used = frappe._dict(
			account_number="4837",
			account_name="Sonstige Erträge betriebsfremd und regelmäßig",
			root_type="Income",
			gl_entries=3,
		)
		self.assertEqual(proposer.propose(used), ("", "", ""))
		# an account the user added (not in SKR04) still gets the generic proposals
		own = frappe._dict(
			account_number="", account_name="Erlöse 19 % USt", root_type="Income", gl_entries=3
		)
		self.assertEqual(proposer.propose(own)[2], "Similar name")

	def test_no_mapping_for_other_pairs(self):
		self.assertEqual(coa_switch.load_shipped_mapping("SKR03 mit Kontonummern", SKR42), {})


class TestAfterSteps(StdCompanyCase):
	"""Default accounts after the switch (#91)."""

	def test_defaults_on_kept_accounts_get_a_suggestion(self):
		doc = self.ready_switch()
		coa_switch.execute_switch(doc)
		rows = {row["fieldname"]: row for row in coa_switch.get_default_accounts_check(doc.name)}
		receivable = rows["default_receivable_account"]
		self.assertEqual(receivable["status"], "kept")  # "Debtors" was kept as it is
		self.assertEqual(
			receivable["suggestion"], f"1200 - Forderungen aus Lieferungen und Leistungen - {STD_ABBR}"
		)
		self.assertEqual(rows["default_cash_account"]["status"], "ok")  # Cash became 1600 - Kasse

		# a default on an account of the new chart with the wrong type gets a suggestion too
		frappe.db.set_value("Company", STD_COMPANY, "default_bank_account", f"1600 - Kasse - {STD_ABBR}")
		bank = next(
			r
			for r in coa_switch.get_default_accounts_check(doc.name)
			if r["fieldname"] == "default_bank_account"
		)
		self.assertEqual(bank["status"], "wrong_type")
		self.assertEqual(bank["suggestion"], f"1800 - Bank - {STD_ABBR}")

		self.assertGreaterEqual(
			coa_switch.apply_default_suggestions(doc.name, '["default_receivable_account"]'), 1
		)
		self.assertEqual(
			frappe.db.get_value("Company", STD_COMPANY, "default_receivable_account"),
			f"1200 - Forderungen aus Lieferungen und Leistungen - {STD_ABBR}",
		)


# ---------------------------------------------------------------------------
# Account number length (GitLab #99)
# ---------------------------------------------------------------------------

PARTY = "_Test CoA Switch Kunde"


def datev_settings(company, length=4):
	"""DATEV Settings with Personenkonten as numbers: Debitoren 10000-69999, Kreditoren 70000-99999."""
	settings = (
		frappe.get_doc("DATEV Settings", company)
		if frappe.db.exists("DATEV Settings", company)
		else frappe.new_doc("DATEV Settings")
	)
	settings.update(
		{
			"client": company,
			"client_number": "10001",
			"consultant_number": "1001",
			"account_number_length": length,
			"temporary_against_account_number": "9090".ljust(length, "0"),
			"opening_against_account_number": "9000".ljust(length, "0"),
			"personenkonto_mode": "number",
			"debtor_number_start": int("1".ljust(length + 1, "0")),
			"debtor_number_end": int("6".ljust(length + 1, "9")),
			"creditor_number_start": int("7".ljust(length + 1, "0")),
			"creditor_number_end": int("9" * (length + 1)),
		}
	)
	settings.flags.ignore_permissions = True
	settings.save()
	return settings


def customer_with_number(company, number):
	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": PARTY,
			"accounts": [{"company": company, "debtor_creditor_number": number}],
		}
	).insert()
	return customer.accounts[0]


class TestResize(TestCase):
	def test_lengthen(self):
		self.assertEqual(coa_switch_length.resize("1200", 5), "12000")
		self.assertEqual(coa_switch_length.resize("10001", 6), "100010")
		self.assertEqual(coa_switch_length.resize("10001", 7, coa_switch_length.RULE_AFTER_FIRST), "1000001")

	def test_shorten_only_with_zeros(self):
		self.assertEqual(coa_switch_length.resize("12000", 4), "1200")
		self.assertIsNone(coa_switch_length.resize("12345", 4))
		self.assertEqual(coa_switch_length.resize("100001", 5, coa_switch_length.RULE_AFTER_FIRST), "10001")
		self.assertIsNone(coa_switch_length.resize("110001", 5, coa_switch_length.RULE_AFTER_FIRST))

	def test_range_bounds_hold_every_converted_number(self):
		self.assertEqual(coa_switch_length.resize_bound(69999, 6, coa_switch_length.RULE_END, True), 699999)
		self.assertEqual(coa_switch_length.resize_bound(10000, 6, coa_switch_length.RULE_END, False), 100000)
		self.assertEqual(
			coa_switch_length.resize_bound(69999, 6, coa_switch_length.RULE_AFTER_FIRST, True), 609999
		)

	def test_converter_classifies_by_length(self):
		convert = coa_switch_length.Converter(
			frappe._dict(source_account_number_length=4, account_number_length=5, personenkonto_rule="")
		)
		self.assertEqual(convert.account("1200"), ("12000", None))
		self.assertEqual(convert.account("10001"), ("100010", None))
		self.assertIsNone(convert.account("123")[0])


class TestLengthPlan(CoASwitchCase):
	"""Dry run with a new account number length: every number, Personenkonto and range follows."""

	ready_switch = TestDryRun.ready_switch

	def setUp(self):
		super().setUp()
		datev_settings(COMPANY)
		self.party_row = customer_with_number(COMPANY, "10001")

	def longer_switch(self):
		doc = self.ready_switch()
		self.assertEqual(doc.source_account_number_length, 4)
		doc.account_number_length = 5
		doc.save()
		return doc

	def test_ranges_are_proposed_for_the_new_length(self):
		doc = self.longer_switch()
		self.assertEqual((doc.debtor_number_start, doc.debtor_number_end), (100000, 699999))
		self.assertEqual((doc.creditor_number_start, doc.creditor_number_end), (700000, 999999))
		self.assertEqual(doc.temporary_against_account_number, "90900")

	def test_every_number_gets_the_new_length(self):
		plan = coa_switch.build_plan(self.longer_switch())
		self.assertEqual(plan["blockers"], [])
		renumbered = {item["account"]: item["number"] for item in plan["renumber"]}
		self.assertEqual(renumbered[account("4400")], "44000")
		self.assertIn(account("4400"), {n["account"] for n in plan["numbers"]})
		self.assertTrue(all(len(item["number"]) in (5, 6) for item in plan["rekey"]))
		self.assertIn("44000", plan["totals"]["by_account"])
		party = next(p for p in plan["party_numbers"] if p["name"] == self.party_row.name)
		self.assertEqual((party["old"], party["new"]), ("10001", "100010"))
		self.assertEqual(plan["settings"]["account_number_length"], 5)

	def test_party_outside_the_new_range_blocks(self):
		doc = self.longer_switch()
		doc.debtor_number_start = 200000
		doc.save()
		messages = [b["message"] for b in coa_switch.build_plan(doc)["blockers"]]
		self.assertTrue(any("100010" in m for m in messages), messages)

	def test_same_length_changes_nothing(self):
		plan = coa_switch.build_plan(self.ready_switch())
		self.assertEqual((plan["rekey"], plan["numbers"], plan["settings"]), ([], [], {}))


class TestRunWithLength(StdCompanyCase):
	def test_switch_gives_accounts_personenkonten_and_settings_the_new_length(self):
		datev_settings(STD_COMPANY)
		party_row = customer_with_number(STD_COMPANY, "10001")
		doc = self.ready_switch()
		doc.account_number_length = 5
		doc.save()
		log = coa_switch.execute_switch(doc)

		self.assertTrue(frappe.db.exists("Account", f"44000 - Erlöse 19 % USt - {STD_ABBR}"))
		numbers = frappe.get_all(
			"Account",
			filters={"company": STD_COMPANY, "is_group": 0, "account_number": ("is", "set")},
			pluck="account_number",
		)
		self.assertEqual({len(n) for n in numbers}, {5})
		self.assertEqual(
			frappe.db.get_value("Party Account", party_row.name, "debtor_creditor_number"), "100010"
		)
		settings = frappe.get_doc("DATEV Settings", STD_COMPANY)
		self.assertEqual(settings.account_number_length, 5)
		self.assertEqual(settings.debtor_number_end, 699999)
		self.assertEqual(settings.temporary_against_account_number, "90900")
		self.assertTrue(any("Balances checked" in line for line in log))

	def test_length_stays_locked_outside_the_switch(self):
		settings = datev_settings(STD_COMPANY)
		settings.account_number_length = 5
		self.assertRaises(frappe.ValidationError, settings.save)
