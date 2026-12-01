#!/usr/bin/env python3
"""EU TED v3 & UK Find a Tender OCDS Procurement Extractor (128 MB Pure-HTTP)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

UA = "UltrathinkProcurementAPI/1.0"


def _pick(obj: Any) -> str:
    if not obj:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return str(obj[0]) if obj else ""
    if isinstance(obj, dict):
        for k in ("eng", "deu", "fra", "spa"):
            if k in obj:
                v = obj[k]
                return str(v[0] if isinstance(v, list) and v else v)
        first = next(iter(obj.values()), "")
        return str(first[0] if isinstance(first, list) and first else first)
    return str(obj)


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    countries = [str(c).strip().upper() for c in (cfg.get("countries") or []) if str(c).strip()]
    keyword = str(cfg.get("keyword") or "").strip().replace('"', "")
    include_uk = bool(cfg.get("includeUkFindATender", True))
    days_back = max(1, min(90, int(cfg.get("daysBack", 14))))
    limit = max(1, min(100, int(cfg.get("maxNotices", 25))))
    now_iso = datetime.now(timezone.utc).isoformat()
    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y%m%d")

    out: list[dict[str, Any]] = []
    clauses = [f"publication-date >= {since}"]
    if countries:
        clauses.append(f"buyer-country IN ({' '.join(countries)})")
    if keyword:
        clauses.append(f'FT~"{keyword}"')

    payload = json.dumps({
        "query": " AND ".join(clauses),
        "fields": ["publication-number", "notice-title", "buyer-name", "buyer-country", "publication-date", "deadline-receipt-tender-date-lot"],
        "page": 1,
        "limit": limit,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.ted.europa.eu/v3/notices/search",
        data=payload,
        headers={"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        ted = json.loads(r.read().decode("utf-8"))
    for n in ted.get("notices") or []:
        pub_no = str(n.get("publication-number") or "")
        out.append({
            "timestamp_utc": now_iso,
            "portal": "EU_TED_V3",
            "publication_number": pub_no,
            "publication_date": str(n.get("publication-date") or ""),
            "deadline_date": _pick(n.get("deadline-receipt-tender-date-lot")),
            "buyer_country": _pick(n.get("buyer-country")),
            "buyer_name": _pick(n.get("buyer-name"))[:180],
            "title": _pick(n.get("notice-title"))[:240],
            "xml_url": ((n.get("links") or {}).get("xml") or {}).get("MUL") or f"https://ted.europa.eu/en/notice/{pub_no}/xml",
            "notice_url": f"https://ted.europa.eu/en/notice/-/detail/{pub_no}",
        })

    if include_uk:
        try:
            uk_req = urllib.request.Request(
                f"https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit={min(25, limit)}",
                headers={"User-Agent": UA, "Accept": "application/json"},
            )
            with urllib.request.urlopen(uk_req, timeout=20) as r:
                uk = json.loads(r.read().decode("utf-8"))
            for rel in (uk.get("releases") or [])[:limit]:
                tender = rel.get("tender") or {}
                buyer = rel.get("buyer") or {}
                ocid = str(rel.get("ocid") or rel.get("id") or "")
                out.append({
                    "timestamp_utc": now_iso,
                    "portal": "UK_FIND_A_TENDER",
                    "publication_number": ocid,
                    "publication_date": str(rel.get("date") or ""),
                    "deadline_date": str(((tender.get("tenderPeriod") or {}).get("endDate")) or ""),
                    "buyer_country": "GBR",
                    "buyer_name": str(buyer.get("name") or "")[:180],
                    "title": str(tender.get("title") or "")[:240],
                    "xml_url": "",
                    "notice_url": f"https://www.find-tender.service.gov.uk/Notice/{rel.get('id', '')}",
                })
        except Exception:
            pass
    return out


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        rows = collect_records(cfg)
        if not is_paying and len(rows) > 20:
            rows = rows[:20]
        for rec in rows:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="tender-notice", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(rows)} EU TED v3 & UK public procurement tenders.")


if __name__ == "__main__":
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        out = collect_records({"countries": ["DEU"], "includeUkFindATender": True, "maxNotices": 4})
        print(json.dumps({"actor": "eu-ted-procurement-tenders", "count": len(out), "top2": out[:2]}, indent=2))
    else:
        asyncio.run(run_apify())
