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


def _gtins(row: dict[str, Any]) -> list[str]:
    """RappelConso identifiers precede a dollar sign, followed by batch and date fields."""
    entries = row.get("identification_produits") or row.get("gtin") or []
    if not isinstance(entries, list):
        entries = [entries]
    codes = (str(entry).partition("$")[0].strip() for entry in entries)
    return list(dict.fromkeys(code for code in codes if re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", code)))


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = str(cfg.get("mode") or "EU_CTIS_TRIALS").upper().strip()
    kw = str(cfg.get("keyword") or "").strip()
    gtin = re.sub(r"[\s-]", "", str(cfg.get("gtin") or ""))
    if gtin and mode == "GLOBAL_RECALLS" and not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", gtin):
        raise ValueError("Use an exact GTIN with 8, 12, 13 or 14 digits. Preserve leading zeros.")
    if mode not in ("GLOBAL_RECALLS", "EU_CTIS", "EU_CTIS_TRIALS"):
        raise ValueError("Choose GLOBAL_RECALLS or EU_CTIS_TRIALS.")
    limit = max(1, min(60, int(cfg.get("maxRecords") or 20)))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if mode in ("EU_CTIS_TRIALS", "EU_CTIS"):
        out: list[dict[str, Any]] = []
        seen_ct: set[str] = set()
        page_size = min(30, limit)
        page = 1
        while len(out) < limit and page <= 3:
            try:
                d = _get(
                    "https://euclinicaltrials.eu/ctis-public-api/search",
                    {"pagination": {"page": page, "size": page_size}, "searchCriteria": {"containAll": kw or "oncology"}},
                )
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                if not out:
                    raise RuntimeError("EU CTIS API unavailable. Clinical trials could not be retrieved.") from exc
                print("Partial coverage. EU CTIS pagination interrupted.", file=sys.stderr)
                break
            batch = d.get("data") or []
            if not batch:
                break
            for t in batch:
                ct_num = str(t.get("ctNumber") or "")
                if ct_num and ct_num in seen_ct:
                    continue
                if ct_num:
                    seen_ct.add(ct_num)
                out.append({
                    "source": "EU_CTIS",
                    "reference": ct_num,
                    "title": t.get("ctTitle") or t.get("shortTitle") or "",
                    "sponsor_or_brand": t.get("sponsor") or "",
                    "category_or_condition": t.get("conditions") or "",
                    "gtin_or_status": str(t.get("ctStatus") or ""),
                    "published_date": t.get("startDateEU") or t.get("decisionDate") or "",
                    "official_url": f"https://euclinicaltrials.eu/search-for-clinical-trials/?lang=en&EUCT={urllib.parse.quote(ct_num)}",
                    "scraped_utc": now,
                })
                if len(out) >= limit:
                    break
            if len(batch) < page_size:
                break
            page += 1
        return [{**row, "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
                 "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
                 "details": str(row["category_or_condition"])} for row in out[:limit]]

    out = []
    # 1. France RappelConso (GTIN/EAN)
    try:
        parts = [f"limit={60 if gtin else min(25, limit)}", "order_by=date_publication%20desc"]
        if gtin:
            parts.append("where=" + urllib.parse.quote(f'search(identification_produits,"{gtin}")'))
        elif kw:
            parts.append("where=" + urllib.parse.quote(f'search(libelle,"{_clean_odsql(kw)}")'))
        fr = _get("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/rappelconso-v2-gtin-espaces/records?" + "&".join(parts))
        if not isinstance(fr.get("results"), list):
            raise ValueError("Unexpected RappelConso response.")
        seen_references = set()
        for r in fr["results"]:
            codes = _gtins(r)
            if gtin and gtin not in codes:
                continue
            reference = str(r.get("numero_fiche") or "")
            if reference and reference in seen_references:
                continue
            seen_references.add(reference)
            out.append({
                "source": "FR_RAPPELCONSO",
                "reference": reference,
                "title": r.get("libelle") or r.get("modeles_ou_references") or "",
                "sponsor_or_brand": r.get("marque_produit") or "",
                "category_or_condition": r.get("categorie_produit") or "",
                "gtin_or_status": gtin or (codes[0] if codes else ""),
                "gtins": codes,
                "published_date": r.get("date_publication") or "",
                "official_url": r.get("lien_vers_la_fiche_rappel") or "",
                "scraped_utc": now,
            })
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        if gtin:
            raise RuntimeError("RappelConso unavailable. The barcode could not be checked.") from exc
        print("Partial coverage. RappelConso unavailable.", file=sys.stderr)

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

    return [{**row, "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
             "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
             "details": str(row["category_or_condition"])} for row in out[:limit]]


EVENT = 'regulatory-alert'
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
        paying = bool(os.environ.get("APIFY_IS_AT_HOME") and os.environ.get("APIFY_USER_IS_PAYING") == "1")
        capped = FREE_CAP is not None and not paying and len(records) > FREE_CAP
        if capped:
            records = records[:FREE_CAP]
        count, limited = await _publish(Actor, records)
        suffix = " Run limit reached." if limited else (" Sample limit reached." if capped else "")
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 3}), indent=2))
    else:
        asyncio.run(run_apify())
