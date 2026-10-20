from unittest import TestCase
from unittest.mock import patch

import frappe

from datev import install
from datev.patches.v1_0 import seed_default_mappings


BUCHUNGSSTAPEL = install.BUCHUNGSSTAPEL_REPORT


class FakeMapping(frappe._dict):
	def append(self, table, row):
		self.setdefault(table, []).append(frappe._dict(row))

	def save(self, ignore_permissions=False):
		self.saved = True


class TestDatevInstall(TestCase):
	def test_upsert_adds_only_missing_rows_and_keeps_user_rows(self):
		existing = FakeMapping(
			mapping_fields=[
				frappe._dict(report_type=BUCHUNGSSTAPEL, map_to_field="due_date", map_to_column="Fälligkeit"),
				frappe._dict(
					report_type=BUCHUNGSSTAPEL, map_to_field="remarks", map_to_column="Buchungstext"
				),
			]
		)
		with (
			patch.object(install.frappe.db, "exists", return_value=True),
			patch.object(install.frappe, "get_doc", return_value=existing),
		):
			install.upsert_mapping(
				"Sales Invoice",
				"Both",
				[
					{"map_to_field": "due_date", "map_to_column": "Fälligkeit"},
					{"map_to_field": "po_no", "map_to_column": "Beleginfo - Inhalt 5"},
				],
			)

		self.assertEqual(
			[(row.map_to_field, row.map_to_column) for row in existing.mapping_fields],
			[
				("due_date", "Fälligkeit"),
				("remarks", "Buchungstext"),
				("po_no", "Beleginfo - Inhalt 5"),
			],
		)
		self.assertTrue(existing.saved)

	def test_seed_patch_runs_the_idempotent_seeder(self):
		with patch.object(seed_default_mappings, "create_default_datev_mappings") as seeder:
			seed_default_mappings.execute()

		seeder.assert_called_once_with()
