# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

from datev.install import create_missing_default_datev_mappings


def execute():
	"""Create default DATEV Mapping records that are missing on sites installed earlier.

	Existing mappings are left exactly as they are, including rows a user removed on
	purpose, so the patch is safe to run again. When a later version adds a new default
	mapping, re-trigger it by appending a dated comment to its line in patches.txt, for
	example `datev.patches.v1_0.seed_default_mappings #2026-11-01`.
	"""
	create_missing_default_datev_mappings()
