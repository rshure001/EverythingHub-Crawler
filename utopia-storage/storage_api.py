#!/usr/bin/env python3
"""Utopia content-addressed, two-disk object store for Everything Hub."""
import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psycopg

DATABASE_URL = os.environ["DATABASE_URL"]
API_TOKEN = os.environ["UTOPIA_STORAGE_API_TOKEN"].encode()
ROOTS = [Path(p).resolve() for p in os.environ.get("UTOPIA_STORAGE_ROOTS", "/data/disk-a,/data/disk-b").split(",") if p]
MAX_BYTES = int(os.environ.get("UTOPIA_MAX_OBJECT_BYTES", str(100 * 1024 * 1024)))
MIN_FREE_BYTES = int(os.environ.get("UTOPIA_MIN_FREE_BYTES", str(1024 * 1024 * 1024)))
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")


def disk_status():
    devices = {}
    disks = []
    for root in ROOTS:
        root.mkdir(parents=True, exist_ok=True)
        stat = os.stat(root)
        usage = shutil.disk_usage(root)
        devices[str(root)] = stat.st_dev
        disks.append({
            "path": str(root),
            "device_id": stat.st_dev,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "capacity_ready": usage.free >= MIN_FREE_BYTES,
        })
    distinct = len(set(devices.values()))
    independent = len(ROOTS) >= 2 and distinct == len(ROOTS)
    capacity_ready = bool(disks) and all(disk["capacity_ready"] for disk in disks)
    return {
        "configured_disks": len(ROOTS),
        "distinct_devices": distinct,
        "redundancy_ready": independent,
        "capacity_ready": capacity_ready,
        "minimum_free_bytes": MIN_FREE_BYTES,
        "disks": disks,
    }


def object_path(root, digest):
    return root / digest[:2] / digest[2:4] / digest


