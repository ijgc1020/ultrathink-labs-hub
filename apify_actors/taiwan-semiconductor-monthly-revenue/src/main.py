"""Taiwan TWSE monthly revenue by company & sector."""

from __future__ import annotations

import asyncio
import csv
import io
import ipaddress
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

def amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def setting(cfg, key, default, low, high, *, integer=False):
    value = amount(cfg.get(key, default))
    if value is None or not low <= value <= high or (integer and not value.is_integer()):
        raise ValueError(f"Use a {'whole ' if integer else ''}number between {low} and {high} for {key}.")
    return int(value) if integer else value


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
            raise RuntimeError("The source response exceeded the safe size limit. Narrow the request.")
        if not dec.eof:
            raise RuntimeError("The source response was truncated.")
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


ALLOWED_HOSTS = frozenset({"openapi.twse.com.tw"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def request_text(url, payload=None, timeout=15, agent="UltrathinkLabs/1.2", limit=4_000_000):
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    headers = {"User-Agent": agent, "Accept": "application/json, text/csv",
               "Accept-Encoding": "identity"}
    data = None
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with _open_https(request, timeout=timeout) as response:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            if isinstance(final_url, str) and final_url:
                _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
            status = getattr(response, "status", None)
            if status is None and hasattr(response, "getcode"):
                status = response.getcode()
            resp_headers = getattr(response, "headers", None) or {}
            if status != 200 or resp_headers.get("Content-Range"):
                raise RuntimeError("TWSE returned an incomplete response.")
            expected_len = _parse_content_length(
                resp_headers, limit, RuntimeError,
                "The source response exceeded the safe size limit. Narrow the request.",
                "TWSE returned an unexpected response length.",
            )
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise RuntimeError("The source response exceeded the safe size limit. Narrow the request.")
            if expected_len is not None and len(raw) != expected_len:
                raise RuntimeError("TWSE returned an unexpected response length.")
            encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
            if encoding in ("gzip", "x-gzip"):
                raw = _gunzip_bounded(raw, limit)
            elif encoding not in ("", "identity"):
                raise RuntimeError("TWSE returned an unsupported content encoding.")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise
    return raw.decode("utf-8-sig")


REQUIRED_COLUMNS = {"公司代號", "公司名稱", "資料年月", "營業收入-當月營收"}


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise RuntimeError("TWSE returned duplicate JSON fields.")
    return obj


def parse_table(text):
    """TWSE serves CSV and JSON at the same URL. Validate the whole table before filtering."""
    text = text.lstrip("\ufeff \t\r\n")
    if not text or "\x00" in text:
        raise RuntimeError("TWSE returned an empty or invalid response.")
    try:
        if text.startswith(("[", "{")):
            rows = json.loads(text, object_pairs_hook=_unique_object)
        else:
            reader = csv.reader(io.StringIO(text, newline=""), strict=True)
            headers = [value.strip() for value in next(reader, [])]
            if not REQUIRED_COLUMNS.issubset(headers) or not all(headers) or len(headers) != len(set(headers)):
                raise RuntimeError("TWSE returned unexpected or duplicate CSV headers.")
            rows = []
            for fields in reader:
                if not fields:
                    continue
                if len(fields) != len(headers):
                    raise RuntimeError("TWSE returned a CSV row with an unexpected column count.")
                rows.append(dict(zip(headers, fields, strict=True)))
    except (csv.Error, json.JSONDecodeError) as exc:
        raise RuntimeError("TWSE returned a malformed company table.") from exc
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("TWSE did not return a company table. Retry later.")
    for row in rows:
        if (not isinstance(row, dict) or not REQUIRED_COLUMNS.issubset(row)
                or any(isinstance(value, (bool, dict, list)) for value in row.values())
                or any(row.get(flag) for flag in ("error", "errors", "truncated", "incomplete", "partial"))):
            raise RuntimeError("TWSE returned an incomplete company table.")
        name = row["公司名稱"]
        original = str(row["營業收入-當月營收"]).strip()
        if not isinstance(name, str) or not name.strip():
            raise RuntimeError("TWSE returned a company without a name.")
        revenue = _to_num(original)
        if (not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", original)
                or revenue is None or abs(revenue) > 2**53 - 1):
            raise RuntimeError("TWSE returned missing or invalid monthly revenue.")
    return rows


def get_json(url, timeout=15):
    return parse_table(request_text(url, timeout=timeout))


TWSE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
IND_MAP = {
    "半導體業": "Semiconductor", "電腦及週邊設備業": "Computers & Peripherals",
    "電子零組件業": "Electronic Components", "通信網路業": "Communications & Networking",
    "光電業": "Optoelectronics", "其他電子業": "Other Electronics",
    "電子通路業": "Electronic Distribution", "資訊服務業": "Information Services",
    "金融保險業": "Financial & Insurance", "航運業": "Shipping & Transport",
    "生技醫療業": "Biotech & Medical", "電機機械": "Electric Machinery",
}
SYM_EN = {
    "2330": "TSMC", "2317": "Hon Hai (Foxconn)", "2454": "MediaTek", "2382": "Quanta Computer",
    "6669": "Wiwynn", "2308": "Delta Electronics", "3711": "ASE Technology", "2303": "UMC",
    "3231": "Wistron", "2376": "Gigabyte", "2357": "ASUSTeK", "3034": "Novatek",
    "2379": "Realtek", "3037": "Unimicron", "2356": "Inventec", "4938": "Pegatron",
    "2324": "Compal", "2345": "Accton Technology", "3661": "Alchip Technologies",
    "3443": "Global Unichip (GUC)", "2408": "Nanya Technology", "2344": "Winbond",
    "5347": "Vanguard International", "8299": "Phison Electronics", "2395": "Advantech",
    "2301": "Lite-On Technology", "2385": "Chicony Electronics", "2474": "Catcher Technology",
    "3008": "Largan Precision", "2412": "Chunghwa Telecom",
}


def _to_num(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().removesuffix("%")
    if "," in text and not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
        return None
    return amount(text.replace(",", ""))


def _pct(value):
    number = _to_num(value)
    return round(number, 2) if number is not None else None


def _roc_to_iso(roc_ym):
    text = str(roc_ym).strip()
    match = (re.fullmatch(r"(\d{2,4})[/-](\d{1,2})", text)
             or re.fullmatch(r"(\d{2,4})(\d{2})", text))
    if not match:
        return None
    year, month = map(int, match.groups())
    if not 1 <= month <= 12 or not year:
        return None
    year = year + 1911 if year < 1000 else year
    return f"{year:04d}-{month:02d}" if 1912 <= year <= 2200 else None


def parse_symbols(value):
    if isinstance(value, str):
        value = value.split(",") if value.strip() else []
    if not isinstance(value, list):
        raise ValueError("Use a list of TWSE stock codes.")
    codes = set()
    for item in value:
        code = str(item).strip().upper().removesuffix(".TW")
        if not re.fullmatch(r"\d{4,6}[A-Z]?", code):
            raise ValueError("Use TWSE stock codes such as 2330 or 2330.TW.")
        codes.add(code)
    return codes


def revenue_row(item, code, period, now):
    industry = str(item.get("產業別") or "").strip()
    name = str(item.get("公司名稱") or "").strip()
    return {
        "timestamp_utc": now, "scraped_utc": now, "source_url": TWSE_URL,
        "ticker": f"{code}.TW", "company_code": code, "period_iso": period,
        "company_name_en": SYM_EN.get(code) or name, "company_name_zh": name,
        "industry_en": IND_MAP.get(industry, industry), "industry_zh": industry,
        "monthly_revenue_twd_thousands": _to_num(item.get("營業收入-當月營收")),
        "prior_month_twd_thousands": _to_num(item.get("營業收入-上月營收")),
        "prior_year_month_twd_thousands": _to_num(item.get("營業收入-去年當月營收")),
        "mom_change_pct": _pct(item.get("營業收入-上月比較增減(%)")),
        "yoy_change_pct": _pct(item.get("營業收入-去年同月增減(%)")),
        "ytd_revenue_twd_thousands": _to_num(item.get("累計營業收入-當月累計營收")),
        "ytd_change_pct": _pct(item.get("累計營業收入-前期比較增減(%)")),
        "note_zh": str(item.get("備註") or "").strip(),
    }


def collect_records(cfg):
    symbols = parse_symbols(cfg.get("symbols", ["2330", "2317", "2454", "2382", "6669"]))
    industry = str(cfg.get("industryFilter") or cfg.get("industry") or "").strip().casefold()
    limit = setting(cfg, "maxRecords", 50, 1, 500, integer=True)
    data = get_json(TWSE_URL, timeout=20)
    if not isinstance(data, list) or not data:
        raise RuntimeError("TWSE did not return a company table. Retry later.")
    observed = datetime.now(timezone.utc).isoformat()
    rows = {}
    for item in data:
        if not isinstance(item, dict) or not REQUIRED_COLUMNS.issubset(item):
            raise RuntimeError("TWSE company record is missing required fields.")
        code = str(item.get("公司代號") or "").strip().upper()
        period = _roc_to_iso(item.get("資料年月"))
        if not re.fullmatch(r"[0-9]{4,6}[A-Za-z]?", code) or not period:
            raise RuntimeError("TWSE table contained an invalid company code or month.")
        if symbols and code not in symbols:
            continue
        row = revenue_row(item, code, period, observed)
        if industry and not any(industry in row[field].casefold() for field in ("industry_zh", "industry_en")):
            continue
        key = (code, period)
        if key in rows and rows[key] != row:
            raise RuntimeError("TWSE supplied conflicting figures for a single company month.")
        rows[key] = row
    field = "monthly_revenue_twd_thousands"
    return sorted(rows.values(), key=lambda r: (r[field] is None, -(r[field] or 0), r["company_code"]))[:limit]


EVENT = 'revenue-record'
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


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        rows = collect_records({})
        print(json.dumps({"actor": "taiwan-semiconductor-monthly-revenue", "count": len(rows), "top3": rows[:3]}, indent=2, allow_nan=False))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
