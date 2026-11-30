#!/usr/bin/env python3
"""Fail-closed source-terms, robots.txt, redirect, and rate-limit gate for catalog APIs and landing pages."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from crawl import (
    UA,
    RobotsAwareRedirectHandler,
    effective_host_delay,
    load_robots_policy,
    robots_can_fetch,
    same_origin,
)
from safe_http import build_pinned_opener

REGISTRY_PATH = Path(__file__).with_name("catalog-source-terms.json")
_REVIEWED_STATUSES = {"reviewed", "reviewed_per_dataset"}
_REGISTRY = None
_ROBOTS_CACHE = {}
_LAST_REQUEST_AT = {}
_REQUEST_COUNTS = {}


class SourcePolicyError(ValueError):
    """Raised when source terms or robots.txt do not authorize a catalog request."""


class SourceRequestBudgetExceeded(SourcePolicyError):
    """Raised when a reviewed host's per-run request budget is exhausted."""


def load_registry() -> dict:
    global _REGISTRY
    if _REGISTRY is None:
        payload = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        if payload.get("default_policy") != "deny" or not isinstance(payload.get("sources"), dict):
            raise SourcePolicyError("catalog source policy registry must use a deny-by-default sources map")
        _REGISTRY = payload
    return _REGISTRY


def policy_for_host(host: str) -> dict | None:
    if not isinstance(host, str) or not host:
        return None
    value = load_registry()["sources"].get(host.lower().rstrip("."))
    return dict(value) if isinstance(value, dict) else None


def path_allowed(path: str, prefixes: list[str]) -> bool:
    if not isinstance(path, str) or not isinstance(prefixes, list):
        return False
    return any(
        isinstance(prefix, str)
        and prefix.startswith("/")
        and (path == prefix or path.startswith(prefix.rstrip("/") + "/"))
        for prefix in prefixes
    )


def _catalog_path_pattern_allowed(path: str, patterns: object) -> bool:
    """Match exact path shapes; '*' matches one segment and never crosses '/'. """
    if not isinstance(patterns, list):
        return False
    decoded_path = urllib.parse.unquote(path)
    if decoded_path.count("/") != path.count("/") or "\\" in decoded_path:
        return False
    path_segments = [segment for segment in path.split("/") if segment]
    if any(segment in {".", ".."} for segment in path_segments):
        return False
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.startswith("/"):
            continue
        pattern_segments = [segment for segment in pattern.split("/") if segment]
        if len(pattern_segments) != len(path_segments):
            continue
        if all(expected == "*" or expected == actual for expected, actual in zip(pattern_segments, path_segments)):
            return True
    return False


def _purpose_path_allowed(path: str, policy: dict, purpose: str) -> bool:
    if purpose == "discovery":
        return path_allowed(path, policy.get("allowed_api_paths") or [])
    if purpose == "probe":
        return path_allowed(path, policy.get("allowed_probe_paths") or [])
    if purpose == "landing_page":
        return (
            path_allowed(path, policy.get("allowed_catalog_paths") or [])
            or _catalog_path_pattern_allowed(path, policy.get("allowed_catalog_path_patterns"))
        )
    return False


