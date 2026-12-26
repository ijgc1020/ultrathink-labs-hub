"""Kalshi liquidity programs & order book snapshots."""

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
        remaining = limit + 1 - len(out)
        try:
            chunk = dec.decompress(buf, remaining)
        except zlib.error as exc:
            raise ValueError("invalid gzip stream") from exc
        out.extend(chunk)
        if len(out) > limit or dec.unconsumed_tail:
            raise RuntimeError("The source response exceeded the safe size limit. Narrow the request.")
        if not dec.eof:
            raise RuntimeError("The source response was truncated.")
        buf = dec.unused_data
    return bytes(out)


def _read_bounded_bytes(response, limit):
    resp_headers = getattr(response, "headers", None) or {}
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
        return _gunzip_bounded(raw, limit)
    if encoding not in ("", "identity"):
        raise RuntimeError("The source returned an unsupported content encoding.")
    return raw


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


ALLOWED_HOSTS = frozenset({"api.elections.kalshi.com", "external-api.kalshi.com"})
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
                raw = _read_bounded_bytes(response, limit)
            return raw.decode("utf-8-sig")
        except urllib.error.HTTPError as exc:
            code = exc.code
            ra = exc.headers.get("Retry-After") if exc.headers else None
            exc.close()
            if attempt == 0 and code in (429, 500, 502, 503, 504):
                try:
                    delay = min(3.0, max(0.2, float(ra))) if ra else 0.5
                except ValueError:
                    delay = 0.5
                time.sleep(delay)
                continue
            raise
        except urllib.error.URLError:
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise


def get_json(url, timeout=15):
    return json.loads(request_text(url, timeout=timeout))


KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
MARKET_RE = re.compile(r"(?!.*\.\.)[a-zA-Z0-9][a-zA-Z0-9._-]{0,159}")
LOOKUP_ERRORS = (OSError, RuntimeError, ValueError, TypeError, AttributeError)


def _valid_kalshi_id(value: str) -> bool:
    return isinstance(value, str) and ".." not in value and bool(MARKET_RE.fullmatch(value))


def score_side(levels_desc, target_size, df):
    """Legacy research model with a 20% cumulative reference and per-cent decay."""
    total = sum(q for _, q in levels_desc)
    if not levels_desc or target_size <= 0 or total < target_size * 0.20:
        return 0, 0.0, 0.0, 0.0, total
    better = 0.0
    for ref, current in levels_desc:
        if better + current >= target_size * 0.20:
            score = sum(size * df ** max(0, round(ref - price, 6)) for price, size in levels_desc)
            return ref, better, better + current, score, total
        better += current
    return 0, 0.0, 0.0, 0.0, total


def levels(book, field):
    raw = book.get(field)
    if raw is None and field in book:
        return []
    if not isinstance(raw, list):
        raise ValueError("Order book did not include the requested side.")
    collapsed = {}
    for pair in raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Malformed book level.")
        px, qty = map(amount, pair)
        if px is None or not 0 < px < 1 or qty is None or not 0 < qty < 1e15:
            raise ValueError("Unusable book price or quantity.")
        cents = round(px * 100, 6)
        collapsed[cents] = collapsed.get(cents, 0) + qty
    return sorted(collapsed.items(), reverse=True)


def program_data(program, now):
    if not isinstance(program, dict) or program.get("incentive_type") != "liquidity" or program.get("paid_out"):
        return None
    ticker = str(program.get("market_ticker") or "")
    series = str(program.get("series_ticker") or "")
    if not _valid_kalshi_id(ticker) or (series and not _valid_kalshi_id(series)):
        return None
    reward = amount(program.get("period_reward"))
    target = amount(program.get("target_size_fp") or program.get("target_size"))
    discount = amount(program.get("discount_factor_bps"))
    if (not reward or not 0 < reward <= 2**63 or not reward.is_integer()
            or not target or not 0.01 <= target < 1e15 or discount is None or not 0 <= discount <= 10000):
        return None
    try:
        start, end = (datetime.fromisoformat(str(program[k]).replace("Z", "+00:00"))
                      for k in ("start_date", "end_date"))
    except (KeyError, ValueError):
        return None
    if not start.tzinfo or not end.tzinfo:
        return None
    if not start <= now < end:
        return None
    hours = (end - now).total_seconds() / 3600
    if hours < 12:
        return None
    daily = (reward / 10_000) * 86400 / (end - start).total_seconds()
    cap = amount(program.get("max_reward_per_account"))
    return {
        "ticker": ticker, "series": series, "program_id": str(program.get("id") or ""),
        "daily_pool_usd": daily, "hours_remaining": round(hours, 2),
        "period_reward_usd": reward / 10_000, "end_date": end.isoformat(),
        "target_size": target, "discount_factor": discount / 10_000,
        "account_cap_period_usd": cap / 10_000 if cap is not None else None,
    }


