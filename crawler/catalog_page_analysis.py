#!/usr/bin/env python3
"""Build a provenance-preserving, deduplicated page-derived catalog candidate network.

This pass analyzes the existing canonical index only. It does not refetch source
pages, bypass robots.txt, import to PostgreSQL, or claim candidates are verified.
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import hashlib
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bulk_entry_page_materializer import materialize as materialize_entry_pages
from index_store import load_index
from record_related_catalogs import validate_record_catalog_inputs

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INDEX = ROOT / "data" / "index.json"
DEFAULT_OUTPUT = ROOT / "data" / "page-derived-catalogs"
DEFAULT_SOURCE_POLICY_REVIEWS = ROOT / "data" / "source-policy-reviews.json"
ANALYZER_VERSION = 23
TRACKING_KEYS = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "ref", "source"}
STOP_TOKENS = {
    "the", "and", "for", "with", "from", "our", "your", "all", "new", "home", "page",
    "official", "welcome", "lock", "menu", "search", "skip", "content", "login", "sign",
    "subscribe", "close", "cookie", "accept", "privacy", "terms", "policy", "back", "next",
    "previous", "print", "share",
}
GENERIC_TITLES = {"home", "homepage", "welcome", "404", "not found", "access denied", "page not found"}
MEDIA_URL_RE = re.compile(r"https?://[^\s<>\"']+\.(?:jpg|jpeg|png|webp|gif|svg|mp4|webm|mov|mp3|wav|m4a)(?:\?[^\s<>\"']*)?", re.I)
LISTING_RE = re.compile(
    r"\b(?:browse(?:\s+all)?|view\s+all|all\s+(?:products|models|services|locations|places|events|datasets|articles|brands|offices)|filter\s+by|sort\s+by|search\s+results|showing\s+\d+|catalog(?:ue)?\s+(?:of|for)|(?:product|model|service|business|place|event|dataset|article|brand)\s+catalog(?:ue)?|store\s+locator|find\s+(?:a\s+)?(?:location|business|place|office)|business\s+directory|places\s+directory|office\s+directory)\b",
    re.I,
)
CATALOG_TITLE_RE = re.compile(
    r"\b(?:catalog(?:ue)?\s+(?:of|for)|(?:product|model|service|business|place|event|dataset|article|brand)\s+catalog(?:ue)?|all\s+(?:products|models|services|locations|places|events|datasets|articles|brands|offices)|browse\s+all|shop\s+all|store\s+locator|product\s+listing|model\s+listing|business\s+directory|places\s+directory|service\s+directory|office\s+directory)\b",
    re.I,
)

TITLE_KIND_PATTERNS = {
    "product": re.compile(r"\b(?:products?|items?)\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+(?:products?|items?)\b|\b(?:all|browse(?:\s+all)?|shop(?:\s+all)?)\s+(?:products?|items?)\b", re.I),
    "model": re.compile(r"\bmodels?\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+models?\b|\b(?:all|browse(?:\s+all)?)\s+models?\b|\bwatches?\s+(?:catalog(?:ue)?|models?)\b", re.I),
    "brand": re.compile(r"\bbrands?\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+brands?\b|\b(?:all|browse(?:\s+all)?)\s+brands?\b", re.I),
    "service": re.compile(r"\bservices?\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+services?\b|\bservice\s+directory\b", re.I),
    "business": re.compile(r"\b(?:businesses|companies|stores|dealers|vendors)\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+(?:businesses|companies|stores|dealers|vendors)\b|\bstore\s+locator\b", re.I),
    "place": re.compile(r"\b(?:places|locations|attractions|destinations|parks|museums)\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+(?:places|locations|attractions|destinations|parks|museums)\b", re.I),
    "person": re.compile(r"\b(?:people|authors|speakers|artists)\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:people|staff|team)\s+directory\b", re.I),
    "organization": re.compile(r"\b(?:organizations|agencies|institutions|offices)\s+(?:catalog(?:ue)?|listing|directory)\b|\b(?:organization|agency|office)\s+directory\b", re.I),
    "event": re.compile(r"\b(?:events|conferences|exhibitions)\s+(?:catalog(?:ue)?|listing|directory|calendar)\b|\b(?:event|conference)\s+calendar\b", re.I),
    "dataset": re.compile(r"\b(?:datasets?|data\s+sets?|registries)\s+(?:catalog(?:ue)?|listing|directory|registry)\b|\b(?:catalog(?:ue)?|listing|directory)\s+(?:of|for)\s+(?:datasets?|data\s+sets?|registries)\b", re.I),
    "article": re.compile(r"\b(?:articles?|news|publications?|reports?|papers?)\s+(?:catalog(?:ue)?|listing|directory|archive|library)\b|\b(?:article|news|publication|research)\s+(?:archive|library|directory)\b", re.I),
    "media": re.compile(r"\b(?:media|images?|videos?|audio)\s+(?:catalog(?:ue)?|gallery|listing|directory|library)\b|\b(?:image|video|media)\s+gallery\b", re.I),
    "software": re.compile(r"\b(?:software|packages?|tools?|libraries)\s+(?:catalog(?:ue)?|listing|directory|registry)\b|\bsoftware\s+directory\b", re.I),
    "resource": re.compile(r"\bresources?\s+(?:catalog(?:ue)?|listing|directory|library)\b|\bresource\s+library\b", re.I),
}



SEGMENT_TYPES = {
    "products": "product", "product": "product", "items": "product", "item": "product",
    "shop": "product", "collections": "product", "collection": "product",
    "watches": "model", "models": "model", "model": "model",
    "brands": "brand", "brand": "brand",
    "services": "service", "service": "service", "support": "service", "repairs": "service",
    "businesses": "business", "business": "business", "stores": "business", "dealers": "business",
    "restaurants": "business", "hotels": "business", "directory": "business",
    "places": "place", "locations": "place", "location": "place", "parks": "place",
    "museums": "place", "attractions": "place", "destinations": "place",
    "people": "person", "person": "person", "authors": "person", "author": "person",
    "profiles": "person", "profile": "person", "staff": "person", "team": "person",
    "organizations": "organization", "organization": "organization", "offices": "organization", "office": "organization", "agencies": "organization",
    "agency": "organization", "institutions": "organization", "foundation": "organization",
    "events": "event", "event": "event", "calendar": "event", "conferences": "event",
    "datasets": "dataset", "dataset": "dataset", "data": "dataset", "api": "dataset",
    "registries": "dataset", "registry": "dataset",
    "news": "article", "articles": "article", "article": "article", "blog": "article",
    "posts": "article", "post": "article", "research": "article", "publications": "article",
    "publication": "article", "papers": "article", "reports": "article", "archive": "article",
    "archives": "article", "library": "article",
    "media": "media", "images": "media", "videos": "media", "audio": "media", "gallery": "media",
    "software": "software", "packages": "software", "package": "software", "tools": "software",
    "libraries": "software", "projects": "software",
    "resources": "resource", "resource": "resource",
}
CATALOG_SEGMENTS = set(SEGMENT_TYPES)
ROOTS_BY_TYPE = {
    "product": {"products", "product", "items", "item", "shop", "collections", "collection"},
    "model": {"watches", "models", "model"},
    "brand": {"brands", "brand"},
    "service": {"services", "service", "support", "repairs"},
    "business": {"businesses", "business", "stores", "dealers", "restaurants", "hotels", "directory"},
    "place": {"places", "locations", "location", "parks", "museums", "attractions", "destinations"},
    "person": {"people", "person", "authors", "author", "profiles", "profile", "staff", "team"},
    "organization": {"organizations", "organization", "offices", "office", "agencies", "agency", "institutions", "foundation"},
    "event": {"events", "event", "calendar", "conferences"},
    "dataset": {"datasets", "dataset", "data", "api", "registries", "registry"},
    "article": {"news", "articles", "article", "blog", "posts", "post", "research", "publications", "publication", "papers", "reports", "archive", "archives", "library"},
    "media": {"media", "images", "videos", "audio", "gallery"},
    "software": {"software", "packages", "package", "tools", "libraries", "projects"},
    "resource": {"resources", "resource"},
}
CATEGORY_SEGMENTS = {"watches", "phones", "smartphones", "laptops", "computers", "shoes", "cars", "books", "courses", "hotels", "restaurants", "parks", "museums", "attractions", "events", "models", "brands", "software", "datasets"}
CATALOG_TYPE = {
    "product": "commerce", "model": "commerce", "brand": "commerce",
    "service": "service_directory", "business": "business_directory",
    "place": "geographic", "person": "people_directory", "organization": "organization_directory",
    "event": "events", "dataset": "open_data", "article": "knowledge_base",
    "media": "media", "software": "software", "resource": "resource_library",
}
TYPE_LABEL = {
    "product": "Products", "model": "Models", "brand": "Brands", "service": "Services",
    "business": "Businesses", "place": "Places", "person": "People",
    "organization": "Organizations", "event": "Events", "dataset": "Datasets",
    "article": "Articles", "media": "Media", "software": "Software", "resource": "Resources",
}
CONTENT_INTENT_TOKENS = {
    "news", "article", "articles", "story", "stories", "research", "paper", "papers",
    "report", "reports", "media", "image", "images", "video", "videos", "resource", "resources",
    "subject", "subjects", "topic", "topics",
}
SEGMENT_TYPES.update({
    "subjects": "subject", "subject": "subject", "topics": "subject",
    "topic": "subject", "themes": "subject", "theme": "subject",
})
CATALOG_SEGMENTS.update({"subjects", "subject", "topics", "topic", "themes", "theme"})
ROOTS_BY_TYPE["subject"] = {"subjects", "subject", "topics", "topic", "themes", "theme"}
CATEGORY_SEGMENTS.update({"subjects", "topics", "themes"})
CATALOG_TYPE["subject"] = "knowledge_base"
TYPE_LABEL["subject"] = "Subjects"

LIST_ENTITY_PATTERNS = (
    ("product", "products", re.compile(r"\b(?:products?|items?)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("model", "models", re.compile(r"\bmodels?\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("brand", "brands", re.compile(r"\bbrands?\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("service", "services", re.compile(r"\bservices?\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("business", "businesses", re.compile(r"\b(?:businesses|companies|stores|dealers|vendors)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("place", "places", re.compile(r"\b(?:places|locations|attractions|destinations|parks|museums)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("person", "people", re.compile(r"\b(?:people|authors|speakers|artists|team members)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("organization", "organizations", re.compile(r"\b(?:organizations|agencies|institutions|partners)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("event", "events", re.compile(r"\b(?:events|conferences|exhibitions)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("dataset", "datasets", re.compile(r"\b(?:datasets|data sets|registries)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("article", "articles", re.compile(r"\b(?:articles|publications|reports|papers)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("software", "software", re.compile(r"\b(?:software|tools|packages|libraries)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
    ("subject", "subjects", re.compile(r"\b(?:subjects|topics|themes)\s+(?:include|such as|like|:)\s+([^.!?\n]{3,260})", re.I)),
)
DEFAULT_CATALOG_PATHS = {
    "product": "/products", "model": "/models", "brand": "/brands",
    "service": "/services", "business": "/businesses", "place": "/places",
    "person": "/people", "organization": "/organizations", "event": "/events",
    "dataset": "/datasets", "article": "/articles", "media": "/media",
    "software": "/software", "resource": "/resources", "subject": "/subjects",
}

def stable_id(prefix: str, key: str) -> str:
    return prefix + ":" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def canonical_url(value: str) -> str | None:
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if port and not ((parsed.scheme.lower() == "https" and port == 443) or (parsed.scheme.lower() == "http" and port == 80)):
        host += ":" + str(port)
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k.lower() not in TRACKING_KEYS and not k.lower().startswith("utm_")]
    query.sort()
    return urlunsplit((parsed.scheme.lower(), host, path, urlencode(query, doseq=True), ""))


def _title(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:240]


def _dedupe_source_pages(pages: list[dict]) -> tuple[list[dict], int]:
    """Deduplicate canonical source URLs; any robots denial wins conservatively."""
    by_url: dict[str, dict] = {}
    invalid_pages = []
    duplicate_rows = 0

    def quality(page: dict) -> tuple[int, int]:
        content_size = sum(len(str(page.get(key) or "")) for key in ("title", "description", "text"))
        try:
            fetched_at = int(page.get("fetched_at") or 0)
        except (TypeError, ValueError):
            fetched_at = 0
        return content_size, fetched_at

    for page in pages:
        if not isinstance(page, dict):
            invalid_pages.append(page)
            continue
        url = canonical_url(page.get("url"))
        if not url:
            invalid_pages.append(page)
            continue
        current = by_url.get(url)
        if current is None:
            by_url[url] = dict(page)
            continue
        duplicate_rows += 1
        candidates = (current, page)
        winner = dict(max(candidates, key=quality))
        if any(candidate.get("robots_allowed") is False for candidate in candidates):
            winner["robots_allowed"] = False
        timestamps = []
        for candidate in candidates:
            try:
                timestamps.append(int(candidate.get("fetched_at") or 0))
            except (TypeError, ValueError):
                pass
        if timestamps:
            winner["fetched_at"] = max(timestamps)
        by_url[url] = winner

    deduplicated = [by_url[url] for url in sorted(by_url)]
    deduplicated.extend(invalid_pages)
    return deduplicated, duplicate_rows


def _timestamp_iso(value):
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _norm(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _host_label(host: str) -> str:
    first = host.split(".", 1)[0].replace("-", " ").replace("_", " ")
    return " ".join(x.capitalize() for x in first.split())


def _path_segments(url: str) -> list[str]:
    return [x.casefold() for x in urlsplit(url).path.split("/") if x]


def _valid_title(value: str) -> bool:
    return len(value) >= 3 and _norm(value) not in GENERIC_TITLES and not value.casefold().startswith(("error ", "403 ", "404 "))


def _record_type(page: dict, segments: list[str]) -> str | None:
    lane = str(page.get("lane") or "").casefold()
    path_types = [SEGMENT_TYPES[x] for x in segments if x in SEGMENT_TYPES]
    priority = ("model", "product", "business", "place", "service", "event", "dataset",
                "person", "organization", "subject", "article", "media", "software", "brand", "resource")
    if lane == "shopping":
        return "model" if "model" in path_types else "product"
    if lane == "business":
        return "business"
    if lane == "places":
        return "place"
    if lane in ("news", "research"):
        return "article"
    for kind in priority:
        if kind in path_types:
            return kind
    return None


def _group_path(record_type: str, segments: list[str]) -> str:
    roots = ROOTS_BY_TYPE.get(record_type, set())
    for i, segment in enumerate(segments):
        if segment not in roots:
            continue
        end = i + 1
        if i + 1 < len(segments):
            nxt = segments[i + 1]
            if record_type in ("place", "business", "product", "model") and nxt in CATEGORY_SEGMENTS:
                end = i + 2
        return "/" + "/".join(segments[:end])
    return "/" + "/".join(segments[:-1]) if len(segments) > 1 else "/"


def _candidate_groups(page: dict, host: str, segments: list[str], body: str, title: str) -> list[tuple[str, str, str, list[str]]]:
    title_is_catalog = bool(CATALOG_TITLE_RE.search(title))
    listing = bool(LISTING_RE.search(body) or title_is_catalog)
    found = {}
    for i, segment in enumerate(segments):
        if segment not in CATALOG_SEGMENTS:
            continue
        mentioned = segment.replace("-", " ") in _norm(title) or segment in body.casefold()
        if i != len(segments) - 1 and not (mentioned and listing):
            continue
        kind = SEGMENT_TYPES[segment]
        end = i + 1
        if kind in ("place", "business", "product", "model") and i + 1 < len(segments) and segments[i + 1] in CATEGORY_SEGMENTS:
            end = i + 2
        path = "/" + "/".join(segments[:end])
        key = host + "|" + kind + "|" + path
        evidence = ["url_segment:" + segment]
        if mentioned:
            evidence.append("page_content_mentions:" + segment)
        if listing:
            evidence.append("listing_language")
        found[key] = (key, kind, path, evidence)

    # A catalog title can define a collection even when the URL is /catalog,
    # /directory, or /about rather than a typed path such as /products.
    if title_is_catalog:
        for kind, pattern in TITLE_KIND_PATTERNS.items():
            if not pattern.search(title):
                continue
            roots = ROOTS_BY_TYPE.get(kind, set())
            path = (
                _group_path(kind, segments)
                if any(segment in roots for segment in segments)
                else DEFAULT_CATALOG_PATHS[kind]
            )
            key = host + "|" + kind + "|" + path
            found[key] = (key, kind, path, ["catalog_title", "listing_language", "title_kind:" + kind])
    return list(found.values())

def _valid_mod_11_2(value: str) -> bool:
    """Validate ORCID/ISNI ISO 7064 MOD 11-2 check digits before record merges."""
    compact = str(value or "").replace("-", "").upper()
    if not re.fullmatch(r"\d{15}[\dX]", compact):
        return False
    total = 0
    for digit in compact[:15]:
        total = (total + int(digit)) * 2
    check = (12 - (total % 11)) % 11
    expected = "X" if check == 10 else str(check)
    return compact[-1] == expected


def _external_identity(attributes: dict | None, key: str = "same_as_ids") -> str:
    """Return a vetted global identifier; unknown sameAs URLs never merge records."""
    if not isinstance(attributes, dict):
        return ""
    values = attributes.get(key)
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return ""
    patterns = (
        (re.compile(r"wikidata:(Q[1-9]\d*)", re.I), "wikidata"),
        (re.compile(r"orcid:(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", re.I), "orcid"),
        (re.compile(r"viaf:(\d+)", re.I), "viaf"),
        (re.compile(r"isni:(\d{15}[\dX])", re.I), "isni"),
        (re.compile(r"geonames:(\d+)", re.I), "geonames"),
        (re.compile(r"osm:(node|way|relation):(\d+)", re.I), "osm"),
    )
    for value in values[:10]:
        if not isinstance(value, str):
            continue
        candidate = value.strip()
        for pattern, namespace in patterns:
            match = pattern.fullmatch(candidate)
            if not match:
                continue
            if namespace == "wikidata":
                return namespace + ":" + match.group(1).upper()
            if namespace in {"orcid", "isni"}:
                if not _valid_mod_11_2(match.group(1)):
                    continue
                return namespace + ":" + match.group(1).upper()
            if namespace == "osm":
                return namespace + ":" + match.group(1).lower() + ":" + match.group(2)
            return namespace + ":" + match.group(1)
    return ""


def _record_entity_key(kind: str, host: str, title: str, attributes: dict | None = None) -> str:
    external_id = _external_identity(attributes)
    if external_id:
        return kind + "|external|" + external_id
    normalized = _norm(title)
    # Without a vetted global identifier, host scope prevents false merges.
    return kind + "|" + host + "|" + normalized


def _has_commerce_signal(product: object) -> bool:
    if not isinstance(product, dict):
        return False
    return any(
        str(product.get(key) or "").strip()
        for key in ("sku", "mpn", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "price", "availability")
    )


def _product_entity_key(record_type: str, host: str, title: str, attributes: dict) -> str:
    gtin = _norm(attributes.get("gtin", ""))
    sku = _norm(attributes.get("sku", ""))
    brand = _norm(attributes.get("brand", ""))
    if gtin:
        return record_type + "|gtin|" + gtin
    external_id = _external_identity(attributes)
    if external_id:
        return record_type + "|external|" + external_id
    if sku and brand:
        return record_type + "|brand|" + brand + "|sku|" + sku
    if sku:
        return record_type + "|host|" + host + "|sku|" + sku
    return _record_entity_key(record_type, host, title, attributes)


def _brand_entity_key(name: str, attributes: dict | None = None) -> str:
    external_id = _external_identity(attributes, "brand_same_as_ids") or _external_identity(attributes)
    if external_id:
        return "brand|external|" + external_id
    return "brand|name|" + _norm(name)


def _content_group_path(record_type: str, segments: list[str]) -> str:
    if not any(segment in ROOTS_BY_TYPE.get(record_type, set()) for segment in segments):
        return DEFAULT_CATALOG_PATHS[record_type]
    return _group_path(record_type, segments)


def _extract_list_entities(body: str) -> list[tuple[str, str, str]]:
    """Extract only explicitly enumerated, title-cased entities from page text."""
    found = {}
    for record_type, cue, pattern in LIST_ENTITY_PATTERNS:
        for match in pattern.finditer(body):
            parts = re.split(r"\s*[,;•]\s*|\s+\band\b\s+|\s+\bor\b\s+", match.group(1), flags=re.I)
            for part in parts:
                name = re.sub(r"^(?:the|a|an)\s+", "", part.strip(), flags=re.I)
                name = re.sub(r"\s+(?:etc\.?|and more|among others|and others)$", "", name, flags=re.I)
                name = name.strip(" \t:-–—'\"()[]{}")
                normalized = _norm(name)
                if name.split() and name.split()[0].casefold() in {"its", "their", "our", "his", "her", "this", "that", "these", "those"}:
                    continue
                if not 3 <= len(name) <= 100 or not re.search(r"[A-Z0-9]", name):
                    continue
                if normalized in {"more", "other", "others", "various", "etc"}:
                    continue
                match_text = match.group(0)
                catalog_cue = cue if re.search(r"\binclude\b", match_text, re.I) or ":" in match_text else cue + "_examples"
                found[(record_type, normalized)] = (record_type, name, catalog_cue)
                if len(found) >= 30:
                    return list(found.values())
    return list(found.values())


def _catalog_title(host: str, kind: str, path: str, source_titles: list[str]) -> str:

    explicit = [x for x in source_titles if CATALOG_TITLE_RE.search(x)]
    if explicit:
        return sorted(explicit, key=lambda x: (len(x), x.casefold()))[0]
    token_sets = []
    for value in source_titles:
        tokens = [x for x in _norm(value).split() if len(x) > 2 and x not in STOP_TOKENS]
        if tokens:
            token_sets.append(set(tokens))
    common = set.intersection(*token_sets) if len(token_sets) >= 2 else set()
    if common:
        chosen = [x for x in source_titles[0].split() if _norm(x) in common]
        if chosen:
            subject = " ".join(chosen[:3])
            return subject + " " + TYPE_LABEL[kind]
    segment = path.strip("/").split("/")[-1] if path.strip("/") else ""
    if segment and segment not in ROOTS_BY_TYPE.get(kind, set()):
        subject = " ".join(x.capitalize() for x in segment.replace("-", " ").split())
        return subject + " " + TYPE_LABEL[kind]
    return _host_label(host) + " " + TYPE_LABEL[kind]



def _global_subject_catalog_source_key(token: str) -> str:
    """Keep canonical topic tokens distinct even when their display slugs collide."""
    slug = re.sub(r"[^a-z0-9]+", "-", token).strip("-")
    return "__global__|subject|/topics/" + slug + "|" + token


def _add_global_subject_catalogs(pages: list[dict], page_rows: list[dict], records, catalogs) -> int:
    """Create cross-host topic catalogs from recurring titles with bounded member storage.

    First count token occurrences and host diversity. Only qualifying tokens retain
    page references in a second pass, and each participating page's metadata is
    stored once rather than copied into every token's member dictionary.
    """
    eligible_page_ids = {
        row.get("page_id")
        for row in page_rows
        if row.get("page_id") and row.get("eligible") is True
    }
    excluded = {
        "about", "best", "complete", "facts", "free", "guide", "guides", "history", "product", "products", "item", "items", "model", "models", "watch", "watches",
        "home", "information", "latest", "learn", "news", "official", "online",
        "page", "pages", "photos", "picture", "pictures", "search", "site",
        "website", "welcome", "what", "when", "where", "with", "your",
    }

    def member_for_page(page: dict) -> dict | None:
        if not isinstance(page, dict) or page.get("robots_allowed") is False:
            return None
        url = canonical_url(page.get("url"))
        if not url:
            return None
        page_id = stable_id("page", url)
        if page_id not in eligible_page_ids:
            return None
        title = _title(page.get("title"))
        tokens = set()
        for raw_token in _search_tokens(title):
            token = _singular_search_token(raw_token) or raw_token
            if len(token) >= 4 and token not in excluded:
                tokens.add(token)
        if not tokens:
            return None
        host = urlsplit(url).hostname or ""
        return {
            "page_id": page_id,
            "url": url,
            "host": host,
            "title": title,
            "description": re.sub(r"\s+", " ", str(page.get("description") or page.get("text") or "")).strip()[:500],
            "fetched_at": page.get("fetched_at"),
            "tokens": tokens,
        }

    # Keep only aggregate token counts during the first pass. Retaining a
    # token set and normalized page payload for every source page creates a
    # large transient memory spike on the full corpus. Recompute the bounded
    # per-page token set in the second pass instead; host caches still avoid
    # repeating the more expensive entity/catalog extraction work.
    topic_counts: Counter = Counter()
    topic_hosts: dict[str, set[str]] = defaultdict(set)
    for page in pages:
        member = member_for_page(page)
        if member is None:
            continue
        for token in member["tokens"]:
            topic_counts[token] += 1
            topic_hosts[token].add(member["host"])

    qualified_tokens = {
        token for token, count in topic_counts.items()
        if count >= 3 and len(topic_hosts[token]) >= 2
    }
    if not qualified_tokens:
        return 0

    # Second pass retains only pages that actually belong to a qualified
    # cross-host topic catalog. This bounds transient token storage by one
    # page rather than the entire corpus while preserving deterministic IDs.
    topic_pages: dict[str, list[str]] = defaultdict(list)
    page_info: dict[str, dict] = {}
    for page in pages:
        member = member_for_page(page)
        if member is None:
            continue
        matched_tokens = member["tokens"].intersection(qualified_tokens)
        if not matched_tokens:
            continue
        page_id = member["page_id"]
        page_info[page_id] = {
            key: value for key, value in member.items() if key != "tokens"
        }
        for token in matched_tokens:
            topic_pages[token].append(page_id)

    relevant_page_ids = set(page_info)
    page_rows_by_id = {
        row["page_id"]: row
        for row in page_rows
        if row.get("page_id") in relevant_page_ids
    }

    records_are_list = isinstance(records, list)
    catalogs_are_list = isinstance(catalogs, list)
    original_record_ids = {item["record_id"] for item in records} if records_are_list else set()
    original_catalog_ids = {item["catalog_id"] for item in catalogs} if catalogs_are_list else set()
    if isinstance(records, dict):
        record_map = records
    else:
        record_map = {item["record_id"]: item for item in records}
    if isinstance(catalogs, dict):
        catalog_map = catalogs
    else:
        catalog_map = {item["catalog_id"]: item for item in catalogs}

    created = 0
    for token in sorted(topic_pages):
        member_ids = sorted(
            set(topic_pages[token]),
            key=lambda page_id: page_info[page_id]["url"],
        )
        hosts = topic_hosts[token]
        if len(member_ids) < 3 or len(hosts) < 2:
            continue
        source_key = _global_subject_catalog_source_key(token)
        catalog_id = stable_id("catalog", source_key)
        record_ids = []
        for page_id in member_ids:
            member = page_info[page_id]
            # A subject entity is shared across source pages; each page-topic
            # occurrence retains its own stable record ID and provenance.
            entity_key = "subject|" + token
            record_key = entity_key + "|" + member["url"]
            record_id = stable_id("record", record_key)
            record = record_map.setdefault(record_id, {
                "record_id": record_id,
                "entity_id": stable_id("entity", entity_key),
                "canonical_entity_key": record_key,
                "canonical_subject_key": entity_key,
                "record_type": "subject",
                "title": member["title"],
                "description": member["description"],
                "source_urls": [member["url"]],
                "source_page_ids": [member["page_id"]],
                "catalog_ids": [],
                "last_seen_at": member["fetched_at"],
                "attributes": {"topic": token},
                "content_extracted": True,
                "source_terms_status": "not_reviewed",
                "rights_status": "publicly_accessible_not_cleared_for_redistribution",
                "commercial_eligible": False,
                "record_level_clearance": "not_reviewed",
                "source_url": member["url"],
                "source_page_count": 1,
            })
            if record.get("canonical_entity_key") not in (None, record_key):
                raise ValueError("global subject record ID maps to a different canonical record key")
            record["canonical_entity_key"] = record_key
            record["canonical_subject_key"] = entity_key
            record["entity_id"] = stable_id("entity", entity_key)
            if not isinstance(record.get("attributes"), dict):
                record["attributes"] = {}
            record["attributes"].setdefault("topic", token)
            if not isinstance(record.get("source_urls"), list):
                current_urls = record.get("source_urls")
                record["source_urls"] = [current_urls] if isinstance(current_urls, str) and current_urls else []
            if not isinstance(record.get("source_page_ids"), list):
                record["source_page_ids"] = []
            if not isinstance(record.get("catalog_ids"), list):
                record["catalog_ids"] = []
            if member["url"] not in record["source_urls"]:
                record["source_urls"].append(member["url"])
            if member["page_id"] not in record["source_page_ids"]:
                record["source_page_ids"].append(member["page_id"])
            record["source_urls"] = sorted(set(record["source_urls"]))
            record["source_page_ids"] = sorted(set(record["source_page_ids"]))
            record["source_url"] = record["source_urls"][0] if record["source_urls"] else ""
            record["source_page_count"] = len(record["source_page_ids"])
            if catalog_id not in record["catalog_ids"]:
                record["catalog_ids"].append(catalog_id)
            record_ids.append(record_id)
            row = page_rows_by_id.get(page_id)
            if row is None:
                raise ValueError(f"global subject page {page_id} has no eligible page row")
            row["record_ids"] = sorted(set(row.get("record_ids", [])) | {record_id})
            row["catalog_group_keys"] = sorted(set(row.get("catalog_group_keys", [])) | {source_key})

        record_ids = sorted(set(record_ids))
        source_page_ids = sorted(member_ids)
        source_urls = sorted(page_info[page_id]["url"] for page_id in member_ids)
        timestamps = sorted(
            stamp for stamp in (
                _timestamp_iso(page_info[page_id]["fetched_at"])
                for page_id in member_ids
            ) if stamp
        )
        if catalog_id in catalog_map:
            existing_catalog = catalog_map[catalog_id]
            current_record_ids = set(record_ids)
            for existing_record in record_map.values():
                existing_catalog_ids = existing_record.get("catalog_ids", [])
                if catalog_id in existing_catalog_ids and existing_record.get("record_id") not in current_record_ids:
                    existing_record["catalog_ids"] = [value for value in existing_catalog_ids if value != catalog_id]
            existing_catalog.update({
                "source_key": source_key,
                "title": token.capitalize() + " Subject Catalog",
                "catalog_type": "knowledge_base",
                "record_type": "subject",
                "subject": token,
                "source_host": "__global__",
                "catalog_origin": "derived_from_repeated_records",
                "source_page_ids": source_page_ids,
                "source_page_count": len(source_page_ids),
                "source_url": source_urls[0] if source_urls else existing_catalog.get("source_url"),
                "first_seen_at": timestamps[0] if timestamps else None,
                "last_seen_at": timestamps[-1] if timestamps else None,
                "record_ids": record_ids,
                "record_count": len(record_ids),
            })
            continue
        catalog_map[catalog_id] = {
            "catalog_id": catalog_id,
            "source_key": source_key,
            "title": token.capitalize() + " Subject Catalog",
            "catalog_type": "knowledge_base",
            "record_type": "subject",
            "subject": token,
            "source_host": "__global__",
            "source_url": source_urls[0],
            "source_page_ids": source_page_ids,
            "source_page_count": len(source_page_ids),
            "first_seen_at": timestamps[0] if timestamps else None,
            "last_seen_at": timestamps[-1] if timestamps else None,
            "record_ids": record_ids,
            "record_count": len(record_ids),
            "parent_catalog_id": None,
            "evidence": ["recurring_page_title_topic", "minimum_3_pages", "minimum_2_hosts"],
            "catalog_origin": "derived_from_repeated_records",
            "is_source_declared_catalog": False,
            "catalog_definition": False,
            "evidence_strength": "derived",
            "catalog_status": "derived_candidate_needs_source_validation",
            "source_terms_status": "not_reviewed",
            "rights_status": "publicly_accessible_not_cleared_for_redistribution",
            "commercial_eligible": False,
            "status": "derived_candidate_needs_source_validation",
            "verified": False,
        }
        created += 1
    if records_are_list:
        records.extend(item for key, item in record_map.items() if key not in original_record_ids)
    if catalogs_are_list:
        catalogs.extend(item for key, item in catalog_map.items() if key not in original_catalog_ids)
    return created



def _add_global_typed_entity_catalogs(page_rows: list[dict], records, catalogs) -> dict[str, int]:
    """Create cross-host typed directories from distinct, provenance-backed records.

    These are aggregate directories, not one synthetic catalog per source page.
    A directory is created only when at least three unique records from at least
    three source pages and two independent hosts support that record type.
    """
    directory_types = {
        "brand": ("Global Brand Directory", "commerce"),
        "business": ("Global Business Directory", "business_directory"),
        "dataset": ("Global Dataset Directory", "open_data"),
        "event": ("Global Event Directory", "events"),
        "media": ("Global Media Directory", "media"),
        "model": ("Global Model Directory", "commerce"),
        "organization": ("Global Organization Directory", "organization_directory"),
        "person": ("Global People Directory", "people_directory"),
        "place": ("Global Place Directory", "geographic"),
        "product": ("Global Product Directory", "commerce"),
        "service": ("Global Service Directory", "service_directory"),
        "software": ("Global Software Directory", "software"),
    }
    page_rows_by_id = {
        row.get("page_id"): row for row in page_rows
        if isinstance(row, dict) and row.get("page_id")
    }
    records_are_list = isinstance(records, list)
    record_map = (
        {item["record_id"]: item for item in records if isinstance(item, dict) and item.get("record_id")}
        if records_are_list else records
    )
    catalogs_are_list = isinstance(catalogs, list)
    original_catalog_ids = {
        item.get("catalog_id") for item in catalogs
        if isinstance(item, dict) and item.get("catalog_id")
    } if catalogs_are_list else set()
    catalog_map = (
        {item["catalog_id"]: item for item in catalogs if isinstance(item, dict) and item.get("catalog_id")}
        if catalogs_are_list else catalogs
    )
    catalog_by_id = {
        item.get("catalog_id"): item for item in catalog_map.values()
        if isinstance(item, dict) and item.get("catalog_id")
    }

    created_by_type: dict[str, int] = {}
    for record_type, (title, catalog_type) in sorted(directory_types.items()):
        members = []
        for item in record_map.values():
            if not isinstance(item, dict) or item.get("record_type") != record_type:
                continue
            page_ids = sorted({
                page_id for page_id in item.get("source_page_ids", [])
                if page_id in page_rows_by_id
            })
            if page_ids:
                members.append((item, page_ids))
        record_ids = sorted({
            item["record_id"] for item, _ in members
            if isinstance(item.get("record_id"), str) and item.get("record_id")
        })
        source_page_ids = sorted({
            page_id for _, page_ids in members for page_id in page_ids
        })
        source_hosts = set()
        source_urls = set()
        timestamps = []
        page_record_ids: dict[str, set[str]] = defaultdict(set)
        for item, page_ids in members:
            for page_id in page_ids:
                page_record_ids[page_id].add(item["record_id"])
        for page_id in source_page_ids:
            row = page_rows_by_id[page_id]
            page_url = canonical_url(row.get("url"))
            if page_url:
                source_urls.add(page_url)
                host = urlsplit(page_url).hostname or ""
                if host:
                    source_hosts.add(host)
            stamp = _timestamp_iso(row.get("fetched_at"))
            if stamp:
                timestamps.append(stamp)
        timestamps.extend(
            stamp for item, _ in members
            if (stamp := _timestamp_iso(item.get("last_seen_at")))
        )
        if len(record_ids) < 3 or len(source_page_ids) < 3 or len(source_hosts) < 2:
            continue

        source_key = f"__global__|{record_type}|/directory"
        catalog_id = stable_id("catalog", source_key)
        stamps = sorted(set(timestamps))
        catalog = {
            "catalog_id": catalog_id,
            "source_key": source_key,
            "title": title,
            "catalog_type": catalog_type,
            "record_type": record_type,
            "subject": record_type,
            "source_host": "__global__",
            "source_url": min(source_urls) if source_urls else "",
            "source_page_ids": source_page_ids,
            "source_page_count": len(source_page_ids),
            "first_seen_at": stamps[0] if stamps else None,
            "last_seen_at": stamps[-1] if stamps else None,
            "record_ids": record_ids,
            "record_count": len(record_ids),
            "parent_catalog_id": None,
            "evidence": [
                "multiple_distinct_typed_records",
                "minimum_3_distinct_records",
                "minimum_3_source_pages",
                "minimum_2_source_hosts",
                "source_page_provenance",
            ],
            "catalog_origin": "derived_from_global_typed_records",
            "is_source_declared_catalog": False,
            "catalog_definition": False,
            "evidence_strength": "derived",
            "catalog_status": "derived_candidate_needs_source_validation",
            "source_terms_status": "not_reviewed",
            "source_policy_review_status": "not_reviewed",
            "rights_status": "publicly_accessible_not_cleared_for_redistribution",
            "record_level_clearance": "not_reviewed",
            "commercial_eligible": False,
            "status": "derived_candidate_needs_source_validation",
            "verified": False,
        }
        existing = catalog_by_id.get(catalog_id)
        if existing is not None:
            existing.update(catalog)
            catalog = existing
        else:
            catalog_map[catalog_id] = catalog
            catalog_by_id[catalog_id] = catalog

        for record_id in record_ids:
            item = record_map[record_id]
            catalog_ids = item.get("catalog_ids")
            if not isinstance(catalog_ids, list):
                catalog_ids = []
            if catalog_id not in catalog_ids:
                catalog_ids.append(catalog_id)
            item["catalog_ids"] = catalog_ids
        for page_id in source_page_ids:
            row = page_rows_by_id[page_id]
            row["record_ids"] = sorted(set(row.get("record_ids", [])) | page_record_ids[page_id])
            row["catalog_group_keys"] = sorted(set(row.get("catalog_group_keys", [])) | {source_key})
        created_by_type[record_type] = 1

    # Existing host-specific directories become children of the corresponding
    # global typed directory, preserving any deeper path hierarchy already set.
    for record_type in created_by_type:
        global_catalog_id = stable_id("catalog", f"__global__|{record_type}|/directory")
        catalog_type = directory_types[record_type][1]
        for item in catalog_by_id.values():
            if (
                item.get("record_type") == record_type
                and item.get("catalog_id") != global_catalog_id
                and item.get("source_host") != "__global__"
                and not item.get("parent_catalog_id")
                and item.get("catalog_type") == catalog_type
            ):
                item["parent_catalog_id"] = global_catalog_id

    if catalogs_are_list:
        catalogs.extend(
            item for catalog_id, item in catalog_map.items()
            if catalog_id not in original_catalog_ids
        )
    return created_by_type


def _reconcile_page_record_provenance(page_rows: list[dict], records) -> int:
    """Reconcile page-to-record edges with each record's reverse provenance index."""
    if isinstance(records, dict):
        records_by_id = records
    else:
        records_by_id = {
            item.get("record_id"): item
            for item in records
            if isinstance(item, dict) and item.get("record_id")
        }

    repaired = 0
    for page in page_rows:
        if not isinstance(page, dict):
            continue
        page_id = page.get("page_id")
        if not page_id:
            continue
        page_url = canonical_url(page.get("url"))
        page_record_ids = page.get("record_ids", [])
        if not isinstance(page_record_ids, list):
            raise ValueError(f"source page {page_id} has malformed record relationships")
        if page_record_ids and not page_url:
            raise ValueError(f"source page {page_id} has record relationships but no canonical URL")

        for record_id in page_record_ids:
            record = records_by_id.get(record_id)
            if record is None:
                raise ValueError(f"source page {page_id} ({page_url}) references missing record {record_id}")
            entity_key = record.get("canonical_entity_key")
            if entity_key and stable_id("record", entity_key) != record_id:
                raise ValueError(f"source page {page_id} references record {record_id} with inconsistent canonical identity")

            source_page_ids = record.get("source_page_ids")
            if not isinstance(source_page_ids, list):
                source_page_ids = []
            changed = False
            if page_id not in source_page_ids:
                source_page_ids.append(page_id)
                changed = True

            # A source page ID is provenance for the record, but its page URL
            # must not be mixed into source_urls when a structured item has a
            # distinct direct record URL.
            record["source_page_ids"] = sorted(set(source_page_ids))
            record["source_page_count"] = len(record["source_page_ids"])
            source_urls = record.get("source_urls")
            if isinstance(source_urls, list):
                direct_urls = sorted({
                    value for value in source_urls
                    if isinstance(value, str) and canonical_url(value)
                })
                if direct_urls:
                    record["source_url"] = direct_urls[0]
            if changed:
                repaired += 1
    return repaired


