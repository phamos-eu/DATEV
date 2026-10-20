# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

from datev.install import create_default_datev_mappings


def execute():
	"""Create or complete the default DATEV Mapping records on sites installed earlier.

	`create_default_datev_mappings` only adds missing rows and never deletes rows a user
	changed, so this patch is safe to re-run. When a later version adds a default mapping,
	re-trigger it by appending a dated comment to its line in patches.txt, for example
	`datev.patches.v1_0.seed_default_mappings #2026-11-01`.
	"""
	create_default_datev_mappings()