def discover(now, minimum, page_limit):
    by_market, cursors, cursor = {}, set(), None
    for _ in range(page_limit):
        params = {"status": "active", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = get_json(KALSHI + "/incentive_programs?" + urllib.parse.urlencode(params))
        if not isinstance(data, dict) or not isinstance(data.get("incentive_programs"), list):
            raise RuntimeError("Kalshi did not return a program list.")
        batch = data["incentive_programs"]
        if any(not isinstance(program, dict) or not isinstance(program.get("incentive_type"), str)
               for program in batch):
            raise RuntimeError("The program list contains unidentified rows. Retry later.")
        for program in batch:
            record = program_data(program, now)
            if record and record["daily_pool_usd"] >= minimum:
                ticker = record["ticker"]
                if ticker not in by_market or record["daily_pool_usd"] > by_market[ticker]["daily_pool_usd"]:
                    by_market[ticker] = record
        cursor = data.get("next_cursor")
        if not cursor:
            break
        if not isinstance(cursor, str) or cursor in cursors or not data["incentive_programs"]:
            raise RuntimeError("The Kalshi program cursor stopped advancing.")
        cursors.add(cursor)
        time.sleep(0.12)
    if cursor:
        LOG.warning("Program page limit reached. The result covers a subset of active programs.")
    return sorted(by_market.values(), key=lambda p: (-p["daily_pool_usd"], p["ticker"])), bool(cursor)


def estimate_sides(row, book, budget):
    bids = levels(book, "yes_dollars"), levels(book, "no_dollars")
    if not all(bids):
        return []
    spread = round(100 - bids[0][0][0] - bids[1][0][0], 6)
    if not 1 <= spread <= 10:
        return []
    target = row["target_size"]
    sides = []
    for label, side in zip(("YES", "NO"), bids, strict=True):
        price, ahead, queue, weight, total = score_side(side, target, row["discount_factor"])
        if total < target or weight <= 0:
            return []
        if not 8 <= price <= 85:
            continue
        size = min(2 * target, budget * 100 / price)
        cost = size * price / 100
        estimate = row["daily_pool_usd"] * 0.50 * size / (weight + size)
        sides.append({
            "side": label, "reference_price_cents": price, "book_spread_cents": spread,
            "shield_strictly_better_contracts": round(ahead, 2), "queue_ahead_total_contracts": round(queue, 2),
            "full_book_side_q": round(weight, 4), "daily_pool_usd": round(row["daily_pool_usd"], 4),
            "collateral_usd": round(cost, 2), "contracts_quoted": round(size, 2),
            "est_gross_daily_usd": round(estimate, 4),
            "est_daily_roi_pct": round(100 * estimate / cost, 4) if cost else None,
        })
    return sorted(sides, key=lambda side: -side["est_daily_roi_pct"])


def collect_records(cfg):
    budget = setting(cfg, "budgetPerMarketUsd", 200, 10, 1e9)
    minimum = setting(cfg, "minDailyPoolUsd", 20, 0, 1e9)
    limit = setting(cfg, "maxMarketsToScan", 60, 1, 300, integer=True)
    pages = setting(cfg, "maxProgramPages", 15, 1, 30, integer=True)
    no_maker = flag(cfg, "onlyZeroMakerFee")
    now = datetime.now(timezone.utc)
    candidates, capped = discover(now, minimum, pages)
    series_count, fees = {}, {}
    selected = []
    for row in candidates:
        if len(selected) >= limit:
            break
        series = row["series"]
        group = series or row["ticker"]
        if series_count.get(group, 0) >= 2:
            continue
        series_count[group] = series_count.get(group, 0) + 1
        selected.append(row)
    scanned = len(selected)
    unique_series = list(dict.fromkeys(r["series"] for r in selected if r["series"]))

    def _fetch_fee(series_name):
        if not _valid_kalshi_id(series_name):
            return series_name, "unknown"
        try:
            info = get_json(KALSHI + "/series/" + series_name, timeout=8)["series"]
            return series_name, str(info.get("fee_type") or "unknown")
        except LOOKUP_ERRORS + (KeyError,):
            return series_name, "unknown"

    if len(unique_series) <= 1:
        for s in unique_series:
            k, v = _fetch_fee(s)
            fees[k] = v
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(unique_series))) as pool:
            for k, v in pool.map(_fetch_fee, unique_series):
                fees[k] = v

    results, failed, eligible = [], 0, []
    for row in selected:
        fee = fees.get(row["series"], "unknown") if row["series"] else "unknown"
        if no_maker and fee != "quadratic":
            if fee == "unknown":
                failed += 1
            continue
        eligible.append((row, fee))

    def _fetch_book(item):
        row, fee = item
        if not _valid_kalshi_id(row["ticker"]):
            return row, fee, None, True
        try:
            data = get_json(KALSHI + "/markets/" + row["ticker"] + "/orderbook", timeout=10)
            sides = estimate_sides(row, data.get("orderbook_fp"), budget)
            return row, fee, sides, False
        except LOOKUP_ERRORS:
            return row, fee, None, True

    if len(eligible) <= 1:
        book_outcomes = [_fetch_book(it) for it in eligible]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(eligible))) as pool:
            book_outcomes = list(pool.map(_fetch_book, eligible))

    for row, fee, sides, err in book_outcomes:
        if err:
            failed += 1
            continue
        if sides:
            results.append({**row, **sides[0], "sides": sides, "fee_type": fee,
                            "timestamp_utc": now.isoformat(), "program_pages_capped": capped,
                            "model": "sampled_book_20pct_reference_per_cent_decay"})
    if failed:
        LOG.warning("Incomplete fee or book data for %d of %d candidate markets.", failed, scanned)
        if not results:
            raise RuntimeError("Incomplete source coverage. Retry before concluding no markets qualified.")
    for row in results:
        row.update(markets_scanned=scanned, unavailable_markets=failed)
    return sorted(results, key=lambda row: (-row["est_daily_roi_pct"], row["ticker"]))


EVENT = 'lip-market'
FREE_CAP = 15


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
        print(json.dumps({"actor": "kalshi-lip-intelligence", "count": len(rows), "top3": rows[:3]}, indent=2, allow_nan=False))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
