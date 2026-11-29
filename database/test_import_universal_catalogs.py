import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_universal_catalogs as importer


class UniversalCatalogImporterTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "catalogs": [{
                "catalog_id": "catalog:one", "source_id": "one", "title": "One",
                "catalog_type": "open_data", "source_url": "https://example.org/api",
                "record_count": 1,
            }],
            "records": [{
                "record_id": "record:one", "catalog_id": "catalog:one",
                "record_type": "dataset", "title": "Dataset One",
                "source_key": "dataset-one", "source_url": "https://example.org/dataset/one",
                "attributes": {"formats": ["CSV"], "public_search_allowed": True},
            }],
        }

    def test_imports_only_eh_quad(self):
        self.assertEqual(importer.target_schema("eh_quad"), "eh_quad")
        with self.assertRaises(ValueError):
            importer.target_schema("public")
        self.assertIn("eh_quad.eh_catalogs", importer.catalog_upsert_sql())
        self.assertIn("eh_quad.eh_catalog_records", importer.record_upsert_sql())
        self.assertIn("eh_quad.eh_catalog_relationships", importer.relationship_upsert_sql())

    def test_builds_catalog_and_record_rows(self):
        catalogs = importer.build_catalog_rows(self.payload)
        records = importer.build_record_rows(self.payload)
        self.assertEqual(len(catalogs), 1)
        self.assertEqual(catalogs[0][0], "catalog:one")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][0], "record:one")
        self.assertIn('"formats": ["CSV"]', records[0][10])

    def test_rejects_non_https_and_embedded_credentials(self):
        bad = {"catalogs": [{
            "catalog_id": "x", "source_id": "x", "title": "X",
            "catalog_type": "open_data", "source_url": "http://example.org/api",
        }], "records": []}
        with self.assertRaises(ValueError):
            importer.build_catalog_rows(bad)
        bad_record = {"catalogs": [], "records": [{
            "record_id": "r", "catalog_id": "c", "record_type": "dataset",
            "title": "R", "source_key": "r",
            "source_url": "https://user:pass@example.org/r",
        }]}
        with self.assertRaises(ValueError):
            importer.build_record_rows(bad_record)

    def test_rejects_missing_required_fields_and_non_object_attributes(self):
        with self.assertRaises(ValueError):
            importer.build_catalog_rows({"catalogs": [{"catalog_id": "x"}]})
        bad = {"records": [{
            "record_id": "r", "catalog_id": "c", "record_type": "dataset",
            "title": "R", "source_key": "r",
            "source_url": "https://example.org/r", "attributes": ["bad"],
        }]}
        with self.assertRaises(ValueError):
            importer.build_record_rows(bad)


    def test_skips_records_without_explicit_source_rights_approval(self):
        restricted = {
            "catalogs": [{
                "catalog_id": "catalog:restricted", "source_id": "restricted", "title": "Restricted",
                "catalog_type": "library_archive", "source_url": "https://example.org/api",
                "record_count": 1,
            }],
            "records": [{
                "record_id": "record:restricted", "catalog_id": "catalog:restricted",
                "record_type": "document", "title": "Restricted work",
                "source_key": "work-1", "source_url": "https://example.org/work/1",
                "attributes": {"public_search_allowed": False},
            }],
        }
        self.assertEqual(importer.build_record_rows(restricted), [])
        self.assertEqual(importer.build_catalog_rows(restricted)[0][11], 0)


    def test_builds_deduplicated_parent_child_relationships(self):
        payload = {"catalogs": [
            {"catalog_id": "root", "source_id": "root", "title": "Root",
             "catalog_type": "open_data", "source_url": "https://example.org/root"},
            {"catalog_id": "child", "source_id": "child", "title": "Child",
             "catalog_type": "open_data", "source_url": "https://example.org/child",
             "parent_catalog_id": "root", "subcategory_kind": "organization",
             "subcategory_value": "Agency"},
            {"catalog_id": "child", "source_id": "child", "title": "Child",
             "catalog_type": "open_data", "source_url": "https://example.org/child",
             "parent_catalog_id": "root", "subcategory_kind": "organization",
             "subcategory_value": "Agency"},
        ]}
        self.assertEqual(
            importer.build_relationship_rows(payload),
            [("root", "child", "organization", "Agency")],
        )

    def test_builds_deduplicated_record_catalog_memberships(self):
        payload = {
            "catalogs": [
                {"catalog_id": "root"},
                {"catalog_id": "sub"},
            ],
            "records": [{
                "record_id": "record:multi", "catalog_id": "root",
                "catalog_ids": ["root", "sub", "sub"],
                "attributes": {"public_search_allowed": True},
            }],
        }
        self.assertEqual(
            importer.build_membership_rows(payload),
            [("record:multi", "root"), ("record:multi", "sub")],
        )
        self.assertIn("eh_quad.eh_catalog_record_memberships", importer.membership_upsert_sql())

    def test_skips_restricted_record_memberships_and_rejects_orphan_catalogs(self):
        restricted = {"catalogs": [{"catalog_id": "root"}], "records": [{
            "record_id": "record:no", "catalog_id": "root",
            "attributes": {"public_search_allowed": False},
        }]}
        self.assertEqual(importer.build_membership_rows(restricted), [])
        orphan = {"catalogs": [{"catalog_id": "root"}], "records": [{
            "record_id": "record:orphan", "catalog_ids": ["missing"],
            "attributes": {"public_search_allowed": True},
        }]}
        with self.assertRaises(ValueError):
            importer.build_membership_rows(orphan)

    def test_rejects_orphan_and_self_parent_relationships(self):
        orphan = {"catalogs": [{
            "catalog_id": "child", "parent_catalog_id": "missing",
            "subcategory_kind": "tag", "subcategory_value": "science",
        }]}
        with self.assertRaises(ValueError):
            importer.build_relationship_rows(orphan)
        self_parent = {"catalogs": [{
            "catalog_id": "same", "parent_catalog_id": "same",
            "subcategory_kind": "tag", "subcategory_value": "science",
        }]}
        with self.assertRaises(ValueError):
            importer.build_relationship_rows(self_parent)


