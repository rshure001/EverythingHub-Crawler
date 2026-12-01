import json
import tempfile
import unittest
from pathlib import Path

from bulk_entry_page_materializer import (
    build_entry_page,
    materialize,
    stable_entry_page_id,
)


class BulkEntryPageMaterializerTests(unittest.TestCase):
    def setUp(self):
        self.catalogs = [{"catalog_id": "catalog:alpha"}]
        self.records = [{
            "record_id": "record:one",
            "title": "Example record",
            "description": "A sourced candidate",
            "record_type": "product",
            "catalog_ids": ["catalog:alpha"],
            "source_urls": ["https://example.org/items/one"],
            "source_page_ids": ["page:one"],
            "source_terms_status": "not_reviewed",
            "rights_status": "publicly_accessible_not_cleared_for_redistribution",
            "record_level_clearance": "not_reviewed",
        }]

    def test_stable_identity_and_rights_are_not_promoted(self):
        first = stable_entry_page_id("record:one")
        self.assertEqual(first, stable_entry_page_id("record:one"))
        page = build_entry_page(self.records[0], {"catalog:alpha"})
        self.assertEqual(page["entry_page_id"], first)
        self.assertEqual(page["parent_catalog_ids"], ["catalog:alpha"])
        self.assertEqual(page["publication_status"], "staged_not_published")
        self.assertEqual(page["source_terms_status"], "not_reviewed")
        self.assertFalse(page["commercial_eligible"])

    def test_materializes_in_batches_and_resumes_idempotently(self):
        records = [dict(self.records[0], record_id=f"record:{i}") for i in range(5)]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first = materialize(records, self.catalogs, output, batch_size=2)
            self.assertEqual(first["records_processed"], 5)
            self.assertEqual(first["records_written_this_run"], 5)
            second = materialize(records, self.catalogs, output, batch_size=2)
            self.assertEqual(second["records_processed"], 5)
            self.assertEqual(second["records_written_this_run"], 0)
            lines = (output / "entry-pages.ndjson").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 5)
            self.assertTrue(all(json.loads(line)["publication_status"] == "staged_not_published" for line in lines))

    def test_rejects_missing_catalog_reference(self):
        with self.assertRaisesRegex(ValueError, "missing catalogs"):
            build_entry_page(self.records[0], set())

    def test_rejects_missing_source_provenance(self):
        record = dict(self.records[0], source_urls=[])
        with self.assertRaisesRegex(ValueError, "source provenance"):
            build_entry_page(record, {"catalog:alpha"})

    def test_rejects_changed_input_for_existing_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            materialize(self.records, self.catalogs, output)
            changed = [dict(self.records[0], title="Changed")]
            # The source digest intentionally tracks record identity and provenance,
            # not presentation text; title edits remain compatible with same IDs.
            materialize(changed, self.catalogs, output)
            changed[0]["source_urls"] = ["https://example.org/other"]
            with self.assertRaisesRegex(ValueError, "input changed"):
                materialize(changed, self.catalogs, output)


if __name__ == "__main__":
    unittest.main()