def write_replica(root, digest, payload):
    target = object_path(root, digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise RuntimeError("Existing content-addressed object failed integrity check")
        return
    fd, temp_name = tempfile.mkstemp(prefix=".utopia-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
        dir_fd = os.open(str(target.parent), os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def validate_name(bucket, key):
    if not BUCKET_RE.fullmatch(bucket):
        raise ValueError("Invalid bucket name")
    parts = key.split("/")
    if not key or len(key) > 1024 or any(p in ("", ".", "..") for p in parts):
        raise ValueError("Invalid object key")
    if any("\\" in p or "\x00" in p for p in parts):
        raise ValueError("Invalid object key")


def record_object(bucket, key, digest, size, content_type, roots):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (bucket + "/" + key,))
            cur.execute("SELECT COALESCE(MAX(version),0)+1 FROM utopia_storage.objects WHERE bucket=%s AND object_key=%s", (bucket, key))
            version = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO utopia_storage.objects
                  (bucket, object_key, version, sha256, byte_size, content_type, replica_roots)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                RETURNING version
            """, (bucket, key, version, digest, size, content_type, [str(p) for p in roots]))
            cur.execute("""
                INSERT INTO utopia_storage.events(bucket, object_key, version, action, sha256)
                VALUES (%s,%s,%s,'PUT',%s)
            """, (bucket, key, version, digest))
            return version


class Handler(BaseHTTPRequestHandler):
    server_version = "UtopiaStorage/1.0"

    def send_json(self, status, value):
        body = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + API_TOKEN.decode()
        return hmac.compare_digest(supplied, expected)

    def parse_object_path(self):
        raw = urlsplit(self.path).path
        if not raw.startswith("/v1/objects/"):
            raise ValueError("Unknown endpoint")
        parts = [unquote(x) for x in raw[len("/v1/objects/"):].split("/")]
        if len(parts) < 2:
            raise ValueError("Bucket and object key are required")
        bucket, key = parts[0], "/".join(parts[1:])
        validate_name(bucket, key)
        return bucket, key

    def do_GET(self):
        request_path = urlsplit(self.path).path
        if request_path == "/control":
            try:
                page = Path("/app/control.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page)
                return
            except OSError:
                return self.send_json(404, {"error": "control_panel_unavailable"})
        if request_path == "/healthz":
            disk = disk_status()
            try:
                with psycopg.connect(DATABASE_URL) as conn:
                    conn.execute("SELECT 1 FROM utopia_storage.objects LIMIT 0")
                db_ok = True
            except Exception:
                db_ok = False
            ready = disk["redundancy_ready"] and disk["capacity_ready"] and db_ok
            return self.send_json(200 if ready else 503, {"service": "utopia-storage", "ready": ready, "database": db_ok, **disk})
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        try:
            if request_path == "/v1/status":
                disk = disk_status()
                with psycopg.connect(DATABASE_URL) as conn:
                    row = conn.execute("""
                        SELECT count(*) FILTER (WHERE deleted_at IS NULL),
                               COALESCE(sum(byte_size) FILTER (WHERE deleted_at IS NULL), 0),
                               count(DISTINCT bucket) FILTER (WHERE deleted_at IS NULL)
                        FROM utopia_storage.objects
                    """).fetchone()
                    latest = conn.execute("SELECT max(created_at) FROM utopia_storage.events").fetchone()[0]
                return self.send_json(200, {
                    "active_objects": row[0],
                    "logical_bytes": row[1],
                    "bucket_count": row[2],
                    "latest_event": latest.isoformat() if latest else None,
                    **disk,
                })
            bucket, key = self.parse_object_path()
            with psycopg.connect(DATABASE_URL) as conn:
                row = conn.execute("""
                    SELECT sha256, byte_size, content_type, version, replica_roots
                    FROM utopia_storage.objects
                    WHERE bucket=%s AND object_key=%s AND deleted_at IS NULL
                    ORDER BY version DESC LIMIT 1
                """, (bucket, key)).fetchone()
            if not row:
                return self.send_json(404, {"error": "not_found"})
            digest, size, content_type, version, roots = row
            for root in [Path(p) for p in roots]:
                path = object_path(root, digest)
                if path.is_file():
                    payload = path.read_bytes()
                    if len(payload) == size and hashlib.sha256(payload).hexdigest() == digest:
                        self.send_response(200)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Content-Length", str(size))
                        self.send_header("ETag", '"' + digest + '"')
                        self.send_header("X-Utopia-Version", str(version))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
            return self.send_json(503, {"error": "all_replicas_missing_or_corrupt"})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})

    def do_HEAD(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        try:
            bucket, key = self.parse_object_path()
            with psycopg.connect(DATABASE_URL) as conn:
                row = conn.execute("""
                    SELECT sha256, byte_size, content_type, version FROM utopia_storage.objects
                    WHERE bucket=%s AND object_key=%s AND deleted_at IS NULL ORDER BY version DESC LIMIT 1
                """, (bucket, key)).fetchone()
            if not row:
                return self.send_json(404, {"error": "not_found"})
            digest, size, content_type, version = row
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", '"' + digest + '"')
            self.send_header("X-Utopia-Version", str(version))
            self.end_headers()
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})

    def do_PUT(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        try:
            bucket, key = self.parse_object_path()
            disk = disk_status()
            if not disk["redundancy_ready"]:
                return self.send_json(503, {"error": "two_independent_disks_required", **disk})
            length = int(self.headers.get("Content-Length", "-1"))
            if length < 0 or length > MAX_BYTES:
                return self.send_json(413, {"error": "invalid_or_oversized_content_length", "max_bytes": MAX_BYTES})
            if any(item["free_bytes"] < length + MIN_FREE_BYTES for item in disk["disks"]):
                return self.send_json(507, {"error": "insufficient_storage_reserve", "minimum_free_bytes": MIN_FREE_BYTES, **disk})
            payload = self.rfile.read(length)
            if len(payload) != length:
                return self.send_json(400, {"error": "incomplete_upload"})
            digest = hashlib.sha256(payload).hexdigest()
            # Write and fsync every independent disk before committing metadata.
            for root in ROOTS:
                write_replica(root, digest, payload)
            content_type = self.headers.get("Content-Type", "application/octet-stream")[:255]
            version = record_object(bucket, key, digest, length, content_type, ROOTS)
            return self.send_json(201, {"bucket": bucket, "key": key, "version": version, "sha256": digest, "bytes": length, "replicas": len(ROOTS)})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except Exception:
            return self.send_json(503, {"error": "storage_write_failed"})

    def do_DELETE(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        try:
            bucket, key = self.parse_object_path()
            with psycopg.connect(DATABASE_URL) as conn:
                row = conn.execute("""
                    SELECT version, sha256 FROM utopia_storage.objects
                    WHERE bucket=%s AND object_key=%s AND deleted_at IS NULL ORDER BY version DESC LIMIT 1
                """, (bucket, key)).fetchone()
                if not row:
                    return self.send_json(404, {"error": "not_found"})
                version, digest = row
                conn.execute("UPDATE utopia_storage.objects SET deleted_at=now() WHERE bucket=%s AND object_key=%s AND deleted_at IS NULL", (bucket, key))
                conn.execute("INSERT INTO utopia_storage.events(bucket,object_key,version,action,sha256) VALUES (%s,%s,%s,'SOFT_DELETE',%s)", (bucket,key,version,digest))
            return self.send_json(200, {"deleted": True, "soft_delete": True, "version": version})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})

    def log_message(self, fmt, *args):
        print(json.dumps({"event": "http", "message": fmt % args}), flush=True)


if __name__ == "__main__":
    from urllib.parse import urlsplit
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("UTOPIA_PORT", "8081"))), Handler).serve_forever()
