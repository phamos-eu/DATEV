# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Charts of accounts shipped with the datev app.

ERPNext reads chart templates only from its own ``chart_of_accounts/verified`` folder and has no
hook for charts from other apps. The JSON files in this folder (same format as ERPNext's
``de_kontenplan_SKR04.json``) are added in two places:

- ``get_charts_for_country`` and ``get_chart`` replace ERPNext's whitelisted methods through the
  ``override_whitelisted_methods`` hook, so the setup wizard and the Company form list the charts.
- ``install_chart_loader`` is run from the Company ``validate`` hook. It points ERPNext's module-level
  ``get_chart`` at ours, because ``Company.on_update`` calls it directly when it creates the accounts
  and syncs the financial report templates. Without this, an unknown chart name breaks company creation.
"""

import json
import os

import frappe
from erpnext.accounts.doctype.account.chart_of_accounts import chart_of_accounts as erpnext_charts


CHARTS_PATH = os.path.dirname(os.path.abspath(__file__))
STANDARD_CHARTS = ("Standard", "Standard with Numbers")

_erpnext_get_chart = erpnext_charts.get_chart
_erpnext_get_charts_for_country = erpnext_charts.get_charts_for_country


def get_app_charts():
	"""Return ``{chart name: country code}`` for the chart files in this folder."""
	charts = {}
	for fname in sorted(os.listdir(CHARTS_PATH)):
		if fname.endswith(".json"):
			with open(os.path.join(CHARTS_PATH, fname), encoding="utf-8") as f:
				content = json.load(f)
			charts[content["name"]] = content.get("country_code")
	return charts


def load_app_chart(chart_template):
	"""Return the account tree of the chart file named ``chart_template``, or None."""
	for fname in sorted(os.listdir(CHARTS_PATH)):
		if fname.endswith(".json"):
			with open(os.path.join(CHARTS_PATH, fname), encoding="utf-8") as f:
				content = json.load(f)
			if content.get("name") == chart_template:
				return content["tree"]
	return None


@frappe.whitelist()
def get_charts_for_country(country, with_standard=False):
	"""ERPNext's chart list for ``country``, plus the charts of this app for the same country code."""
	charts = _erpnext_get_charts_for_country(country, with_standard)
	country_code = frappe.get_cached_value("Country", country, "code")
	own = [name for name, code in get_app_charts().items() if code == country_code and name not in charts]
	if not own:
		return charts
	# keep the Standard entries at the end, as ERPNext lists them
	standard = [c for c in charts if c in STANDARD_CHARTS]
	return [c for c in charts if c not in STANDARD_CHARTS] + own + standard


@frappe.whitelist()
def get_chart(chart_template, existing_company=None):
	"""ERPNext's ``get_chart``, falling back to the chart files of this app."""
	chart = _erpnext_get_chart(chart_template, existing_company)
	if not chart and chart_template and not existing_company:
		chart = load_app_chart(chart_template)
	return chart


def install_chart_loader(doc=None, method=None):
	"""Make ERPNext's server-side ``get_chart`` find the charts of this app (idempotent)."""
	if erpnext_charts.get_chart is not get_chart:
		erpnext_charts.get_chart = get_chart
