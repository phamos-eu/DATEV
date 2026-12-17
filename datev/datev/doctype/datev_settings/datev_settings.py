# Copyright (c) 2023, phamos GmbH and contributors
# For license information, please see license.txt

import frappe
from frappe import _, throw
from frappe.model.document import Document
from frappe.utils import cint

from datev.datev.account import has_automatic_accounts, msgprint_net_amount_basis_warning
from datev.datev.duo import validate_belege_settings
from datev.datev.kost import validate_kost_settings
from datev.datev.master_data import is_party_tax_id_field
from datev.datev.party_account import validate_personenkonto_settings
from datev.datev.sphere import default_kost1_for_new_settings


class DATEVSettings(Document):
	@property
	def personenkonto_length(self):
		"""DATEV gives a Personenkonto one digit more than a Sachkonto (GitLab #95)."""
		return cint(self.account_number_length) + 1

	def before_insert(self):
		default_kost1_for_new_settings(self)

	def onload(self):
		self.set_onload("has_gl_entries", company_has_gl_entries(self.client))

	def validate(self):
		self.validate_account_number_length_change()

		if (
			self.temporary_against_account_number
			and len(self.temporary_against_account_number) != self.account_number_length
		):
			throw(
				_("Temporary Against Account Number must be {0} digits long").format(
					self.account_number_length
				)
			)

		# Hidden and unused when opening entries are left out (GitLab #114)
		if (
			self.opening_entries != "leave_out"
			and self.opening_against_account_number
			and len(self.opening_against_account_number) != self.account_number_length
		):
			throw(
				_("Opening Against Account Number must be {0} digits long").format(self.account_number_length)
			)

		if self.invoice_amount_basis not in {
			"net",
			"gross",
			None,
			"",
		}:
			throw(_("Amount Basis must be Net or Gross."))

		if self.payment_line_mode not in {"per_invoice", "per_payment", None, ""}:
			throw(_("Lines per Payment must be per_invoice or per_payment."))

		if self.payment_belegfeld_1 not in {"payment_entry", "invoice", None, ""}:
			throw(_("Belegfeld 1 on Payment Lines must be payment_entry or invoice."))

		if self.credit_note_belegfeld_1 not in {"credit_note", "original_invoice", None, ""}:
			throw(_("Belegfeld 1 on Credit Notes must be credit_note or original_invoice."))

		for fieldname in ("steuernummer_field", "ust_idnr_field"):
			value = self.get(fieldname)
			if value and not is_party_tax_id_field(value):
				throw(
					_("{0}: {1} must be a Data field on both Customer and Supplier.").format(
						_(self.meta.get_label(fieldname)), value
					)
				)

		validate_personenkonto_settings(self)
		validate_belege_settings(self)
		validate_kost_settings(self)

		if self.invoice_amount_basis != "gross" and has_automatic_accounts(self.client):
			msgprint_net_amount_basis_warning()

	def validate_account_number_length_change(self):
		"""
		Keep the Account Number Length once the company has bookings (GitLab #95).

		Changing it alone renumbers nothing: existing Personenkonten would no longer
		be longer than a Sachkonto, and the export would treat them as Sachkonten.
		The length may only change together with the accounts.
		"""
		before = self.get_doc_before_save()
		if not before or cint(before.account_number_length) == cint(self.account_number_length):
			return
		# the Chart of Accounts Switch changes the length together with every account and
		# Personenkonto, in the same transaction (GitLab #99); the flag is only set by its run
		if frappe.local.flags.coa_switch_running:
			return
		if company_has_gl_entries(self.client):
			throw(
				_(
					"{0} already has bookings, so the Account Number Length stays {1}. Changing it "
					"alone would renumber no account, and the export would mix up Sachkonten and "
					"Personenkonten. The length can only change together with the accounts."
				).format(frappe.bold(self.client), before.account_number_length),
				title=_("Account Number Length locked"),
			)


def company_has_gl_entries(company):
	return bool(company and frappe.db.exists("GL Entry", {"company": company}))