def _emit_progress(enabled: bool, stage: str, **details) -> None:
    if enabled:
        print(json.dumps({"stage": stage, **details}, sort_keys=True), flush=True)


def _catalog_membership_coverage_by_source_page(
    page_rows: list[dict],
    catalogs: list[dict],
    progress: bool = False,
) -> dict[str, int]:
    """Count eligible source pages with zero, one, or multiple real catalog memberships."""
    started = time.monotonic()
    _emit_progress(
        progress,
        "catalog_source_page_coverage_start",
        catalogs=len(catalogs),
        page_rows=len(page_rows),
    )
    catalog_counts: Counter[str] = Counter()
    page_references = 0
    for catalog_index, catalog in enumerate(catalogs, start=1):
        if not isinstance(catalog, dict):
            continue
        page_ids = {
            page_id for page_id in catalog.get("source_page_ids", [])
            if isinstance(page_id, str) and page_id
        }
        page_references += len(page_ids)
        for page_id in page_ids:
            catalog_counts[page_id] += 1
        if progress and (catalog_index % 5000 == 0 or catalog_index == len(catalogs)):
            _emit_progress(
                True,
                "catalog_source_page_coverage_progress",
                catalogs_processed=catalog_index,
                catalogs_total=len(catalogs),
                page_references=page_references,
                elapsed_seconds=round(time.monotonic() - started, 3),
            )

    eligible_page_ids = {
        page.get("page_id")
        for page in page_rows
        if isinstance(page, dict)
        and page.get("eligible") is True
        and isinstance(page.get("page_id"), str)
        and page.get("page_id")
    }
    result = {
        "eligible_source_pages_with_catalogs": sum(catalog_counts.get(page_id, 0) > 0 for page_id in eligible_page_ids),
        "eligible_source_pages_without_catalogs": sum(catalog_counts.get(page_id, 0) == 0 for page_id in eligible_page_ids),
        "eligible_source_pages_with_multiple_catalogs": sum(catalog_counts.get(page_id, 0) > 1 for page_id in eligible_page_ids),
    }
    _emit_progress(
        progress,
        "catalog_source_page_coverage_complete",
        eligible_pages=len(eligible_page_ids),
        page_references=page_references,
        elapsed_seconds=round(time.monotonic() - started, 3),
        **result,
    )
    return result


def _build_identity_catalogs(page_rows: list[dict], records, stream_catalogs: bool = False):
    """Build private one-to-one page/record identity registries.

    These sidecars are deliberately separate from evidence-backed catalog
    definitions, source page rows, record rows, and public search indexes.
    """
    record_map = records if isinstance(records, dict) else {
        item["record_id"]: item for item in records
        if isinstance(item, dict) and item.get("record_id")
    }
    page_rows_by_id = {
        page["page_id"]: page for page in page_rows
        if isinstance(page, dict) and page.get("page_id") and page.get("url")
    }
    # Page rows already own their forward record edges. The preceding
    # provenance reconciliation guarantees each page edge resolves to a
    # canonical record and repairs the reverse record->page edge. Rebuilding
    # a second dict of sets here duplicates every page/record edge in memory;
    # on a million-record corpus that extra index can exhaust the runner.

    def iter_page_catalogs():
        for page_id in sorted(page_rows_by_id):
            page = page_rows_by_id[page_id]
            url = page["url"]
            title = _title(page.get("title")) or url
            record_ids = sorted({
                record_id for record_id in page.get("record_ids", [])
                if record_id in record_map
            })
            yield {
                "catalog_id": stable_id("catalog", "__page__|" + page_id),
                "source_key": "__page__|" + page_id,
                "identity_type": "page",
                "page_id": page_id,
                "title": (title[:220] + " — Page Catalog"),
                "catalog_type": "knowledge_base",
                "record_type": "page",
                "subject": title,
                "source_host": urlsplit(url).hostname or "",
                "source_url": url,
                "source_page_ids": [page_id],
                "source_page_count": 1,
                "first_seen_at": _timestamp_iso(page.get("fetched_at")),
                "last_seen_at": _timestamp_iso(page.get("fetched_at")),
                "record_ids": record_ids,
                "record_count": len(record_ids),
                "evidence": ["one_to_one_indexed_page_identity"],
                "catalog_origin": "page_owned_identity_catalog",
                "status": "identity_container_pending_validation",
                "source_terms_status": "not_reviewed",
                "rights_status": "publicly_accessible_not_cleared_for_redistribution",
                "record_level_clearance": "not_reviewed",
                "commercial_eligible": False,
                "public_search_allowed": False,
                "verified": False,
            }

    def iter_record_catalogs():
        for record_id in sorted(record_map):
            record = record_map[record_id]
            source_page_ids = sorted(set(record.get("source_page_ids", [])))
            page_catalog_ids = sorted({
                stable_id("catalog", "__page__|" + page_id)
                for page_id in source_page_ids
                if page_id in page_rows_by_id
            })
            yield {
                "catalog_id": stable_id("record-catalog", record_id),
                "source_key": "__record__|" + record_id,
                "identity_type": "record",
                "record_id": record_id,
                "title": _title(record.get("title")) or record_id,
                "record_type": record.get("record_type", "other"),
                "page_catalog_ids": page_catalog_ids,
                "source_catalog_ids": sorted(set(record.get("catalog_ids", []))),
                "record_catalog_id": stable_id("record-catalog", record_id),
                "owner_record_id": record_id,
                "catalog_kind": "record_related_items",
                "membership_mode": "virtual_shared_catalog_references",
                "shared_catalog_ids": sorted({
                    catalog_id for catalog_id in record.get("catalog_ids", [])
                    if isinstance(catalog_id, str) and catalog_id
                }),
                "source_page_ids": source_page_ids,
                "source_urls": sorted(set(record.get("source_urls", []))),
                "record_ids": [record_id],
                "catalog_origin": "record_owned_identity_catalog",
                "status": "identity_container_pending_validation",
                "source_terms_status": "not_reviewed",
                "rights_status": "publicly_accessible_not_cleared_for_redistribution",
                "record_level_clearance": "not_reviewed",
                "commercial_eligible": False,
                "public_search_allowed": False,
                "verified": False,
            }

    page_catalog_count = len(page_rows_by_id)
    page_catalogs_with_records = sum(bool(page.get("record_ids")) for page in page_rows_by_id.values())
    metrics = {
        "page_owned_identity_catalogs": page_catalog_count,
        "page_owned_identity_catalogs_with_records": page_catalogs_with_records,
        "page_owned_identity_catalogs_without_records": page_catalog_count - page_catalogs_with_records,
        "record_owned_identity_catalogs": len(record_map),
        "record_related_catalogs": len(record_map),
        "record_related_catalog_shared_catalog_references": sum(
            len({
                catalog_id for catalog_id in record.get("catalog_ids", [])
                if isinstance(catalog_id, str) and catalog_id
            })
            for record in record_map.values() if isinstance(record, dict)
        ),
        "identity_catalogs_total": page_catalog_count + len(record_map),
    }
    page_catalogs = iter_page_catalogs()
    record_catalogs = iter_record_catalogs()
    if not stream_catalogs:
        page_catalogs = list(page_catalogs)
        record_catalogs = list(record_catalogs)
    return metrics, page_catalogs, record_catalogs


