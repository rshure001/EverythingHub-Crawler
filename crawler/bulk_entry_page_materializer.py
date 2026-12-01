#!/usr/bin/env python3
"""Resumable bulk entry-page materializer for Everything Hub candidate records.

Creates internal, provenance-preserving entry-page documents from existing
canonical records. It does not fetch sources, publish pages, clear rights, or
write to a production database. Output is deterministic, immutable NDJSON
batch files plus an atomically replaced checkpoint manifest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1
DEFAULT_BATCH_SIZE = 10_000


def stable_entry_page_id(record_id: str) -> str:
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError("record_id must be a non-empty string")
    return "entry:" + hashlib.sha256(record_id.encode("utf-8")).hexdigest()[:24]


def _strings(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return sorted({item.strip() for item in value if isinstance(item, str) and item.strip()})


def build_entry_page(record: Mapping[str, Any], catalog_ids: set[str]) -> dict[str, Any]:
    record_id = record.get("record_id")
    page_id = stable_entry_page_id(record_id)
    parents = _strings(record.get("catalog_ids"))
    missing = sorted(set(parents) - catalog_ids)
    if missing:
        raise ValueError(f"record {record_id} references missing catalogs: {missing[:3]}")
    source_urls = _strings(record.get("source_urls"))
    source_page_ids = _strings(record.get("source_page_ids"))
    if not source_urls or not source_page_ids:
        raise ValueError(f"record {record_id} has no complete source provenance")
    return {
        "schema_version": SCHEMA_VERSION,
        "entry_page_id": page_id,
        "record_id": record_id,
        "title": str(record.get("title") or record_id)[:240],
        "description": str(record.get("description") or "")[:1000],
        "record_type": str(record.get("record_type") or "unknown"),
        "route": "/entry/" + page_id.split(":", 1)[1],
        "parent_catalog_ids": parents,
        "source_urls": source_urls,
        "source_page_ids": source_page_ids,
        "last_seen_at": record.get("last_seen_at"),
        "source_terms_status": record.get("source_terms_status", "not_reviewed"),
        "rights_status": record.get(
            "rights_status", "publicly_accessible_not_cleared_for_redistribution"
        ),
        "record_level_clearance": record.get("record_level_clearance", "not_reviewed"),
        "commercial_eligible": record.get("commercial_eligible") is True,
        "public_search_allowed": record.get("public_search_allowed") is True,
        "publication_status": "staged_not_published",
    }


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _source_digest(records: list[Mapping[str, Any]]) -> str:
    """Hash canonical records incrementally without building a second giant JSON string."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest.update(b"[")
    for index, record in enumerate(records):
        if index:
            digest.update(b",")
        for chunk in encoder.iterencode(record):
            digest.update(chunk.encode("utf-8"))
    digest.update(b"]")
    return digest.hexdigest()


def materialize(
    records: Iterable[Mapping[str, Any]],
    catalogs: Iterable[Mapping[str, Any]],
    output_dir: Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    catalog_ids = {
        item.get("catalog_id") for item in catalogs
        if isinstance(item.get("catalog_id"), str) and item.get("catalog_id")
    }
    if not catalog_ids:
        raise ValueError("catalog registry is empty or invalid")
    # The catalog analyzer already supplies a deterministic canonical order.
    # Reuse its list instead of allocating another sorted million-row list.
    ordered = records if isinstance(records, list) else list(records)
    seen_ids = set()
    for row in ordered:
        if not isinstance(row, Mapping):
            raise ValueError("every canonical record must be an object")
        record_id = row.get("record_id")
        if not isinstance(record_id, str) or not record_id:
            raise ValueError("every record must have a non-empty record_id")
        if record_id in seen_ids:
            raise ValueError("duplicate canonical record IDs in input")
        seen_ids.add(record_id)
    digest = _source_digest(ordered)
    manifest_path = output_dir / "manifest.json"
    output_dir.mkdir(parents=True, exist_ok=True)
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("source_records_sha256") != digest:
            raise ValueError("input changed since checkpoint; use a new output directory")
        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("checkpoint schema version mismatch")
        if manifest.get("batch_size") != batch_size:
            raise ValueError("batch size changed since checkpoint; resume with the original batch size")
        completed = int(manifest.get("records_processed", 0))
        batch_files = list(manifest.get("batch_files", []))
    else:
        completed = 0
        batch_files = []
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "source_records_sha256": digest,
            "records_total": len(ordered),
            "records_processed": 0,
            "entry_pages_materialized": 0,
            "batch_size": batch_size,
            "batch_files": [],
            "publication_status": "staged_not_published",
            "rights_clearance_performed": False,
        }
        _atomic_json(manifest_path, manifest)
    if completed < 0 or completed > len(ordered):
        raise ValueError("checkpoint record count is outside input bounds")

    # Batch files are immutable and atomically renamed. If a process dies after
    # writing a batch but before updating the manifest, rerunning verifies and
    # adopts that exact deterministic file instead of appending duplicates.
    for start in range(completed, len(ordered), batch_size):
        batch = ordered[start:start + batch_size]
        rendered = [build_entry_page(row, catalog_ids) for row in batch]
        payload = "".join(
            json.dumps(page, ensure_ascii=False, sort_keys=True) + "\n"
            for page in rendered
        )
        batch_name = f"entry-pages-{start:012d}-{start + len(batch):012d}.ndjson"
        batch_path = output_dir / batch_name
        if batch_path.exists():
            existing = batch_path.read_text(encoding="utf-8")
            if existing != payload:
                raise ValueError(f"existing batch differs from deterministic output: {batch_name}")
        else:
            _atomic_write(batch_path, payload)
        if batch_name not in batch_files:
            batch_files.append(batch_name)
        completed = start + len(batch)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "source_records_sha256": digest,
            "records_total": len(ordered),
            "records_processed": completed,
            "entry_pages_materialized": completed,
            "batch_size": batch_size,
            "batch_files": batch_files,
            "publication_status": "staged_not_published",
            "rights_clearance_performed": False,
        }
        _atomic_json(manifest_path, manifest)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True,
                        help="JSON object containing records and catalogs arrays")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    args = parser.parse_args()
    source = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(source, dict) or not isinstance(source.get("records"), list) or not isinstance(source.get("catalogs"), list):
        raise SystemExit("input must contain records and catalogs arrays")
    result = materialize(source["records"], source["catalogs"], args.output_dir,
                         batch_size=args.batch_size)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
