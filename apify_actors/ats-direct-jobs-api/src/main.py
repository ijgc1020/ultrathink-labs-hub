#!/usr/bin/env python3
"""Apify Actor #14: Direct Company Jobs API — Greenhouse, Lever & Ashby ATS Feed (Pure-HTTP, 128MB RAM)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

USER_AGENT = "AegisDirectATSJobs/1.0 (+https://apify.com)"


def get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_greenhouse(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs")
    out = []
    for j in data.get("jobs") or []:
        loc = ((j.get("location") or {}).get("name")) or ""
        depts = [d.get("name", "") for d in (j.get("departments") or []) if isinstance(d, dict) and d.get("name")]
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "greenhouse",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("title") or "",
            "department": ", ".join(depts),
            "location": loc,
            "is_remote": "remote" in loc.lower(),
            "employment_type": "",
            "published_at": j.get("updated_at") or j.get("first_published") or "",
            "apply_url": j.get("absolute_url") or "",
        })
    return out


def fetch_ashby(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}")
    out = []
    for j in data.get("jobs") or []:
        loc = str(j.get("location") or "")
        is_rem = bool(j.get("isRemote")) or ("remote" in loc.lower()) or (str(j.get("workplaceType") or "").lower() == "remote")
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "ashby",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("title") or "",
            "department": str(j.get("department") or j.get("team") or ""),
            "location": loc,
            "is_remote": is_rem,
            "employment_type": str(j.get("employmentType") or ""),
            "published_at": str(j.get("publishedAt") or ""),
            "apply_url": str(j.get("jobUrl") or j.get("applyUrl") or ""),
        })
    return out


def fetch_lever(slug: str, now_iso: str) -> list[dict[str, Any]]:
    data = get_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json")
    out = []
    for j in (data if isinstance(data, list) else []):
        cats = j.get("categories") or {}
        loc = str(cats.get("location") or "")
        wp = str(j.get("workplaceType") or "")
        ts_ms = int(j.get("createdAt") or 0)
        pub = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat() if ts_ms else ""
        out.append({
            "timestamp_utc": now_iso,
            "ats_provider": "lever",
            "company_slug": slug,
            "job_id": str(j.get("id") or ""),
            "title": j.get("text") or "",
            "department": str(cats.get("department") or cats.get("team") or ""),
            "location": loc,
            "is_remote": ("remote" in loc.lower()) or (wp.lower() == "remote"),
            "employment_type": str(cats.get("commitment") or ""),
            "published_at": pub,
            "apply_url": str(j.get("hostedUrl") or j.get("applyUrl") or ""),
        })
    return out


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "ashby": fetch_ashby,
    "lever": fetch_lever,
}


def fetch_company_jobs(spec: str, now_iso: str) -> list[dict[str, Any]]:
    raw = spec.strip().lower()
    if ":" in raw:
        prov, slug = raw.split(":", 1)
        fn = FETCHERS.get(prov.strip())
        if fn:
            try:
                return fn(slug.strip(), now_iso)
            except Exception:
                return []
    # Auto-detect across Greenhouse -> Ashby -> Lever
    for prov in ("greenhouse", "ashby", "lever"):
        try:
            res = FETCHERS[prov](raw, now_iso)
            if res:
                return res
        except Exception:
            continue
    return []


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    companies = cfg.get("companies") or ["greenhouse:stripe", "greenhouse:anthropic", "ashby:openai", "ashby:linear"]
    kws = [str(k).lower().strip() for k in (cfg.get("titleKeywords") or []) if str(k).strip()]
    remote_only = bool(cfg.get("remoteOnly", False))
    max_per = max(1, min(1000, int(cfg.get("maxJobsPerCompany", 50))))
    now_iso = datetime.now(timezone.utc).isoformat()

    out: list[dict[str, Any]] = []
    for spec in companies[:100]:
        jobs = fetch_company_jobs(str(spec), now_iso)
        kept = 0
        for j in jobs:
            if remote_only and not j["is_remote"]:
                continue
            if kws and not any(k in j["title"].lower() for k in kws):
                continue
            out.append(j)
            kept += 1
            if kept >= max_per:
                break
    return out


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        records = collect_records(cfg)
        if not is_paying and len(records) > 25:
            records = records[:25]
            await Actor.set_status_message("Free tier sample capped at 25 jobs. Upgrade to unlock unlimited ATS feeds.")
        for rec in records:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="job", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(records)} live ATS job listings.")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({"companies": ["greenhouse:stripe", "ashby:linear", "lever:palantir"], "maxJobsPerCompany": 3})
        print(json.dumps({"actor": "ats-direct-jobs-api", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
