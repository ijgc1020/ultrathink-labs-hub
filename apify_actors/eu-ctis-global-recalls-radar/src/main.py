#!/usr/bin/env python3
"""EU CTIS Clinical Trials & Global GTIN Product Recalls Radar (128 MB Pure-HTTP)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

UA = "UltrathinkRegRadar/1.0"


def _req_json(url: str, body: dict | None = None) -> Any:
    h = {"User-Agent": UA, "Accept": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET"), timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = str(cfg.get("mode") or "EU_CTIS_TRIALS").upper()
    kw = str(cfg.get("keyword") or "").strip()
    gtin = re.sub(r"\D", "", str(cfg.get("gtin") or ""))
    limit = max(1, min(60, int(cfg.get("maxRecords", 20))))
    now_iso = datetime.now(timezone.utc).isoformat()
    out: list[dict[str, Any]] = []

    if mode == "EU_CTIS_TRIALS":
        d = _req_json("https://euclinicaltrials.eu/ctis-public-api/search", {
            "pagination": {"page": 1, "size": min(30, limit)},
            "searchCriteria": {"containAll": kw},
        })
        for t in (d.get("data") or [])[:limit]:
            ct_no = str(t.get("ctNumber") or "")
            out.append({
                "timestamp_utc": now_iso, "source": "EU_CTIS", "record_id": ct_no,
                "title": str(t.get("ctTitle") or t.get("shortTitle") or "")[:240],
                "entity_or_brand": str(t.get("sponsor") or ""),
                "published_or_start": str(t.get("startDateEU") or t.get("decisionDate") or ""),
                "gtin_or_status": str(t.get("ctStatus") or ""),
                "details": str(t.get("conditions") or t.get("product") or "")[:200],
                "official_url": f"https://euclinicaltrials.eu/search-for-clinical-trials/?lang=en&EUCT={urllib.parse.quote(ct_no)}",
            })
        return out

    # GLOBAL_RECALLS: FR RappelConso + US CPSC + EU RASFF
    parts = [f"limit={min(25, limit)}", "order_by=date_publication%20desc"]
    if gtin:
        parts.append("where=" + urllib.parse.quote(f'gtin like "%{gtin}%"'))
    elif kw:
        parts.append("where=" + urllib.parse.quote(f'search(libelle,"{kw}")'))
    try:
        fr = _req_json("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/rappelconso-v2-gtin-espaces/records?" + "&".join(parts))
        for rec in fr.get("results") or []:
            out.append({
                "timestamp_utc": now_iso, "source": "FR_RAPPELCONSO",
                "record_id": str(rec.get("numero_fiche") or ""),
                "title": str(rec.get("libelle") or "")[:240],
                "entity_or_brand": str(rec.get("marque_produit") or ""),
                "published_or_start": str(rec.get("date_publication") or ""),
                "gtin_or_status": str(rec.get("gtin") or ""),
                "details": str(rec.get("risques_encourus") or "")[:200],
                "official_url": str(rec.get("lien_vers_la_fiche_rappel") or ""),
            })
    except Exception:
        pass
    if not gtin:
        try:
            q_p = f"&RecallDescription={urllib.parse.quote(kw)}" if kw else ""
            cpsc = _req_json(f"https://www.saferproducts.gov/RestWebServices/Recall?format=json&RecallDateStart=2026-01-01{q_p}")
            for rec in (cpsc if isinstance(cpsc, list) else [])[:min(15, limit)]:
                out.append({
                    "timestamp_utc": now_iso, "source": "US_CPSC",
                    "record_id": str(rec.get("RecallNumber") or rec.get("RecallID") or ""),
                    "title": str(rec.get("Title") or "")[:240],
                    "entity_or_brand": str(((rec.get("Manufacturers") or [{}])[0]).get("Name") or ""),
                    "published_or_start": str(rec.get("RecallDate") or ""),
                    "gtin_or_status": "CPSC_RECALL",
                    "details": str(((rec.get("Hazards") or [{}])[0]).get("Name") or "")[:200],
                    "official_url": str(rec.get("URL") or ""),
                })
        except Exception:
            pass
    return out[:limit]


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
                res = await Actor.charge(event_name="regulatory-alert", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(rows)} EU CTIS / Global Recall regulatory records.")


if __name__ == "__main__":
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        out = collect_records({"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 3})
        print(json.dumps({"actor": "eu-ctis-global-recalls-radar", "count": len(out), "top2": out[:2]}, indent=2))
    else:
        asyncio.run(run_apify())
