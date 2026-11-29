import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from stage_page_catalog_memberships import build_membership_staging


def child_row(record_id="page-child:abc", source="https://example.org/catalog"):
    return {
        "record_id": record_id,
        "catalog_ids": ["catalog:a", "catalog:b"],
        "title": "Article metadata",
        "article_url": "https://example.org/catalog/articles/1",
        "record_type": "article_link_metadata",
        "rights_status": "per_record_review_required",
        "verified": False,
        "content_fetched": False,
        "source_urls": [source],
        "source_hosts": ["example.org"],
        "source_provenance": [{
            "source_url": source,
            "catalog_ids": ["catalog:a", "catalog:b"],
            "terms_url": "https://example.org/terms",
            "terms_status": "reviewed",
            "attribution_required": "yes",
            "rights_scope": "metadata_only",
        }],
        "discovered_at": "2026-11-28T00:00:00Z",
        "last_seen_at": "2026-11-28T00:00:00Z",
    }


class MembershipBridgeTests(unittest.TestCase):
    def test_child_candidates_are_staged_without_publication(self):
        out = build_membership_staging({"records": [child_row()]})
        self.assertEqual(out["source_record_count"], 1)
        self.assertEqual(out["page_child_input_count"], 1)
        self.assertEqual(out["excluded_child_records"], 0)
        self.assertEqual(out["candidate_count"], 1)
        self.assertEqual(out["membership_count"], 2)
        self.assertEqual(out["rejected_rows"], 0)
        self.assertEqual(out["candidates"][0]["candidate_id"], "page-child:abc")
        self.assertEqual(len(out["memberships"]), 2)
        self.assertEqual(out["candidates"][0]["staging_status"], "metadata_only_not_a_verified_record")
        self.assertFalse(out["production_import_allowed"])
        self.assertFalse(out["public_search_allowed"])

    def test_duplicate_child_candidates_merge_provenance_and_memberships(self):
        out = build_membership_staging({"records": [
            child_row(source="https://example.org/a"),
            child_row(source="https://example.org/b"),
        ]})
        self.assertEqual(out["page_child_input_count"], 2)
        self.assertEqual(out["excluded_child_records"], 0)
        self.assertEqual(out["candidate_count"], 1)
        self.assertEqual(out["membership_count"], 2)
        self.assertEqual(len(out["candidates"][0]["source_urls"]), 2)
        self.assertEqual(len(out["candidates"][0]["source_provenance"]), 2)

    def test_child_rows_are_excluded_even_if_legacy_fields_are_malformed(self):
        bad = child_row()
        bad["verified"] = True
        bad["article_url"] = "http://example.org/not-https"
        out = build_membership_staging({"records": [bad]})
        self.assertEqual(out["excluded_child_records"], 0)
        self.assertEqual(out["rejected_rows"], 1)
        self.assertEqual(out["candidate_count"], 0)

    def test_non_child_rows_are_rejected_not_published(self):
        bad = child_row()
        bad["record_id"] = "catalog-record:abc"
        out = build_membership_staging({"records": [bad]})
        self.assertEqual(out["page_child_input_count"], 0)
        self.assertEqual(out["excluded_child_records"], 0)
        self.assertEqual(out["rejected_rows"], 1)
        self.assertEqual(out["candidate_count"], 0)
        self.assertEqual(out["membership_count"], 0)

    def test_empty_bridge_is_valid(self):
        out = build_membership_staging({"records": []})
        self.assertEqual(out["candidate_count"], 0)
        self.assertEqual(out["membership_count"], 0)
        self.assertEqual(out["excluded_child_records"], 0)

    def test_requires_records_array(self):
        with self.assertRaises(ValueError):
            build_membership_staging({})


if __name__ == "__main__":
    unittest.main()
