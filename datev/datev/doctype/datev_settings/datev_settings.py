# Copyright (c) 2023, phamos GmbH and contributors
# For license information, please see license.txt

import re

from frappe import _, throw
from frappe.model.document import Document


# DATEV header fields 11 and 12 (DATEV-Format, header version 700)
CONSULTANT_NUMBER_PATTERN = re.compile(r"\d{4,7}")
CLIENT_NUMBER_PATTERN = re.compile(r"\d{1,5}")


class DATEVSettings(Document):
	def validate(self):
		# Stored without spaces: the header writes these values as they are (fields 11 and 12)
		self.consultant_number = str(self.consultant_number or "").strip()
		self.client_number = str(self.client_number or "").strip()

		if self.consultant_number and not CONSULTANT_NUMBER_PATTERN.fullmatch(self.consultant_number):
			throw(_("Consultant ID (Beraternummer) must have 4 to 7 digits."))

		if self.client_number and not CLIENT_NUMBER_PATTERN.fullmatch(self.client_number):
			throw(_("Client ID (Mandantennummer) must have 1 to 5 digits."))

		if (
			self.temporary_against_account_number
			and len(self.temporary_against_account_number) != self.account_number_length
		):
			throw(
				_("Temporary Against Account Number must be {0} digits long").format(
					self.account_number_length
				)
			)

		if (
			self.opening_against_account_number
			and len(self.opening_against_account_number) != self.account_number_length
		):
			throw(
				_("Opening Against Account Number must be {0} digits long").format(self.account_number_length)
			)

		if self.invoice_amount_basis not in {"net", "gross", None, ""}:
			throw(_("Amount Basis must be Net or Gross."))

		if self.get("payment_line_mode") not in {"per_invoice", "per_payment", None, ""}:
			throw(_("Lines per Payment must be per_invoice or per_payment."))

		if self.get("payment_belegfeld_1") not in {"payment_entry", "invoice", None, ""}:
			throw(_("Belegfeld 1 on Payment Lines must be payment_entry or invoice."))
