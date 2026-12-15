# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ChartofAccountsSwitchAccount(Document):
	"""One existing ledger account and the decision what happens to it; see `datev.datev.coa_switch`."""
