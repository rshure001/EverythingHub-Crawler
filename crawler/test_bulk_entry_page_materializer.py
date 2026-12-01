import json
import tempfile
import unittest
from pathlib import Path

from bulk_entry_page_materializer import (
    build_entry_page,
    materialize,
    stable_entry_page_id,
)
from catalog_page_analysis import preflight_entry_page_records, write_entry_page_staging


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

    def test_materializes_in_batches_and_resume_adds_no_duplicates(self):
        records = [dict(self.records[0], record_id=f"record:{i}") for i in range(5)]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first = materialize(records, self.catalogs, output, batch_size=2)
            self.assertEqual(first["records_processed"], 5)
            self.assertEqual(len(first["batch_files"]), 3)
            second = materialize(records, self.catalogs, output, batch_size=2)
            self.assertEqual(second["records_processed"], 5)
            self.assertEqual(second["batch_files"], first["batch_files"])
            lines = [
                line
                for name in second["batch_files"]
                for line in (output / name).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(lines), 5)
            self.assertEqual(len({json.loads(line)["record_id"] for line in lines}), 5)
            self.assertTrue(all(json.loads(line)["publication_status"] == "staged_not_published" for line in lines))

    def test_catalog_analyzer_wires_canonical_records_into_staged_entry_pages(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "entry-pages"
            analysis = {
                "records": self.records,
                "catalogs": [{"catalog_id": "catalog:alpha"}],
            }
            manifest = write_entry_page_staging(analysis, output, batch_size=1)
            self.assertEqual(manifest["records_total"], 1)
            self.assertEqual(manifest["records_processed"], 1)
            self.assertEqual(manifest["publication_status"], "staged_not_published")
            self.assertFalse(manifest["rights_clearance_performed"])
            page_path = output / manifest["batch_files"][0]
            page = json.loads(page_path.read_text(encoding="utf-8"))
            self.assertEqual(page["record_id"], "record:one")
            self.assertEqual(page["parent_catalog_ids"], ["catalog:alpha"])
            self.assertEqual(page["rights_status"], "publicly_accessible_not_cleared_for_redistribution")

    def test_preflight_excludes_unassigned_and_unprovenanced_records(self):
        records = [
            self.records[0],
            dict(self.records[0], record_id="record:unassigned", catalog_ids=[]),
            dict(self.records[0], record_id="record:no-provenance", source_urls=[]),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "staging"
            manifest = write_entry_page_staging(
                {"records": records, "catalogs": self.catalogs},
                output,
                batch_size=10,
            )
            self.assertEqual(manifest["canonical_records_total"], 3)
            self.assertEqual(manifest["eligible_records"], 1)
            self.assertEqual(manifest["records_processed"], 1)
            self.assertEqual(manifest["unassigned_records_excluded"], 1)
            self.assertEqual(manifest["records_missing_provenance_excluded"], 1)
            self.assertEqual(manifest["records_excluded_total"], 2)

    def test_preflight_only_reports_eligibility_without_creating_output(self):
        records = [
            self.records[0],
            dict(self.records[0], record_id="record:unassigned", catalog_ids=[]),
            dict(self.records[0], record_id="record:no-provenance", source_urls=[]),
        ]
        eligible, summary = preflight_entry_page_records({
            "records": records,
            "catalogs": self.catalogs,
        })
        self.assertEqual(len(eligible), 1)
        self.assertEqual(summary["canonical_records_total"], 3)
        self.assertEqual(summary["eligible_records"], 1)
        self.assertEqual(summary["records_excluded_total"], 2)
        self.assertFalse(summary["writes_performed"])

    def test_preflight_rejects_bad_catalog_reference_before_writing_any_batch(self):
        invalid = dict(self.records[0], record_id="record:broken-catalog", catalog_ids=["catalog:missing"])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "staging"
            with self.assertRaisesRegex(ValueError, "missing catalogs"):
                write_entry_page_staging(
                    {"records": [self.records[0], invalid], "catalogs": self.catalogs},
                    output,
                    batch_size=1,
                )
            self.assertFalse(output.exists())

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
            with self.assertRaisesRegex(ValueError, "input changed"):
                materialize(changed, self.catalogs, output)

    def test_rejects_changed_batch_size_on_resume(self):
        records = [dict(self.records[0], record_id=f"record:{i}") for i in range(3)]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            materialize(records, self.catalogs, output, batch_size=2)
            with self.assertRaisesRegex(ValueError, "batch size changed"):
                materialize(records, self.catalogs, output, batch_size=3)


if __name__ == "__main__":
    unittest.main()
