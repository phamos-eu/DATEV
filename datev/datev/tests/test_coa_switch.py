# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Chart of Accounts Switch (GitLab #84): mapping overview (#88)."""

import io
from unittest import TestCase

import frappe
from frappe.utils import today

from datev.datev import coa_switch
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


def make_switch(target=SKR42):
	return frappe.get_doc(
		{"doctype": "Chart of Accounts Switch", "company": COMPANY, "target_chart": target}
	).insert()


class CoASwitchCase(TestCase):
	@classmethod
	def setUpClass(cls):
		setup_company()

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
		self.assertEqual((same.action, same.proposal, same.confirmed), ("Map", "Same number", 0))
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

	def test_accept_proposals_confirms_only_proposed_rows(self):
		doc = make_switch()
		coa_switch.accept_proposals(doc.name)
		doc.reload()
		self.assertTrue(self.row(doc, "4400").confirmed)
		self.assertFalse(self.row(doc, ODD_ACCOUNT[0]).confirmed)
		self.assertEqual(coa_switch.get_summary(doc)["open"], 1)

	def test_reload_keeps_decisions(self):
		doc = make_switch()
		row = self.row(doc, ODD_ACCOUNT[0])
		row.update({"action": "Map", "target_account": "4200", "confirmed": 1, "proposal": "Manual"})
		doc.save()
		coa_switch.reload_accounts(doc.name)
		doc.reload()
		row = self.row(doc, ODD_ACCOUNT[0])
		self.assertEqual((row.target_account, row.confirmed, row.proposal), ("4200 - Erlöse", 1, "Manual"))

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
		row.update({"action": "Map", "target_account": "4200"})
		doc.save()
		self.assertEqual(self.row(doc, ODD_ACCOUNT[0]).target_account_type, "Income Account")
		self.assertIn("Income Account", self.row(doc, ODD_ACCOUNT[0]).warning)

	def test_protected_type_is_kept(self):
		doc = make_switch()
		receivable = next(r for r in doc.accounts if r.account_type == "Receivable")
		receivable.update({"action": "Map", "target_account": "1300", "gl_entries": 3})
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
				values[header.index("Action")] = "Map"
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
			coa_switch.accept_proposals(doc.name)


class TestDryRun(CoASwitchCase):
	"""Dry run (#89): the plan the run will execute; nothing is changed."""

	def ready_switch(self):
		doc = make_switch()
		coa_switch.accept_proposals(doc.name)
		doc.reload()
		self.row(doc, ODD_ACCOUNT[0]).update({"action": "Map", "target_account": "4200", "confirmed": 1})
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

	def test_several_sources_are_merged_into_one_target(self):
		doc = self.ready_switch()
		self.row(doc, ODD_ACCOUNT[0]).target_account = "4400"
		doc.save()
		plan = coa_switch.build_plan(doc)
		self.assertIn({"account": account(ODD_ACCOUNT[0]), "number": "4400"}, plan["merge"])
		# the account that already has the number stays the main one
		self.assertIn(account("4400"), [item["account"] for item in plan["renumber"]])
		self.assertEqual(plan["totals"]["by_account"]["4400"], -169)

	def test_swapped_numbers_need_temporary_numbers(self):
		doc = self.ready_switch()
		self.row(doc, "4400").target_account = "4300"
		self.row(doc, "4300").update({"action": "Map", "target_account": "4400"})
		doc.save()
		plan = coa_switch.build_plan(doc)
		temporary = {item["account"] for item in plan["renumber"] if item["temporary"]}
		self.assertTrue({account("4400"), account("4300")} & temporary)
		self.assertGreaterEqual(plan["counts"]["temporary"], 1)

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
		receivable = next(r for r in doc.accounts if r.account_type == "Receivable" and r.action == "Map")
		receivable.gl_entries = 2
		plan = coa_switch.build_plan(doc)
		item = next(i for i in plan["renumber"] if i["account"] == receivable.account)
		self.assertEqual(item["account_type"], "Receivable")
