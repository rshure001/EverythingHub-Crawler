import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
os.environ.setdefault('UTOPIA_STORAGE_API_TOKEN','unit-test-token-longer-than-32-characters')
from storage_api import disk_status,object_path,validate_name,write_replica,initialize_metadata,record_object,latest_metadata,soft_delete

class UtopiaStorageTests(unittest.TestCase):
 def test_replica_write_and_integrity(self):
  data=b"everything within reach";digest=hashlib.sha256(data).hexdigest()
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);write_replica(root,digest,data);self.assertEqual(object_path(root,digest).read_bytes(),data);write_replica(root,digest,data)
 def test_corrupt_existing_object_rejected(self):
  data=b"original";digest=hashlib.sha256(data).hexdigest()
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);p=object_path(root,digest);p.parent.mkdir(parents=True);p.write_bytes(b"corrupt")
   with self.assertRaises(RuntimeError):write_replica(root,digest,data)
 def test_path_traversal_rejected(self):
  for key in ("../escape","a//b","/root","a/./b"):
   with self.assertRaises(ValueError):validate_name("catalogs",key)
 def test_bucket_validation(self):
  validate_name("catalogs","2026/11/index.json")
  for bucket in ("../bad","A","contains spaces"):
   with self.assertRaises(ValueError):validate_name(bucket,"object")
 def test_same_filesystem_is_not_redundancy(self):
  with tempfile.TemporaryDirectory() as d:
   a,b=Path(d)/"a",Path(d)/"b"
   with patch("storage_api.ROOTS",[a,b]):s=disk_status()
   self.assertFalse(s["redundancy_ready"]);self.assertEqual(s["distinct_devices"],1)
 def test_two_distinct_physical_devices_are_required(self):
  with tempfile.TemporaryDirectory() as d:
   a,b=Path(d)/"a",Path(d)/"b"
   with patch("storage_api.ROOTS",[a,b]),patch("storage_api.physical_device_id",side_effect=["disk-a","disk-b"]),patch("storage_api.os.path.ismount",return_value=True):
    self.assertTrue(disk_status()["redundancy_ready"])
   with patch("storage_api.ROOTS",[a,b]),patch("storage_api.physical_device_id",return_value=None),patch("storage_api.os.path.ismount",return_value=True):
    self.assertFalse(disk_status()["redundancy_ready"])
   with patch("storage_api.ROOTS",[a,b]),patch("storage_api.physical_device_id",side_effect=["disk-a,disk-b","disk-b,disk-c"]),patch("storage_api.os.path.ismount",return_value=True):
    self.assertFalse(disk_status()["redundancy_ready"])
 def test_capacity_reserve(self):
  with tempfile.TemporaryDirectory() as d:
   a,b=Path(d)/"a",Path(d)/"b"
   with patch("storage_api.ROOTS",[a,b]),patch("storage_api.MIN_FREE_BYTES",10**30):self.assertFalse(disk_status()["capacity_ready"])
 def test_replicated_metadata_and_versions_without_postgres(self):
  with tempfile.TemporaryDirectory() as a,tempfile.TemporaryDirectory() as b:
   roots=[Path(a),Path(b)]
   with patch("storage_api.ROOTS",roots):
    for r in roots:initialize_metadata(r)
    h1=hashlib.sha256(b"one").hexdigest();h2=hashlib.sha256(b"two").hexdigest()
    self.assertEqual(record_object("catalogs","pages/index.json",h1,3,"application/json"),1)
    self.assertEqual(record_object("catalogs","pages/index.json",h2,3,"application/json"),2)
    self.assertEqual(latest_metadata("catalogs","pages/index.json")["sha256"],h2)
    for r in roots:
     with sqlite3.connect(r/"metadata.sqlite3") as c:self.assertEqual(c.execute("select count(*) from objects").fetchone()[0],2)
 def test_soft_delete_is_mirrored(self):
  with tempfile.TemporaryDirectory() as a,tempfile.TemporaryDirectory() as b:
   roots=[Path(a),Path(b)]
   with patch("storage_api.ROOTS",roots):
    for r in roots:initialize_metadata(r)
    h=hashlib.sha256(b"data").hexdigest();record_object("b","key",h,4,"text/plain")
    self.assertEqual(soft_delete("b","key"),1);self.assertIsNotNone(latest_metadata("b","key")["deleted_at"])
    for r in roots:
     with sqlite3.connect(r/"metadata.sqlite3") as c:self.assertIsNotNone(c.execute("select deleted_at from objects").fetchone()[0])
if __name__=="__main__":unittest.main()
