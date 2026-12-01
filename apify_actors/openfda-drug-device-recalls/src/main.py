#!/usr/bin/env python3
"""Apify Actor #19: FDA Drug Recalls & 510(k) Medical Device Clearances API (Pure-HTTP, 128MB RAM)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

USER_AGENT = "UltrathinkOpenFDAIntel/1.0 (+https://apify.com/ultrathink-labs)"

ENDPOINTS = {
    "drug_recalls": ("https://api.fda.gov/drug/enforcement.json", "report_date:desc"),
    "device_recalls": ("https://api.fda.gov/device/enforcement.json", "report_date:desc"),
    "device_510k": ("https://api.fda.gov/device/510k.json", "decision_date:desc"),
}


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    dtype = str(cfg.get("datasetType") or "drug_recalls").strip()
    if dtype not in ENDPOINTS:
        dtype = "drug_recalls"
    kw = str(cfg.get("searchKeyword") or "").strip()
    limit = max(1, min(100, int(cfg.get("maxRecords", 25))))
    base_url, sort_expr = ENDPOINTS[dtype]

    params: dict[str, str] = {"limit": str(limit), "sort": sort_expr}
    if kw:
        params["search"] = kw
    req = urllib.request.Request(f"{base_url}?{urllib.parse.urlencode(params)}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))

    now_iso = datetime.now(timezone.utc).isoformat()
    rows: list[dict[str, Any]] = []
    for it in data.get("results") or []:
        if dtype == "device_510k":
            rows.append({
                "timestamp_utc": now_iso,
                "feed_type": dtype,
                "record_id": str(it.get("k_number") or ""),
                "firm_name": str(it.get("applicant") or ""),
                "classification": str(it.get("decision_description") or ""),
                "status": str(it.get("clearance_type") or ""),
                "event_date": str(it.get("decision_date") or ""),
                "state": str(it.get("state") or ""),
                "product_description": str(it.get("device_name") or "")[:240],
                "reason_or_specialty": str(it.get("advisory_committee_description") or "")[:240],
            })
        else:
            rows.append({
                "timestamp_utc": now_iso,
                "feed_type": dtype,
                "record_id": str(it.get("recall_number") or it.get("event_id") or ""),
                "firm_name": str(it.get("recalling_firm") or ""),
                "classification": str(it.get("classification") or ""),
                "status": str(it.get("status") or ""),
                "event_date": str(it.get("report_date") or ""),
                "state": str(it.get("state") or ""),
                "product_description": str(it.get("product_description") or "")[:240],
                "reason_or_specialty": str(it.get("reason_for_recall") or "")[:240],
            })
    return rows


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        records = collect_records(cfg)
        if not is_paying and len(records) > 20:
            records = records[:20]
        for rec in records:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="fda-record", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(records)} official openFDA regulatory records.")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({"datasetType": "drug_recalls", "maxRecords": 5})
        print(json.dumps({"actor": "openfda-drug-device-recalls", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
