# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from datev.datev.coa_switch import build_rows, get_target_accounts, validate_rows


class ChartofAccountsSwitch(Document):
	"""Switch the chart of accounts of a company with transactions (GitLab #84).

	The rows are loaded from the company's ledger accounts when the document is created; the
	logic lives in `datev.datev.coa_switch`.
	"""

	def before_insert(self):
		self.source_chart = frappe.get_cached_value("Company", self.company, "chart_of_accounts")
		get_target_accounts(self.target_chart)  # raises when the template does not exist
		build_rows(self)

	def validate(self):
		self.validate_one_open_switch()
		if self.status == "Draft":
			validate_rows(self)

	def validate_one_open_switch(self):
		other = frappe.db.get_value(
			"Chart of Accounts Switch",
			{"company": self.company, "status": "Draft", "name": ["!=", self.name or ""]},
		)
		if other:
			frappe.throw(
				_("Company {0} already has an open chart of accounts switch: {1}.").format(
					frappe.bold(self.company), frappe.bold(other)
				)
			)

	def check_editable(self):
		if self.status != "Draft":
			frappe.throw(_("This switch is {0} and can no longer be changed.").format(_(self.status)))