class UniversalCatalogImporterPostgresTests(unittest.TestCase):
    """Optional real-PostgreSQL bridge test; CI supplies an isolated DATABASE_URL."""

    def test_parent_child_rows_round_trip_and_deduplicate(self):
        import os
        if not os.environ.get("DATABASE_URL"):
            self.skipTest("DATABASE_URL not configured; unit-only environment")
        try:
            import psycopg
        except ImportError:
            self.skipTest("psycopg is not installed")

        import uuid
        suffix = uuid.uuid4().hex
        parent_id = f"ci-parent:{suffix}"
        child_id = f"ci-child:{suffix}"
        payload = {"catalogs": [
            {"catalog_id": parent_id, "source_id": parent_id, "title": "CI parent",
             "catalog_type": "test", "source_url": "https://example.org/parent"},
            {"catalog_id": child_id, "source_id": child_id, "title": "CI child",
             "catalog_type": "test", "source_url": "https://example.org/child",
             "parent_catalog_id": parent_id, "subcategory_kind": "organization",
             "subcategory_value": "CI fixture"},
        ], "records": [{
            "record_id": f"ci-record:{suffix}", "catalog_id": parent_id,
            "catalog_ids": [parent_id, child_id], "record_type": "dataset",
            "title": "CI record", "source_key": f"ci-key:{suffix}",
            "source_url": "https://example.org/record",
            "attributes": {"public_search_allowed": True},
        }]}

        with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
            try:
                with connection.cursor() as cursor:
                    cursor.executemany(importer.catalog_upsert_sql(), importer.build_catalog_rows(payload))
                    relationship_rows = importer.build_relationship_rows(payload)
                    cursor.executemany(importer.relationship_upsert_sql(), relationship_rows)
                    cursor.executemany(importer.relationship_upsert_sql(), relationship_rows)
                    cursor.executemany(importer.record_upsert_sql(), importer.build_record_rows(payload))
                    membership_rows = importer.build_membership_rows(payload)
                    cursor.executemany(importer.membership_upsert_sql(), membership_rows)
                    cursor.executemany(importer.membership_upsert_sql(), membership_rows)
                    cursor.execute(
                        "select count(*) from eh_quad.eh_catalog_relationships "
                        "where parent_catalog_id=%s and child_catalog_id=%s",
                        (parent_id, child_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 1)
                    cursor.execute(
                        "select count(*) from eh_quad.eh_catalog_record_memberships "
                        "where record_id=%s",
                        (f"ci-record:{suffix}",),
                    )
                    self.assertEqual(cursor.fetchone()[0], 2)
            finally:
                connection.rollback()


if __name__ == "__main__":
    unittest.main()