def analyze_pages(
    pages: list[dict],
    source_total: int | None = None,
    source_updated_at: str | None = None,
    source_index_sha256: str | None = None,
    progress_callback=None,
    progress_interval: int = 500,
    include_identity_catalogs: bool = True,
) -> dict:
    source_page_rows = len(pages)
    pages, duplicate_source_page_rows = _dedupe_source_pages(pages)
    records: dict[str, dict] = {}
    record_groups: dict[str, set[str]] = defaultdict(set)
    group_pages: dict[str, set[str]] = defaultdict(set)
    group_titles: dict[str, list[str]] = defaultdict(list)
    group_urls: dict[str, set[str]] = defaultdict(set)
    explicit_groups: dict[str, dict] = {}
    content_list_groups: dict[str, dict] = {}
    page_rows = []
    media_urls = set()
    media_references = {}
    eligible = 0
    pages_with_signals = 0
    content_entity_mentions = 0
    structured_product_pages = 0
    structured_catalog_pages = 0
    structured_catalog_list_count = 0
    structured_catalog_item_count = 0
    structured_entity_pages = 0
    structured_entity_occurrences = 0

    progress_interval = max(1, int(progress_interval))
    for page_index, page in enumerate(pages, start=1):
        if callable(progress_callback) and (
            page_index == 1 or page_index % progress_interval == 0 or page_index == len(pages)
        ):
            progress_callback(page_index, len(pages))
        if not isinstance(page, dict):
            page_rows.append({"page_id": None, "url": None, "eligible": False, "reason": "malformed_page"})
            continue
        url = canonical_url(page.get("url"))
        if not url:
            page_rows.append({"page_id": None, "url": None, "eligible": False, "reason": "invalid_public_url"})
            continue
        page_id = stable_id("page", url)
        title = _title(page.get("title"))
        description = re.sub(r"\s+", " ", str(page.get("description") or "")).strip()[:500]
        text = re.sub(r"\s+", " ", str(page.get("text") or "")).strip()[:4000]
        body = " ".join((title, description, text))
        host = urlsplit(url).hostname or ""
        segments = _path_segments(url)
        is_eligible = page.get("robots_allowed") is not False and bool(title or description or text) and _valid_title(title)
        if is_eligible:
            eligible += 1
        product_metadata = page.get("product") if is_eligible else None
        structured_product = (
            product_metadata if isinstance(product_metadata, dict)
            and product_metadata.get("type") == "product"
            and _has_commerce_signal(product_metadata) else None
        )
        product_name = _title(structured_product.get("name")) if structured_product else ""
        if not _valid_title(product_name):
            structured_product = None
            product_name = ""
        product_kind = (
            "model" if any(segment in ROOTS_BY_TYPE.get("model", set()) for segment in segments)
            else "product"
        )
        product_attributes = {}
        if structured_product:
            for key, limit in {
                "brand": 160, "sku": 120, "gtin": 32, "price": 64, "currency": 8,
                "availability": 80, "image": 2048, "url": 2048,
            }.items():
                value = structured_product.get(key)
                if isinstance(value, (str, int, float)) and str(value).strip():
                    product_attributes[key] = str(value).strip()[:limit]
            for key in ("same_as_ids", "brand_same_as_ids"):
                values = structured_product.get(key)
                if isinstance(values, list):
                    cleaned = []
                    for value in values[:5]:
                        canonical = _external_identity({key: [value]}, key)
                        if canonical and canonical not in cleaned:
                            cleaned.append(canonical)
                    if cleaned:
                        product_attributes[key] = cleaned
            structured_product_pages += 1

        structured_lists = []
        structured_catalog = page.get("structured_catalog") if is_eligible else None
        if isinstance(structured_catalog, dict) and structured_catalog.get("version") == 1:
            for raw_list in (structured_catalog.get("lists") or [])[:8]:
                if not isinstance(raw_list, dict):
                    continue
                list_name = _title(raw_list.get("name"))
                list_kind = str(raw_list.get("record_type") or "").casefold()
                if not list_name or list_kind not in CATALOG_TYPE:
                    continue
                structured_items = []
                seen_structured_items = set()
                for raw_item in (raw_list.get("items") or [])[:50]:
                    if not isinstance(raw_item, dict):
                        continue
                    item_kind = str(raw_item.get("record_type") or list_kind).casefold()
                    item_title = _title(raw_item.get("name"))
                    item_url = canonical_url(raw_item.get("url"))
                    if item_kind != list_kind or not _valid_title(item_title) or not item_url:
                        continue
                    identity = (item_kind, item_url)
                    if identity in seen_structured_items:
                        continue
                    seen_structured_items.add(identity)
                    attributes = {}
                    for key, limit in (("brand", 80), ("sku", 64), ("gtin", 32)):
                        value = raw_item.get(key)
                        if isinstance(value, (str, int, float)) and str(value).strip():
                            attributes[key] = str(value).strip()[:limit]
                    for key in ("same_as_ids", "brand_same_as_ids"):
                        values = raw_item.get(key)
                        if isinstance(values, list):
                            cleaned = []
                            for value in values[:10]:
                                canonical = _external_identity({key: [value]}, key)
                                if canonical and canonical not in cleaned:
                                    cleaned.append(canonical)
                            if cleaned:
                                attributes[key] = cleaned
                    position = raw_item.get("position")
                    if isinstance(position, int) and not isinstance(position, bool) and position > 0:
                        attributes["position"] = position
                    structured_items.append({
                        "record_type": item_kind,
                        "title": item_title,
                        "url": item_url,
                        "attributes": attributes,
                    })
                if len(structured_items) >= 2:
                    structured_lists.append({
                        "name": list_name,
                        "record_type": list_kind,
                        "items": structured_items,
                    })
        if structured_lists:
            structured_catalog_pages += 1
            structured_catalog_list_count += len(structured_lists)
            structured_catalog_item_count += sum(len(item["items"]) for item in structured_lists)

        structured_entities = []
        raw_structured_entities = page.get("structured_entities") if is_eligible else []
        for raw_entity in (raw_structured_entities or [])[:8]:
            if not isinstance(raw_entity, dict):
                continue
            entity_kind = str(raw_entity.get("record_type") or "").casefold()
            if entity_kind not in CATALOG_TYPE or entity_kind in {"media", "resource", "subject"}:
                continue
            entity_title = _title(raw_entity.get("name"))
            if not _valid_title(entity_title):
                continue
            raw_attributes = raw_entity.get("attributes")
            raw_attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
            entity_attributes = {}
            attribute_limits = {
                "schema_type": 120, "entity_url": 2048, "address_locality": 120,
                "address_region": 80, "address_country": 80, "postal_code": 24,
                "location_name": 120, "category": 120, "brand": 120, "model_number": 80,
                "sku": 64, "mpn": 64, "gtin": 32, "price": 64, "currency": 8,
                "availability": 80, "service_type": 120, "area_served": 120,
                "provider_name": 120, "organizer_name": 120, "author_name": 120,
                "publisher_name": 120, "job_title": 120, "affiliation": 120,
                "works_for": 120, "parent_organization": 120, "founding_date": 40,
                "start_date": 40, "end_date": 40, "date_published": 40,
                "date_modified": 40, "event_status": 100, "attendance_mode": 100,
                "identifier": 120, "license": 300, "temporal_coverage": 100,
                "spatial_coverage": 120, "measurement_technique": 120,
                "application_category": 120, "operating_system": 120,
                "software_version": 80, "programming_language": 80,
            }
            for key in ("same_as_ids", "brand_same_as_ids"):
                values = raw_attributes.get(key)
                if isinstance(values, list):
                    cleaned = []
                    for value in values[:5]:
                        canonical = _external_identity({key: [value]}, key)
                        if canonical and canonical not in cleaned:
                            cleaned.append(canonical)
                    if cleaned:
                        entity_attributes[key] = cleaned
            for key, limit in attribute_limits.items():
                value = raw_attributes.get(key)
                if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
                    entity_attributes[key] = str(value).strip()[:limit]
            entity_url = canonical_url(raw_entity.get("entity_url"))
            if entity_url:
                entity_attributes["entity_url"] = entity_url
            if entity_kind == "product" and not _has_commerce_signal(entity_attributes):
                continue
            if entity_kind == "model" and not any(
                entity_attributes.get(key) for key in ("model_number", "sku", "gtin")
            ):
                continue
            entity_description = re.sub(
                r"\s+", " ", str(raw_entity.get("description") or description or text[:500])
            ).strip()[:500]
            location_parts = [
                entity_attributes.get("address_locality"),
                entity_attributes.get("address_region"),
                entity_attributes.get("address_country"),
            ]
            location_label = ", ".join(value for value in location_parts if value)
            if location_label and location_label.casefold() not in entity_description.casefold():
                suffix = "Location: " + location_label
                entity_description = (entity_description + (" " if entity_description else "") + suffix)[:500]
            structured_entities.append({
                "record_type": entity_kind,
                "title": entity_title,
                "description": entity_description,
                "attributes": entity_attributes,
            })
        if structured_entities:
            structured_entity_pages += 1
            structured_entity_occurrences += len(structured_entities)

        page_media = set()
        if is_eligible:
            page_media.update({
                normalized for raw_media in MEDIA_URL_RE.findall(text)
                if (normalized := canonical_url(raw_media.rstrip(".,);]")))
            })
            if isinstance(product_metadata, dict):
                product_image = canonical_url(product_metadata.get("image"))
                if product_image:
                    page_media.add(product_image)
        media_urls.update(page_media)
        for media_url in page_media:
            media_references[(page_id, media_url)] = {
                "media_id": stable_id("media", media_url),
                "media_url": media_url,
                "source_page_id": page_id,
                "source_url": url,
                "discovered_at": page.get("fetched_at"),
            }
        explicit = _candidate_groups(page, host, segments, body, title) if is_eligible else []
        content_entities = _extract_list_entities(body) if is_eligible else []
        content_entity_mentions += len(content_entities)
        content_counts = Counter(
            entity_kind for entity_kind, _entity_title, cue in content_entities
            if not cue.endswith("_examples")
        )
        is_catalog_definition = bool(explicit) or any(count >= 2 for count in content_counts.values()) or bool(structured_lists)
        kind = _record_type(page, segments) if is_eligible else None
        if structured_product and kind in (None, "product", "model"):
            kind = product_kind
        group_key = host + "|" + kind + "|" + _group_path(kind, segments) if kind and not is_catalog_definition else None
        record_id = None
        page_record_ids = []
        if kind and not is_catalog_definition:
            matching_structured_entity = next((
                entity for entity in structured_entities
                if entity["record_type"] == kind and _norm(entity["title"]) == _norm(title)
            ), None)
            record_title = (
                product_name if structured_product and kind == product_kind
                else matching_structured_entity["title"] if matching_structured_entity
                else title
            )
            record_attributes = dict(matching_structured_entity["attributes"]) if matching_structured_entity else {}
            if structured_product and kind == product_kind:
                record_attributes.update(product_attributes)
                entity_key = _product_entity_key(kind, host, record_title, record_attributes)
            else:
                entity_key = _record_entity_key(kind, host, record_title, record_attributes)
            record_id = stable_id("record", entity_key)
            item = records.setdefault(record_id, {
                "record_id": record_id, "entity_id": stable_id("entity", entity_key),
                "canonical_entity_key": entity_key, "record_type": kind,
                "title": record_title,
                "description": (
                    matching_structured_entity["description"]
                    if matching_structured_entity and matching_structured_entity["description"]
                    else description or text[:500]
                ),
                "source_urls": [], "source_page_ids": [], "catalog_ids": [],
                "last_seen_at": page.get("fetched_at"), "attributes": {},
            })
            item.setdefault("attributes", {}).update(record_attributes)
            if matching_structured_entity:
                item["structured_entity"] = True
            if structured_product and kind == product_kind:
                item["attributes"].update(product_attributes)
                item["structured_product"] = True
            if url not in item["source_urls"]:
                item["source_urls"].append(url)
            if page_id not in item["source_page_ids"]:
                item["source_page_ids"].append(page_id)
            if page.get("fetched_at") and (not item.get("last_seen_at") or page["fetched_at"] > item["last_seen_at"]):
                item["last_seen_at"] = page["fetched_at"]
            record_groups[group_key].add(record_id)
            group_pages[group_key].add(page_id)
            group_urls[group_key].add(url)
            if title and title not in group_titles[group_key]:
                group_titles[group_key].append(title)
            page_record_ids.append(record_id)

        page_group_keys = []
        explicit_keys_by_kind = defaultdict(list)
        for key, catalog_kind, path, evidence in explicit:
            explicit_groups.setdefault(key, {
                "catalog_key": key, "catalog_type": CATALOG_TYPE[catalog_kind],
                "record_type": catalog_kind, "path": path, "evidence": set(),
            })
            explicit_groups[key]["evidence"].update(evidence)
            explicit_keys_by_kind[catalog_kind].append(key)
            group_pages[key].add(page_id)
            group_urls[key].add(url)
            if title and title not in group_titles[key]:
                group_titles[key].append(title)
            page_group_keys.append(key)

        product_record_id = None
        product_targets = []
        brand_record_id = None
        brand_targets = []
        if structured_product:
            product_entity_key = _product_entity_key(product_kind, host, product_name, product_attributes)
            product_record_id = stable_id("record", product_entity_key)
            product_item = records.setdefault(product_record_id, {
                "record_id": product_record_id,
                "entity_id": stable_id("entity", product_entity_key),
                "canonical_entity_key": product_entity_key,
                "record_type": product_kind,
                "title": product_name,
                "description": description or text[:500],
                "source_urls": [], "source_page_ids": [], "catalog_ids": [],
                "last_seen_at": page.get("fetched_at"), "attributes": {},
                "structured_product": True,
            })
            product_item.setdefault("attributes", {}).update(product_attributes)
            product_item["structured_product"] = True
            if url not in product_item["source_urls"]:
                product_item["source_urls"].append(url)
            if page_id not in product_item["source_page_ids"]:
                product_item["source_page_ids"].append(page_id)
            if page.get("fetched_at") and (not product_item.get("last_seen_at") or page["fetched_at"] > product_item["last_seen_at"]):
                product_item["last_seen_at"] = page["fetched_at"]
            product_targets = explicit_keys_by_kind.get(product_kind) or [
                host + "|" + product_kind + "|" + _content_group_path(product_kind, segments)
            ]
            for product_group_key in product_targets:
                record_groups[product_group_key].add(product_record_id)
                group_pages[product_group_key].add(page_id)
                group_urls[product_group_key].add(url)
                if title and title not in group_titles[product_group_key]:
                    group_titles[product_group_key].append(title)
                page_group_keys.append(product_group_key)
            if product_record_id not in page_record_ids:
                page_record_ids.append(product_record_id)
            if record_id is None:
                record_id = product_record_id

            brand_name = _title(product_attributes.get("brand", ""))
            if brand_name and _valid_title(brand_name) and _norm(brand_name) != _norm(product_name):
                brand_entity_key = _brand_entity_key(brand_name, product_attributes)
                brand_record_id = stable_id("record", brand_entity_key)
                brand_item = records.setdefault(brand_record_id, {
                    "record_id": brand_record_id,
                    "entity_id": stable_id("entity", brand_entity_key),
                    "canonical_entity_key": brand_entity_key,
                    "record_type": "brand",
                    "title": brand_name,
                    "description": "Brand identified in structured product metadata.",
                    "source_urls": [], "source_page_ids": [], "catalog_ids": [],
                    "last_seen_at": page.get("fetched_at"),
                    "attributes": {"metadata_source": "structured_product_metadata"},
                    "structured_brand": True,
                })
                brand_item.setdefault("attributes", {}).setdefault("metadata_source", "structured_product_metadata")
                if product_attributes.get("brand_same_as_ids"):
                    brand_item["attributes"]["same_as_ids"] = list(product_attributes["brand_same_as_ids"])
                brand_item["structured_brand"] = True
                if url not in brand_item["source_urls"]:
                    brand_item["source_urls"].append(url)
                if page_id not in brand_item["source_page_ids"]:
                    brand_item["source_page_ids"].append(page_id)
                if page.get("fetched_at") and (not brand_item.get("last_seen_at") or page["fetched_at"] > brand_item["last_seen_at"]):
                    brand_item["last_seen_at"] = page["fetched_at"]
                brand_targets = explicit_keys_by_kind.get("brand") or [host + "|brand|/brands"]
                for brand_group_key in brand_targets:
                    record_groups[brand_group_key].add(brand_record_id)
                    group_pages[brand_group_key].add(page_id)
                    group_urls[brand_group_key].add(url)
                    if title and title not in group_titles[brand_group_key]:
                        group_titles[brand_group_key].append(title)
                    page_group_keys.append(brand_group_key)
                if brand_record_id not in page_record_ids:
                    page_record_ids.append(brand_record_id)

        for entity_kind, entity_title, cue in content_entities:
            matching_structured_entity = next((
                entity for entity in structured_entities
                if entity["record_type"] == entity_kind and _norm(entity["title"]) == _norm(entity_title)
            ), None)
            entity_attributes = dict(matching_structured_entity["attributes"]) if matching_structured_entity else {}
            entity_key = _record_entity_key(entity_kind, host, entity_title, entity_attributes)
            content_record_id = stable_id("record", entity_key)
            item = records.setdefault(content_record_id, {
                "record_id": content_record_id, "entity_id": stable_id("entity", entity_key),
                "canonical_entity_key": entity_key, "record_type": entity_kind,
                "title": entity_title,
                "description": (
                    f"{'Example' if cue.endswith('_examples') else 'Explicit'} "
                    f"{cue.removesuffix('_examples')} list item extracted from {title or host}."
                ),
                "source_urls": [], "source_page_ids": [], "catalog_ids": [],
                "last_seen_at": page.get("fetched_at"), "content_extracted": True,
                "attributes": {},
            })
            item["content_extracted"] = True
            item.setdefault("attributes", {}).update(entity_attributes)
            if matching_structured_entity:
                item["structured_entity"] = True
                if matching_structured_entity["description"]:
                    item["description"] = matching_structured_entity["description"]
            if url not in item["source_urls"]:
                item["source_urls"].append(url)
            if page_id not in item["source_page_ids"]:
                item["source_page_ids"].append(page_id)
            if page.get("fetched_at") and (not item.get("last_seen_at") or page["fetched_at"] > item["last_seen_at"]):
                item["last_seen_at"] = page["fetched_at"]
            if content_record_id not in page_record_ids:
                page_record_ids.append(content_record_id)

            target_keys = explicit_keys_by_kind.get(entity_kind)
            if target_keys:
                group_keys = target_keys
            else:
                content_path = _content_group_path(entity_kind, segments)
                content_key = host + "|" + entity_kind + "|" + content_path
                group_keys = [content_key]
                if content_counts[entity_kind] >= 2:
                    content_list_groups.setdefault(content_key, {
                        "catalog_key": content_key, "catalog_type": CATALOG_TYPE[entity_kind],
                        "record_type": entity_kind, "path": content_path, "evidence": set(),
                    })
                    content_list_groups[content_key]["evidence"].add("explicit_content_list:" + cue)

            for group_key_for_record in group_keys:
                record_groups[group_key_for_record].add(content_record_id)
                group_pages[group_key_for_record].add(page_id)
                group_urls[group_key_for_record].add(url)
                if title and title not in group_titles[group_key_for_record]:
                    group_titles[group_key_for_record].append(title)
                page_group_keys.append(group_key_for_record)

        for structured_entity in structured_entities:
            entity_kind = structured_entity["record_type"]
            entity_title = structured_entity["title"]
            entity_attributes = dict(structured_entity["attributes"])
            if entity_kind == "brand":
                entity_key = _brand_entity_key(entity_title, entity_attributes)
            elif entity_kind in ("product", "model"):
                entity_key = _product_entity_key(entity_kind, host, entity_title, entity_attributes)
            else:
                entity_key = _record_entity_key(entity_kind, host, entity_title, entity_attributes)
            entity_record_id = stable_id("record", entity_key)
            entity_item = records.setdefault(entity_record_id, {
                "record_id": entity_record_id,
                "entity_id": stable_id("entity", entity_key),
                "canonical_entity_key": entity_key,
                "record_type": entity_kind,
                "title": entity_title,
                "description": structured_entity["description"] or description or text[:500],
                "source_urls": [], "source_page_ids": [], "catalog_ids": [],
                "last_seen_at": page.get("fetched_at"), "attributes": {},
                "structured_entity": True,
            })
            entity_item.setdefault("attributes", {}).update(entity_attributes)
            entity_item["structured_entity"] = True
            if structured_entity["description"] and (
                len(structured_entity["description"]) > len(str(entity_item.get("description") or ""))
            ):
                entity_item["description"] = structured_entity["description"]
            if url not in entity_item["source_urls"]:
                entity_item["source_urls"].append(url)
            if page_id not in entity_item["source_page_ids"]:
                entity_item["source_page_ids"].append(page_id)
            if page.get("fetched_at") and (
                not entity_item.get("last_seen_at") or page["fetched_at"] > entity_item["last_seen_at"]
            ):
                entity_item["last_seen_at"] = page.get("fetched_at")

            # The page-level, content-list, and structured-product paths above
            # already assigned this entity to their evidence-backed groups.
            # Do not create a second catalog association for the same page.
            if entity_record_id not in page_record_ids:
                target_keys = []
                if entity_record_id == product_record_id and product_targets:
                    target_keys = product_targets
                elif entity_record_id == brand_record_id and brand_targets:
                    target_keys = brand_targets
                if not target_keys:
                    content_path = _content_group_path(entity_kind, segments)
                    target_keys = [host + "|" + entity_kind + "|" + content_path]
                for group_key_for_record in target_keys:
                    record_groups[group_key_for_record].add(entity_record_id)
                    group_pages[group_key_for_record].add(page_id)
                    group_urls[group_key_for_record].add(url)
                    if title and title not in group_titles[group_key_for_record]:
                        group_titles[group_key_for_record].append(title)
                    page_group_keys.append(group_key_for_record)
                page_record_ids.append(entity_record_id)

        for structured_list in structured_lists:
            list_kind = structured_list["record_type"]
            list_name = structured_list["name"]
            list_slug = re.sub(r"[^a-z0-9]+", "-", _norm(list_name)).strip("-")[:80]
            if not list_slug:
                continue
            parent_path = _content_group_path(list_kind, segments)
            generic_list_names = {
                "product": {"products", "items", "catalog", "catalogue"},
                "model": {"models", "watches", "catalog", "catalogue"},
                "brand": {"brands", "catalog", "catalogue"},
                "business": {"businesses", "business", "stores", "catalog", "catalogue"},
                "place": {"places", "locations", "catalog", "catalogue"},
                "service": {"services", "catalog", "catalogue"},
                "event": {"events", "catalog", "catalogue"},
                "dataset": {"datasets", "data sets", "catalog", "catalogue"},
                "article": {"articles", "publications", "catalog", "catalogue"},
                "software": {"software", "tools", "catalog", "catalogue"},
                "person": {"people", "authors", "catalog", "catalogue"},
                "organization": {"organizations", "agencies", "catalog", "catalogue"},
                "media": {"media", "images", "videos", "catalog", "catalogue"},
                "resource": {"resources", "catalog", "catalogue"},
                "subject": {"subjects", "topics", "catalog", "catalogue"},
            }
            if _norm(list_name) in generic_list_names.get(list_kind, set()):
                path = parent_path
            else:
                path = (parent_path.rstrip("/") + "/" + list_slug) if parent_path != "/" else "/" + list_slug
            structured_key = host + "|" + list_kind + "|" + path
            group_info = content_list_groups.setdefault(structured_key, {
                "catalog_key": structured_key,
                "catalog_type": CATALOG_TYPE[list_kind],
                "record_type": list_kind,
                "path": path,
                "evidence": set(),
                "title": list_name,
            })
            group_info["evidence"].update({"structured_item_list", "schema_org_itemlist"})
            group_pages[structured_key].add(page_id)
            group_urls[structured_key].add(url)
            if list_name not in group_titles[structured_key]:
                group_titles[structured_key].append(list_name)
            page_group_keys.append(structured_key)

            for entry in structured_list["items"]:
                record_title = entry["title"]
                attributes = dict(entry.get("attributes") or {})
                if list_kind in ("product", "model"):
                    entity_key = _product_entity_key(list_kind, host, record_title, attributes)
                elif list_kind == "brand":
                    entity_key = _brand_entity_key(record_title, attributes)
                else:
                    entity_key = _record_entity_key(list_kind, host, record_title, attributes)
                structured_record_id = stable_id("record", entity_key)
                structured_item = records.setdefault(structured_record_id, {
                    "record_id": structured_record_id,
                    "entity_id": stable_id("entity", entity_key),
                    "canonical_entity_key": entity_key,
                    "record_type": list_kind,
                    "title": record_title,
                    "description": description or text[:500],
                    "source_urls": [],
                    "source_page_ids": [],
                    "catalog_ids": [],
                    "last_seen_at": page.get("fetched_at"),
                    "attributes": {},
                    "structured_catalog_item": True,
                })
                structured_item.setdefault("attributes", {}).update(attributes)
                structured_item["structured_catalog_item"] = True
                item_url = entry["url"]
                if item_url not in structured_item["source_urls"]:
                    structured_item["source_urls"].append(item_url)
                if page_id not in structured_item["source_page_ids"]:
                    structured_item["source_page_ids"].append(page_id)
                if page.get("fetched_at") and (
                    not structured_item.get("last_seen_at")
                    or page["fetched_at"] > structured_item["last_seen_at"]
                ):
                    structured_item["last_seen_at"] = page["fetched_at"]
                record_groups[structured_key].add(structured_record_id)
                group_pages[structured_key].add(page_id)
                group_urls[structured_key].add(url)
                if structured_record_id not in page_record_ids:
                    page_record_ids.append(structured_record_id)

        if group_key:
            page_group_keys.append(group_key)
        if kind or explicit or content_entities or structured_product or structured_lists or structured_entities:
            pages_with_signals += 1
        page_rows.append({
            "page_id": page_id, "url": url, "eligible": is_eligible,
            "catalog_definition": is_catalog_definition,
            "record_type": kind, "record_id": record_id,
            "record_ids": sorted(set(page_record_ids)),
            "catalog_group_keys": sorted(set(page_group_keys)),
            "media_reference_count": len(page_media),
            "content_entity_count": len(content_entities),
            "structured_product": bool(structured_product),
            "structured_catalog_list_count": len(structured_lists),
            "structured_catalog_item_count": sum(len(item["items"]) for item in structured_lists),
            "structured_entity_count": len(structured_entities),
            "fetched_at": page.get("fetched_at"),
        })

    candidate_keys = set(explicit_groups) | set(content_list_groups)
    for key, ids in record_groups.items():
        # Ordinary article mentions do not become catalogs merely because a
        # single page names multiple things. Repeated records need two pages;
        # an explicit content list is handled separately above.
        if len(ids) >= 2 and len(group_pages.get(key, set())) >= 2:
            candidate_keys.add(key)

    page_by_id = {item["page_id"]: item for item in page_rows if item.get("page_id")}
    catalogs = {}
    for key in sorted(candidate_keys):
        is_declared = key in explicit_groups
        is_content_list = key in content_list_groups
        if is_declared:
            info = explicit_groups[key]
            kind, path = info["record_type"], info["path"]
            evidence = sorted(info["evidence"])
        elif is_content_list:
            info = content_list_groups[key]
            kind, path = info["record_type"], info["path"]
            evidence = sorted(info["evidence"])
        else:
            _, kind, path = key.split("|", 2)
            evidence = ["multiple_distinct_records_across_source_pages"]
        catalog_id = stable_id("catalog", key)
        source_page_ids = sorted(group_pages.get(key, set()))
        source_rows = [page_by_id.get(page_id, {}) for page_id in source_page_ids]
        source_timestamps = sorted(stamp for stamp in (_timestamp_iso(row.get("fetched_at")) for row in source_rows) if stamp)
        record_ids = sorted(record_groups.get(key, set()))
        structured_info = content_list_groups.get(key, {}) if is_content_list else {}
        generic_titles = {"products", "items", "models", "watches", "brands", "businesses", "stores", "places", "locations", "services", "events", "datasets", "data sets", "articles", "publications", "software", "tools", "people", "authors", "organizations", "agencies", "media", "images", "videos", "resources", "subjects", "topics", "catalog", "catalogue"}
        declared_list_title = structured_info.get("title")
        title = (
            declared_list_title
            if isinstance(declared_list_title, str) and _norm(declared_list_title) not in generic_titles
            else _catalog_title(key.split("|", 1)[0], kind, path, group_titles.get(key, []))
        )
        if not is_declared and not is_content_list:
            title += " — referenced in indexed pages"
        evidence_strength = (
            "high" if is_declared and ("listing_language" in evidence or "catalog_title" in evidence)
            else "medium" if is_declared or is_content_list else "derived"
        )
        catalog_status = (
            "definition_only" if (is_declared or is_content_list) and not record_ids
            else "candidate_needs_source_validation" if (is_declared or is_content_list)
            else "derived_candidate_needs_source_validation"
        )
        catalog_origin = (
            "source_declared_collection" if is_declared
            else "structured_schema_collection" if is_content_list and "structured_item_list" in evidence
            else "content_list_declared_collection" if is_content_list
            else "derived_from_repeated_records"
        )
        catalogs[key] = {
            "catalog_id": catalog_id, "source_key": key, "title": title,
            "catalog_type": CATALOG_TYPE[kind], "record_type": kind,
            "subject": path.strip("/").split("/")[-1].replace("-", " ")[:160],
            "source_host": key.split("|", 1)[0], "source_url": min(group_urls[key]) if group_urls.get(key) else "",
            "source_page_ids": source_page_ids, "source_page_count": len(source_page_ids),
            "first_seen_at": source_timestamps[0] if source_timestamps else None,
            "last_seen_at": source_timestamps[-1] if source_timestamps else None,
            "record_ids": record_ids, "record_count": len(record_ids),
            "parent_catalog_id": None, "evidence": evidence,
            "catalog_origin": catalog_origin,
            "is_source_declared_catalog": is_declared,
            "catalog_definition": is_declared or is_content_list,
            "evidence_strength": evidence_strength, "catalog_status": catalog_status,
            "source_terms_status": "not_reviewed",
            "rights_status": "publicly_accessible_not_cleared_for_redistribution",
            "commercial_eligible": False, "status": catalog_status, "verified": False,
        }

    key_to_id = {key: item["catalog_id"] for key, item in catalogs.items()}
    for key, item in catalogs.items():
        host, kind, path = key.split("|", 2)
        parent_path = "/" + "/".join(path.strip("/").split("/")[:-1]) if len(path.strip("/").split("/")) > 1 else None
        if parent_path:
            parent_key = host + "|" + kind + "|" + parent_path
            if parent_key in key_to_id:
                item["parent_catalog_id"] = key_to_id[parent_key]

    for key, ids in record_groups.items():
        catalog_id = key_to_id.get(key)
        if not catalog_id:
            continue
        for record_id in ids:
            if catalog_id not in records[record_id]["catalog_ids"]:
                records[record_id]["catalog_ids"].append(catalog_id)

    global_subject_catalogs = _add_global_subject_catalogs(pages, page_rows, records, catalogs)
    _reconcile_page_record_provenance(page_rows, records)
    global_typed_catalogs_by_type = _add_global_typed_entity_catalogs(page_rows, records, catalogs)
    registry_metrics = (
        validate_record_catalog_inputs(records, list(catalogs.values()))
        if include_identity_catalogs else {}
    )

    for item in records.values():
        item["source_urls"] = sorted(item["source_urls"])
        item["source_page_ids"] = sorted(item["source_page_ids"])
        item["catalog_ids"] = sorted(item["catalog_ids"])
        item["source_url"] = item["source_urls"][0] if item["source_urls"] else ""
        item["source_page_count"] = len(item["source_page_ids"])
        item["source_terms_status"] = "not_reviewed"
        item["rights_status"] = "publicly_accessible_not_cleared_for_redistribution"
        item["commercial_eligible"] = False

    record_list = sorted(records.values(), key=lambda x: (x["record_type"], x["title"].casefold(), x["record_id"]))
    catalog_list = sorted(catalogs.values(), key=lambda x: (x["catalog_type"], x["title"].casefold(), x["catalog_id"]))
    discovered_catalog_list = catalog_list
    catalog_coverage_by_source_page = _catalog_membership_coverage_by_source_page(page_rows, discovered_catalog_list)
    type_counts = dict(sorted(Counter(x["record_type"] for x in record_list).items()))
    source_total = max(source_total if isinstance(source_total, int) and source_total >= 0 else source_page_rows, source_page_rows)
    unique_source_total = max(len(pages), source_total - duplicate_source_page_rows)
    source_set_complete = len(pages) == unique_source_total
    source_row_coverage = (len(pages) / source_total * 100.0) if source_total else 0.0
    unique_coverage = (len(pages) / unique_source_total * 100.0) if unique_source_total else 0.0
    eligible_pages_analyzed = sum(1 for item in page_rows if item.get("eligible") is True)
    if eligible_pages_analyzed != eligible:
        raise ValueError("eligible page metrics do not match the analyzed page rows")
    eligible_coverage = 100.0 if source_set_complete else None
    eligibility_rate = (eligible / len(pages) * 100.0) if pages else 0.0
    source_row_deduplication = (duplicate_source_page_rows / source_page_rows * 100.0) if source_page_rows else 0.0
    page_refs = sum(len(x.get("source_page_ids", [])) for x in discovered_catalog_list)
    additional_catalog_page_associations = max(0, page_refs - len(discovered_catalog_list))
    average_catalog_page_associations_per_catalog = (
        page_refs / len(discovered_catalog_list) if discovered_catalog_list else 0.0
    )
    if include_identity_catalogs:
        identity_metrics, page_identity_catalogs, record_identity_catalogs = _build_identity_catalogs(
            page_rows, record_list, stream_catalogs=False
        )
    else:
        identity_metrics = {
            "page_owned_identity_catalogs": 0,
            "page_owned_identity_catalogs_with_records": 0,
            "page_owned_identity_catalogs_without_records": 0,
            "record_owned_identity_catalogs": 0,
            "record_related_catalogs": 0,
            "record_related_catalog_shared_catalog_references": 0,
            "identity_catalogs_total": 0,
        }
        page_identity_catalogs, record_identity_catalogs = [], []

    metrics = {
        "pages_analyzed": len(pages),
        "source_page_rows": source_page_rows,
        "unique_source_pages": len(pages),
        "duplicate_source_page_rows": duplicate_source_page_rows,
        "eligible_pages": eligible,
        "eligible_pages_analyzed": eligible_pages_analyzed,
        "source_index_unique_pages": unique_source_total,
        "eligibility_rate_percentage": round(eligibility_rate, 4),
        "source_row_coverage_percentage": round(source_row_coverage, 4),
        "source_row_deduplication_percentage": round(source_row_deduplication, 4),
        "eligible_page_coverage_status": "complete" if source_set_complete else "unknown_incomplete_source_set",
        "global_subject_catalogs": global_subject_catalogs,
        "global_typed_catalogs": sum(global_typed_catalogs_by_type.values()),
        "global_typed_catalogs_by_type": global_typed_catalogs_by_type,
        "global_typed_catalog_page_associations": sum(len(x.get("source_page_ids", [])) for x in discovered_catalog_list if x.get("catalog_origin") == "derived_from_global_typed_records"),
        "global_typed_catalog_record_associations": sum(len(x.get("record_ids", [])) for x in discovered_catalog_list if x.get("catalog_origin") == "derived_from_global_typed_records"),
        "catalogs_by_origin": dict(sorted(Counter(x.get("catalog_origin") or "unknown" for x in discovered_catalog_list).items())),
        "unique_catalogs_discovered": len(discovered_catalog_list),
        **catalog_coverage_by_source_page,
                "unique_catalogs_by_type": dict(sorted(Counter(x["catalog_type"] for x in discovered_catalog_list).items())),
        "source_declared_catalogs": sum(bool(x.get("is_source_declared_catalog")) for x in discovered_catalog_list),
        "derived_catalogs": sum(x.get("catalog_origin") in {"derived_from_repeated_records", "derived_from_global_typed_records"} for x in discovered_catalog_list),
        "content_list_catalogs": sum(x.get("catalog_origin") == "content_list_declared_collection" for x in discovered_catalog_list),
        "structured_schema_catalogs": sum(x.get("catalog_origin") == "structured_schema_collection" for x in discovered_catalog_list),
        "catalogs_with_records": sum(bool(x.get("record_ids")) for x in discovered_catalog_list),
        "catalogs_without_records": sum(not x.get("record_ids") for x in discovered_catalog_list),
        "catalogs_with_multiple_records": sum(len(x.get("record_ids", [])) >= 2 for x in discovered_catalog_list),
        "records_assigned_to_catalogs": sum(bool(x.get("catalog_ids")) for x in record_list),
        "unassigned_records": sum(not x.get("catalog_ids") for x in record_list),
        "records_with_provenance": sum(bool(x.get("source_urls") and x.get("source_page_ids")) for x in record_list),
        "records_with_timestamps": sum(x.get("last_seen_at") is not None for x in record_list),
        "source_terms_reviewed_records": sum(x.get("source_terms_status") != "not_reviewed" for x in record_list),
        "commercially_eligible_records": sum(bool(x.get("commercial_eligible")) for x in record_list),
        "catalog_page_associations": page_refs,
        "catalog_candidate_page_references": page_refs,
        "catalog_candidate_occurrences": page_refs,
        "additional_catalog_page_associations": additional_catalog_page_associations,
        "average_catalog_page_associations_per_catalog": round(average_catalog_page_associations_per_catalog, 4),
        # Legacy names retained for existing consumers; these count additional
        # page associations, not duplicate catalog entities.
        "duplicate_catalog_candidates": additional_catalog_page_associations,
        "duplicate_catalog_candidate_page_references": additional_catalog_page_associations,
        "subcatalogs_discovered": sum(bool(x["parent_catalog_id"]) for x in discovered_catalog_list),
        "catalog_definition_pages": sum(bool(x.get("catalog_definition")) for x in page_rows),
        "unique_records": len(record_list),
        "cross_host_record_merges": 0,
        "unique_entities": len({x.get("entity_id") for x in record_list if x.get("entity_id")}),
        "subject_page_records": sum(1 for x in record_list if x.get("record_type") == "subject"),
        "unique_subject_entities": len({x.get("entity_id") for x in record_list if x.get("record_type") == "subject" and x.get("entity_id")}),
        "unique_records_by_type": type_counts,
        "content_entity_mentions": content_entity_mentions,
        "content_extracted_unique_records": sum(1 for item in record_list if item.get("content_extracted")),
        "structured_product_pages": structured_product_pages,
        "structured_product_records": sum(1 for item in record_list if item.get("structured_product")),
        "structured_brand_records": sum(1 for item in record_list if item.get("structured_brand")),
        "structured_catalog_pages": structured_catalog_pages,
        "structured_catalog_lists": structured_catalog_list_count,
        "structured_catalog_items": structured_catalog_item_count,
        "structured_catalog_records": sum(1 for item in record_list if item.get("structured_catalog_item")),
        "structured_entity_pages": structured_entity_pages,
        "structured_entity_occurrences": structured_entity_occurrences,
        "structured_entity_records": sum(1 for item in record_list if item.get("structured_entity")),
        "structured_entity_records_by_type": dict(sorted(Counter(item.get("record_type") for item in record_list if item.get("structured_entity")).items())),
        "media_references": len(media_references),
        "unique_media_urls": len(media_urls),
        "records_staged": len(record_list),
        "records_published": 0,
        "catalogs_verified": 0,
        "pages_with_catalog_signals": pages_with_signals,
        "coverage_percentage": round(unique_coverage, 4),
        "unique_source_coverage_percentage": round(unique_coverage, 4),
        "eligible_page_coverage_percentage": round(eligible_coverage, 4) if eligible_coverage is not None else None,
        "eligible_unique_source_page_coverage_percentage": round(eligible_coverage, 4) if eligible_coverage is not None else None,
    }
    metrics.update(identity_metrics)
    metrics.update(registry_metrics)
    return {
        "schema_version": 1,
        "analysis_version": ANALYZER_VERSION,
        "strategy": "page-content-derived-catalog-candidates",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_index_pages": source_total,
        "source_index_updated_at": source_updated_at,
        "source_index_sha256": source_index_sha256,
        "metrics": metrics,
        "page_catalogs": page_identity_catalogs,
        "record_catalogs": record_identity_catalogs,
        "catalogs": catalog_list,
        "records": record_list,
        "pages": page_rows,
        "media_urls": sorted(media_urls),
        "media_references": sorted(media_references.values(), key=lambda x: (x["media_url"], x["source_page_id"])),
    }