def authorize_source_url(url: str, purpose: str = "discovery") -> tuple[dict, object, float, list[str]]:
    parsed = urllib.parse.urlsplit(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise SourcePolicyError("invalid source URL port") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise SourcePolicyError("catalog source URLs must be credential-free HTTPS URLs")
    host = parsed.hostname.lower().rstrip(".")
    policy = policy_for_host(host)
    if not policy or policy.get("discovery_allowed") is not True:
        raise SourcePolicyError(f"source terms do not authorize discovery for {host}")
    if policy.get("terms_status") not in _REVIEWED_STATUSES or not policy.get("terms_url") or not policy.get("reviewed_at"):
        raise SourcePolicyError(f"source terms are not reviewed for {host}")
    if purpose == "discovery":
        allowed_paths = policy.get("allowed_api_paths") or []
    elif purpose == "probe":
        allowed_paths = policy.get("allowed_probe_paths") or []
    elif purpose == "landing_page":
        if policy.get("metadata_only") is not True:
            raise SourcePolicyError("catalog landing-page discovery must remain metadata-only")
        metadata_fields = policy.get("allowed_metadata_fields")
        prohibited_content = policy.get("prohibited_content")
        if not isinstance(metadata_fields, list) or not metadata_fields:
            raise SourcePolicyError("catalog landing-page policy must enumerate allowed metadata fields")
        if not isinstance(prohibited_content, list) or not prohibited_content:
            raise SourcePolicyError("catalog landing-page policy must enumerate prohibited content")
        allowed_paths = policy.get("allowed_catalog_paths") or []
    else:
        raise SourcePolicyError("unsupported catalog request purpose")
    if not _purpose_path_allowed(parsed.path, policy, purpose):
        raise SourcePolicyError(f"path is outside the approved {purpose} allowlist for {host}")
    parser = _ROBOTS_CACHE.get(host)
    if parser is None:
        try:
            parser = load_robots_policy("https://" + host)
        except Exception as exc:
            raise SourcePolicyError(f"robots.txt could not be safely verified for {host}: {type(exc).__name__}") from exc
        _ROBOTS_CACHE[host] = parser
    if not robots_can_fetch(parser, UA, url):
        raise SourcePolicyError(f"robots.txt disallows {parsed.path} on {host}")
    delay = max(float(policy.get("min_interval_seconds", 1.0)), float(effective_host_delay(parser)))
    return policy, parser, delay, list(allowed_paths)


def request_source_bytes(
    url: str,
    *,
    purpose: str = "discovery",
    max_bytes: int = 8_000_000,
    timeout: int = 20,
    accept: str = "application/json",
) -> tuple[bytes, int, dict, dict]:
    policy, parser, delay, allowed_paths = authorize_source_url(url, purpose)
    if purpose == "landing_page":
        if accept != "text/html":
            raise SourcePolicyError("catalog landing-page requests must explicitly accept text/html")
        try:
            policy_max_bytes = int(policy.get("max_response_bytes") or 0)
        except (TypeError, ValueError) as exc:
            raise SourcePolicyError("catalog landing-page policy has an invalid response-size limit") from exc
        if policy_max_bytes < 1:
            raise SourcePolicyError("catalog landing-page policy must set a positive response-size limit")
        max_bytes = min(max_bytes, policy_max_bytes)
    host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
    count = _REQUEST_COUNTS.get(host, 0)
    if count >= int(policy.get("max_requests_per_run", 1)):
        raise SourceRequestBudgetExceeded(f"per-run request budget exhausted for {host}")
    now = time.monotonic()
    previous = _LAST_REQUEST_AT.get(host)
    if previous is not None:
        wait = delay - (now - previous)
        if wait > 0:
            time.sleep(wait)
    _LAST_REQUEST_AT[host] = time.monotonic()
    _REQUEST_COUNTS[host] = count + 1

    def redirect_allowed(target: str) -> bool:
        return (
            same_origin(url, target)
            and _purpose_path_allowed(urllib.parse.urlsplit(target).path, policy, purpose)
            and robots_can_fetch(parser, UA, target)
        )

    opener = build_pinned_opener(RobotsAwareRedirectHandler(redirect_allowed))
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        if purpose == "landing_page":
            content_type = response.headers.get("Content-Type") or response.headers.get("content-type") or ""
            if not str(content_type).lower().startswith("text/html"):
                raise SourcePolicyError("catalog landing-page response must be text/html")
        if not same_origin(url, final_url):
            raise SourcePolicyError("cross-origin catalog API redirect blocked")
        final = urllib.parse.urlsplit(final_url)
        if not _purpose_path_allowed(final.path, policy, purpose) or not robots_can_fetch(parser, UA, final_url):
            raise SourcePolicyError("catalog API redirect target is outside source policy or robots rules")
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise SourcePolicyError("catalog API response exceeded the configured size limit")
        return raw, int(response.status), dict(response.headers.items()), policy


def reset_policy_state_for_tests() -> None:
    _ROBOTS_CACHE.clear()
    _LAST_REQUEST_AT.clear()
    _REQUEST_COUNTS.clear()
