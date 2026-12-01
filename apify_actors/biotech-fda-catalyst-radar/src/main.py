#!/usr/bin/env python3
"""Apify Actor #5: Biotech Phase-3 Clinical Trial Catalyst Radar (Pure-HTTP, ~128MB RAM, ~78% PPE margin).

Queries official ClinicalTrials.gov REST API v2 for active, industry-sponsored Phase 3 clinical trials
and extracts structured catalyst dates (`primaryCompletionDate`), enrollment, sponsor, and drug interventions.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

CT_API = "https://clinicaltrials.gov/api/v2/studies"


def fetch_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "ApifyBiotechCatalyst/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    cond = str(cfg.get("condition") or "").strip()
    max_studies = max(5, min(200, int(cfg.get("maxStudies", 40))))
    now_iso = datetime.now(timezone.utc).isoformat()
    today_ym = datetime.now(timezone.utc).strftime("%Y-%m")

    params: dict[str, str] = {
        "filter.overallStatus": "ACTIVE_NOT_RECRUITING,RECRUITING",
        "filter.advanced": "AREA[Phase]PHASE3 AND AREA[LeadSponsorClass]INDUSTRY",
        "pageSize": str(min(100, max_studies * 2)),
        "sort": "LastUpdatePostDate:desc",
        "format": "json",
    }
    if cond:
        params["query.cond"] = cond

    data = fetch_json(f"{CT_API}?{urllib.parse.urlencode(params)}")
    studies = data.get("studies") or []
    records: list[dict[str, Any]] = []
    for st in studies:
        ps = st.get("protocolSection") or {}
        idm = ps.get("identificationModule") or {}
        stm = ps.get("statusModule") or {}
        spm = ps.get("sponsorCollaboratorsModule") or {}
        dsm = ps.get("designModule") or {}
        cdm = ps.get("conditionsModule") or {}
        arm = ps.get("armsInterventionsModule") or {}

        pcd = ((stm.get("primaryCompletionDateStruct") or {}).get("date")) or ""
        if pcd and pcd[:7] < today_ym:
            continue
        interventions = [
            f"{iv.get('type', '')}: {iv.get('name', '')}".strip(": ")
            for iv in (arm.get("interventions") or [])[:4]
        ]
        nct = idm.get("nctId") or ""
        records.append({
            "timestamp_utc": now_iso,
            "nct_id": nct,
            "study_url": f"https://clinicaltrials.gov/study/{nct}",
            "sponsor": ((spm.get("leadSponsor") or {}).get("name")) or "",
            "sponsor_class": ((spm.get("leadSponsor") or {}).get("class")) or "",
            "status": stm.get("overallStatus") or "",
            "phases": dsm.get("phases") or [],
            "primary_completion_date": pcd,
            "completion_date": ((stm.get("completionDateStruct") or {}).get("date")) or "",
            "enrollment": ((dsm.get("enrollmentInfo") or {}).get("count")) or 0,
            "conditions": (cdm.get("conditions") or [])[:4],
            "interventions": interventions,
            "brief_title": (idm.get("briefTitle") or "")[:180],
        })
        if len(records) >= max_studies:
            break

    records.sort(key=lambda x: x["primary_completion_date"] or "9999-99")
    return records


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
                res = await Actor.charge(event_name="trial-catalyst", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(records)} Phase-3 clinical trial catalysts.")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({"maxStudies": 15})
        print(json.dumps({"actor": "biotech-fda-catalyst-radar", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
