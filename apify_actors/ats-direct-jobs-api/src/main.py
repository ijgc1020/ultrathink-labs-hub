#!/usr/bin/env python3
"""Apify Actor #14: Direct Company Jobs API — Greenhouse, Lever & Ashby ATS Feed (Pure-HTTP, 128MB RAM)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from typing import Any

USER_AGENT = "AegisDirectATSJobs/1.0 (+https://apify.com)"


def _gunzip_bounded(raw: bytes, limit: int) -> bytes:
    if not raw:
        raise ValueError("invalid gzip stream")
    out = bytearray()
    buf = raw
    members = 0
    while buf:
        members += 1
        if members > 64:
            raise ValueError("gzip stream exceeded safe member limit")

        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            chunk = dec.decompress(buf, limit + 1 - len(out))
        except zlib.error as exc:
            raise ValueError("invalid gzip stream") from exc
        out.extend(chunk)
        if len(out) > limit or dec.unconsumed_tail:
            raise ValueError("ATS response exceeded safe byte limit.")
        if not dec.eof:
            raise ValueError("ATS gzip response was truncated.")
        buf = dec.unused_data
    return bytes(out)


class _BlockedUrlError(ValueError):
    """Raised when a URL or redirect violates HTTPS/public-host security policy."""


_BLOCKED_HOST_SUFFIXES = (
    ".localhost", ".local", ".internal", ".intranet", ".corp", ".lan", ".arpa", ".metadata.goog",
    ".nip.io", ".sslip.io", ".xip.io", ".localtest.me", ".lvh.me", ".vcap.me",
    ".traefik.me", ".localho.st", ".rbndr.us",
)
_BLOCKED_HOSTS = frozenset({
    "localhost", "metadata.google.internal", "metadata.goog", "metadata.azure.com",
    "localtest.me", "lvh.me", "vcap.me", "traefik.me", "localho.st", "rbndr.us",
})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_EXTRA_BLOCKED_V4 = (_CGNAT_NET, ipaddress.ip_network("192.88.99.0/24"))
_EXTRA_BLOCKED_V6 = (
    ipaddress.ip_network("fec0::/10"),
    ipaddress.ip_network("2001:20::/28"),
    ipaddress.ip_network("5f00::/16"),
    ipaddress.ip_network("3fff::/20"),
)


def _parse_content_length(resp_headers, limit: int, err_cls, oversized_msg: str, invalid_msg: str) -> int | None:
    if hasattr(resp_headers, "get_all"):
        raw_values = resp_headers.get_all("Content-Length")
        values = [str(v).strip() for v in raw_values] if raw_values else []
    else:
        raw_v = resp_headers.get("Content-Length")
        values = [str(raw_v).strip()] if raw_v is not None else []
    if not values:
        return None
    parts = [p.strip() for v in values for p in v.split(",")]
    if any(not (p.isascii() and p.isdigit()) for p in parts):
        raise err_cls(invalid_msg)
    unique = {int(p) for p in parts}
    if len(unique) != 1:
        raise err_cls(invalid_msg)
    declared = next(iter(unique))
    if declared > limit:
        raise err_cls(oversized_msg)
    return declared


def _assert_https(url: str, allowed_hosts: frozenset[str] | None = None) -> str:
    if not isinstance(url, str) or not url or "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise _BlockedUrlError("Blocked invalid URL.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise _BlockedUrlError(f"Blocked non-HTTPS URL scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise _BlockedUrlError("Blocked URL with embedded credentials.")
    if ":" in parsed.netloc.rsplit("]", 1)[-1] and parsed.netloc.rsplit(":", 1)[-1] == "":
        raise _BlockedUrlError("Blocked URL with empty port.")
    try:
        port = parsed.port
    except ValueError:
        raise _BlockedUrlError("Blocked URL with invalid port.") from None
    if port not in (None, 443):
        raise _BlockedUrlError(f"Blocked non-standard HTTPS port: {port}")
    raw_host = (parsed.hostname or "").lower()
    if not raw_host or ".." in raw_host or "%" in raw_host:
        raise _BlockedUrlError(f"Blocked disallowed host: {raw_host!r}")
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host or host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise _BlockedUrlError(f"Blocked disallowed host: {host!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise _BlockedUrlError(f"Blocked single-label host: {host!r}") from None
        last_label = host.rsplit(".", 1)[-1]
        if re.fullmatch(r"(?:\d+|0x[0-9a-f]+)", last_label):
            raise _BlockedUrlError(f"Blocked non-canonical numeric host: {host!r}") from None
    else:
        candidates = [ip]
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        for addr in candidates:
            if (not addr.is_global or getattr(addr, "is_site_local", False)
                    or addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_multicast or addr.is_reserved or addr.is_unspecified
                    or (isinstance(addr, ipaddress.IPv4Address) and any(addr in n for n in _EXTRA_BLOCKED_V4))
                    or (isinstance(addr, ipaddress.IPv6Address) and any(addr in n for n in _EXTRA_BLOCKED_V6))):
                raise _BlockedUrlError(f"Blocked non-public IP address: {host!r}")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise _BlockedUrlError(f"Blocked host outside allowlist: {host!r}")
    return url


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: frozenset[str] | None = None):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        try:
            _assert_https(target, allowed_hosts=self.allowed_hosts)
        except Exception:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


ALLOWED_HOSTS = frozenset({"boards-api.greenhouse.io", "api.ashbyhq.com", "api.lever.co"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def get_json(url: str, timeout: int = 12, limit: int = 10_000_000) -> Any:
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip, identity"},
    )
    for attempt in range(2):
        try:
            with _open_https(req, timeout=timeout) as r:
                final_url = r.geturl() if hasattr(r, "geturl") else url
                if isinstance(final_url, str) and final_url:
                    _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
                status = getattr(r, "status", None)
                if status is None and hasattr(r, "getcode"):
                    status = r.getcode()
                resp_headers = getattr(r, "headers", None) or {}
                if status != 200 or resp_headers.get("Content-Range"):
                    raise ValueError(f"ATS returned unexpected or partial response (status={status}).")
                expected_len = _parse_content_length(
                    resp_headers, limit, ValueError,
                    'ATS response exceeded safe byte limit.', 'ATS returned conflicting or invalid Content-Length.',
                )
                raw = r.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError('ATS response exceeded safe byte limit.')
                if expected_len is not None and len(raw) != expected_len:
                    raise ValueError('ATS returned conflicting or invalid Content-Length.')
                encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
                if encoding in ("gzip", "x-gzip"):
                    raw = _gunzip_bounded(raw, limit)
                elif encoding not in ("", "identity"):
                    raise ValueError(f"Unsupported ATS Content-Encoding: {encoding!r}")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if attempt == 0 and code in (429, 500, 502, 503, 504):
                time.sleep(0.4)
                continue
            raise
        except urllib.error.URLError:
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise


def _remote(location: str, workplace: str = "") -> bool:
    if workplace.strip():
        return workplace.strip().casefold() == "remote"
    return bool(re.search(r"\bremote\b", location, re.I)
                and not re.search(r"\b(?:non[- ]?remote|not remote|no remote|hybrid|on[- ]?site)\b", location, re.I))


def fetch_greenhouse(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs")
    out = []
    for j in data.get("jobs") or []:
        if not isinstance(j, dict) or not j.get("id"):
            continue
        loc = ((j.get("location") or {}).get("name")) or ""
        depts = [d.get("name", "") for d in (j.get("departments") or []) if isinstance(d, dict) and d.get("name")]
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "greenhouse",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("title") or "",
            "department": ", ".join(depts),
            "location": loc,
            "is_remote": _remote(loc),
            "employment_type": "",
            "published_at": j.get("first_published") or j.get("updated_at") or "",
            "apply_url": j.get("absolute_url") or "",
        })
    return out


def fetch_ashby(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}")
    out = []
    for j in data.get("jobs") or []:
        if not isinstance(j, dict) or not j.get("id"):
            continue
        loc = str(j.get("location") or "")
        is_rem = j["isRemote"] if type(j.get("isRemote")) is bool else _remote(loc, str(j.get("workplaceType") or ""))
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "ashby",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("title") or "",
            "department": str(j.get("department") or j.get("team") or ""),
            "location": loc,
            "is_remote": is_rem,
            "employment_type": str(j.get("employmentType") or ""),
            "published_at": str(j.get("publishedAt") or ""),
            "apply_url": str(j.get("jobUrl") or j.get("applyUrl") or ""),
        })
    return out


def fetch_lever(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json")
    out = []
    for j in (data if isinstance(data, list) else []):
        if not isinstance(j, dict) or not j.get("id"):
            continue
        cats = j.get("categories") or {}
        loc = str(cats.get("location") or "")
        wp = str(j.get("workplaceType") or "")
        try:
            ts_ms = int(j.get("createdAt") or 0)
            pub = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat() if ts_ms else ""
        except (ValueError, TypeError, OverflowError, OSError):
            pub = ""
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "lever",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("text") or "",
            "department": str(cats.get("department") or cats.get("team") or ""),
            "location": loc,
            "is_remote": _remote(loc, wp),
            "employment_type": str(cats.get("commitment") or ""),
            "published_at": pub,
            "apply_url": str(j.get("hostedUrl") or j.get("applyUrl") or ""),
        })
    return out


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "ashby": fetch_ashby,
    "lever": fetch_lever,
}


def fetch_company_jobs(spec: str, now_iso: str) -> list[dict[str, Any]]:
    provider, sep, slug = spec.strip().partition(":")
    provider = provider.strip().lower()
    slug = slug.strip() if sep else spec.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", slug) or slug in (".", ".."):
        raise ValueError("Enter a board slug, without a URL or path.")
    if sep and provider not in FETCHERS:
        raise ValueError("Use greenhouse, ashby or lever before the colon.")
    for fetch in ([FETCHERS[provider]] if sep else FETCHERS.values()):
        try:
            result = fetch(slug, now_iso)
            if result:
                return result
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return []


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    companies = cfg.get("companies", ["greenhouse:stripe", "greenhouse:anthropic", "ashby:openai", "ashby:linear"])
    if not isinstance(companies, list) or not 1 <= len(companies) <= 100:
        raise ValueError("Use a list of one to 100 company boards.")
    if not isinstance(cfg.get("titleKeywords", []), list):
        raise ValueError("Use a list of job title keywords.")
    kws = [str(k).lower().strip() for k in (cfg.get("titleKeywords") or []) if str(k).strip()]
    remote_only = bool(cfg.get("remoteOnly", False))
    max_per = max(1, min(1000, int(cfg.get("maxJobsPerCompany", 50))))
    now_iso = datetime.now(timezone.utc).isoformat()

    specs = [str(spec) for spec in dict.fromkeys(companies)]
    for spec in specs:
        provider, sep, slug = spec.strip().partition(":")
        provider = provider.strip().lower()
        slug = slug.strip() if sep else spec.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", slug) or slug in (".", ".."):
            raise ValueError("Enter a board slug, without a URL or path.")
        if sep and provider not in FETCHERS:
            raise ValueError("Use greenhouse, ashby or lever before the colon.")

    if len(specs) <= 1:
        batches = [fetch_company_jobs(spec, now_iso) for spec in specs]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(specs))) as pool:
            batches = list(pool.map(lambda s: fetch_company_jobs(s, now_iso), specs))

    out: list[dict[str, Any]] = []
    seen = set()
    for jobs in batches:
        kept = 0
        for j in jobs:
            if remote_only and not j["is_remote"]:
                continue
            if kws and not any(k in j["title"].lower() for k in kws):
                continue
            key = j["ats_provider"], j["company_slug"].casefold(), j["job_id"]
            if key in seen:
                continue
            seen.add(key)
            out.append(j)
            kept += 1
            if kept >= max_per:
                break
    return out


EVENT = 'job'
FREE_CAP = 25


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    """Use Apify's budget-aware dataset operation. A failed write must fail the run."""
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        batch = rows[confirmed:confirmed + size]
        result = await actor.push_data(batch, charged_event_name=EVENT)
        if type(result.charged_count) is not int or not 0 <= result.charged_count <= size:
            raise RuntimeError('Invalid event count. Check the dataset and charges before retrying.')
        if result.charged_count != size:
            if not result.event_charge_limit_reached:
                raise RuntimeError('Unexpected event count. Check pricing and dataset before retrying.')
            return confirmed + result.charged_count, True
        confirmed += size
        if result.event_charge_limit_reached:
            return confirmed, True
    return confirmed, False


async def run_apify() -> None:
    from apify import Actor

    async with Actor:
        cfg = await Actor.get_input() or {}
        if not _budget(Actor, 1):
            await Actor.set_status_message("Run limit reached before processing any records.")
            return
        records = await asyncio.to_thread(collect_records, cfg)
        paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        capped = FREE_CAP is not None and not paying and len(records) > FREE_CAP
        if capped:
            records = records[:FREE_CAP]
        count, limited = await _publish(Actor, records)
        suffix = " Run limit reached." if limited else (" Sample limit reached." if capped else "")
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({"companies": ["greenhouse:stripe", "ashby:linear", "lever:palantir"], "maxJobsPerCompany": 3})
        print(json.dumps({"actor": "ats-direct-jobs-api", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
