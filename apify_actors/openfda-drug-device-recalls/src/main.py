"""FDA drug recalls, device recalls and 510(k) decisions."""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib

MAX_BYTES = 5_000_000
AGENT = "UltrathinkLabs/1.1 (+https://apify.com/ultrathink-labs)"


class SourceError(RuntimeError):
    """A provider could not establish a result, including an empty result."""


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


def _gunzip_bounded(raw: bytes, limit: int) -> bytes:
    if not raw:
        raise SourceError("invalid gzip stream")
    out = bytearray()
    buf = raw
    members = 0
    while buf:
        members += 1
        if members > 64:
            raise SourceError("gzip stream exceeded safe member limit")

        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            chunk = dec.decompress(buf, limit + 1 - len(out))
        except zlib.error as exc:
            raise SourceError("Source returned an unreadable gzip response.") from exc
        out.extend(chunk)
        if len(out) > limit or dec.unconsumed_tail:
            raise SourceError("Source response exceeds 5 MB. Narrow the input.")
        if not dec.eof:
            raise SourceError("Source returned a truncated gzip response.")
        buf = dec.unused_data
    return bytes(out)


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


ALLOWED_HOSTS = frozenset({"api.fda.gov"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def _request(url, timeout=15, empty_fda=False):
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    headers = {"User-Agent": AGENT, "Accept": "application/json", "Accept-Encoding": "identity"}
    req = urllib.request.Request(url, headers=headers)
    status = 0
    try:
        with _open_https(req, timeout=timeout) as response:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            if isinstance(final_url, str) and final_url:
                _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
            resp_status = getattr(response, "status", None)
            if resp_status is None and hasattr(response, "getcode"):
                resp_status = response.getcode()
            resp_headers = getattr(response, "headers", None) or {}
            if resp_status != 200 or resp_headers.get("Content-Range"):
                raise SourceError("Source returned an incomplete response.")
            expected_len = _parse_content_length(
                resp_headers, MAX_BYTES, SourceError,
                'Source response exceeds 5 MB. Narrow the input.', 'Source returned conflicting or invalid Content-Length.',
            )
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise SourceError('Source response exceeds 5 MB. Narrow the input.')
            if expected_len is not None and len(data) != expected_len:
                raise SourceError('Source returned conflicting or invalid Content-Length.')
            encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
            if encoding in ("gzip", "x-gzip"):
                data = _gunzip_bounded(data, MAX_BYTES)
            elif encoding not in ("", "identity"):
                raise SourceError("Source returned an unsupported content encoding.")
    except _BlockedUrlError:
        raise
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            data = exc.read(2048) if status == 404 and empty_fda else b""
        except OSError:
            data = b""
        finally:
            exc.close()
    except (OSError, ValueError):
        raise SourceError("Could not reach the selected data source. Retry later.") from None
    if status:
        if status == 404 and empty_fda:
            try:
                err = json.loads(data)["error"]
                if err.get("code") == "NOT_FOUND" and str(err.get("message", "")).lower().startswith("no matches found"):
                    return {"results": []}
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
        if status in (403, 429):
            raise SourceError("Access limited by the data source. Retry later.")
        raise SourceError(f"Source returned HTTP {status}. Check the input or try later.")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise SourceError("Source returned an unreadable response.") from None
    if not isinstance(payload, dict) or payload.get("error") or payload.get("errors"):
        raise SourceError("Source did not return a usable result.")
    return payload


def _items(response, field):
    rows = response.get(field) if isinstance(response, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SourceError(f"Missing or invalid {field} list in the response.")
    return rows


def _limit(cfg, key, default, ceiling):
    value = cfg.get(key, default)
    if type(value) is not int or not 1 <= value <= ceiling:
        raise ValueError(f"{key} must be a whole number from 1 through {ceiling}.")
    return value


def _text(cfg, key, default="", max_length=256):
    value = cfg.get(key, default)
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise ValueError(f"{key} must be text with at most {max_length} characters.")
    return value.strip()


def _utc():
    return datetime.now(timezone.utc)


def _time():
    return _utc().isoformat().replace("+00:00", "Z")


SLUG = 'openfda-drug-device-recalls'
EVENT = 'fda-record'
FREE_CAP = 20
SAMPLE = {'datasetType': 'drug_recalls', 'maxRecords': 5}


ENDPOINTS = {
    "drug_recalls": ("https://api.fda.gov/drug/enforcement.json", "report_date"),
    "device_recalls": ("https://api.fda.gov/device/enforcement.json", "report_date"),
    "device_510k": ("https://api.fda.gov/device/510k.json", "decision_date"),
}


def _iso(raw):
    value = str(raw or "")
    if re.fullmatch(r"[0-9]{8}", value):
        value = value[:4] + "-" + value[4:6] + "-" + value[6:]
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


IDENTIFIER_RE = re.compile(r"[A-Za-z0-9-]+")


def _id_str(value):
    return "" if value is None or isinstance(value, bool) else str(value).strip()


def _record(item, dataset, stamp, last_update):
    device = dataset == "device_510k"
    endpoint, date_field = ENDPOINTS[dataset]
    key = "k_number" if device else "recall_number"
    identifier = _id_str(item.get(key))
    if not device and not IDENTIFIER_RE.fullmatch(identifier):
        key = "event_id"
        identifier = _id_str(item.get(key))
    if not IDENTIFIER_RE.fullmatch(identifier):
        raise SourceError("A source record lacks a usable identifier.")
    event_date = str(item.get(date_field) or "")
    expression = f'{key}:"{identifier}"'
    return {
        "timestamp_utc": stamp, "feed_type": dataset, "record_id": identifier, "id_type": key,
        "source_url": endpoint + "?" + urllib.parse.urlencode({"search":expression}),
        "source_last_updated": last_update,
        "firm_name": item.get("applicant" if device else "recalling_firm") or "",
        "classification": item.get("decision_description" if device else "classification") or "",
        "status": item.get("clearance_type" if device else "status") or "",
        "event_date": event_date, "event_date_iso": _iso(event_date), "date_type": date_field,
        "state": item.get("state") or "",
        "product_description": item.get("device_name" if device else "product_description") or "",
        "reason_or_specialty": item.get("advisory_committee_description" if device else "reason_for_recall") or "",
        "decision_code": item.get("decision_code") or "",
        "decision_description": item.get("decision_description") or "",
        "product_code": item.get("product_code") or "",
        "recall_initiated": _iso(item.get("recall_initiation_date")) if not device else "",
        "recall_event_id": str(item.get("event_id") or "") if not device else "",
    }


def collect_records(cfg):
    dataset = _text(cfg, "datasetType", "drug_recalls")
    if dataset not in ENDPOINTS:
        raise ValueError("Choose drug_recalls, device_recalls or device_510k.")
    keyword = _text(cfg, "searchKeyword", max_length=500)
    limit = _limit(cfg, "maxRecords", 25, 100)
    endpoint, date = ENDPOINTS[dataset]
    params = {"limit": limit, "sort": date + ":desc"}
    if keyword:
        params["search"] = keyword
    data = _request(endpoint + "?" + urllib.parse.urlencode(params), empty_fda=True)
    stamp = _time()
    updated = _iso((data.get("meta") or {}).get("last_updated"))
    records = {}
    for item in _items(data, "results"):
        row = _record(item, dataset, stamp, updated)
        key = (row["id_type"],row["record_id"])
        # An event can cover multiple products. Fall back to a per-product key.
        if key[0] == "event_id":
            key += (row["product_description"], row["firm_name"])
        records.setdefault(key, row)
        if len(records) == limit:
            break
    return list(records.values())


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        result = await actor.push_data(rows[confirmed:confirmed + size], charged_event_name=EVENT)
        if type(result.charged_count) is not int or not 0 <= result.charged_count <= size:
            raise RuntimeError("Unexpected charge count. Check the pricing and dataset before retrying.")
        if result.charged_count != size:
            if not result.event_charge_limit_reached or not 0 <= result.charged_count < size:
                raise RuntimeError("Unexpected charge count. Check the pricing and dataset before retrying.")
            return confirmed + result.charged_count, True
        confirmed += size
        if result.event_charge_limit_reached:
            return confirmed, True
    return confirmed, False


async def run_apify():
    from apify import Actor
    async with Actor:
        cfg = await Actor.get_input() or {}
        if not _budget(Actor, 1):
            await Actor.set_status_message("Run limit reached before processing any records.")
            return
        records = await asyncio.to_thread(collect_records, cfg)
        cap = FREE_CAP if os.environ.get("APIFY_USER_IS_PAYING") != "1" else len(records)
        count, limited = await _publish(Actor, records[:cap])
        suffix = " Run limit reached." if limited else (" Sample limit reached." if len(records) > cap else "")
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


def main():
    if "--local" in sys.argv:
        rows = collect_records(SAMPLE)
        print(json.dumps({"actor": SLUG, "count": len(rows), "top3": rows[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
