import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql://unused:unused@localhost/unused")
os.environ.setdefault("UTOPIA_STORAGE_API_TOKEN", "test-token")

from storage_api import disk_status, object_path, validate_name, write_replica


class UtopiaStorageTests(unittest.TestCase):
    def test_content_addressed_replica_is_written_and_verified(self):
        payload = b"everything within reach"
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_replica(root, digest, payload)
            target = object_path(root, digest)
            self.assertEqual(target.read_bytes(), payload)
            write_replica(root, digest, payload)
            self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), digest)

    def test_corrupt_existing_object_is_rejected(self):
        payload = b"original"
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = object_path(root, digest)
            target.parent.mkdir(parents=True)
            target.write_bytes(b"corrupt")
            with self.assertRaises(RuntimeError):
                write_replica(root, digest, payload)

    def test_path_traversal_is_rejected(self):
        for key in ("../escape", "a//b", "/root", "a/./b"):
            with self.assertRaises(ValueError):
                validate_name("catalogs", key)

    def test_bucket_validation(self):
        validate_name("catalogs", "2026/11/index.json")
        for bucket in ("../bad", "A", "contains spaces"):
            with self.assertRaises(ValueError):
                validate_name(bucket, "object")

    def test_same_filesystem_is_not_redundancy(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Path(directory) / "a", Path(directory) / "b"
            with patch("storage_api.ROOTS", [a, b]):
                status = disk_status()
            self.assertFalse(status["redundancy_ready"])
            self.assertEqual(status["distinct_devices"], 1)
            self.assertEqual(len(status["disks"]), 2)
            self.assertTrue(all(item["total_bytes"] > 0 for item in status["disks"]))

    def test_capacity_reserve_blocks_writes_when_disk_is_nearly_full(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Path(directory) / "a", Path(directory) / "b"
            fake_stats = [SimpleNamespace(st_dev=101), SimpleNamespace(st_dev=202)]
            with patch("storage_api.ROOTS", [a, b]), patch("storage_api.MIN_FREE_BYTES", 10**30), patch("storage_api.os.stat", side_effect=fake_stats):
                status = disk_status()
            self.assertFalse(status["capacity_ready"])
            self.assertTrue(status["redundancy_ready"])


if __name__ == "__main__":
    unittest.main()