def _record_timestamp(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError):
            return 0.0
    return 0.0


def _ensure_record_list(item: dict, key: str) -> list:
    value = item.get(key)
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        value = list(value)
    else:
        value = []
    item[key] = value
    return value


def _prepare_cross_host_record(item: dict) -> str:
    if not isinstance(item, dict):
        raise ValueError("host analysis produced a malformed record")
    record_id = item.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("host analysis produced a record without a stable record ID")
    for key in ("source_urls", "source_page_ids", "catalog_ids"):
        _ensure_record_list(item, key)
    if not isinstance(item.get("attributes"), dict):
        item["attributes"] = {}
    return record_id


def _merge_cross_host_record_into(current: dict, item: dict) -> int:
    current_id = _prepare_cross_host_record(current)
    incoming_id = _prepare_cross_host_record(item)
    if current_id != incoming_id:
        raise ValueError("cross-host record merge attempted with different record IDs")
    if current is item:
        return 0
    if current.get("canonical_entity_key") != item.get("canonical_entity_key"):
        raise ValueError("the same record ID maps to different canonical entity keys")

    incoming_is_newer = _record_timestamp(item.get("last_seen_at")) > _record_timestamp(current.get("last_seen_at"))
    if incoming_is_newer:
        current["last_seen_at"] = item.get("last_seen_at")
        if item.get("description"):
            current["description"] = item["description"]
        current["attributes"].update(item["attributes"])
    else:
        for key, value in item["attributes"].items():
            current["attributes"].setdefault(key, value)

    for key in ("source_urls", "source_page_ids", "catalog_ids"):
        target = _ensure_record_list(current, key)
        seen = set(target)
        for value in item[key]:
            if value not in seen:
                target.append(value)
                seen.add(value)
        target.sort()

    for key in ("structured_product", "structured_brand", "content_extracted", "structured_catalog_item", "structured_entity"):
        if item.get(key):
            current[key] = True
    current["commercial_eligible"] = False
    current["source_terms_status"] = "not_reviewed"
    return 1


def _finalize_cross_host_record_map(merged: dict[str, dict]) -> dict[str, dict]:
    for item in merged.values():
        for key in ("source_urls", "source_page_ids", "catalog_ids"):
            values = _ensure_record_list(item, key)
            values[:] = sorted(set(values))
        item["source_url"] = item["source_urls"][0] if item["source_urls"] else ""
        item["source_page_count"] = len(item["source_page_ids"])
    return merged


def _merge_cross_host_records(records: list[dict]) -> tuple[dict[str, dict], int]:
    """Merge duplicate canonical records while retaining the first record object."""
    merged: dict[str, dict] = {}
    merge_count = 0
    for item in records:
        record_id = _prepare_cross_host_record(item)
        current = merged.get(record_id)
        if current is None:
            merged[record_id] = item
        else:
            merge_count += _merge_cross_host_record_into(current, item)
    return _finalize_cross_host_record_map(merged), merge_count

def _analyze_host_partition(host_pages: list[dict]) -> dict:
    """CPU-bound worker entry point; kept module-level so process workers can pickle it."""
    return analyze_pages(
        host_pages,
        source_total=len(host_pages),
        include_identity_catalogs=False,
    )


