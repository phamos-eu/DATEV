from unittest import TestCase
from unittest.mock import patch

import frappe

from datev.datev.report.datev.datev import (
	AMOUNT_BASIS_GROSS,
	AMOUNT_BASIS_NET,
	UMSATZ_DECIMAL_COMMA,
	get_datev_export_filter_values,
)


def get_filter_values(settings):
	with patch(
		"datev.datev.report.datev.datev.frappe.get_cached_doc",
		return_value=frappe._dict(settings),
	):
		return get_datev_export_filter_values("_Test GmbH")


class TestDATEVSettings(TestCase):
	def test_filter_values_from_settings_doc(self):
		filter_values = get_filter_values(
			{
				"temporary_against_account_number": "9090",
				"opening_against_account_number": "9000",
				"invoice_amount_basis": AMOUNT_BASIS_NET,
			}
		)

		self.assertEqual(filter_values["invoice_amount_basis"], AMOUNT_BASIS_NET)
		self.assertEqual(filter_values["against_account"], "9090")
		self.assertEqual(filter_values["opening_account"], "9000")
		self.assertEqual(filter_values["umsatz_decimal_separator"], UMSATZ_DECIMAL_COMMA)
		self.assertNotIn("buchungsstapel_export_mode", filter_values)

	def test_gross_amount_basis_is_passed_through(self):
		filter_values = get_filter_values(
			{
				"temporary_against_account_number": "9090",
				"opening_against_account_number": "",
				"invoice_amount_basis": AMOUNT_BASIS_GROSS,
			}
		)

		self.assertEqual(filter_values["invoice_amount_basis"], AMOUNT_BASIS_GROSS)
		# Without an opening account the temporary account is used for opening entries too
		self.assertEqual(filter_values["opening_account"], "9090")

	def test_blank_amount_basis_defaults_to_net(self):
		filter_values = get_filter_values({"temporary_against_account_number": "9090"})

		self.assertEqual(filter_values["invoice_amount_basis"], AMOUNT_BASIS_NET)

	def test_umsatz_decimal_separator_is_always_comma(self):
		filter_values = get_filter_values(
			{
				"temporary_against_account_number": "9090",
				"opening_against_account_number": "9000",
				"invoice_amount_basis": AMOUNT_BASIS_NET,
				"umsatz_decimal_separator": ".",
			}
		)

		self.assertEqual(filter_values["umsatz_decimal_separator"], UMSATZ_DECIMAL_COMMA)
