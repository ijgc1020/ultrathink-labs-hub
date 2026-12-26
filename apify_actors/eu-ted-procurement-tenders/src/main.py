#!/usr/bin/env python3
"""Official EU TED v3 & UK Find a Tender Public Procurement API (Pure HTTP, 128 MB)."""
from __future__ import annotations

import asyncio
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
from datetime import datetime, timedelta, timezone
from typing import Any


def _pick(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return _pick(obj[0]) if obj else ""
    if isinstance(obj, dict):
        for k in ("eng", "deu", "fra", "spa"):
            if k in obj:
                return _pick(obj[k])
        vals = list(obj.values())
        return _pick(vals[0]) if vals else ""
    return str(obj)


def _list_notices(data, key):
    values = data.get(key) if isinstance(data, dict) else None
    if not isinstance(values, list):
        raise ValueError('Unexpected portal response.')
    return [row for row in values if isinstance(row, dict)]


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
            raise ValueError("Portal response exceeded safe size limit.")
        if not dec.eof:
            raise ValueError("Portal gzip response was truncated.")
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


ALLOWED_HOSTS = frozenset({"api.ted.europa.eu", "www.find-tender.service.gov.uk"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def _fetch(req, limit: int = 8_000_000):
    _assert_https(req.full_url, allowed_hosts=ALLOWED_HOSTS)
    if not req.has_header("Accept-encoding"):
        req.add_header("Accept-Encoding", "gzip, identity")
    for attempt in range(2):
        try:
            with _open_https(req, timeout=20) as response:
                final_url = response.geturl() if hasattr(response, "geturl") else req.full_url
                if isinstance(final_url, str) and final_url:
                    _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
                status = getattr(response, "status", None)
                if status is None and hasattr(response, "getcode"):
                    status = response.getcode()
                resp_headers = getattr(response, "headers", None) or {}
                if status != 200 or resp_headers.get("Content-Range"):
                    raise ValueError(f"Portal returned unexpected or partial response (status={status}).")
                expected_len = _parse_content_length(
                    resp_headers, limit, ValueError,
                    'Portal response exceeded safe size limit.', 'Portal returned conflicting or invalid Content-Length.',
                )
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError('Portal response exceeded safe size limit.')
                if expected_len is not None and len(raw) != expected_len:
                    raise ValueError('Portal returned conflicting or invalid Content-Length.')
                encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
                if encoding in ("gzip", "x-gzip"):
                    raw = _gunzip_bounded(raw, limit)
                elif encoding not in ("", "identity"):
                    raise ValueError(f"Unsupported portal Content-Encoding: {encoding!r}")
                return json.loads(raw.decode('utf8'))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if attempt == 0 and code in (429, 500, 502, 503, 504):
                time.sleep(0.5)
                continue
            raise
        except urllib.error.URLError:
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise


def _recent(stamp, since):
    try:
        return datetime.fromisoformat(stamp[:10] if '-' in stamp[:10] else stamp[:8]).date() >= since
    except (ValueError, TypeError):
        return False


def _ted(clauses, limit, since):
    fields = ['publication-number', 'notice-title', 'buyer-name', 'buyer-country', 'publication-date',
              'deadline-receipt-tender-date-lot']
    rows = {}
    page_size = min(limit, 50)
    for page in range(1, 4):
        query = {'query': ' AND '.join(clauses), 'fields': fields, 'page': page, 'limit': page_size}
        req = urllib.request.Request('https://api.ted.europa.eu/v3/notices/search',
                                     data=json.dumps(query).encode(), method='POST',
                                     headers={'Content-Type':'application/json','Accept':'application/json',
                                              'User-Agent':'UltrathinkLabs/2.1'})
        notices = _list_notices(_fetch(req), 'notices')
        previous = len(rows)
        for notice in notices:
            number = _pick(notice.get('publication-number'))
            stamp = _pick(notice.get('publication-date'))
            if not number or not _recent(stamp, since):
                continue
            xml = (notice.get('links') or {}).get('xml') or {}
            rows[number] = {
                'source': 'EU_TED_V3', 'publication_number': number, 'publication_date': stamp,
                'deadline_date': _pick(notice.get('deadline-receipt-tender-date-lot')),
                'buyer_country': _pick(notice.get('buyer-country')),
                'buyer_name': _pick(notice.get('buyer-name')), 'title': _pick(notice.get('notice-title')),
                'notice_url': f'https://ted.europa.eu/en/notice/-/detail/{number}',
                'xml_url': (_pick(xml.get('MUL')) if isinstance(xml,dict) else '') or f'https://ted.europa.eu/en/notice/{number}/xml',
            }
            if len(rows) >= limit:
                return list(rows.values())
        if len(notices) < page_size or len(rows) == previous:
            break
    return list(rows.values())


def _uk(keyword, limit, since):
    req = urllib.request.Request('https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit=50',
                                 headers={'User-Agent':'UltrathinkLabs/2.1','Accept':'application/json'})
    rows = {}
    for release in _list_notices(_fetch(req), 'releases'):
        tender = release.get('tender') or {}
        stamp = str(release.get('date') or '')
        identifier = str(release.get('id') or '')
        title = str(tender.get('title') or '')
        if not identifier or not _recent(stamp, since):
            continue
        if keyword.casefold() not in (title + ' ' + str(tender.get('description') or '')).casefold():
            continue
        rows[identifier] = {
            'source': 'UK_FIND_A_TENDER', 'publication_number': str(release.get('ocid') or identifier),
            'publication_date': stamp, 'deadline_date': (tender.get('tenderPeriod') or {}).get('endDate') or '',
            'buyer_country': 'GBR', 'buyer_name': (release.get('buyer') or {}).get('name') or '',
            'title': title, 'notice_url': f'https://www.find-tender.service.gov.uk/Notice/{identifier}', 'xml_url': '',
        }
        if len(rows) >= limit:
            break
    return list(rows.values())


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw = cfg.get('countries')
    if raw is None:
        raw = ['DEU', 'FRA']
    elif isinstance(raw, str):
        raw = raw.split(',')
    elif not isinstance(raw, (list, tuple, set)):
        raise ValueError('Use three-letter country codes such as DEU or FRA.')
    countries = list(dict.fromkeys(str(c).strip().upper() for c in raw if str(c).strip()))
    if any(not re.fullmatch(r'[A-Z]{3}', c) for c in countries):
        raise ValueError('Use three-letter country codes such as DEU or FRA.')
    keyword = re.sub(r'["\\\r\n;()]', ' ', str(cfg.get('keyword') or '')).strip()[:100]
    days = max(1, min(90, int(cfg.get('daysBack', 14))))
    limit = max(1, min(100, int(cfg.get('maxNotices', 25))))
    now = datetime.now(timezone.utc)
    since = now.date() - timedelta(days=days-1)
    clauses = [f'publication-date >= {since:%Y%m%d}']
    if countries:
        clauses.append(f"buyer-country IN ({' '.join(countries)})")
    if keyword:
        clauses.append(f'FT~"{keyword}"')
    sources = [('EU TED', lambda: _ted(clauses, limit, since))]
    if cfg.get('includeUkFindATender', True):
        sources.append(('UK Find a Tender', lambda: _uk(keyword, limit, since)))
    groups, unavailable = [], []
    for name, fetch in sources:
        try:
            groups.append(fetch())
        except (OSError, ValueError, TypeError, AttributeError):
            unavailable.append(name)
    if not groups:
        raise RuntimeError('No procurement portal responded with usable data.')
    if unavailable:
        print('Partial coverage. Unavailable portals ' + ', '.join(unavailable), file=sys.stderr)
    output = []
    for i in range(max(map(len,groups))):
        for group in groups:
            if i < len(group):
                row = group[i]
                output.append({**row, 'portal': row['source'], 'timestamp_utc': now.isoformat(),
                               'scraped_utc': now.isoformat(), 'unavailable_sources': unavailable.copy()})
    return output[:limit]


EVENT = 'tender-notice'
FREE_CAP = 20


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


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"countries": ["DEU"], "maxNotices": 4}), indent=2))
    else:
        asyncio.run(run_apify())