def analyze_pages_incremental(
    pages: list[dict],
    source_total: int | None = None,
    source_updated_at: str | None = None,
    source_index_sha256: str | None = None,
    cache_dir: Path | None = None,
    progress: bool = False,
    cache_only: bool = False,
    workers: int = 4,
) -> dict:
    """Reuse per-host analysis shards when that host's indexed pages are unchanged.

    Catalog IDs remain host-scoped; records with vetted external identifiers can
    merge across host partitions without merging generic same-title entities.
    Global typed directories are built only after all host partitions are merged.
    """
    source_page_rows = len(pages)
    pages, duplicate_source_page_rows = _dedupe_source_pages(pages)
    cache_dir = cache_dir or (DEFAULT_OUTPUT.parent / ".page-derived-catalog-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[dict]] = defaultdict(list)
    for page in pages:
        url = canonical_url(page.get("url")) if isinstance(page, dict) else None
        host = urlsplit(url).hostname if url else None
        grouped[host or "_invalid_public_url"].append(page)
    all_catalogs, all_page_rows = [], []
    all_records: dict[str, dict] = {}
    cross_host_record_merges = 0
    all_media: set[str] = set()
    all_media_references = []
    content_entity_mentions = 0
    structured_catalog_lists = 0
    structured_catalog_items = 0
    eligible = signals = 0
    reused = rebuilt = 0
    host_count = len(grouped)
    analysis_started = time.monotonic()
    if progress:
        print(json.dumps({
            "stage": "catalog_analysis_start",
            "unique_pages": len(pages),
            "host_count": host_count,
            "cache_dir": str(cache_dir),
        }, sort_keys=True), flush=True)
    workers = max(1, min(int(workers), os.cpu_count() or 1, max(1, host_count)))
    max_inflight = max(workers, workers * 2)
    executor = ProcessPoolExecutor(max_workers=workers) if workers > 1 else None
    pending = {}

    def consume_host(task: dict, shard: dict, cache_status: str) -> None:
        nonlocal rebuilt, cross_host_record_merges
        nonlocal content_entity_mentions, structured_catalog_lists, structured_catalog_items, eligible, signals
        host = task["host"]
        host_pages = task["host_pages"]
        host_index = task["host_index"]
        host_started = task["host_started"]
        if cache_status == "rebuilt":
            raw = json.dumps({
                "analyzer_version": ANALYZER_VERSION,
                "input_sha256": task["digest"],
                "analysis": shard,
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            temp = task["cache_path"].with_suffix(".tmp")
            temp.write_bytes(gzip.compress(raw, compresslevel=6, mtime=0))
            temp.replace(task["cache_path"])
            rebuilt += 1
        if progress:
            print(json.dumps({
                "stage": "catalog_host_analysis_complete",
                "host": host,
                "host_index": host_index,
                "host_count": host_count,
                "host_page_count": len(host_pages),
                "cache_status": cache_status,
                "catalogs": len(shard["catalogs"]),
                "records": len(shard["records"]),
                "eligible_pages": shard["metrics"]["eligible_pages"],
                "pages_with_catalog_signals": shard["metrics"]["pages_with_catalog_signals"],
                "elapsed_seconds": round(time.monotonic() - host_started, 3),
                "analysis_elapsed_seconds": round(time.monotonic() - analysis_started, 3),
                "cache_reused_hosts": reused,
                "cache_rebuilt_hosts": rebuilt,
                "workers": workers,
            }, sort_keys=True), flush=True)
        if not cache_only:
            all_catalogs.extend(shard["catalogs"])
            for item in shard["records"]:
                record_id = _prepare_cross_host_record(item)
                current = all_records.get(record_id)
                if current is None:
                    all_records[record_id] = item
                else:
                    cross_host_record_merges += _merge_cross_host_record_into(current, item)
            all_page_rows.extend(shard["pages"])
            all_media.update(shard["media_urls"])
            all_media_references.extend(shard.get("media_references", []))
            content_entity_mentions += shard["metrics"].get("content_entity_mentions", 0)
            structured_catalog_lists += shard["metrics"].get("structured_catalog_lists", 0)
            structured_catalog_items += shard["metrics"].get("structured_catalog_items", 0)
            eligible += shard["metrics"]["eligible_pages"]
            signals += shard["metrics"]["pages_with_catalog_signals"]

    def drain_one() -> None:
        if not pending:
            return
        completed, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
        for future in completed:
            task = pending.pop(future)
            consume_host(task, future.result(), "rebuilt")

    try:
        for host_index, (host, host_pages) in enumerate(sorted(grouped.items()), start=1):
            host_started = time.monotonic()
            payload = json.dumps(host_pages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha256(payload).hexdigest()
            cache_path = cache_dir / (hashlib.sha256(host.encode("utf-8")).hexdigest()[:32] + ".json.gz")
            task = {
                "host": host,
                "host_pages": host_pages,
                "host_index": host_index,
                "host_started": host_started,
                "digest": digest,
                "cache_path": cache_path,
            }
            shard = None
            if cache_path.exists():
                try:
                    cached = json.loads(gzip.decompress(cache_path.read_bytes()).decode("utf-8"))
                    if cached.get("analyzer_version") == ANALYZER_VERSION and cached.get("input_sha256") == digest:
                        shard = cached.get("analysis")
                        reused += 1
                except (OSError, ValueError, json.JSONDecodeError):
                    shard = None
            if shard is not None:
                consume_host(task, shard, "reused")
                continue
            if executor is None:
                shard = _analyze_host_partition(host_pages)
                consume_host(task, shard, "rebuilt")
            else:
                pending[executor.submit(_analyze_host_partition, host_pages)] = task
                if len(pending) >= max_inflight:
                    drain_one()
        while pending:
            drain_one()
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
    if cache_only:
        return {
            "cache_only": True,
            "host_count": host_count,
            "cache_reused_hosts": reused,
            "cache_rebuilt_hosts": rebuilt,
            "unique_pages": len(pages),
            "cache_files": len(list(cache_dir.glob("*.json.gz"))),
        }
    _finalize_cross_host_record_map(all_records)
    if progress:
        print(json.dumps({
            "stage": "catalog_global_reconciliation_start",
            "pages": len(pages),
            "records": len(all_records),
            "catalogs": len(all_catalogs),
        }, sort_keys=True), flush=True)
    global_started = time.monotonic()
    global_subject_catalogs = _add_global_subject_catalogs(pages, all_page_rows, all_records, all_catalogs)
    if progress:
        print(json.dumps({
            "stage": "catalog_global_subjects_complete",
            "new_catalogs": global_subject_catalogs,
            "records": len(all_records),
            "elapsed_seconds": round(time.monotonic() - global_started, 3),
        }, sort_keys=True), flush=True)
    _reconcile_page_record_provenance(all_page_rows, all_records)
    global_typed_catalogs_by_type = _add_global_typed_entity_catalogs(all_page_rows, all_records, all_catalogs)
    registry_metrics = validate_record_catalog_inputs(all_records, all_catalogs)
    if progress:
        print(json.dumps({
            "stage": "catalog_global_typed_catalogs_complete",
            "catalogs_by_type": global_typed_catalogs_by_type,
            "records": len(all_records),
            "elapsed_seconds": round(time.monotonic() - global_started, 3),
        }, sort_keys=True), flush=True)
    identity_started = time.monotonic()
    if progress:
        print(json.dumps({
            "stage": "catalog_identity_sidecars_start",
            "pages": len(all_page_rows),
            "records": len(all_records),
        }, sort_keys=True), flush=True)
    identity_metrics, page_identity_catalogs, record_identity_catalogs = _build_identity_catalogs(
        all_page_rows, all_records, stream_catalogs=True
    )
    if progress:
        print(json.dumps({
            "stage": "catalog_identity_sidecars_complete",
            "page_identity_catalogs": identity_metrics["page_owned_identity_catalogs"],
            "record_identity_catalogs": identity_metrics["record_owned_identity_catalogs"],
            "elapsed_seconds": round(time.monotonic() - identity_started, 3),
        }, sort_keys=True), flush=True)
    # Keep the canonical record map through all global reconciliation passes.
    # The sidecar generators retain this map and stream one identity row at a time.
    sort_started = time.monotonic()
    if progress:
        print(json.dumps({
            "stage": "catalog_snapshot_sort_start",
            "pages": len(all_page_rows),
            "records": len(all_records),
            "catalogs": len(all_catalogs),
        }, sort_keys=True), flush=True)
    all_records = list(all_records.values())
    all_catalogs.sort(key=lambda x: (x["catalog_type"], x["title"].casefold(), x["catalog_id"]))
    all_records.sort(key=lambda x: (x["record_type"], x["title"].casefold(), x["record_id"]))
    all_page_rows.sort(key=lambda x: (x.get("url") or "", x.get("page_id") or ""))
    if progress:
        print(json.dumps({
            "stage": "catalog_snapshot_sort_complete",
            "elapsed_seconds": round(time.monotonic() - sort_started, 3),
        }, sort_keys=True), flush=True)
    metrics_started = time.monotonic()
    _emit_progress(
        progress,
        "catalog_metrics_start",
        pages=len(pages),
        eligible_pages=eligible,
        catalogs=len(all_catalogs),
        records=len(all_records),
    )
    source_total = max(source_total if isinstance(source_total, int) and source_total >= 0 else source_page_rows, source_page_rows)
    unique_source_total = max(len(pages), source_total - duplicate_source_page_rows)
    source_set_complete = len(pages) == unique_source_total
    source_row_coverage = (len(pages) / source_total * 100.0) if source_total else 0.0
    unique_coverage = (len(pages) / unique_source_total * 100.0) if unique_source_total else 0.0
    eligible_pages_analyzed = sum(1 for item in all_page_rows if item.get("eligible") is True)
    if eligible_pages_analyzed != eligible:
        raise ValueError("eligible page metrics do not match the analyzed page rows")
    eligible_coverage = 100.0 if source_set_complete else None
    eligibility_rate = (eligible / len(pages) * 100.0) if pages else 0.0
    source_row_deduplication = (duplicate_source_page_rows / source_page_rows * 100.0) if source_page_rows else 0.0
    discovered_catalogs = all_catalogs
    catalog_coverage_by_source_page = _catalog_membership_coverage_by_source_page(
        all_page_rows, discovered_catalogs, progress=progress
    )
    page_refs = sum(len(x.get("source_page_ids", [])) for x in discovered_catalogs)
    type_counts = dict(sorted(Counter(x["record_type"] for x in all_records).items()))
    metrics = {
        "pages_analyzed": len(pages),
        "source_page_rows": source_page_rows,
        "unique_source_pages": len(pages),
        "duplicate_source_page_rows": duplicate_source_page_rows,
        "eligible_pages": eligible,
        "eligible_pages_analyzed": eligible_pages_analyzed,
        "source_index_unique_pages": unique_source_total,
        "eligibility_rate_percentage": round(eligibility_rate, 4),
        "source_row_coverage_percentage": round(source_row_coverage, 4),
        "source_row_deduplication_percentage": round(source_row_deduplication, 4),
        "eligible_page_coverage_status": "complete" if source_set_complete else "unknown_incomplete_source_set",
        "global_subject_catalogs": global_subject_catalogs,
        "global_typed_catalogs": sum(global_typed_catalogs_by_type.values()),
        "global_typed_catalogs_by_type": global_typed_catalogs_by_type,
        "global_typed_catalog_page_associations": sum(len(x.get("source_page_ids", [])) for x in discovered_catalogs if x.get("catalog_origin") == "derived_from_global_typed_records"),
        "global_typed_catalog_record_associations": sum(len(x.get("record_ids", [])) for x in discovered_catalogs if x.get("catalog_origin") == "derived_from_global_typed_records"),
        "catalogs_by_origin": dict(sorted(Counter(x.get("catalog_origin") or "unknown" for x in discovered_catalogs).items())),
        "unique_catalogs_discovered": len(discovered_catalogs),
        **catalog_coverage_by_source_page,
        "unique_catalogs_by_type": dict(sorted(Counter(x["catalog_type"] for x in discovered_catalogs).items())),
        "source_declared_catalogs": sum(bool(x.get("is_source_declared_catalog")) for x in discovered_catalogs),
        "derived_catalogs": sum(x.get("catalog_origin") in {"derived_from_repeated_records", "derived_from_global_typed_records"} for x in discovered_catalogs),
        "content_list_catalogs": sum(x.get("catalog_origin") == "content_list_declared_collection" for x in discovered_catalogs),
        "structured_schema_catalogs": sum(x.get("catalog_origin") == "structured_schema_collection" for x in discovered_catalogs),
        "catalogs_with_records": sum(bool(x.get("record_ids")) for x in discovered_catalogs),
        "catalogs_without_records": sum(not x.get("record_ids") for x in discovered_catalogs),
        "catalogs_with_multiple_records": sum(len(x.get("record_ids", [])) >= 2 for x in discovered_catalogs),
        "records_assigned_to_catalogs": sum(bool(x.get("catalog_ids")) for x in all_records),
        "unassigned_records": sum(not x.get("catalog_ids") for x in all_records),
        "records_with_provenance": sum(bool(x.get("source_urls") and x.get("source_page_ids")) for x in all_records),
        "records_with_timestamps": sum(x.get("last_seen_at") is not None for x in all_records),
        "source_terms_reviewed_records": sum(x.get("source_terms_status") != "not_reviewed" for x in all_records),
        "commercially_eligible_records": sum(bool(x.get("commercial_eligible")) for x in all_records),
        "catalog_page_associations": page_refs,
        "catalog_page_associations": page_refs,
        "catalog_candidate_page_references": page_refs,
        "catalog_candidate_occurrences": page_refs,
        "duplicate_catalog_candidates": max(0, page_refs - len(discovered_catalogs)),
        "duplicate_catalog_candidate_page_references": max(0, page_refs - len(discovered_catalogs)),
        "subcatalogs_discovered": sum(bool(x["parent_catalog_id"]) for x in discovered_catalogs),
        "catalog_definition_pages": sum(bool(x.get("catalog_definition")) for x in all_page_rows),
        "unique_records": len(all_records),
        "cross_host_record_merges": cross_host_record_merges,
        "unique_entities": len({x.get("entity_id") for x in all_records if x.get("entity_id")}),
        "subject_page_records": sum(1 for x in all_records if x.get("record_type") == "subject"),
        "unique_subject_entities": len({x.get("entity_id") for x in all_records if x.get("record_type") == "subject" and x.get("entity_id")}),
        "unique_records_by_type": type_counts,
        "content_entity_mentions": content_entity_mentions,
        "content_extracted_unique_records": sum(1 for item in all_records if item.get("content_extracted")),
        "structured_product_pages": sum(1 for item in all_page_rows if item.get("structured_product")),
        "structured_product_records": sum(1 for item in all_records if item.get("structured_product")),
        "structured_brand_records": sum(1 for item in all_records if item.get("structured_brand")),
        "structured_catalog_pages": sum(1 for item in all_page_rows if item.get("structured_catalog_list_count", 0) > 0),
        "structured_catalog_lists": structured_catalog_lists,
        "structured_catalog_items": structured_catalog_items,
        "structured_catalog_records": sum(1 for item in all_records if item.get("structured_catalog_item")),
        "media_references": len({(x["source_page_id"], x["media_url"]) for x in all_media_references}),
        "unique_media_urls": len(all_media), "records_staged": len(all_records),
        "records_published": 0, "catalogs_verified": 0,
        "pages_with_catalog_signals": signals,
        "coverage_percentage": round(unique_coverage, 4),
        "unique_source_coverage_percentage": round(unique_coverage, 4),
        "eligible_page_coverage_percentage": round(eligible_coverage, 4) if eligible_coverage is not None else None,
        "eligible_unique_source_page_coverage_percentage": round(eligible_coverage, 4) if eligible_coverage is not None else None,
        "host_partitions_reused": reused, "host_partitions_rebuilt": rebuilt,
    }
    metrics.update(identity_metrics)
    metrics.update(registry_metrics)
    _emit_progress(
        progress,
        "catalog_metrics_complete",
        pages=len(pages),
        eligible_pages=eligible,
        catalogs=len(all_catalogs),
        records=len(all_records),
        elapsed_seconds=round(time.monotonic() - metrics_started, 3),
    )
    return {
        "schema_version": 1, "analysis_version": ANALYZER_VERSION,
        "strategy": "incremental-host-partitioned-page-content-derived-catalog-candidates",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_index_pages": source_total, "source_index_updated_at": source_updated_at,
        "source_index_sha256": source_index_sha256, "metrics": metrics,
        "page_catalogs": page_identity_catalogs,
        "record_catalogs": record_identity_catalogs,
        "catalogs": all_catalogs,
        "records": all_records, "pages": all_page_rows,
        "media_urls": sorted(all_media),
        "media_references": sorted(
            {(x["source_page_id"], x["media_url"]): x for x in all_media_references}.values(),
            key=lambda x: (x["media_url"], x["source_page_id"]),
        ),
    }


def _searchable_attribute_text(attributes: object) -> str:
    if not isinstance(attributes, dict):
        return ""
    searchable = {"brand", "model", "sku", "mpn", "gtin", "manufacturer", "category"}
    return " ".join(
        str(value) for key, value in attributes.items()
        if str(key).casefold() in searchable and isinstance(value, (str, int, float))
    )


def search_catalog_network(query: str, analysis: dict, limit: int = 10) -> list[dict]:
    tokens = list(dict.fromkeys(_norm(query).split()))
    if not tokens or limit <= 0:
        return []
    token_set = set(tokens)
    query_phrase = " ".join(tokens)
    records = {x["record_id"]: x for x in analysis.get("records", [])}
    product_types = {"product", "brand", "model"}
    location_types = {"place", "business", "service", "organization", "dataset"}
    content_types = {"article", "resource", "media", "subject"}
    product_terms = {
        "product", "products", "model", "models", "watch", "watches",
        "buy", "shop", "retailer", "retailers", "dealer", "dealers",
        "price", "prices", "reference", "references",
    }
    business_terms = {
        "business", "businesses", "restaurant", "restaurants", "hotel",
        "hotels", "store", "stores", "shop", "shops", "venue", "venues",
        "dealer", "dealers",
    }
    event_terms = {
        "event", "events", "concert", "concerts", "festival", "festivals",
        "calendar", "schedule", "schedules", "grand", "prix",
    }
    content_intent = bool(token_set & CONTENT_INTENT_TOKENS)
    event_intent = bool(token_set & event_terms)
    business_intent = bool(token_set & business_terms)
    product_term_intent = bool(token_set & product_terms)

    def query_matches_record(record: dict) -> bool:
        title_tokens = set(_norm(record.get("title", "")).split())
        description_tokens = set(_norm(record.get("description", "")).split())
        attribute_tokens = set(_norm(_searchable_attribute_text(record.get("attributes", {}))).split())
        return token_set.issubset(title_tokens | description_tokens | attribute_tokens)

    global_product_match = any(
        str(record.get("record_type", "")).casefold() in product_types
        and query_matches_record(record)
        for record in records.values()
    )
    global_place_match = any(
        str(record.get("record_type", "")).casefold() == "place"
        and query_matches_record(record)
        for record in records.values()
    )
    product_intent = not content_intent and not business_intent and (product_term_intent or global_product_match)
    geo_intent = (
        len(tokens) >= 2 and global_place_match
        and not content_intent and not event_intent and not business_intent
    )
    location_business_intent = business_intent and not content_intent
    results = []
    for catalog in analysis.get("catalogs", []):
        if catalog.get("public_search_allowed") is False:
            continue
        related = [records[x] for x in catalog.get("record_ids", []) if x in records]
        catalog_text = _norm(" ".join((catalog.get("title", ""), catalog.get("subject", ""))))
        catalog_tokens = set(catalog_text.split())
        catalog_match = token_set.issubset(catalog_tokens)
        record_type = str(catalog.get("record_type", "")).casefold()
        content_record = record_type in content_types
        # A derived subject catalog represents its own recurring topic, not
        # every topic mentioned by one of its member-page titles. Keep generic
        # subject catalogs out of unrelated searches (e.g. "committed" for Rolex).
        if (
            record_type == "subject"
            and catalog.get("catalog_origin") == "derived_from_repeated_records"
        ):
            subject_tokens = set(_norm(catalog.get("subject", "")).split())
            if not subject_tokens.intersection(token_set):
                continue
        matched = []
        for record in related:
            title_norm = _norm(record.get("title", ""))
            title_tokens = set(title_norm.split())
            description_tokens = set(_norm(record.get("description", "")).split())
            attribute_tokens = set(_norm(_searchable_attribute_text(record.get("attributes", {}))).split())
            title_match = token_set.issubset(title_tokens)
            if content_record and not content_intent and not title_match:
                continue
            combined_tokens = catalog_tokens | title_tokens | attribute_tokens
            if not content_record or content_intent:
                combined_tokens |= description_tokens
            if not token_set.issubset(combined_tokens):
                continue
            score = 20
            if title_match:
                score += 40
            if query_phrase and query_phrase in title_norm:
                score += 10
            score += 2 * len(token_set & description_tokens)
            score += 4 * len(token_set & attribute_tokens)
            matched.append((score, record))
        if not matched:
            continue
        ranked = sorted(matched, key=lambda x: (-x[0], x[1]["title"].casefold()))[:5]
        matched_types = {str(record.get("record_type", "")).casefold() for _, record in ranked}
        catalog_type = str(catalog.get("catalog_type", "")).casefold()
        record_scores = [score for score, _record in ranked]
        aggregate_record_score = max(record_scores) + min(30, sum(record_scores) - max(record_scores))
        catalog_score = 100 + (10 * len(tokens)) if catalog_match else 0

        type_bonus = 0
        if product_intent:
            if matched_types & product_types:
                type_bonus = 180
            elif matched_types & content_types:
                type_bonus = -100
        elif geo_intent:
            if catalog_type == "geographic" and "place" in matched_types:
                type_bonus = 180
            elif catalog_type == "business_directory" and "business" in matched_types:
                type_bonus = 145
            elif catalog_type == "service_directory" and "service" in matched_types:
                type_bonus = 140
            elif catalog_type == "organization_directory" and "organization" in matched_types:
                type_bonus = 110
            elif catalog_type == "events" and "event" in matched_types:
                type_bonus = 60
            elif matched_types & content_types:
                type_bonus = -100
        elif location_business_intent:
            if catalog_type == "business_directory" and "business" in matched_types:
                type_bonus = 180
            elif catalog_type == "service_directory" and "service" in matched_types:
                type_bonus = 160
            elif catalog_type == "geographic" and "place" in matched_types:
                type_bonus = 100
            elif matched_types & content_types:
                type_bonus = -80
        elif event_intent:
            if catalog_type == "events" and "event" in matched_types:
                type_bonus = 180
            elif matched_types & content_types:
                type_bonus = -80
        else:
            if catalog_type == "geographic":
                type_bonus = 70 if len(tokens) >= 2 and "place" in matched_types else -20
            elif catalog_type == "commerce":
                type_bonus = 50 if matched_types & product_types else -20
            elif catalog_type == "business_directory":
                type_bonus = 40 if "business" in matched_types else -15
            elif catalog_type == "service_directory":
                type_bonus = 40 if "service" in matched_types else -15

        if product_intent and matched_types & product_types:
            relevance_class = "typed_product_match"
        elif geo_intent and matched_types & location_types:
            relevance_class = "typed_location_match"
        elif geo_intent and "event" in matched_types:
            relevance_class = "related_event_match"
        elif location_business_intent and matched_types & {"business", "service"}:
            relevance_class = "typed_business_match"
        elif event_intent and "event" in matched_types:
            relevance_class = "typed_event_match"
        elif matched_types & content_types:
            relevance_class = "related_mention"
        elif catalog_match:
            relevance_class = "catalog_match"
        else:
            relevance_class = "record_match"
        query_intent = (
            "product" if product_intent else
            "location" if geo_intent else
            "business" if location_business_intent else
            "event" if event_intent else
            "content" if content_intent else
            "general"
        )
        relevance_label = {
            "typed_product_match": "Product or model match",
            "typed_location_match": "Place or local directory match",
            "typed_business_match": "Business or service match",
            "typed_event_match": "Event catalog match",
            "related_event_match": "Related event mention for this location",
            "related_mention": "Related mention, not a dedicated catalog match",
            "catalog_match": "Catalog title match",
            "record_match": "Record match",
        }[relevance_class]
        results.append({
            "catalog_id": catalog["catalog_id"], "title": catalog["title"],
            "catalog_type": catalog["catalog_type"], "record_type": catalog.get("record_type"),
            "subject": catalog.get("subject"), "source_host": catalog.get("source_host"),
            "source_url": catalog.get("source_url"),
            "catalog_origin": catalog.get("catalog_origin", "unknown"),
            "is_source_declared_catalog": bool(catalog.get("is_source_declared_catalog")),
            "evidence_strength": catalog.get("evidence_strength", "unknown"),
            "catalog_status": catalog.get("catalog_status", catalog.get("status")),
            "source_terms_status": catalog.get("source_terms_status", "not_reviewed"),
            "rights_status": catalog.get("rights_status", "publicly_accessible_not_cleared_for_redistribution"),
            "commercial_eligible": bool(catalog.get("commercial_eligible", False)),
            "verified": bool(catalog.get("verified", False)),
            "status": catalog.get("status", "candidate_needs_source_validation"),
            "match_scope": "catalog" if catalog_match else "records",
            "query_intent": query_intent,
            "relevance_class": relevance_class,
            "relevance_label": relevance_label,
            "score": catalog_score + type_bonus + aggregate_record_score,
            "record_count": len(related),
            "source_page_count": catalog.get("source_page_count", len(catalog.get("source_page_ids", []))),
            "matched_records": [{
                "record_id": record["record_id"], "entity_id": record.get("entity_id"),
                "title": record["title"], "record_type": record["record_type"],
                "description": record.get("description", ""),
                "attributes": record.get("attributes", {}),
                "source_url": record.get("source_url", ""),
                "source_urls": record.get("source_urls", []),
                "source_page_count": record.get("source_page_count", 0),
                "last_seen_at": record.get("last_seen_at"),
            } for _, record in ranked],
        })
    return sorted(results, key=lambda x: (-x["score"], -len(x["matched_records"]), x["title"].casefold()))[:limit]


def search_source_page_evidence(query: str, pages: list[dict], limit: int = 5) -> list[dict]:
    """Return bounded source-page evidence without promoting snippets to catalogs."""
    tokens = set(_norm(query).split())
    if not tokens or limit <= 0:
        return []
    matches = []
    for page in pages:
        if not isinstance(page, dict) or page.get("robots_allowed") is False:
            continue
        url = canonical_url(page.get("url"))
        if not url:
            continue
        title = _title(page.get("title"))
        description = re.sub(r"\s+", " ", str(page.get("description") or "")).strip()
        body = re.sub(r"\s+", " ", str(page.get("text") or "")).strip()
        combined = set(_norm(" ".join((title, description, body))).split())
        if not tokens.issubset(combined):
            continue
        title_tokens = set(_norm(title).split())
        score = 20 + (30 if tokens.issubset(title_tokens) else 0)
        score += 3 * len(tokens & set(_norm(description).split()))
        matches.append({
            "url": url, "title": title, "lane": page.get("lane"),
            "matched_in_title": tokens.issubset(title_tokens),
            "snippet": (description or body)[:280],
            "score": score,
        })
    matches.sort(key=lambda x: (-x["score"], x["title"].casefold(), x["url"]))
    return matches[:limit]




def _normalized_policy_host(value: object) -> str:
    if not isinstance(value, str):
        return ""
    host = value.strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _policy_hosts_from_urls(urls: object) -> set[str]:
    hosts = set()
    if not isinstance(urls, list):
        return hosts
    for value in urls:
        if not isinstance(value, str):
            continue
        try:
            host = _normalized_policy_host(urlsplit(value).hostname or "")
        except ValueError:
            host = ""
        if host:
            hosts.add(host)
    return hosts


def _policy_host_matches(source_host: str, aliases: set[str]) -> bool:
    return any(
        source_host == alias or source_host.endswith("." + alias)
        for alias in aliases if alias
    )


def apply_source_policy_reviews(
    analysis: dict,
    policy_path: Path = DEFAULT_SOURCE_POLICY_REVIEWS,
) -> dict:
    """Annotate matching source-level policy reviews without clearing record-level rights."""
    raw = Path(policy_path).read_bytes()
    register = json.loads(raw.decode("utf-8"))
    policy = register.get("policy") if isinstance(register, dict) else None
    reviews = register.get("reviews") if isinstance(register, dict) else None
    if (
        register.get("schema_version") != 1
        or not isinstance(register.get("reviewed_at"), str)
        or not register.get("reviewed_at")
        or not isinstance(policy, dict)
        or policy.get("default_status") != "candidate_only"
        or policy.get("record_level_clearance") != "not_reviewed"
        or policy.get("commercial_eligibility") is not False
        or policy.get("republication") != "not_cleared"
        or not isinstance(reviews, list)
    ):
        raise ValueError("source policy review register must remain conditional and deny-by-default")

    normalized_reviews = []
    for review in reviews:
        if not isinstance(review, dict):
            raise ValueError("source policy review entry is malformed")
        host = _normalized_policy_host(review.get("host"))
        api_host = _normalized_policy_host(review.get("api_host"))
        evidence_urls = review.get("evidence_urls")
        if (
            not host
            or not isinstance(review.get("status"), str)
            or not review.get("status")
            or review.get("record_level_clearance") != "not_reviewed"
            or review.get("commercial_eligibility") is not False
            or not isinstance(evidence_urls, list)
            or not evidence_urls
        ):
            raise ValueError("source policy review entry cannot grant record-level clearance")
        safe_evidence = []
        for evidence_url in evidence_urls:
            if not isinstance(evidence_url, str):
                raise ValueError("source policy evidence URL is malformed")
            parsed = urlsplit(evidence_url)
            if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("source policy evidence must use credential-free HTTPS URLs")
            safe_evidence.append(evidence_url)
        normalized_reviews.append({
            "host": host,
            "aliases": {host, api_host},
            "status": review["status"],
            "evidence_urls": sorted(set(safe_evidence)),
        })

    matched_review_hosts = set()

    def annotate(item: dict, source_hosts: set[str]) -> str:
        matched = []
        matched_source_hosts = set()
        for review in normalized_reviews:
            covered = {
                host for host in source_hosts
                if _policy_host_matches(host, review["aliases"])
            }
            if covered:
                matched.append(review)
                matched_source_hosts.update(covered)
                matched_review_hosts.add(review["host"])
        unmatched_hosts = sorted(source_hosts - matched_source_hosts)
        matched_hosts = sorted({review["host"] for review in matched})
        if not matched:
            status = "not_reviewed"
        elif unmatched_hosts:
            status = "partial_source_review"
        else:
            status = "conditional_source_review"
        item.update({
            "source_policy_review_status": status,
            "source_policy_review_hosts": matched_hosts,
            "source_policy_review_categories": sorted({review["status"] for review in matched}),
            "source_policy_review_evidence_urls": sorted({
                url for review in matched for url in review["evidence_urls"]
            }),
            "source_policy_review_unmatched_hosts": unmatched_hosts,
            "source_policy_reviewed_at": register["reviewed_at"] if matched else None,
            "source_policy_review_scope": "source-level-only" if matched else "none",
            "record_level_clearance": "not_reviewed",
            "source_terms_status": "not_reviewed",
            "rights_status": "publicly_accessible_not_cleared_for_redistribution",
            "commercial_eligible": False,
        })
        return status

    records = analysis.get("records", [])
    catalogs = analysis.get("catalogs", [])
    if not isinstance(records, list) or not isinstance(catalogs, list):
        raise ValueError("source policy annotation requires record and catalog lists")

    for record in records:
        urls = record.get("source_urls", [])
        if not urls and record.get("source_url"):
            urls = [record["source_url"]]
        source_hosts = _policy_hosts_from_urls(urls)
        if record.get("source_host"):
            host = _normalized_policy_host(record["source_host"])
            if host:
                source_hosts.add(host)
        annotate(record, source_hosts)

    for catalog in catalogs:
        urls = [catalog.get("source_url")] if catalog.get("source_url") else []
        source_hosts = _policy_hosts_from_urls(urls)
        if catalog.get("source_host"):
            host = _normalized_policy_host(catalog["source_host"])
            if host:
                source_hosts.add(host)
        annotate(catalog, source_hosts)

    metrics = analysis.setdefault("metrics", {})
    metrics.update({
        "records_with_conditional_source_policy_review": sum(
            item.get("source_policy_review_status") == "conditional_source_review" for item in records
        ),
        "records_with_partial_source_policy_review": sum(
            item.get("source_policy_review_status") == "partial_source_review" for item in records
        ),
        "catalogs_with_conditional_source_policy_review": sum(
            item.get("source_policy_review_status") == "conditional_source_review" for item in catalogs
        ),
        "catalogs_with_partial_source_policy_review": sum(
            item.get("source_policy_review_status") == "partial_source_review" for item in catalogs
        ),
        "source_policy_review_hosts_matched": sorted(matched_review_hosts),
        "source_policy_review_register_entries": len(normalized_reviews),
        "source_terms_reviewed_records": sum(
            item.get("source_terms_status") != "not_reviewed" for item in records
        ),
        "commercially_eligible_records": sum(bool(item.get("commercial_eligible")) for item in records),
    })
    analysis["source_policy_review"] = {
        "schema_version": 1,
        "register_path": "data/source-policy-reviews.json",
        "register_sha256": hashlib.sha256(raw).hexdigest(),
        "reviewed_at": register["reviewed_at"],
        "review_count": len(normalized_reviews),
        "matched_hosts": sorted(matched_review_hosts),
        "scope": "source-level-only",
        "record_level_clearance": "not_reviewed",
        "commercial_eligibility": False,
        "republication": "not_cleared",
    }
    return analysis


def _write_gzip(
    path: Path,
    payload: dict,
    progress_label: str | None = None,
    progress_interval_seconds: int = 60,
) -> tuple[int, str]:
    """Write deterministic gzip JSON incrementally without duplicating the full payload in RAM."""
    started = time.monotonic()
    last_progress = started
    uncompressed_bytes = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    with temp.open("wb") as raw_file:
        with gzip.GzipFile(
            fileobj=raw_file,
            mode="wb",
            filename="",
            compresslevel=9,
            mtime=0,
        ) as compressed_file:
            for chunk in encoder.iterencode(payload):
                encoded = chunk.encode("utf-8")
                compressed_file.write(encoded)
                uncompressed_bytes += len(encoded)
                now = time.monotonic()
                if progress_label and now - last_progress >= progress_interval_seconds:
                    _emit_progress(
                        True,
                        progress_label + "_progress",
                        phase="compress",
                        uncompressed_bytes=uncompressed_bytes,
                        elapsed_seconds=round(now - started, 3),
                    )
                    last_progress = now
            compressed_file.write(b"\n")
    temp.replace(path)

    digest = hashlib.sha256()
    hashed_bytes = 0
    with path.open("rb") as compressed_file:
        for chunk in iter(lambda: compressed_file.read(1024 * 1024), b""):
            digest.update(chunk)
            hashed_bytes += len(chunk)
            now = time.monotonic()
            if progress_label and now - last_progress >= progress_interval_seconds:
                _emit_progress(
                    True,
                    progress_label + "_progress",
                    phase="hash",
                    hashed_bytes=hashed_bytes,
                    elapsed_seconds=round(now - started, 3),
                )
                last_progress = now
    size = path.stat().st_size
    result_digest = digest.hexdigest()
    _emit_progress(
        bool(progress_label),
        (progress_label + "_complete") if progress_label else "",
        uncompressed_bytes=uncompressed_bytes,
        compressed_bytes=size,
        sha256=result_digest,
        elapsed_seconds=round(time.monotonic() - started, 3),
    )
    return size, result_digest


def _write_gzip_jsonl_catalogs(
    path: Path,
    kind: str,
    catalogs,
    expected_count: int,
    progress_label: str | None = None,
    progress_interval_seconds: int = 60,
) -> tuple[int, str, int]:
    """Write large identity registries as deterministic, line-streamed gzip JSONL."""
    started = time.monotonic()
    last_progress = started
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    count = 0
    with temp.open("wb") as raw_file:
        with gzip.GzipFile(
            fileobj=raw_file,
            mode="wb",
            filename="",
            compresslevel=9,
            mtime=0,
        ) as compressed_file:
            header = {
                "schema_version": 1,
                "kind": kind,
                "items": expected_count,
            }
            compressed_file.write(encoder.encode(header).encode("utf-8") + b"\n")
            for item in catalogs:
                compressed_file.write(encoder.encode(item).encode("utf-8") + b"\n")
                count += 1
                now = time.monotonic()
                if progress_label and (
                    count % 10000 == 0 or now - last_progress >= progress_interval_seconds
                ):
                    _emit_progress(
                        True,
                        progress_label + "_progress",
                        items_written=count,
                        items_expected=expected_count,
                        elapsed_seconds=round(now - started, 3),
                    )
                    last_progress = now
            if count != expected_count:
                raise ValueError(
                    f"{kind} stream count mismatch: expected {expected_count}, wrote {count}"
                )
    temp.replace(path)
    digest = hashlib.sha256()
    hashed_bytes = 0
    with path.open("rb") as compressed_file:
        for chunk in iter(lambda: compressed_file.read(1024 * 1024), b""):
            digest.update(chunk)
            hashed_bytes += len(chunk)
            now = time.monotonic()
            if progress_label and now - last_progress >= progress_interval_seconds:
                _emit_progress(
                    True,
                    progress_label + "_progress",
                    phase="hash",
                    hashed_bytes=hashed_bytes,
                    elapsed_seconds=round(now - started, 3),
                )
                last_progress = now
    size = path.stat().st_size
    result_digest = digest.hexdigest()
    _emit_progress(
        bool(progress_label),
        (progress_label + "_complete") if progress_label else "",
        items_written=count,
        items_expected=expected_count,
        compressed_bytes=size,
        sha256=result_digest,
        elapsed_seconds=round(time.monotonic() - started, 3),
    )
    return size, result_digest, count



def _write_gzip_jsonl_catalog_shards(
    output_dir: Path,
    catalogs,
    expected_count: int,
    shard_size: int = 5000,
    progress_label: str | None = None,
) -> list[dict]:
    """Write record identity catalogs as bounded, deterministic gzip JSONL shards."""
    if isinstance(shard_size, bool) or not isinstance(shard_size, int) or shard_size < 1:
        raise ValueError("shard_size must be a positive integer")
    directory = output_dir / "record-catalogs"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    files = []
    written = 0
    iterator = iter(catalogs)
    shard_number = 0
    while True:
        chunk = list(islice(iterator, shard_size))
        if not chunk:
            break
        path = directory / f"{shard_number:05d}.jsonl.gz"
        temp = path.with_suffix(path.suffix + ".tmp")
        with temp.open("wb") as raw_file:
            with gzip.GzipFile(fileobj=raw_file, mode="wb", filename="", compresslevel=9, mtime=0) as stream:
                stream.write(encoder.encode({
                    "schema_version": 1,
                    "kind": "record_identity_catalogs",
                    "items": expected_count,
                    "shard_items": len(chunk),
                    "shard": shard_number,
                }).encode("utf-8") + b"\n")
                for item in chunk:
                    stream.write(encoder.encode(item).encode("utf-8") + b"\n")
                    written += 1
        temp.replace(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        relative = path.relative_to(output_dir).as_posix()
        files.append({"file": relative, "bytes": path.stat().st_size, "sha256": digest, "items": len(chunk), "format": "jsonl"})
        _emit_progress(bool(progress_label), (progress_label + "_progress") if progress_label else "", shards_written=shard_number + 1, items_written=written, items_expected=expected_count)
        shard_number += 1
    if not files:
        path = directory / "00000.jsonl.gz"
        temp = path.with_suffix(path.suffix + ".tmp")
        with temp.open("wb") as raw_file:
            with gzip.GzipFile(fileobj=raw_file, mode="wb", filename="", compresslevel=9, mtime=0) as stream:
                stream.write(encoder.encode({
                    "schema_version": 1,
                    "kind": "record_identity_catalogs",
                    "items": expected_count,
                    "shard_items": 0,
                    "shard": 0,
                }).encode("utf-8") + b"\n")
        temp.replace(path)
        files.append({"file": path.relative_to(output_dir).as_posix(), "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "items": 0, "format": "jsonl"})
    if written != expected_count:
        raise ValueError(f"record identity shard count mismatch: expected {expected_count}, wrote {written}")
    return files

def _write_gzip_record_shards(
    output_dir: Path,
    records,
    shard_size: int = 5000,
    progress_label: str | None = None,
) -> list[dict]:
    """Write global records as bounded deterministic gzip JSON shards."""
    if isinstance(shard_size, bool) or not isinstance(shard_size, int) or shard_size < 1:
        raise ValueError("shard_size must be a positive integer")
    records = list(records)
    directory = output_dir / "records"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    shard_count = max(1, (len(records) + shard_size - 1) // shard_size)
    for shard_number, start in enumerate(range(0, len(records), shard_size)):
        chunk = records[start:start + shard_size]
        relative = "records/" + f"{shard_number:05d}.json.gz"
        size, digest = _write_gzip(
            output_dir / relative,
            {"version": 1, "shard": shard_number, "shard_count": shard_count, "records": chunk},
            progress_label=(progress_label + "_" + f"{shard_number:05d}") if progress_label else None,
        )
        files.append({"file": relative, "bytes": size, "sha256": digest, "items": len(chunk), "format": "json"})
        _emit_progress(bool(progress_label), (progress_label + "_progress") if progress_label else "", shards_written=shard_number + 1, shards_total=shard_count)
    if not records:
        relative = "records/00000.json.gz"
        size, digest = _write_gzip(output_dir / relative, {"version": 1, "shard": 0, "shard_count": 1, "records": []}, progress_label=progress_label)
        files.append({"file": relative, "bytes": size, "sha256": digest, "items": 0, "format": "json"})
    return files

def _singular_search_token(token: str) -> str | None:
    if token in {"news", "series", "species", "politics", "physics", "mathematics", "economics", "ethics"}:
        return None
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("ches", "shes", "sses", "xes", "zes", "oes")) and len(token) > 4:
        return token[:-2]
    if token.endswith("s") and len(token) > 3 and not token.endswith(("ss", "us", "is", "as", "os", "ws", "ics")):
        return token[:-1]
    return None


def _search_tokens(value: object) -> set[str]:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    raw_tokens = {
        token for token in re.findall(r"[^\W_]+", text, flags=re.UNICODE)
        if len(token) >= 2 and token not in STOP_TOKENS
    }
    tokens = set(raw_tokens)
    for token in raw_tokens:
        singular = _singular_search_token(token)
        if singular and len(singular) >= 2 and singular not in STOP_TOKENS:
            tokens.add(singular)
    return tokens


def _search_catalog_priority(catalog: dict) -> tuple[int, str]:
    """Keep query-relevant typed global directories inside the bounded candidate window."""
    catalog_id = str(catalog.get("catalog_id") or "")
    if catalog.get("catalog_origin") == "derived_from_global_typed_records":
        typed_rank = {
            "geographic": 0,
            "commerce": 1,
            "organization_directory": 2,
            "business_directory": 3,
            "service_directory": 4,
            "people_directory": 5,
            "events": 6,
            "open_data": 7,
            "media": 8,
            "resource_library": 9,
            "software": 10,
        }
        rank = typed_rank.get(str(catalog.get("catalog_type") or ""), 11)
    elif catalog.get("is_source_declared_catalog") is True:
        rank = 20
    elif catalog.get("catalog_type") in {
        "commerce", "geographic", "business_directory", "service_directory",
        "organization_directory", "people_directory", "events", "open_data",
        "media", "resource_library", "software",
    }:
        rank = 30
    else:
        rank = 40
    return rank, catalog_id


def build_search_index(analysis: dict, progress: bool = False) -> dict[str, dict]:
    """Build deterministic, relevance-prioritized token-to-catalog postings."""
    started = time.monotonic()
    catalogs = analysis.get("catalogs", [])
    records = analysis.get("records", [])
    _emit_progress(
        progress,
        "catalog_search_index_start",
        catalogs=len(catalogs),
        records=len(records),
    )
    catalog_by_id = {
        item.get("catalog_id"): item
        for item in catalogs
        if isinstance(item, dict) and isinstance(item.get("catalog_id"), str)
    }
    catalog_ids = set(catalog_by_id)
    token_catalogs: dict[str, set[str]] = defaultdict(set)

    for catalog in catalogs:
        if not isinstance(catalog, dict) or catalog.get("public_search_allowed") is False:
            continue
        catalog_id = catalog.get("catalog_id")
        if catalog_id not in catalog_ids:
            continue
        for value in (catalog.get("title"), catalog.get("subject"), catalog.get("source_host")):
            for token in _search_tokens(value):
                token_catalogs[token].add(catalog_id)

    searchable_attributes = {"brand", "model", "sku", "mpn", "gtin", "manufacturer", "category", "address_locality", "address_region", "address_country", "city", "state", "region", "country", "postal_code", "location_name", "area_served", "service_type"}
    for record_index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            continue
        related_catalogs = [
            catalog_id for catalog_id in record.get("catalog_ids", [])
            if catalog_id in catalog_ids
        ]
        if not related_catalogs:
            if progress and (record_index % 100000 == 0 or record_index == len(records)):
                _emit_progress(
                    True,
                    "catalog_search_index_progress",
                    records_processed=record_index,
                    records_total=len(records),
                    tokens_seen=len(token_catalogs),
                    elapsed_seconds=round(time.monotonic() - started, 3),
                )
            continue
        tokens = set()
        tokens.update(_search_tokens(record.get("title")))
        tokens.update(_search_tokens(str(record.get("description") or "")[:2000]))
        attributes = record.get("attributes")
        if isinstance(attributes, dict):
            for key, value in attributes.items():
                if str(key).lower() in searchable_attributes and isinstance(value, (str, int, float)):
                    tokens.update(_search_tokens(value))
        for token in tokens:
            token_catalogs[token].update(related_catalogs)
        if progress and (record_index % 100000 == 0 or record_index == len(records)):
            _emit_progress(
                True,
                "catalog_search_index_progress",
                records_processed=record_index,
                records_total=len(records),
                tokens_seen=len(token_catalogs),
                elapsed_seconds=round(time.monotonic() - started, 3),
            )

    shards: dict[str, dict] = {}
    for token, related_catalogs in sorted(token_catalogs.items()):
        prefix = hashlib.sha256(token.encode("utf-8")).hexdigest()[:2]
        shard = shards.setdefault(prefix, {"version": 1, "prefix": prefix, "tokens": {}})
        shard["tokens"][token] = list(related_catalogs)
    result = {
        prefix: {
            **payload,
            "tokens": {
                token: sorted(
                    related_catalog_ids,
                    key=lambda catalog_id: _search_catalog_priority(catalog_by_id[catalog_id]),
                )
                for token, related_catalog_ids in sorted(payload["tokens"].items())
            },
        }
        for prefix, payload in sorted(shards.items())
    }
    _emit_progress(
        progress,
        "catalog_search_index_complete",
        records=len(records),
        tokens=sum(len(item["tokens"]) for item in result.values()),
        shards=len(result),
        elapsed_seconds=round(time.monotonic() - started, 3),
    )
    return result


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_payload_sha256(payload: dict) -> str:
    """Hash deterministic JSON incrementally without building a second full string."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    for chunk in encoder.iterencode(payload):
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def write_outputs(
    analysis: dict,
    output_dir: Path,
    index_batch_size: int = 64,
    progress: bool = False,
    validate_output: bool = True,
) -> dict:
    started = time.monotonic()

    def emit(stage: str, **details) -> None:
        _emit_progress(
            progress,
            stage,
            elapsed_seconds=round(time.monotonic() - started, 3),
            **details,
        )

    emit(
        "catalog_output_write_start",
        pages=len(analysis.get("pages", [])),
        catalogs=len(analysis.get("catalogs", [])),
        records=len(analysis.get("records", [])),
        index_batch_size=index_batch_size,
    )
    apply_source_policy_reviews(analysis)
    output_dir.mkdir(parents=True, exist_ok=True)
    for obsolete_name in ("page-catalogs.json.gz", "record-catalogs.json.gz", "records.json.gz", "record-catalogs.jsonl.gz"):
        obsolete_path = output_dir / obsolete_name
        if obsolete_path.is_file():
            obsolete_path.unlink()
    files = []
    for catalog in analysis["catalogs"]:
        index_digest = hashlib.sha256(catalog["catalog_id"].encode("utf-8")).hexdigest()
        filename = index_digest[:24] + ".json.gz"
        catalog["index_file"] = "indexes/" + index_digest[:2] + "/" + filename
        catalog["record_count"] = len(catalog.get("record_ids", []))
        catalog["source_page_count"] = len(catalog.get("source_page_ids", []))
    emit("catalog_output_paths_assigned", catalogs=len(analysis["catalogs"]))
    size, digest = _write_gzip(output_dir / "pages.json.gz", {
        "version": 1, "source_index_pages": analysis["source_index_pages"],
        "pages": analysis["pages"],
    }, progress_label="catalog_write_pages")
    files.append({"file": "pages.json.gz", "bytes": size, "sha256": digest, "items": len(analysis["pages"])})
    page_identity_count = analysis["metrics"].get("page_owned_identity_catalogs", 0)
    size, digest, written_page_identity_count = _write_gzip_jsonl_catalogs(
        output_dir / "page-catalogs.jsonl.gz",
        "page_identity_catalogs",
        analysis.get("page_catalogs", []),
        page_identity_count,
        progress_label="catalog_write_page_identity",
    )
    files.append({
        "file": "page-catalogs.jsonl.gz", "bytes": size, "sha256": digest,
        "items": written_page_identity_count, "format": "jsonl",
    })
    record_identity_count = analysis["metrics"].get("record_owned_identity_catalogs", 0)
    record_identity_files = _write_gzip_jsonl_catalog_shards(
        output_dir,
        analysis.get("record_catalogs", []),
        record_identity_count,
        shard_size=5000,
        progress_label="catalog_write_record_identity",
    )
    files.extend(record_identity_files)
    search_shards = build_search_index(analysis, progress=progress)
    if not search_shards:
        search_shards = {"00": {"version": 1, "prefix": "00", "tokens": {}}}
    analysis["metrics"]["search_index_tokens"] = sum(len(item["tokens"]) for item in search_shards.values())
    analysis["metrics"]["search_index_shards"] = len(search_shards)
    analysis["metrics"]["search_index_catalog_postings"] = sum(
        len(catalog_ids)
        for item in search_shards.values()
        for catalog_ids in item["tokens"].values()
    )
    size, digest = _write_gzip(output_dir / "registry.json.gz", {
        "version": 1, "analysis_version": analysis.get("analysis_version", ANALYZER_VERSION),
        "status": "candidate_staging_not_production",
        "metrics": analysis["metrics"], "source_policy_review": analysis.get("source_policy_review"), "catalogs": analysis["catalogs"],
    }, progress_label="catalog_write_registry")
    files.append({"file": "registry.json.gz", "bytes": size, "sha256": digest, "items": len(analysis["catalogs"])})

    # Keep the full registry for offline validation, but publish compact,
    # query-loadable metadata shards for the Edge search path. Large membership
    # arrays remain in the per-catalog indexes and provenance artifacts.
    registry_shard_dir = output_dir / "registry-shards"
    registry_shard_dir.mkdir(parents=True, exist_ok=True)
    registry_groups = defaultdict(list)
    for catalog in analysis["catalogs"]:
        catalog_id = catalog["catalog_id"]
        registry_prefix = hashlib.sha256(catalog_id.encode("utf-8")).hexdigest()[:2]
        compact_catalog = {
            key: value for key, value in catalog.items()
            if key not in {"record_ids", "source_page_ids"}
        }
        registry_groups[registry_prefix].append(compact_catalog)

    expected_registry_paths = set()
    for registry_prefix, shard_catalogs in sorted(registry_groups.items()):
        relative_path = f"registry-shards/{registry_prefix}.json.gz"
        expected_registry_paths.add(relative_path)
        size, digest = _write_gzip(
            output_dir / relative_path,
            {
                "version": 1,
                "analysis_version": analysis.get("analysis_version", ANALYZER_VERSION),
                "status": "candidate_staging_not_production",
                "source_policy_review": analysis.get("source_policy_review"),
                "catalogs": sorted(shard_catalogs, key=lambda item: item["catalog_id"]),
            },
            progress_label="catalog_write_registry_shard_" + registry_prefix,
        )
        files.append({
            "file": relative_path,
            "bytes": size,
            "sha256": digest,
            "items": len(shard_catalogs),
        })
    for stale_path in registry_shard_dir.glob("*.json.gz"):
        if stale_path.relative_to(output_dir).as_posix() not in expected_registry_paths:
            stale_path.unlink()

    if isinstance(index_batch_size, bool) or not isinstance(index_batch_size, int) or not 1 <= index_batch_size <= 4096:
        raise ValueError("index_batch_size must be an integer from 1 to 4096")

    records_by_catalog = defaultdict(list)
    emit("catalog_record_membership_build_start", records=len(analysis["records"]))
    for record_index, record in enumerate(analysis["records"], start=1):
        for catalog_id in record.get("catalog_ids", []):
            records_by_catalog[catalog_id].append(record)
        if progress and (record_index % 100000 == 0 or record_index == len(analysis["records"])):
            emit(
                "catalog_record_membership_build_progress",
                records_processed=record_index,
                records_total=len(analysis["records"]),
                catalogs_with_records=len(records_by_catalog),
            )
    emit("catalog_record_membership_build_complete", catalogs_with_records=len(records_by_catalog))

    checkpoint_path = output_dir / ".catalog-index-progress.json"
    checkpoint_identity = {
        "schema_version": 1,
        "analysis_version": analysis.get("analysis_version", ANALYZER_VERSION),
        "source_index_sha256": analysis.get("source_index_sha256"),
        "source_policy_register_sha256": (
            analysis.get("source_policy_review") or {}
        ).get("register_sha256"),
    }
    completed_indexes = {}
    if checkpoint_path.is_file():
        try:
            saved_checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if all(saved_checkpoint.get(key) == value for key, value in checkpoint_identity.items()):
                candidate = saved_checkpoint.get("completed")
                if isinstance(candidate, dict):
                    completed_indexes = candidate
        except (OSError, ValueError, json.JSONDecodeError):
            completed_indexes = {}

    previous_index_entries = {}
    previous_manifest_path = output_dir / "manifest.json"
    if previous_manifest_path.is_file():
        try:
            previous_manifest = json.loads(previous_manifest_path.read_text(encoding="utf-8"))
            previous_index_entries = {
                item.get("file"): item
                for item in previous_manifest.get("files", [])
                if isinstance(item, dict) and isinstance(item.get("file"), str)
            }
        except (OSError, ValueError, json.JSONDecodeError):
            previous_index_entries = {}

    def reusable_index_entry(entry: dict | None, relative_path: str, input_digest: str, target: Path) -> bool:
        if (
            not isinstance(entry, dict)
            or entry.get("file") != relative_path
            or entry.get("input_sha256") != input_digest
            or not target.is_file()
        ):
            return False
        expected_size = entry.get("bytes")
        expected_digest = entry.get("sha256")
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size != target.stat().st_size
            or not isinstance(expected_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
        ):
            return False
        return _file_sha256(target) == expected_digest

    indexes_reused = indexes_written = processed_indexes = 0
    emit("catalog_per_catalog_index_build_start", catalogs=len(analysis["catalogs"]))
    for catalog_index, catalog in enumerate(analysis["catalogs"], start=1):
        catalog_id = catalog["catalog_id"]
        relative_path = catalog["index_file"]
        target = output_dir / relative_path
        related = records_by_catalog.get(catalog_id, [])
        payload = {
            "version": 1,
            "catalog_id": catalog_id,
            "title": catalog["title"],
            "status": catalog["status"],
            "records": related,
        }
        input_digest = _json_payload_sha256(payload)
        checkpoint_entry = completed_indexes.get(catalog_id)
        previous_entry = previous_index_entries.get(relative_path)
        if reusable_index_entry(checkpoint_entry, relative_path, input_digest, target):
            entry = {
                "file": relative_path,
                "bytes": checkpoint_entry["bytes"],
                "sha256": checkpoint_entry["sha256"],
                "items": len(related),
                "input_sha256": input_digest,
            }
            indexes_reused += 1
        elif reusable_index_entry(previous_entry, relative_path, input_digest, target):
            entry = {
                "file": relative_path,
                "bytes": previous_entry["bytes"],
                "sha256": previous_entry["sha256"],
                "items": len(related),
                "input_sha256": input_digest,
            }
            indexes_reused += 1
        else:
            size, digest = _write_gzip(target, payload)
            entry = {
                "file": relative_path,
                "bytes": size,
                "sha256": digest,
                "items": len(related),
                "input_sha256": input_digest,
            }
            indexes_written += 1

        completed_indexes[catalog_id] = entry
        files.append(entry)
        processed_indexes += 1
        if processed_indexes % index_batch_size == 0:
            _write_json_atomic(checkpoint_path, {
                **checkpoint_identity,
                "completed": completed_indexes,
            })
            emit(
                "catalog_index_batch_progress",
                indexes_processed=processed_indexes,
                indexes_total=len(analysis["catalogs"]),
                reused=indexes_reused,
                written=indexes_written,
            )

    _write_json_atomic(checkpoint_path, {
        **checkpoint_identity,
        "completed": completed_indexes,
    })
    emit(
        "catalog_per_catalog_index_build_complete",
        indexes_processed=processed_indexes,
        indexes_total=len(analysis["catalogs"]),
        reused=indexes_reused,
        written=indexes_written,
    )
    search_index_dir = output_dir / "search-index"
    search_index_dir.mkdir(parents=True, exist_ok=True)
    expected_search_files = set()
    for shard_index, (prefix, payload) in enumerate(sorted(search_shards.items()), start=1):
        relative_path = "search-index/" + prefix + ".json.gz"
        expected_search_files.add(relative_path)
        size, digest = _write_gzip(
            output_dir / relative_path,
            payload,
            progress_label="catalog_write_search_shard_" + prefix,
        )
        files.append({"file": relative_path, "bytes": size, "sha256": digest, "items": len(payload["tokens"])})
        if progress and (shard_index % 32 == 0 or shard_index == len(search_shards)):
            emit(
                "catalog_search_shard_write_progress",
                shards_processed=shard_index,
                shards_total=len(search_shards),
            )
    for stale_path in search_index_dir.glob("*.json.gz"):
        relative_path = stale_path.relative_to(output_dir).as_posix()
        if relative_path not in expected_search_files:
            stale_path.unlink()

    record_files = _write_gzip_record_shards(
        output_dir,
        analysis["records"],
        shard_size=5000,
        progress_label="catalog_write_records",
    )
    files.extend(record_files)
    size, digest = _write_gzip(output_dir / "media-references.json.gz", {
        "version": 2, "references": analysis["media_references"],
        "unique_media_urls": analysis["media_urls"],
    }, progress_label="catalog_write_media_references")
    files.append({"file": "media-references.json.gz", "bytes": size, "sha256": digest, "items": len(analysis["media_references"])})
    snapshot_fields = {
        "analysis_started_at": analysis.get("analysis_started_at"),
        "analysis_finished_at": analysis.get("analysis_finished_at"),
        "persisted_snapshot_at": analysis.get("persisted_snapshot_at", analysis.get("generated_at")),
        "analysis_elapsed_seconds": analysis.get("analysis_elapsed_seconds"),
        "elapsed_wall_clock_seconds": analysis.get("elapsed_wall_clock_seconds"),
        "previous_counts": analysis.get("previous_counts"),
        "count_deltas": analysis.get("count_deltas"),
        "negative_count_deltas": analysis.get("negative_count_deltas"),
        "throughput": analysis.get("throughput"),
    }
    report = {
        "schema_version": 1, "analysis_version": analysis.get("analysis_version", ANALYZER_VERSION),
        "generated_at": analysis["generated_at"],
        "source_index_pages": analysis["source_index_pages"],
        "source_index_updated_at": analysis["source_index_updated_at"],
        "source_index_sha256": analysis.get("source_index_sha256"),
        "metrics": analysis["metrics"],
        "source_policy_review": analysis.get("source_policy_review"),
        "catalogs_verified": 0, "records_published": 0,
        **snapshot_fields,
    }
    emit("catalog_snapshot_report_write_start")
    _write_json_atomic(output_dir / "report.json", report)
    manifest = {
        "version": 1, "analysis_version": analysis.get("analysis_version", ANALYZER_VERSION),
        "integrity": "sha256",
        "source_index_pages": analysis["source_index_pages"],
        "source_index_updated_at": analysis["source_index_updated_at"],
        "source_index_sha256": analysis.get("source_index_sha256"),
        "catalog_count": len(analysis["catalogs"]), "record_count": len(analysis["records"]),
        "page_identity_catalog_count": analysis["metrics"].get("page_owned_identity_catalogs", 0),
        "record_identity_catalog_count": analysis["metrics"].get("record_owned_identity_catalogs", 0),
        "generated_at": analysis["generated_at"],
        "metrics": analysis["metrics"],
        "source_policy_review": analysis.get("source_policy_review"),
        "catalog_index_build": {
            "reused": indexes_reused,
            "written": indexes_written,
            "batch_size": index_batch_size,
            "resumable_checkpoint": True,
        },
        **snapshot_fields,
        "files": sorted(files, key=lambda x: x["file"]),
    }
    _write_json_atomic(output_dir / "manifest.json", manifest)
    emit("catalog_snapshot_manifest_written", files=len(files), catalogs=len(analysis["catalogs"]))
    validation = validate_outputs(output_dir, progress=progress) if validate_output else None
    emit(
        "catalog_output_write_complete",
        files=len(files),
        catalogs=len(analysis["catalogs"]),
        validation=validation,
        validation_skipped=not validate_output,
    )
    if validate_output:
        checkpoint_path.unlink(missing_ok=True)
    return manifest


def validate_outputs(output_dir: Path, progress: bool = False) -> dict:
    started = time.monotonic()

    def emit(stage: str, **details) -> None:
        _emit_progress(
            progress,
            stage,
            elapsed_seconds=round(time.monotonic() - started, 3),
            **details,
        )

    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    emit(
        "catalog_validation_start",
        files=len(manifest.get("files", [])),
        catalogs=manifest.get("catalog_count"),
        records=manifest.get("record_count"),
    )
    source_index_sha256 = manifest.get("source_index_sha256")
    if source_index_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", str(source_index_sha256)):
        raise ValueError("source index SHA-256 is malformed")
    registry_raw = (output_dir / "registry.json.gz").read_bytes()
    registry = json.loads(gzip.decompress(registry_raw).decode("utf-8"))
    report = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
    emit("catalog_validation_registry_loaded", catalogs=len(registry.get("catalogs", [])))
    if int(manifest.get("analysis_version", 0) or 0) >= 21:
        full_registry_catalogs = registry.get("catalogs") if isinstance(registry, dict) else None
        if not isinstance(full_registry_catalogs, list):
            raise ValueError("full candidate registry catalog list is invalid")
        full_registry_by_id = {
            item.get("catalog_id"): item for item in full_registry_catalogs
            if isinstance(item, dict) and isinstance(item.get("catalog_id"), str)
        }
        if len(full_registry_by_id) != len(full_registry_catalogs):
            raise ValueError("full candidate registry contains duplicate catalog IDs")
        registry_shard_entries = sorted(
            (
                item for item in manifest.get("files", [])
                if isinstance(item, dict) and str(item.get("file", "")).startswith("registry-shards/")
            ),
            key=lambda item: item.get("file", ""),
        )
        if not registry_shard_entries:
            raise ValueError("compact registry shards are missing")
        seen_registry_catalog_ids = set()
        for shard_index, entry in enumerate(registry_shard_entries, start=1):
            relative_path = entry["file"]
            if not re.fullmatch(r"registry-shards/[0-9a-f]{2}[.]json[.]gz", relative_path):
                raise ValueError("compact registry shard path is invalid")
            raw = (output_dir / relative_path).read_bytes()
            if (
                len(raw) != entry.get("bytes")
                or hashlib.sha256(raw).hexdigest() != entry.get("sha256")
            ):
                raise ValueError("compact registry shard integrity mismatch: " + relative_path)
            payload = json.loads(gzip.decompress(raw).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("compact registry shard payload is invalid")
            shard_catalogs = payload.get("catalogs")
            if (
                payload.get("version") != 1
                or payload.get("status") != "candidate_staging_not_production"
                or payload.get("source_policy_review") != manifest.get("source_policy_review")
                or not isinstance(shard_catalogs, list)
                or len(shard_catalogs) != entry.get("items")
            ):
                raise ValueError("compact registry shard metadata or item count is invalid")
            for compact_catalog in shard_catalogs:
                catalog_id = compact_catalog.get("catalog_id") if isinstance(compact_catalog, dict) else None
                full_catalog = full_registry_by_id.get(catalog_id)
                if not isinstance(catalog_id, str) or not catalog_id or full_catalog is None:
                    raise ValueError("compact registry shard references an unknown catalog")
                expected_prefix = hashlib.sha256(catalog_id.encode("utf-8")).hexdigest()[:2]
                if relative_path != f"registry-shards/{expected_prefix}.json.gz":
                    raise ValueError("compact registry catalog is in the wrong shard")
                if catalog_id in seen_registry_catalog_ids:
                    raise ValueError("compact registry shards contain duplicate catalog IDs")
                if "record_ids" in compact_catalog or "source_page_ids" in compact_catalog:
                    raise ValueError("compact registry shard duplicates large membership arrays")
                expected_compact = {
                    key: value for key, value in full_catalog.items()
                    if key not in {"record_ids", "source_page_ids"}
                }
                if compact_catalog != expected_compact:
                    raise ValueError("compact registry metadata differs from the full registry")
                seen_registry_catalog_ids.add(catalog_id)
            if progress and (shard_index % 32 == 0 or shard_index == len(registry_shard_entries)):
                emit(
                    "catalog_validation_registry_shards_progress",
                    shards_processed=shard_index,
                    shards_total=len(registry_shard_entries),
                    catalogs_validated=len(seen_registry_catalog_ids),
                )
        if seen_registry_catalog_ids != set(full_registry_by_id):
            raise ValueError("compact registry shards do not cover the full catalog registry")
        emit(
            "catalog_validation_registry_shards_loaded",
            shards=len(registry_shard_entries),
            catalogs=len(seen_registry_catalog_ids),
        )
    if manifest.get("metrics") != report.get("metrics"):
        raise ValueError("report and manifest metrics do not match")
    policy_review = manifest.get("source_policy_review")
    if (
        policy_review != report.get("source_policy_review")
        or not isinstance(policy_review, dict)
        or not re.fullmatch(r"[0-9a-f]{64}", str(policy_review.get("register_sha256", "")))
        or policy_review.get("scope") != "source-level-only"
        or policy_review.get("record_level_clearance") != "not_reviewed"
        or policy_review.get("commercial_eligibility") is not False
        or policy_review.get("republication") != "not_cleared"
    ):
        raise ValueError("source policy review summary is missing or overstates record-level clearance")
    pages_raw = (output_dir / "pages.json.gz").read_bytes()
    pages = json.loads(gzip.decompress(pages_raw).decode("utf-8"))["pages"]
    page_by_id = {
        item["page_id"]: item for item in pages
        if item.get("page_id") and item.get("url")
    }
    emit("catalog_validation_pages_loaded", pages=len(pages), unique_pages=len(page_by_id))
    media_payload = json.loads(gzip.decompress((output_dir / "media-references.json.gz").read_bytes()).decode("utf-8"))
    media_references = media_payload.get("references", [])
    emit("catalog_validation_media_loaded", media_references=len(media_references))
    media_pairs = [(x.get("source_page_id"), x.get("media_url")) for x in media_references]
    if len(media_pairs) != len(set(media_pairs)):
        raise ValueError("media references contain duplicate page/media pairs")
    for reference_index, reference in enumerate(media_references, start=1):
        source_page = page_by_id.get(reference.get("source_page_id"))
        media_url = reference.get("media_url", "")
        if (
            source_page is None
            or reference.get("source_url") != source_page.get("url")
            or canonical_url(media_url) != media_url
            or stable_id("media", media_url) != reference.get("media_id")
        ):
            raise ValueError("media reference provenance or stable ID is invalid")
        if progress and (reference_index % 10000 == 0 or reference_index == len(media_references)):
            emit("catalog_validation_media_progress", references_processed=reference_index, references_total=len(media_references))
    unique_media_urls = sorted({x.get("media_url") for x in media_references})
    if unique_media_urls != media_payload.get("unique_media_urls", []):
        raise ValueError("media URL registry does not match its provenance references")
    manifest_entries = {item["file"]: item for item in manifest.get("files", [])}
    record_shard_entries = sorted(
        (item for item in manifest_entries.values() if item["file"].startswith("records/")),
        key=lambda item: item["file"],
    )
    if record_shard_entries:
        records = []
        for shard_index, entry in enumerate(record_shard_entries, start=1):
            raw = (output_dir / entry["file"]).read_bytes()
            payload = json.loads(gzip.decompress(raw).decode("utf-8"))
            shard_records = payload.get("records") if isinstance(payload, dict) else None
            if (
                payload.get("version") != 1
                or not isinstance(shard_records, list)
                or len(shard_records) != entry.get("items")
                or payload.get("shard") != shard_index - 1
                or payload.get("shard_count") != len(record_shard_entries)
            ):
                raise ValueError("global record shard metadata or item count is invalid")
            records.extend(shard_records)
            if progress and (shard_index % 10 == 0 or shard_index == len(record_shard_entries)):
                emit("catalog_validation_record_shards_progress", shards_processed=shard_index, shards_total=len(record_shard_entries), records_loaded=len(records))
    else:
        records_raw = (output_dir / "records.json.gz").read_bytes()
        records = json.loads(gzip.decompress(records_raw).decode("utf-8"))["records"]
    emit("catalog_validation_records_loaded", records=len(records))
    page_ids = {
        item["page_id"] for item in pages
        if isinstance(item, dict) and item.get("page_id")
    }
    source_page_ids = [item.get("page_id") for item in pages if isinstance(item, dict) and item.get("page_id")]
    if len(source_page_ids) != len(set(source_page_ids)):
        raise ValueError("source page registry contains duplicate page IDs")
    for page_index, page in enumerate(pages, start=1):
        if page.get("eligible") is True and not page.get("page_id"):
            raise ValueError("eligible source page is missing its canonical page ID")
        if page.get("page_id"):
            canonical_page_url = canonical_url(page.get("url"))
            if not canonical_page_url or stable_id("page", canonical_page_url) != page.get("page_id"):
                raise ValueError("source page ID does not match its canonical URL")
        if progress and (page_index % 50000 == 0 or page_index == len(pages)):
            emit("catalog_validation_page_ids_progress", pages_processed=page_index, pages_total=len(pages))
    record_ids = [x["record_id"] for x in records]
    records_by_id = {x["record_id"]: x for x in records}
    if len(record_ids) != len(set(record_ids)) or len(records) != manifest["record_count"]:
        raise ValueError("global record registry contains duplicates or a count mismatch")
    emit("catalog_validation_record_ids_loaded", records=len(records))

    record_ids_by_page: dict[str, set[str]] = defaultdict(set)
    for page_index, page in enumerate(pages, start=1):
        page_id = page.get("page_id")
        if page_id:
            record_ids_by_page[page_id].update(
                record_id for record_id in page.get("record_ids", [])
                if record_id in records_by_id
            )
        if progress and (page_index % 50000 == 0 or page_index == len(pages)):
            emit("catalog_validation_page_edges_progress", pages_processed=page_index, pages_total=len(pages))
    for record_index, record in enumerate(records, start=1):
        for page_id in record.get("source_page_ids", []):
            if page_id in page_by_id:
                record_ids_by_page[page_id].add(record["record_id"])
        if progress and (record_index % 100000 == 0 or record_index == len(records)):
            emit("catalog_validation_record_edges_progress", records_processed=record_index, records_total=len(records))

    manifest_entries = {item["file"]: item for item in manifest.get("files", [])}
    page_identity_path = output_dir / "page-catalogs.jsonl.gz"
    record_identity_path = output_dir / "record-catalogs.jsonl.gz"
    page_identity_entry = manifest_entries.get("page-catalogs.jsonl.gz")
    record_identity_entries = sorted(
        (item for item in manifest_entries.values() if item["file"].startswith("record-catalogs/")),
        key=lambda item: item["file"],
    )
    legacy_record_identity_entry = manifest_entries.get("record-catalogs.jsonl.gz")
    expected_page_identity_count = len(page_by_id)
    expected_record_identity_count = len(records_by_id)
    record_identity_items = (
        sum(item.get("items", 0) for item in record_identity_entries)
        if record_identity_entries else
        (legacy_record_identity_entry.get("items", 0) if legacy_record_identity_entry else 0)
    )
    if (
        page_identity_entry is None
        or (not record_identity_entries and legacy_record_identity_entry is None)
        or page_identity_entry.get("format") != "jsonl"
        or any(item.get("format") != "jsonl" for item in record_identity_entries)
        or (legacy_record_identity_entry is not None and legacy_record_identity_entry.get("format") != "jsonl")
        or page_identity_entry.get("items") != expected_page_identity_count
        or record_identity_items != expected_record_identity_count
        or manifest.get("page_identity_catalog_count") != expected_page_identity_count
        or manifest.get("record_identity_catalog_count") != expected_record_identity_count
    ):
        raise ValueError("page/record identity sidecar manifest counts are missing or inconsistent")

    def validate_private_identity_status(item: dict) -> None:
        if (
            item.get("status") != "identity_container_pending_validation"
            or item.get("source_terms_status") != "not_reviewed"
            or item.get("rights_status") != "publicly_accessible_not_cleared_for_redistribution"
            or item.get("record_level_clearance") != "not_reviewed"
            or item.get("commercial_eligible") is not False
            or item.get("public_search_allowed") is not False
            or item.get("verified") is not False
        ):
            raise ValueError("identity sidecar overstates verification, rights, or publication status")

    registry_catalog_ids = {
        item.get("catalog_id") for item in registry.get("catalogs", [])
        if isinstance(item, dict) and item.get("catalog_id")
    }
    seen_page_identity_count = 0
    previous_page_identity_id = None
    with gzip.open(page_identity_path, "rt", encoding="utf-8") as stream:
        header = json.loads(stream.readline())
        if (
            header.get("schema_version") != 1
            or header.get("kind") != "page_identity_catalogs"
            or header.get("items") != expected_page_identity_count
        ):
            raise ValueError("page identity sidecar header is invalid")
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            page_id = item.get("page_id")
            page = page_by_id.get(page_id)
            if (
                page is None
                or not isinstance(page_id, str)
                or (previous_page_identity_id is not None and page_id <= previous_page_identity_id)
                or item.get("identity_type") != "page"
                or item.get("catalog_id") != stable_id("catalog", "__page__|" + page_id)
                or item.get("catalog_id") in registry_catalog_ids
                or item.get("source_key") != "__page__|" + page_id
                or item.get("source_page_ids") != [page_id]
                or item.get("source_url") != page.get("url")
                or item.get("record_ids") != sorted(record_ids_by_page.get(page_id, set()))
                or item.get("record_count") != len(record_ids_by_page.get(page_id, set()))
                or item.get("catalog_origin") != "page_owned_identity_catalog"
            ):
                raise ValueError("page identity catalog provenance or stable ID is invalid")
            validate_private_identity_status(item)
            seen_page_identity_count += 1
            previous_page_identity_id = page_id
            if progress and seen_page_identity_count % 50000 == 0:
                emit("catalog_validation_page_identity_progress", items_validated=seen_page_identity_count, items_expected=expected_page_identity_count)
    if seen_page_identity_count != expected_page_identity_count:
        raise ValueError("page identity sidecar does not contain exactly one row per source page")

    seen_record_identity_count = 0
    previous_record_identity_id = None
    record_identity_paths = (
        [output_dir / item["file"] for item in record_identity_entries]
        if record_identity_entries else [record_identity_path]
    )
    for identity_shard_index, identity_path in enumerate(record_identity_paths, start=1):
        with gzip.open(identity_path, "rt", encoding="utf-8") as stream:
            header = json.loads(stream.readline())
            if (
                header.get("schema_version") != 1
                or header.get("kind") != "record_identity_catalogs"
                or header.get("items") != expected_record_identity_count
                or (record_identity_entries and header.get("shard") != identity_shard_index - 1)
                or (record_identity_entries and header.get("shard_items") != record_identity_entries[identity_shard_index - 1].get("items"))
            ):
                raise ValueError("record identity sidecar header is invalid")
            for line in stream:
                if not line.strip():
                    continue
                item = json.loads(line)
                record_id = item.get("record_id")
                record = records_by_id.get(record_id)
                expected_source_pages = sorted(set(record.get("source_page_ids", []))) if record else []
                expected_page_catalog_ids = sorted({
                    stable_id("catalog", "__page__|" + page_id)
                    for page_id in expected_source_pages
                    if page_id in page_by_id
                })
                if (
                    record is None
                    or not isinstance(record_id, str)
                    or (previous_record_identity_id is not None and record_id <= previous_record_identity_id)
                    or item.get("identity_type") != "record"
                    or item.get("catalog_id") != stable_id("record-catalog", record_id)
                    or item.get("record_catalog_id") != stable_id("record-catalog", record_id)
                    or item.get("owner_record_id") != record_id
                    or item.get("catalog_kind") != "record_related_items"
                    or item.get("membership_mode") != "virtual_shared_catalog_references"
                    or item.get("shared_catalog_ids") != sorted(set(record.get("catalog_ids", [])))
                    or item.get("catalog_id") in registry_catalog_ids
                    or item.get("source_key") != "__record__|" + record_id
                    or item.get("record_ids") != [record_id]
                    or item.get("record_type") != record.get("record_type")
                    or item.get("page_catalog_ids") != expected_page_catalog_ids
                    or item.get("source_catalog_ids") != sorted(set(record.get("catalog_ids", [])))
                    or item.get("source_page_ids") != expected_source_pages
                    or item.get("source_urls") != sorted(set(record.get("source_urls", [])))
                    or item.get("catalog_origin") != "record_owned_identity_catalog"
                ):
                    raise ValueError("record identity catalog provenance or stable ID is invalid")
                validate_private_identity_status(item)
                seen_record_identity_count += 1
                previous_record_identity_id = record_id
                if progress and seen_record_identity_count % 50000 == 0:
                    emit("catalog_validation_record_identity_progress", items_validated=seen_record_identity_count, items_expected=expected_record_identity_count)
    if seen_record_identity_count != expected_record_identity_count:
        raise ValueError("record identity sidecar does not contain exactly one row per record")
    emit(
        "catalog_validation_identity_sidecars_complete",
        page_identities=seen_page_identity_count,
        record_identities=seen_record_identity_count,
    )
    for page_index, page in enumerate(pages, start=1):
        page_record_ids = page.get("record_ids", [])
        if not isinstance(page_record_ids, list) or len(page_record_ids) != len(set(page_record_ids)):
            raise ValueError("source page record relationships are malformed or duplicated")
        if page.get("record_id") and page["record_id"] not in page_record_ids:
            raise ValueError("primary page record is missing from its record relationship list")
        if "page_catalog_id" in page or "record_catalog_ids" in page:
            raise ValueError("source pages must remain distinct from catalog definitions")
        for related_record_id in page_record_ids:
            related_record = records_by_id.get(related_record_id)
            if related_record is None:
                raise ValueError(
                    f"source page {page.get('page_id')} ({page.get('url')}) references missing record {related_record_id}"
                )
            if page.get("page_id") not in related_record.get("source_page_ids", []):
                raise ValueError(
                    f"source page {page.get('page_id')} ({page.get('url')}) references record "
                    f"{related_record_id}, but its provenance lists {related_record.get('source_page_ids', [])[:8]}"
                )
        if progress and (page_index % 50000 == 0 or page_index == len(pages)):
            emit("catalog_validation_page_relationships_progress", pages_processed=page_index, pages_total=len(pages))
    for record_index, record in enumerate(records, start=1):
        if "record_catalog_id" in record or "page_catalog_ids" in record:
            raise ValueError("individual records must remain distinct from catalog definitions")
        if stable_id("record", record.get("canonical_entity_key", "")) != record.get("record_id"):
            raise ValueError("record ID does not match its canonical entity key")
        if record.get("commercial_eligible") is not False or record.get("source_terms_status") != "not_reviewed":
            raise ValueError("candidate records cannot be marked commercially eligible or source-cleared")
        if (
            record.get("source_policy_review_status") not in (
                "not_reviewed", "conditional_source_review", "partial_source_review"
            )
            or record.get("record_level_clearance") != "not_reviewed"
        ):
            raise ValueError("source-level policy review cannot clear an individual record")
        if record.get("source_policy_review_status") != "not_reviewed" and (
            not record.get("source_policy_review_hosts")
            or not record.get("source_policy_review_evidence_urls")
            or record.get("source_policy_review_scope") != "source-level-only"
        ):
            raise ValueError("conditional source-policy annotations lack evidence or scope")
        canonical_subject_key = record.get("canonical_subject_key")
        if canonical_subject_key is not None:
            if (
                record.get("record_type") != "subject"
                or not isinstance(canonical_subject_key, str)
                or not canonical_subject_key.startswith("subject|")
            ):
                raise ValueError("canonical subject key is invalid for this record")
            entity_key = canonical_subject_key
        else:
            entity_key = record.get("canonical_entity_key", "")
        if stable_id("entity", entity_key) != record.get("entity_id"):
            raise ValueError("entity ID does not match its canonical entity key")
        if not set(record.get("source_page_ids", [])).issubset(page_ids):
            raise ValueError("record provenance references an unknown source page")
        source_urls = record.get("source_urls", [])
        if not source_urls or any(canonical_url(url) != url for url in source_urls):
            raise ValueError("record source URL is missing or not canonical")
        if progress and (record_index % 100000 == 0 or record_index == len(records)):
            emit("catalog_validation_records_progress", records_processed=record_index, records_total=len(records))
    catalogs = registry["catalogs"]
    if len(catalogs) != manifest["catalog_count"]:
        raise ValueError("registry catalog count does not match manifest")
    catalog_ids = [x["catalog_id"] for x in catalogs]
    catalogs_by_id = {x["catalog_id"]: x for x in catalogs}
    if len(catalog_ids) != len(set(catalog_ids)):
        raise ValueError("duplicate catalog IDs remain after deduplication")
    for catalog_index, catalog in enumerate(catalogs, start=1):
        if stable_id("catalog", catalog.get("source_key", "")) != catalog.get("catalog_id"):
            raise ValueError("catalog ID does not match its canonical source key")
        if catalog.get("catalog_origin") not in ("source_declared_collection", "content_list_declared_collection", "structured_schema_collection", "derived_from_repeated_records", "derived_from_global_typed_records"):
            raise ValueError(f"catalog origin is missing or invalid: id={catalog.get('catalog_id')} origin={catalog.get('catalog_origin')!r} source_key={catalog.get('source_key')!r}")
        if catalog.get("commercial_eligible") is not False or catalog.get("source_terms_status") != "not_reviewed":
            raise ValueError("candidate catalogs cannot be marked commercially eligible or source-cleared")
        if (
            catalog.get("source_policy_review_status") not in (
                "not_reviewed", "conditional_source_review", "partial_source_review"
            )
            or catalog.get("record_level_clearance") != "not_reviewed"
        ):
            raise ValueError("source-level policy review cannot clear an individual catalog")
        if catalog.get("source_policy_review_status") != "not_reviewed" and (
            not catalog.get("source_policy_review_hosts")
            or not catalog.get("source_policy_review_evidence_urls")
            or catalog.get("source_policy_review_scope") != "source-level-only"
        ):
            raise ValueError("conditional catalog policy annotations lack evidence or scope")
        if catalog.get("record_count") != len(catalog.get("record_ids", [])):
            raise ValueError("catalog record count does not match its membership")
        if catalog.get("source_page_count") != len(catalog.get("source_page_ids", [])):
            raise ValueError("catalog source-page count does not match its provenance")
        if len(catalog.get("source_page_ids", [])) != len(set(catalog.get("source_page_ids", []))):
            raise ValueError("catalog source-page provenance contains duplicates")
        if not set(catalog.get("source_page_ids", [])).issubset(page_ids):
            raise ValueError("catalog provenance references an unknown source page")
        related_ids = catalog.get("record_ids", [])
        if len(related_ids) != len(set(related_ids)) or any(x not in records_by_id for x in related_ids):
            raise ValueError("catalog references duplicate or unknown record IDs")
        parent_id = catalog.get("parent_catalog_id")
        if parent_id is not None and parent_id not in catalogs_by_id:
            raise ValueError("catalog references an unknown parent catalog")
        if progress and (catalog_index % 5000 == 0 or catalog_index == len(catalogs)):
            emit("catalog_validation_catalogs_progress", catalogs_processed=catalog_index, catalogs_total=len(catalogs))
    listed_index_files = [x["file"] for x in manifest["files"]]
    if len(listed_index_files) != len(set(listed_index_files)):
        raise ValueError("catalog manifest contains duplicate file paths")
    if any(x.get("index_file") not in set(listed_index_files) for x in catalogs):
        raise ValueError("registry references a missing per-catalog index")
    index_catalog_ids = set()
    search_index_prefixes = set()
    search_index_tokens = set()
    search_index_postings = 0
    for entry_index, entry in enumerate(manifest["files"], start=1):
        path = output_dir / entry["file"]
        raw = path.read_bytes()
        if len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError("catalog analysis artifact integrity mismatch: " + entry["file"])
        if entry["file"] in ("page-catalogs.jsonl.gz", "record-catalogs.jsonl.gz") or entry["file"].startswith("record-catalogs/"):
            if entry.get("format") != "jsonl":
                raise ValueError("identity sidecar format declaration is invalid")
            continue
        payload = json.loads(gzip.decompress(raw).decode("utf-8"))
        if entry["file"].startswith("indexes/"):
            index_parts = Path(entry["file"]).parts
            if (
                len(index_parts) != 3
                or index_parts[0] != "indexes"
                or index_parts[1] != index_parts[2][:2]
                or not re.fullmatch(r"[0-9a-f]{24}\.json\.gz", index_parts[2])
            ):
                raise ValueError("per-catalog index path is not prefix-sharded")
            catalog_id = payload.get("catalog_id")
            if catalog_id not in catalogs_by_id or catalog_id in index_catalog_ids:
                raise ValueError("orphan or duplicate per-catalog index detected")
            index_catalog_ids.add(catalog_id)
            indexed_ids = [x["record_id"] for x in payload.get("records", [])]
            expected_ids = set(catalogs_by_id[catalog_id].get("record_ids", []))
            if len(indexed_ids) != len(set(indexed_ids)) or set(indexed_ids) != expected_ids:
                missing_ids = sorted(expected_ids - set(indexed_ids))[:5]
                extra_ids = sorted(set(indexed_ids) - expected_ids)[:5]
                raise ValueError(
                    f"per-catalog index {catalog_id} membership mismatch: "
                    f"indexed={len(indexed_ids)}, registry={len(expected_ids)}, "
                    f"missing={missing_ids}, extra={extra_ids}"
                )
            if any(catalog_id not in records_by_id[x].get("catalog_ids", []) for x in indexed_ids):
                raise ValueError("per-catalog index record is missing its catalog relationship")
        elif entry["file"].startswith("search-index/"):
            search_parts = Path(entry["file"]).parts
            if (
                len(search_parts) != 2
                or not re.fullmatch(r"[0-9a-f]{2}\.json\.gz", search_parts[1])
            ):
                raise ValueError("search index shard path is invalid")
            prefix = search_parts[1][:2]
            payload_tokens = payload.get("tokens")
            if (
                payload.get("version") != 1
                or payload.get("prefix") != prefix
                or not isinstance(payload_tokens, dict)
                or len(payload_tokens) != entry["items"]
                or prefix in search_index_prefixes
            ):
                raise ValueError("search index shard schema or item count is invalid")
            for token, related_catalog_ids in payload_tokens.items():
                if (
                    not isinstance(token, str)
                    or len(token) < 2
                    or token != unicodedata.normalize("NFKC", token).casefold()
                    or token in STOP_TOKENS
                    or hashlib.sha256(token.encode("utf-8")).hexdigest()[:2] != prefix
                    or token in search_index_tokens
                    or not isinstance(related_catalog_ids, list)
                    or not related_catalog_ids
                    or len(related_catalog_ids) != len(set(related_catalog_ids))
                    or any(catalog_id not in catalogs_by_id for catalog_id in related_catalog_ids)
                    or related_catalog_ids != sorted(
                        related_catalog_ids,
                        key=lambda catalog_id: _search_catalog_priority(catalogs_by_id[catalog_id]),
                    )
                ):
                    raise ValueError("search index token postings are invalid")
                search_index_tokens.add(token)
                search_index_postings += len(related_catalog_ids)
            search_index_prefixes.add(prefix)
        if progress and (entry_index % 128 == 0 or entry_index == len(manifest["files"])):
            emit(
                "catalog_validation_files_progress",
                files_processed=entry_index,
                files_total=len(manifest["files"]),
                per_catalog_indexes=len(index_catalog_ids),
                search_shards=len(search_index_prefixes),
            )
    if index_catalog_ids != set(catalog_ids):
        raise ValueError("one or more catalogs are missing a per-catalog index")
    metrics = manifest.get("metrics", {})
    eligible_page_count = sum(1 for item in pages if item.get("eligible") is True)
    with_catalogs = metrics.get("eligible_source_pages_with_catalogs")
    without_catalogs = metrics.get("eligible_source_pages_without_catalogs")
    multiple_catalogs = metrics.get("eligible_source_pages_with_multiple_catalogs")
    if not all(isinstance(value, int) and value >= 0 for value in (with_catalogs, without_catalogs, multiple_catalogs)):
        raise ValueError("source-page catalog coverage metrics are missing or invalid")
    if with_catalogs + without_catalogs != eligible_page_count or multiple_catalogs > with_catalogs:
        raise ValueError("source-page catalog coverage metrics do not match eligible pages")
    expected_shared_catalog_references = sum(
        len(set(record.get("catalog_ids", []))) for record in records
    )
    if (
        metrics.get("page_owned_identity_catalogs") != expected_page_identity_count
        or metrics.get("record_owned_identity_catalogs") != expected_record_identity_count
        or metrics.get("identity_catalogs_total") != expected_page_identity_count + expected_record_identity_count
    ):
        raise ValueError("identity sidecar metrics do not match validated registries")
    if (
        metrics.get("record_catalog_registry_valid") is not True
        or metrics.get("record_catalogs_expected") != expected_record_identity_count
        or metrics.get("record_catalog_shared_references") != expected_shared_catalog_references
        or metrics.get("record_related_catalogs") != expected_record_identity_count
        or metrics.get("record_related_catalog_shared_catalog_references") != expected_shared_catalog_references
    ):
        raise ValueError("record-related catalog validation metrics do not match the persisted record registry")
    if (
        not search_index_prefixes
        or metrics.get("search_index_tokens") != len(search_index_tokens)
        or metrics.get("search_index_shards") != len(search_index_prefixes)
        or metrics.get("search_index_catalog_postings") != search_index_postings
    ):
        raise ValueError("search index metrics do not match validated token postings")
    if registry["status"] != "candidate_staging_not_production":
        raise ValueError("candidate registry must not be advertised as production")
    emit(
        "catalog_validation_complete",
        catalogs=len(catalog_ids),
        pages=len(pages),
        records=len(records),
        files=len(manifest["files"]),
        per_catalog_indexes=len(index_catalog_ids),
        search_shards=len(search_index_prefixes),
    )
    return {
        "catalogs": len(catalog_ids),
        "pages_analyzed": len(pages),
        "records_validated": len(records),
        "page_identity_catalogs_validated": seen_page_identity_count,
        "record_identity_catalogs_validated": seen_record_identity_count,
        "media_references_validated": len(media_references),
        "unique_media_urls": len(unique_media_urls),
        "files_validated": len(manifest["files"]),
        "per_catalog_indexes_validated": len(index_catalog_ids),
        "search_index_shards_validated": len(search_index_prefixes),
        "search_index_tokens_validated": len(search_index_tokens),
        "search_index_catalog_postings_validated": search_index_postings,
    }


def _read_previous_snapshot(output_dir: Path) -> dict | None:
    report_path = output_dir / "report.json"
    if not report_path.exists():
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report.get("analysis_version") != ANALYZER_VERSION:
            return None
        metrics = report.get("metrics", {})
        snapshot_at = report.get("persisted_snapshot_at") or report.get("generated_at")
        if not snapshot_at:
            return None
        counts = {
            key: metrics.get(key)
            for key in ("pages_analyzed", "eligible_pages", "unique_catalogs_discovered", "subcatalogs_discovered", "unique_records", "media_references")
        }
        if any(value is None for value in counts.values()):
            return None
        return {"snapshot_at": snapshot_at, "counts": counts}
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def measure_persisted_count_deltas(previous_counts: dict, current_counts: dict,
                                     wall_seconds: float) -> dict:
    """Keep signed count changes visible while rates remain non-negative.

    A stricter analyzer can remove previously counted false-positive candidates.
    Such decreases are real count corrections, not negative production throughput.
    """
    minutes = max(0.001, float(wall_seconds)) / 60.0
    deltas = {
        key: int(current_counts.get(key, 0)) - int(previous_counts.get(key, 0))
        for key in previous_counts
    }
    negative_deltas = {key: value for key, value in deltas.items() if value < 0}
    rate_keys = {
        "pages_per_minute": "pages_analyzed",
        "catalogs_per_minute": "unique_catalogs_discovered",
        "records_per_minute": "unique_records",
        "subcatalogs_per_minute": "subcatalogs_discovered",
        "media_references_per_minute": "media_references",
    }
    throughput = {
        rate: round(max(0, deltas.get(count_key, 0)) / minutes, 4)
        for rate, count_key in rate_keys.items()
    }
    throughput.update({
        "measurement": "persisted_count_delta_over_wall_clock_interval",
        "negative_count_deltas_excluded": True,
    })
    return {
        "count_deltas": deltas,
        "negative_count_deltas": negative_deltas,
        "throughput": throughput,
    }


def preflight_entry_page_records(analysis: dict) -> tuple[list[dict], dict]:
    """Count eligible records and validate every catalog reference without writing files."""
    records = analysis.get("records")
    catalogs = analysis.get("catalogs")
    if not isinstance(records, list) or not isinstance(catalogs, list):
        raise ValueError("analysis must contain canonical records and catalog registries")
    catalog_ids = {
        item.get("catalog_id") for item in catalogs
        if isinstance(item, dict) and isinstance(item.get("catalog_id"), str)
    }
    if not catalog_ids:
        raise ValueError("canonical catalog registry is empty or invalid")

    eligible = []
    seen_record_ids = set()
    unassigned = 0
    missing_provenance = 0
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("canonical record registry contains a non-object record")
        record_id = record.get("record_id")
        if not isinstance(record_id, str) or not record_id:
            raise ValueError("canonical record is missing record_id")
        if record_id in seen_record_ids:
            raise ValueError(f"duplicate canonical record ID: {record_id}")
        seen_record_ids.add(record_id)
        parent_ids = record.get("catalog_ids", [])
        if not isinstance(parent_ids, (list, tuple)):
            raise ValueError(f"catalog_ids must be a list for record: {record_id}")
        if any(not isinstance(item, str) or not item for item in parent_ids):
            raise ValueError(f"invalid catalog reference for record: {record_id}")
        missing = sorted(set(parent_ids) - catalog_ids)
        if missing:
            raise ValueError(f"record {record_id} references missing catalogs: {missing[:3]}")
        if not parent_ids:
            unassigned += 1
        has_provenance = bool(record.get("source_urls") and record.get("source_page_ids"))
        if not has_provenance:
            missing_provenance += 1
        if parent_ids and has_provenance:
            eligible.append(record)

    summary = {
        "canonical_records_total": len(records),
        "eligible_records": len(eligible),
        "unassigned_records_excluded": unassigned,
        "records_missing_provenance_excluded": missing_provenance,
        "records_excluded_total": len(records) - len(eligible),
        "eligibility_rule": "at_least_one_valid_catalog_reference_and_source_url_and_source_page_id",
        "writes_performed": False,
    }
    return eligible, summary


def write_entry_page_staging(analysis: dict, output_dir: Path, batch_size: int = 10_000) -> dict:
    """Preflight and materialize only assigned, provenance-backed canonical records."""
    eligible, summary = preflight_entry_page_records(analysis)
    manifest = materialize_entry_pages(
        eligible, analysis["catalogs"], output_dir, batch_size=batch_size
    )
    manifest.update(summary)
    return manifest

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--query", action="append", default=[])
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--skip-output-validation", action="store_true", help="Persist candidate catalogs and indexes now; run the full validator as a separate step")
    parser.add_argument("--no-incremental", action="store_true")
    parser.add_argument("--cache-only", action="store_true", help="Build and persist per-host cache shards without catalog aggregation")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data" / ".page-derived-catalog-cache")
    parser.add_argument("--workers", type=int, default=4, help="Bounded CPU worker processes for uncached host partitions")
    parser.add_argument("--index-batch-size", type=int, default=64, help="Catalog indexes written between durable progress checkpoints")
    entry_page_mode = parser.add_mutually_exclusive_group()
    entry_page_mode.add_argument("--preflight-entry-pages", action="store_true", help="Count eligible entry pages and validate registries without writing staging files")
    entry_page_mode.add_argument("--materialize-entry-pages", action="store_true", help="Build resumable, unpublished entry-page batches from canonical analyzer records")
    parser.add_argument("--entry-page-batch-size", type=int, default=10_000, help="Records per resumable entry-page staging batch")
    parser.add_argument("--entry-page-output-dir", type=Path, default=None, help="Keep staged entry-page batches outside the catalog snapshot directory")
    args = parser.parse_args()
    if args.validate_only:
        print(json.dumps(validate_outputs(args.output_dir, progress=True), indent=2))
        return
    previous_snapshot = _read_previous_snapshot(args.output_dir)
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    source_manifest = json.loads(args.index.read_text(encoding="utf-8"))
    index = load_index(args.index)
    analyze = analyze_pages if args.no_incremental else analyze_pages_incremental
    analysis = analyze(
        index.get("pages", []),
        source_total=source_manifest.get("total_pages"),
        source_updated_at=datetime.fromtimestamp(source_manifest.get("updated_at", 0), timezone.utc).isoformat().replace("+00:00", "Z") if source_manifest.get("updated_at") else None,
        source_index_sha256=hashlib.sha256(args.index.read_bytes()).hexdigest(),
        **({} if args.no_incremental else {"cache_dir": args.cache_dir, "progress": True, "cache_only": args.cache_only, "workers": args.workers}),
    )
    if args.cache_only:
        print(json.dumps(analysis, indent=2))
        return
    finished_at = datetime.now(timezone.utc)
    finished_iso = finished_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    analysis["generated_at"] = finished_iso
    analysis["analysis_started_at"] = started_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    analysis["analysis_finished_at"] = finished_iso
    analysis["persisted_snapshot_at"] = finished_iso
    analysis["analysis_elapsed_seconds"] = round(time.monotonic() - started_monotonic, 3)
    if previous_snapshot:
        previous_at = datetime.fromisoformat(previous_snapshot["snapshot_at"].replace("Z", "+00:00"))
        wall_seconds = max(0.001, (finished_at - previous_at).total_seconds())
        current_counts = {key: analysis["metrics"].get(key, 0) for key in previous_snapshot["counts"]}
        measured = measure_persisted_count_deltas(
            previous_snapshot["counts"], current_counts, wall_seconds
        )
        analysis["previous_counts"] = previous_snapshot["counts"]
        analysis["count_deltas"] = measured["count_deltas"]
        analysis["negative_count_deltas"] = measured["negative_count_deltas"]
        analysis["elapsed_wall_clock_seconds"] = round(wall_seconds, 3)
        analysis["throughput"] = measured["throughput"]
    else:
        analysis["previous_counts"] = None
        analysis["count_deltas"] = None
        analysis["elapsed_wall_clock_seconds"] = None
        analysis["throughput"] = None
    if args.preflight_entry_pages:
        _, preflight = preflight_entry_page_records(analysis)
        print(json.dumps({"entry_page_preflight": preflight}, indent=2))
        return
    manifest = write_outputs(
        analysis,
        args.output_dir,
        index_batch_size=args.index_batch_size,
        progress=True,
        validate_output=not args.skip_output_validation,
    )
    entry_page_staging = None
    if args.materialize_entry_pages:
        entry_page_staging = write_entry_page_staging(
            analysis,
            args.entry_page_output_dir or (args.output_dir / "entry-pages"),
            batch_size=args.entry_page_batch_size,
        )
    print(json.dumps({
        "entry_page_staging": entry_page_staging,
        "metrics": analysis["metrics"],
        "previous_counts": analysis["previous_counts"],
        "count_deltas": analysis["count_deltas"],
        "elapsed_wall_clock_seconds": analysis["elapsed_wall_clock_seconds"],
        "analysis_elapsed_seconds": analysis["analysis_elapsed_seconds"],
        "throughput": analysis["throughput"],
        "catalog_index_files": manifest["catalog_count"],
        "files": len(manifest["files"]),
    }, indent=2))
    for query in (args.query or ["Rolex", "Las Vegas"]):
        print(json.dumps({
            "query": query,
            "results": search_catalog_network(query, analysis),
            "source_page_evidence": search_source_page_evidence(query, index.get("pages", []), limit=5),
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()

# Incremental catalog analysis trigger checkpoint 2026-11-21 16:31Z.

# Inventory recovery checkpoint: reanalyze the refreshed 185,860-page public manifest.
