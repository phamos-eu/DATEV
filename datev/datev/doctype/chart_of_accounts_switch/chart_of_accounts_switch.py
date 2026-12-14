# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from datev.datev.coa_switch import (
	EDITABLE_STATUSES,
	OPEN_STATUSES,
	build_rows,
	get_target_accounts,
	translated_warnings,
	validate_rows,
)
from datev.datev.coa_switch_length import set_defaults, validate_length


class ChartofAccountsSwitch(Document):
	"""Switch the chart of accounts of a company with transactions (GitLab #84).

	The rows are loaded from the company's ledger accounts when the document is created; the
	logic lives in `datev.datev.coa_switch`.
	"""

	def before_insert(self):
		self.source_chart = frappe.get_cached_value("Company", self.company, "chart_of_accounts")
		get_target_accounts(self.target_chart)  # raises when the template does not exist
		build_rows(self)

	def onload(self):
		# switches made before GitLab #99 get the current account number length shown
		if self.status in EDITABLE_STATUSES:
			set_defaults(self)
		# warnings are stored in English (GitLab #94); the form shows them in the reader's language
		self.set_onload("warnings", translated_warnings(self))

	def validate(self):
		self.validate_one_open_switch()
		if self.status in EDITABLE_STATUSES:
			validate_rows(self)
			validate_length(self)

	def validate_one_open_switch(self):
		other = frappe.db.get_value(
			"Chart of Accounts Switch",
			{"company": self.company, "status": ["in", OPEN_STATUSES], "name": ["!=", self.name or ""]},
		)
		if other:
			frappe.throw(
				_("Company {0} already has an open chart of accounts switch: {1}.").format(
					frappe.bold(self.company), frappe.bold(other)
				)
			)

	def check_editable(self):
		if self.status not in EDITABLE_STATUSES:
			frappe.throw(_("This switch is {0} and can no longer be changed.").format(_(self.status)))
