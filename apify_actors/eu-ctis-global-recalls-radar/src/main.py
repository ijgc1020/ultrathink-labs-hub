#!/usr/bin/env python3
"""EU CTIS Clinical Trials & Global Product Recalls API (FR RappelConso + US CPSC + EU RASFF, 128 MB)."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any


_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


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
            raise ValueError("Source response exceeds 8 MB.")
        if not dec.eof:
            raise ValueError("Source gzip response was truncated.")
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


ALLOWED_HOSTS = frozenset({"euclinicaltrials.eu", "data.economie.gouv.fr", "www.saferproducts.gov", "webgate.ec.europa.eu"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def _parse_xml_safe(xml_text: str) -> ET.Element:
    if not isinstance(xml_text, str) or _UNSAFE_XML_DECL_RE.search(xml_text):
        raise ValueError("Unsafe XML document rejected (DOCTYPE/ENTITY not allowed).")
    return ET.fromstring(xml_text)  # nosec B314


def _get(url: str, body: dict[str, Any] | None = None, as_text: bool = False) -> Any:
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "User-Agent": "UltrathinkLabs/2.1",
        "Accept": "application/xml,text/xml,*/*" if as_text else "application/json",
        "Accept-Encoding": "identity",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    try:
        with _open_https(req, timeout=22) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            if isinstance(final_url, str) and final_url:
                _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            resp_headers = getattr(resp, "headers", None) or {}
            if status != 200 or resp_headers.get("Content-Range"):
                raise ValueError("Incomplete source response.")
            expected_len = _parse_content_length(
                resp_headers, 8_000_000, ValueError,
                'Source response exceeds 8 MB.', 'Source returned conflicting or invalid Content-Length.',
            )
            raw = resp.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ValueError('Source response exceeds 8 MB.')
            if expected_len is not None and len(raw) != expected_len:
                raise ValueError('Source returned conflicting or invalid Content-Length.')
            encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
            if encoding in ("gzip", "x-gzip"):
                raw = _gunzip_bounded(raw, 8_000_000)
            elif encoding not in ("", "identity"):
                raise ValueError(f"Unsupported Content-Encoding: {encoding!r}")
            txt = raw.decode("utf-8-sig")
            return txt if as_text else json.loads(txt)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise


def _clean_odsql(val: str) -> str:
    return re.sub(r'["\\\r\n;]', " ", str(val or "")).strip()[:120]


def _object(value):
    if (not isinstance(value, dict) or value.get("partial") or value.get("truncated")
            or value.get("incomplete") or value.get("complete") is False or value.get("ok") is False or value.get("error") or value.get("errors")
            or value.get("success") is False or value.get("showWarning")):
        raise ValueError("Incomplete source data.")
    return value


def _page(payload, field, total):
    rows = _object(payload).get(field)
    if not isinstance(rows, list):
        raise ValueError("Missing source records.")
    if total is not None and (type(total) is not int or total < len(rows) or (total and not rows)):
        raise ValueError("Inconsistent source counts.")
    return [_object(row) for row in rows]


def _trial_page(payload):
    pagination = _object(_object(payload).get("pagination", {}))
    rows = _page(payload, "data", pagination.get("totalRecords"))
    for row in rows:
        for field in (row.get("ctNumber"), row.get("ctTitle") or row.get("shortTitle")):
            if not isinstance(field, str) or not field.strip():
                raise ValueError("Missing CTIS trial number or title.")
    return rows


def _gtins(row: dict[str, Any]) -> list[str]:
    """RappelConso identifiers precede a dollar sign, followed by batch and date fields."""
    entries = row.get("identification_produits") or []
    if not isinstance(entries, list):
        entries = [entries]
    primary = row.get("gtin") or []
    entries = entries + (primary if isinstance(primary, list) else [primary])
    codes = (re.sub(r"[ -]", "", str(entry).partition("$")[0].strip()) for entry in entries)
    return list(dict.fromkeys(code for code in codes if re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", code)))


def _cpsc_records(data, now_dt, now):
    if not isinstance(data, list):
        raise ValueError("Unexpected CPSC response.")
    rows = {}
    for entry in data:
        row = _object(entry)
        title = row.get("Title")
        number = row.get("RecallNumber") or row.get("RecallID")
        if type(number) not in (str, int):
            raise ValueError("Invalid CPSC reference.")
        reference = str(number).strip()
        if (not reference or reference == "0" or not isinstance(title, str) or not title.strip()
                or re.match(r"\s*error retrieving recalls?\b", title, re.I)):
            raise ValueError("CPSC returned a provider error or incomplete notice.")
        date = row.get("RecallDate")
        if not isinstance(date, str) or not date.strip():
            continue
        date = date.strip()
        try:
            when = datetime.fromisoformat(date.replace("Z", "+00:00")).date()
        except ValueError:
            continue
        if not 0 <= (now_dt.date() - when).days <= 180:
            continue
        products = row.get("Products") or []
        upcs = row.get("ProductUPCs") or []
        if not isinstance(products, list) or not isinstance(upcs, list):
            raise ValueError("Invalid product list.")
        codes = _gtins({"gtin": [_object(product).get("UPC") or "" for product in upcs + products]})
        rows.setdefault(reference, {
            "source": "US_CPSC", "reference": reference, "title": title,
            "sponsor_or_brand": ((row.get("Manufacturers") or [{}])[0]).get("Name") or "",
            "category_or_condition": (products or [{}])[0].get("Type") or "",
            "gtin_or_status": ((row.get("Hazards") or [{}])[0]).get("Name") or "",
            "gtins": codes, "published_date": date, "official_url": row.get("URL") or "", "scraped_utc": now,
        })
    return sorted(rows.values(), key=lambda item: item["published_date"], reverse=True)


def _rasff_records(rss, kw, now):
    root = _parse_xml_safe(rss)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None or channel.find("error") is not None:
        raise ValueError("Unexpected RASFF response.")
    out = []
    seen_links = set()
    for item in channel.findall("item")[:40]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            raise ValueError("Incomplete RASFF item.")
        if link in seen_links:
            continue
        seen_links.add(link)
        if kw and kw.casefold() not in title.casefold():
            continue
        out.append({
            "source": "EU_RASFF", "reference": link.rstrip("/").split("/")[-1],
            "title": title, "sponsor_or_brand": "EU Member State Notification",
            "category_or_condition": "Food/Feed/FCM", "gtin_or_status": "EU RASFF Alert",
            "published_date": item.findtext("pubDate") or "", "official_url": link, "scraped_utc": now,
        })
    return out


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = str(cfg.get("mode") or "EU_CTIS_TRIALS").upper().strip()
    kw = str(cfg.get("keyword") or "").strip()
    gtin = re.sub(r"[\s-]", "", str(cfg.get("gtin") or ""))
    if gtin and mode == "GLOBAL_RECALLS" and not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", gtin):
        raise ValueError("Use an exact GTIN with 8, 12, 13 or 14 digits. Preserve leading zeros.")
    if mode not in ("GLOBAL_RECALLS", "EU_CTIS", "EU_CTIS_TRIALS"):
        raise ValueError("Choose GLOBAL_RECALLS or EU_CTIS_TRIALS.")
    limit = max(1, min(60, int(cfg.get("maxRecords") or 20)))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if mode in ("EU_CTIS_TRIALS", "EU_CTIS"):
        out: list[dict[str, Any]] = []
        seen_ct: set[str] = set()
        incomplete = False
        page_size = min(30, limit)
        page = 1
        while len(out) < limit and page <= 3:
            try:
                d = _get(
                    "https://euclinicaltrials.eu/ctis-public-api/search",
                    {"pagination": {"page": page, "size": page_size}, "searchCriteria": {"containAll": kw or "oncology"}},
                )
                batch = _trial_page(d)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                if not out:
                    raise RuntimeError("EU CTIS API unavailable. Clinical trials could not be retrieved.") from exc
                incomplete = True
                print("Partial coverage. EU CTIS pagination interrupted.", file=sys.stderr)
                break
            if not batch:
                break
            for t in batch:
                ct_num = str(t.get("ctNumber") or "")
                if ct_num and ct_num in seen_ct:
                    continue
                if ct_num:
                    seen_ct.add(ct_num)
                out.append({
                    "source": "EU_CTIS",
                    "reference": ct_num,
                    "title": t.get("ctTitle") or t.get("shortTitle") or "",
                    "sponsor_or_brand": t.get("sponsor") or "",
                    "category_or_condition": t.get("conditions") or "",
                    "gtin_or_status": str(t["ctStatus"]) if t.get("ctStatus") is not None else "",
                    "published_date": t.get("startDateEU") or t.get("decisionDateOverall") or t.get("decisionDate") or "",
                    "official_url": f"https://euclinicaltrials.eu/search-for-clinical-trials/?lang=en&EUCT={urllib.parse.quote(ct_num)}",
                    "scraped_utc": now,
                })
                if len(out) >= limit:
                    break
            if len(batch) < page_size:
                break
            page += 1
        return [{**row, "partial": incomplete, "skipped_sources": ["CTIS page"] if incomplete else [],
                 "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
                 "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
                 "details": str(row["category_or_condition"])} for row in out[:limit]]

    fr_rows: list[dict[str, Any]] = []
    cpsc_rows: list[dict[str, Any]] = []
    rasff_rows: list[dict[str, Any]] = []
    missing = []
    # 1. France RappelConso (GTIN/EAN)
    try:
        parts = [f"limit={60 if gtin else min(25, limit)}", "order_by=date_publication%20desc"]
        if gtin:
            parts.append("where=" + urllib.parse.quote(f'search(identification_produits,"{gtin}")'))
        elif kw:
            parts.append("where=" + urllib.parse.quote(f'search(libelle,"{_clean_odsql(kw)}")'))
        fr = _get("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/rappelconso-v2-gtin-espaces/records?" + "&".join(parts))
        french = _page(fr, "results", _object(fr).get("total_count"))
        seen_references = set()
        for r in french:
            codes = _gtins(r)
            if not codes and not (r.get("numero_fiche") and (r.get("libelle") or r.get("modeles_ou_references"))):
                raise ValueError("Incomplete RappelConso notice.")
            if gtin and gtin not in codes:
                continue
            if "numero_fiche" in r and (not isinstance(r["numero_fiche"], str) or not r["numero_fiche"].strip()):
                raise ValueError("Invalid RappelConso identifier.")
            reference = str(r.get("numero_fiche") or "").strip()
            if reference and reference in seen_references:
                continue
            seen_references.add(reference)
            fr_rows.append({
                "source": "FR_RAPPELCONSO",
                "reference": reference,
                "title": r.get("libelle") or r.get("modeles_ou_references") or "",
                "sponsor_or_brand": r.get("marque_produit") or "",
                "category_or_condition": r.get("categorie_produit") or "",
                "gtin_or_status": gtin or (codes[0] if codes else ""),
                "gtins": codes,
                "published_date": r.get("date_publication") or "",
                "official_url": r.get("lien_vers_la_fiche_rappel") or "",
                "scraped_utc": now,
            })
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        if gtin:
            raise RuntimeError("RappelConso unavailable. The barcode could not be checked.") from exc
        fr_rows.clear()
        missing.append("RappelConso")

    # 2. US CPSC (rolling 180-day window) & EU RASFF
    if not gtin:
        try:
            since = (now_dt - timedelta(days=180)).strftime("%Y-%m-%d")
            until = now_dt.date().isoformat()
            qp = f"&RecallDescription={urllib.parse.quote(kw)}" if kw else ""
            us = _get(f"https://www.saferproducts.gov/RestWebServices/Recall?format=json&RecallDateStart={since}&RecallDateEnd={until}{qp}")
            cpsc_rows = _cpsc_records(us, now_dt, now)[:min(15, limit)]
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
            missing.append("CPSC")
        try:
            rss = _get("https://webgate.ec.europa.eu/rasff-window/backend/public/consumer/rss/all/", as_text=True)
            rasff_rows = _rasff_records(rss, kw, now)
        except (OSError, ValueError, TypeError, AttributeError, ET.ParseError):
            missing.append("RASFF")
        groups = [group for group in (fr_rows, cpsc_rows, rasff_rows) if group]
        out = []
        if groups:
            for idx in range(max(len(group) for group in groups)):
                for group in groups:
                    if idx < len(group):
                        out.append(group[idx])
    else:
        out = fr_rows
    if missing:
        message = "Incomplete recall coverage. Unavailable: " + ", ".join(missing) + "."
        if not out:
            raise RuntimeError(message)
        print(message, file=sys.stderr)

    return [{**row, "partial": bool(missing), "skipped_sources": missing,
             "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
             "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
             "details": str(row["category_or_condition"])} for row in out[:limit]]


EVENT = 'regulatory-alert'
FREE_CAP = 20


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    """Use Apify's budget-aware dataset operation. A failed write must fail the run."""
    # Legacy offline barcode lookups can return a code without a French notice number.
    # Such a match is not a publishable RappelConso notice.
    if any(row.get("source") == "FR_RAPPELCONSO" and not row.get("reference") for row in rows):
        raise RuntimeError("A source notice lacks a reference. No records were published.")
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        batch = rows[confirmed:confirmed + size]
        result = await actor.push_data(batch, charged_event_name=EVENT)
        if type(result.charged_count) is not int or not 0 <= result.charged_count <= size:
            raise RuntimeError("Invalid charge receipt. Check the dataset before retrying.")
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
        paying = bool(os.environ.get("APIFY_IS_AT_HOME") and os.environ.get("APIFY_USER_IS_PAYING") == "1")
        capped = FREE_CAP is not None and not paying and len(records) > FREE_CAP
        if capped:
            records = records[:FREE_CAP]
        count, limited = await _publish(Actor, records)
        suffix = " Run limit reached." if limited else (" Sample limit reached." if capped else "")
        if any(row.get("partial") for row in records):
            suffix += " Coverage incomplete. Check skipped_sources."
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 3}), indent=2))
    else:
        asyncio.run(run_apify())
