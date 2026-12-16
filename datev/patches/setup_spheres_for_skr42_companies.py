# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""Sphären for companies already on the SKR42 chart (GitLab #83). Idempotent."""

import frappe

from datev.datev.sphere import SKR42_CHART, setup_spheres_for_company


def execute():
	for company in frappe.get_all("Company", filters={"chart_of_accounts": SKR42_CHART}, pluck="name"):
		setup_spheres_for_company(company)
