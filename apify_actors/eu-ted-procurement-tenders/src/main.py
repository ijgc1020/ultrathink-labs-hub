#!/usr/bin/env python3
"""Official EU TED v3 & UK Find a Tender Public Procurement API (Pure HTTP, 128 MB)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any


def _pick(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return str(obj[0]) if obj else ""
    if isinstance(obj, dict):
        for k in ("eng", "deu", "fra", "spa"):
            if k in obj:
                return _pick(obj[k])
        vals = list(obj.values())
        return _pick(vals[0]) if vals else ""
    return str(obj)


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw_cc = cfg.get("countries") or []
    if isinstance(raw_cc, str):
        raw_cc = [c.strip() for c in raw_cc.split(",") if c.strip()]
    countries = [re.sub(r"[^A-Za-z]", "", str(c)).upper() for c in raw_cc]
    countries = [c for c in countries if len(c) == 3]
    keyword = re.sub(r'["\\\r\n;()]', " ", str(cfg.get("keyword") or "")).strip()[:100]
    include_uk = bool(cfg.get("includeUkFindATender", True))
    days_back = max(1, min(90, int(cfg.get("daysBack") or 14)))
    limit = max(1, min(100, int(cfg.get("maxNotices") or 25)))
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days_back)).strftime("%Y%m%d")

    clauses = [f"publication-date >= {since}"]
    if countries:
        clauses.append(f"buyer-country IN ({' '.join(countries)})")
    if keyword:
        clauses.append(f'FT~"{keyword}"')

    eu_rows: list[dict[str, Any]] = []
    uk_rows: list[dict[str, Any]] = []

    try:
        payload = json.dumps({
            "query": " AND ".join(clauses),
            "fields": ["publication-number", "notice-title", "buyer-name", "buyer-country", "publication-date", "deadline-receipt-tender-date-lot"],
            "page": 1,
            "limit": min(50, limit),
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.ted.europa.eu/v3/notices/search",
            data=payload,
            method="POST",
            headers={"User-Agent": "UltrathinkLabs/2.1", "Content-Type": "application/json", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            ted = json.loads(resp.read().decode("utf-8"))
        for n in ted.get("notices") or []:
            pub_no = n.get("publication-number") or ""
            eu_rows.append({
                "source": "EU_TED_V3",
                "publication_number": pub_no,
                "publication_date": n.get("publication-date") or "",
                "deadline_date": _pick(n.get("deadline-receipt-tender-date-lot")),
                "buyer_country": _pick(n.get("buyer-country")),
                "buyer_name": _pick(n.get("buyer-name")),
                "title": _pick(n.get("notice-title")),
                "notice_url": f"https://ted.europa.eu/en/notice/-/detail/{pub_no}",
                "xml_url": (n.get("links") or {}).get("xml", {}).get("MUL") or f"https://ted.europa.eu/en/notice/{pub_no}/xml",
                "scraped_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
    except Exception:
        pass

    if include_uk:
        try:
            uk_req = urllib.request.Request(
                f"https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit={min(50, limit)}",
                headers={"User-Agent": "UltrathinkLabs/2.1", "Accept": "application/json"},
            )
            with urllib.request.urlopen(uk_req, timeout=18) as resp:
                uk = json.loads(resp.read().decode("utf-8"))
            kw_low = keyword.lower()
            for rel in uk.get("releases") or []:
                t = rel.get("tender") or {}
                title = str(t.get("title") or "")
                desc = str(t.get("description") or "")
                if kw_low and kw_low not in title.lower() and kw_low not in desc.lower():
                    continue
                uk_rows.append({
                    "source": "UK_FIND_A_TENDER",
                    "publication_number": rel.get("ocid") or rel.get("id") or "",
                    "publication_date": rel.get("date") or "",
                    "deadline_date": (t.get("tenderPeriod") or {}).get("endDate") or "",
                    "buyer_country": "GBR",
                    "buyer_name": (rel.get("buyer") or {}).get("name") or "",
                    "title": title,
                    "notice_url": f"https://www.find-tender.service.gov.uk/Notice/{rel.get('id', '')}",
                    "xml_url": "",
                    "scraped_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
        except Exception:
            pass

    if eu_rows and uk_rows:
        merged: list[dict[str, Any]] = []
        for i in range(max(len(eu_rows), len(uk_rows))):
            if i < len(eu_rows):
                merged.append(eu_rows[i])
            if i < len(uk_rows):
                merged.append(uk_rows[i])
        return merged[:limit]
    return (eu_rows + uk_rows)[:limit]


async def main() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = bool(os.environ.get("APIFY_IS_AT_HOME") and os.environ.get("APIFY_USER_IS_PAYING") == "1")
        rows = collect_records(cfg)
        if not is_paying and len(rows) > 20:
            rows = rows[:20]
        for rec in rows:
            try:
                res = await Actor.charge(event_name="tender-notice", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception as exc:
                Actor.log.warning(f"Charge skipped (tender-notice): {exc}")
            await Actor.push_data(rec)
        await Actor.set_status_message(f"Done: {len(rows)} EU TED & UK tenders.")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"countries": ["DEU"], "maxNotices": 4}), indent=2))
    else:
        asyncio.run(main())
