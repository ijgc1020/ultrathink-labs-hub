"""Morpho Blue position health & collateral snapshots."""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import logging
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

LOG = logging.getLogger(__name__)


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


def flag(cfg, key, default=True):
    value = cfg.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"Use true or false for {key}.")
    return value


def _gunzip_bounded(raw, limit):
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


ALLOWED_HOSTS = frozenset({"api.morpho.org"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def request_text(url, payload=None, timeout=15, agent="UltrathinkLabs/1.1", limit=4_000_000):
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    headers = {"User-Agent": agent, "Accept": "application/json, application/xml, text/html, */*",
               "Accept-Encoding": "gzip, identity"}
    data = None
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    for attempt in range(2):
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
                    raise RuntimeError("The source returned an incomplete response.")
                expected_len = _parse_content_length(
                    resp_headers, limit, RuntimeError,
                    'The source response exceeded the safe size limit. Narrow the request.', 'The source returned conflicting or invalid Content-Length.',
                )
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise RuntimeError('The source response exceeded the safe size limit. Narrow the request.')
                if expected_len is not None and len(raw) != expected_len:
                    raise RuntimeError('The source returned conflicting or invalid Content-Length.')
                encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
                if encoding in ("gzip", "x-gzip"):
                    raw = _gunzip_bounded(raw, limit)
                elif encoding not in ("", "identity"):
                    raise RuntimeError("The source returned an unsupported content encoding.")
            return raw.decode("utf-8-sig")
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


def post_json(url, payload=None, timeout=20):
    data = json.loads(request_text(url, payload, timeout))
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected data from the source.")
    return data


# Migrated from blue-api.morpho.org/graphql to api.morpho.org/graphql (live probe 2026-12-25
# verified identical HTTP 200 marketPositions schema & countTotal). Both share Morpho's
# announced 2027-01-31 GraphQL API retirement schedule.
MORPHO = "https://api.morpho.org/graphql"
DEFAULT_CHAINS = [8453, 42161, 143, 999, 4663, 5042]
SOURCE_NOTICE = ("Morpho has announced retirement of the public GraphQL API (api.morpho.org/graphql) on 2027-01-31. "
                 "Use saved source snapshots if this endpoint becomes unavailable.")


def selected_chains(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 30:
        raise ValueError("Choose 1–30 numeric chain IDs.")
    if any(type(cid) is not int or not 1 <= cid <= 2_147_483_647 for cid in value):
        raise ValueError("Chain IDs must be positive integers.")
    return list(dict.fromkeys(value))


def fetch_positions(chains, ceiling, scan_limit):
    LOG.warning(SOURCE_NOTICE)

    def _fetch_page(skip, take):
        query = f"""{{
          marketPositions(first: {take}, skip: {skip}, orderBy: BorrowShares, orderDirection: Desc,
            where: {{ healthFactor_gte: 0, healthFactor_lte: {ceiling}, chainId_in: {json.dumps(chains)} }}) {{
            items {{
              healthFactor user {{ address }} state {{ borrowAssetsUsd collateralUsd }}
              market {{
                marketId lltv morphoBlue {{ chain {{ id network }} }}
                loanAsset {{ symbol }} collateralAsset {{ symbol }}
              }}
            }}
            pageInfo {{ countTotal }}
          }}
        }}"""
        try:
            result = post_json(MORPHO, {"query": query})
        except (OSError, ValueError) as exc:
            raise RuntimeError("Morpho request failed. " + SOURCE_NOTICE) from exc
        page = (result.get("data") or {}).get("marketPositions")
        if result.get("errors") or not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise RuntimeError("Morpho returned incomplete market data. " + SOURCE_NOTICE)
        total = (page.get("pageInfo") or {}).get("countTotal")
        if total is not None and (type(total) is not int or total < 0):
            raise RuntimeError("Morpho returned an invalid page count.")
        return page["items"][:take], total

    first_take = min(250, scan_limit)
    first_batch, total = _fetch_page(0, first_take)
    collected = list(first_batch)
    if type(total) is int and 0 <= total <= len(collected):
        return collected
    if not first_batch and isinstance(total, int) and total > len(collected):
        raise RuntimeError("Morpho stopped before the end of the requested page range.")
    if len(first_batch) < first_take and total is None:
        return collected

    if isinstance(total, int) and total > len(collected) and len(collected) < scan_limit and len(first_batch) == first_take:
        target = min(scan_limit, total)
        stride = len(first_batch)
        offsets = [(skip, min(stride, target - skip)) for skip in range(len(collected), target, stride)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(offsets))) as pool:
            pages = list(pool.map(lambda args: _fetch_page(*args), offsets))
        short = False
        for (_skip, expected_take), (batch, page_total) in zip(offsets, pages, strict=True):
            if not batch and isinstance(page_total, int) and page_total > len(collected):
                raise RuntimeError("Morpho stopped before the end of the requested page range.")
            collected.extend(batch)
            if len(batch) < expected_take:
                short = True
                break
        if not short:
            return collected

    while len(collected) < scan_limit:
        take = min(250, scan_limit - len(collected))
        batch, page_total = _fetch_page(len(collected), take)
        collected.extend(batch)
        if type(page_total) is int and 0 <= page_total <= len(collected):
            break
        if not batch and isinstance(page_total, int) and page_total > len(collected):
            raise RuntimeError("Morpho stopped before the end of the requested page range.")
        if len(batch) < take and page_total is None:
            break
    return collected


def market_row(item, timestamp, source):
    state = item.get("state") or {}
    market = item.get("market") or {}
    chain = (market.get("morphoBlue") or {}).get("chain") or {}
    borrower = str((item.get("user") or {}).get("address") or "").lower()
    market_id = str(market.get("marketId") or "").lower()
    if not re.fullmatch("0x[0-9a-f]{40}", borrower) or not re.fullmatch("0x[0-9a-f]{64}", market_id):
        return None
    if type(chain.get("id")) is not int:
        return None
    hf = amount(item.get("healthFactor"))
    debt, collateral = amount(state.get("borrowAssetsUsd")), amount(state.get("collateralUsd"))
    if hf is None or hf < 0 or debt is None or debt <= 0 or collateral is None or collateral < 0:
        return None
    raw = amount(market.get("lltv"))
    lltv = raw / 1e18 if raw is not None and 0 < raw < 1e18 else None
    factor = min(1.15, 1 / (0.7 + 0.3 * lltv)) if lltv is not None else None
    # A provider USD snapshot cannot establish on-chain bad debt. Keep the legacy screen explicit.
    screened = collateral < debt * 0.10 or collateral < 100
    gross = min(debt, collateral / factor) * (factor - 1) if factor else None
    return {
        "timestamp_utc": timestamp, "source": source, "protocol": "MorphoBlue",
        "chain": str(chain.get("network") or ""), "chain_id": chain["id"],
        "borrower": borrower, "market_id": market_id,
        "collateral_symbol": (market.get("collateralAsset") or {}).get("symbol"),
        "loan_symbol": (market.get("loanAsset") or {}).get("symbol"),
        "health_factor": hf, "borrow_usd": round(debt, 2), "collateral_usd": round(collateral, 2),
        "is_bad_debt": screened, "below_health_threshold": hf < 1,
        "lltv_pct": round(lltv * 100, 4) if lltv is not None else None,
        "liq_bonus_pct": round((factor - 1) * 100, 4) if factor else None,
        "est_gross_bonus_usd": round(gross, 2) if gross is not None else None,
        "liquidatable_now": hf < 1 and not screened and source == "morpho_graphql",
    }


def collect_records(cfg):
    chains = selected_chains(cfg.get("chainIds", DEFAULT_CHAINS))
    ceiling = setting(cfg, "maxHealthFactor", 1.08, 0, 100)
    minimum = setting(cfg, "minBorrowUsd", 10_000, 0, 1e15)
    exclude = flag(cfg, "excludeBadDebt")
    sample = setting(cfg, "scanLimit", 500, 1, 2000, integer=True)
    limit = setting(cfg, "maxRecords", 60, 1, 500, integer=True)
    offline = "snapshot" in cfg
    if offline:
        items = cfg["snapshot"]
        if not isinstance(items, list) or len(items) > 2000:
            raise ValueError("Supply up to 2,000 Morpho marketPositions.items objects.")
        items = items[:sample]
    else:
        items = fetch_positions(chains, ceiling, sample)
    now = datetime.now(timezone.utc).isoformat()
    rows, skipped = {}, 0
    for item in items:
        try:
            row = market_row(item, now, "supplied_snapshot" if offline else "morpho_graphql")
        except (AttributeError, TypeError, ValueError):
            row = None
        if not row:
            skipped += 1
            continue
        if row["chain_id"] not in chains or row["health_factor"] > ceiling:
            continue
        if amount(item["state"]["borrowAssetsUsd"]) < minimum or (exclude and row["is_bad_debt"]):
            continue
        key = (row["chain_id"], row["market_id"], row["borrower"])
        rows.setdefault(key, row)
    if items and skipped == len(items):
        raise RuntimeError("No complete, priced Morpho observations in the sample. Increase scanLimit or check the source.")
    if skipped:
        LOG.warning("Skipped %d incomplete or unpriced positions in a sample of %d.", skipped, len(items))
    return sorted(rows.values(), key=lambda row: (-row["borrow_usd"], row["market_id"], row["borrower"]))[:limit]


EVENT = 'position'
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
        print(json.dumps({"actor": "defi-liquidation-radar", "count": len(rows), "top3": rows[:3]}, indent=2, allow_nan=False))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
