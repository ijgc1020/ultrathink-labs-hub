#!/usr/bin/env python3
"""EU CTIS Clinical Trials & Global Product Recalls API (FR RappelConso + US CPSC + EU RASFF, 128 MB)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any


def _get(url: str, body: dict[str, Any] | None = None, as_text: bool = False) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "UltrathinkLabs/2.1", "Accept": "application/xml,text/xml,*/*" if as_text else "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    with urllib.request.urlopen(req, timeout=22) as resp:
        txt = resp.read().decode("utf-8", errors="ignore")
        return txt if as_text else json.loads(txt)


def _clean_odsql(val: str) -> str:
    return re.sub(r'["\\\r\n;]', " ", str(val or "")).strip()[:120]


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = str(cfg.get("mode") or "EU_CTIS_TRIALS").upper().strip()
    kw = str(cfg.get("keyword") or "").strip()
    gtin = re.sub(r"\D", "", str(cfg.get("gtin") or ""))
    limit = max(1, min(60, int(cfg.get("maxRecords") or 20)))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if mode in ("EU_CTIS_TRIALS", "EU_CTIS"):
        out: list[dict[str, Any]] = []
        page = 1
        while len(out) < limit and page <= 3:
            try:
                d = _get(
                    "https://euclinicaltrials.eu/ctis-public-api/search",
                    {"pagination": {"page": page, "size": min(30, limit - len(out))}, "searchCriteria": {"containAll": kw or "oncology"}},
                )
            except Exception:
                break
            batch = d.get("data") or []
            if not batch:
                break
            for t in batch:
                out.append({
                    "source": "EU_CTIS",
                    "reference": t.get("ctNumber") or "",
                    "title": t.get("ctTitle") or t.get("shortTitle") or "",
                    "sponsor_or_brand": t.get("sponsor") or "",
                    "category_or_condition": t.get("conditions") or "",
                    "gtin_or_status": str(t.get("ctStatus") or ""),
                    "published_date": t.get("startDateEU") or t.get("decisionDate") or "",
                    "official_url": f"https://euclinicaltrials.eu/search-for-clinical-trials/?lang=en&EUCT={urllib.parse.quote(str(t.get('ctNumber') or ''))}",
                    "scraped_utc": now,
                })
                if len(out) >= limit:
                    break
            page += 1
        return out[:limit]

    out = []
    # 1. France RappelConso (GTIN/EAN)
    try:
        parts = [f"limit={min(25, limit)}", "order_by=date_publication%20desc"]
        if gtin:
            parts.append("where=" + urllib.parse.quote(f'gtin like "%{gtin}%"'))
        elif kw:
            parts.append("where=" + urllib.parse.quote(f'search(libelle,"{_clean_odsql(kw)}")'))
        fr = _get("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/rappelconso-v2-gtin-espaces/records?" + "&".join(parts))
        for r in fr.get("results") or []:
            out.append({
                "source": "FR_RAPPELCONSO",
                "reference": r.get("numero_fiche") or "",
                "title": r.get("libelle") or "",
                "sponsor_or_brand": r.get("marque_produit") or "",
                "category_or_condition": r.get("categorie_produit") or "",
                "gtin_or_status": str(r.get("gtin") or ""),
                "published_date": r.get("date_publication") or "",
                "official_url": r.get("lien_vers_la_fiche_rappel") or "",
                "scraped_utc": now,
            })
    except Exception:
        pass

    # 2. US CPSC (rolling 180-day window)
    if not gtin:
        try:
            since = (now_dt - timedelta(days=180)).strftime("%Y-%m-%d")
            qp = f"&RecallDescription={urllib.parse.quote(kw)}" if kw else ""
            us = _get(f"https://www.saferproducts.gov/RestWebServices/Recall?format=json&RecallDateStart={since}{qp}")
            for r in (us if isinstance(us, list) else [])[: min(15, limit)]:
                out.append({
                    "source": "US_CPSC",
                    "reference": str(r.get("RecallNumber") or r.get("RecallID") or ""),
                    "title": r.get("Title") or "",
                    "sponsor_or_brand": ((r.get("Manufacturers") or [{}])[0]).get("Name") or "",
                    "category_or_condition": ((r.get("Products") or [{}])[0]).get("Type") or "",
                    "gtin_or_status": ((r.get("Hazards") or [{}])[0]).get("Name") or "",
                    "published_date": r.get("RecallDate") or "",
                    "official_url": r.get("URL") or "",
                    "scraped_utc": now,
                })
        except Exception:
            pass

    # 3. EU RASFF RSS (Food / Feed / Contact Materials)
    if not gtin:
        try:
            rss = _get("https://webgate.ec.europa.eu/rasff-window/backend/public/consumer/rss/all/", as_text=True)
            kw_low = kw.lower()
            for blk in re.findall(r"<item>([\s\S]*?)</item>", rss)[:40]:
                t_m = re.search(r"<title>([\s\S]*?)</title>", blk)
                l_m = re.search(r"<link>([\s\S]*?)</link>", blk)
                d_m = re.search(r"<pubDate>([\s\S]*?)</pubDate>", blk)
                title = re.sub(r"<!\[CDATA\[|\]\]>", "", t_m.group(1)).strip() if t_m else ""
                if kw_low and kw_low not in title.lower():
                    continue
                link = l_m.group(1).strip() if l_m else ""
                out.append({
                    "source": "EU_RASFF",
                    "reference": link.rstrip("/").split("/")[-1] if link else "",
                    "title": title,
                    "sponsor_or_brand": "EU Member State Notification",
                    "category_or_condition": "Food/Feed/FCM",
                    "gtin_or_status": "EU RASFF Alert",
                    "published_date": d_m.group(1).strip() if d_m else "",
                    "official_url": link,
                    "scraped_utc": now,
                })
                if len(out) >= limit * 2:
                    break
        except Exception:
            pass

    return out[:limit]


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
                res = await Actor.charge(event_name="regulatory-alert", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception as exc:
                Actor.log.warning(f"Charge skipped (regulatory-alert): {exc}")
            await Actor.push_data(rec)
        await Actor.set_status_message(f"Done: {len(rows)} regulatory records.")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 3}), indent=2))
    else:
        asyncio.run(main())
