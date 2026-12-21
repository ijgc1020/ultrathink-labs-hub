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
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any


_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _assert_https(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Blocked non-HTTPS URL scheme: {parsed.scheme!r}")
    return url


def _parse_xml_safe(xml_text: str) -> ET.Element:
    if not isinstance(xml_text, str) or _UNSAFE_XML_DECL_RE.search(xml_text):
        raise ValueError("Unsafe XML document rejected (DOCTYPE/ENTITY not allowed).")
    return ET.fromstring(xml_text)  # nosec B314


def _get(url: str, body: dict[str, Any] | None = None, as_text: bool = False) -> Any:
    _assert_https(url)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "UltrathinkLabs/2.1", "Accept": "application/xml,text/xml,*/*" if as_text else "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    with urllib.request.urlopen(req, timeout=22) as resp:  # nosec B310
        if getattr(resp, "status", 200) != 200 or getattr(resp, "headers", {}).get("Content-Range"):
            raise ValueError("Incomplete source response.")
        raw = resp.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError("Source response exceeds 8 MB.")
        txt = raw.decode("utf-8-sig")
        return txt if as_text else json.loads(txt)


def _clean_odsql(val: str) -> str:
    return re.sub(r'["\\\r\n;]', " ", str(val or "")).strip()[:120]


def _object(value):
    if (not isinstance(value, dict) or value.get("partial") or value.get("truncated")
            or value.get("incomplete") or value.get("complete") is False or value.get("ok") is False or value.get("error") or value.get("errors")
            or value.get("success") is False or value.get("showWarning")):
        raise ValueError("Incomplete source data.")
    return value


def _page(payload, field, total):
    rows = _object(payload).get(field)
    if not isinstance(rows, list):
        raise ValueError("Missing source records.")
    if total is not None and (type(total) is not int or total < len(rows) or (total and not rows)):
        raise ValueError("Inconsistent source counts.")
    return [_object(row) for row in rows]


def _trial_page(payload):
    pagination = _object(_object(payload).get("pagination", {}))
    rows = _page(payload, "data", pagination.get("totalRecords"))
    for row in rows:
        for field in (row.get("ctNumber"), row.get("ctTitle") or row.get("shortTitle")):
            if not isinstance(field, str) or not field.strip():
                raise ValueError("Missing CTIS trial number or title.")
    return rows


def _gtins(row: dict[str, Any]) -> list[str]:
    """RappelConso identifiers precede a dollar sign, followed by batch and date fields."""
    entries = row.get("identification_produits") or []
    if not isinstance(entries, list):
        entries = [entries]
    primary = row.get("gtin") or []
    entries = entries + (primary if isinstance(primary, list) else [primary])
    codes = (re.sub(r"[ -]", "", str(entry).partition("$")[0].strip()) for entry in entries)
    return list(dict.fromkeys(code for code in codes if re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", code)))


def _cpsc_records(data, now_dt, now):
    if not isinstance(data, list):
        raise ValueError("Unexpected CPSC response.")
    rows = {}
    for entry in data:
        row = _object(entry)
        title = row.get("Title")
        number = row.get("RecallNumber") or row.get("RecallID")
        if type(number) not in (str, int):
            raise ValueError("Invalid CPSC reference.")
        reference = str(number).strip()
        if (not reference or reference == "0" or not isinstance(title, str) or not title.strip()
                or re.match(r"\s*error retrieving recalls?\b", title, re.I)):
            raise ValueError("CPSC returned a provider error or incomplete notice.")
        date = row.get("RecallDate")
        when = datetime.fromisoformat(date.replace("Z", "+00:00")).date()
        if not 0 <= (now_dt.date() - when).days <= 180:
            continue
        products = row.get("Products") or []
        upcs = row.get("ProductUPCs") or []
        if not isinstance(products, list) or not isinstance(upcs, list):
            raise ValueError("Invalid product list.")
        codes = _gtins({"gtin": [_object(product).get("UPC") or "" for product in upcs + products]})
        rows.setdefault(reference, {
            "source": "US_CPSC", "reference": reference, "title": title,
            "sponsor_or_brand": ((row.get("Manufacturers") or [{}])[0]).get("Name") or "",
            "category_or_condition": (products or [{}])[0].get("Type") or "",
            "gtin_or_status": ((row.get("Hazards") or [{}])[0]).get("Name") or "",
            "gtins": codes, "published_date": date, "official_url": row.get("URL") or "", "scraped_utc": now,
        })
    return sorted(rows.values(), key=lambda item: item["published_date"], reverse=True)


def _rasff_records(rss, kw, now):
    root = _parse_xml_safe(rss)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None or channel.find("error") is not None:
        raise ValueError("Unexpected RASFF response.")
    out = []
    seen_links = set()
    for item in channel.findall("item")[:40]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            raise ValueError("Incomplete RASFF item.")
        if link in seen_links:
            continue
        seen_links.add(link)
        if kw and kw.casefold() not in title.casefold():
            continue
        out.append({
            "source": "EU_RASFF", "reference": link.rstrip("/").split("/")[-1],
            "title": title, "sponsor_or_brand": "EU Member State Notification",
            "category_or_condition": "Food/Feed/FCM", "gtin_or_status": "EU RASFF Alert",
            "published_date": item.findtext("pubDate") or "", "official_url": link, "scraped_utc": now,
        })
    return out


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
        incomplete = False
        page_size = min(30, limit)
        page = 1
        while len(out) < limit and page <= 3:
            try:
                d = _get(
                    "https://euclinicaltrials.eu/ctis-public-api/search",
                    {"pagination": {"page": page, "size": page_size}, "searchCriteria": {"containAll": kw or "oncology"}},
                )
                batch = _trial_page(d)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                if not out:
                    raise RuntimeError("EU CTIS API unavailable. Clinical trials could not be retrieved.") from exc
                incomplete = True
                print("Partial coverage. EU CTIS pagination interrupted.", file=sys.stderr)
                break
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
                    "gtin_or_status": str(t["ctStatus"]) if t.get("ctStatus") is not None else "",
                    "published_date": t.get("startDateEU") or t.get("decisionDateOverall") or t.get("decisionDate") or "",
                    "official_url": f"https://euclinicaltrials.eu/search-for-clinical-trials/?lang=en&EUCT={urllib.parse.quote(ct_num)}",
                    "scraped_utc": now,
                })
                if len(out) >= limit:
                    break
            if len(batch) < page_size:
                break
            page += 1
        return [{**row, "partial": incomplete, "skipped_sources": ["CTIS page"] if incomplete else [],
                 "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
                 "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
                 "details": str(row["category_or_condition"])} for row in out[:limit]]

    out = []
    missing = []
    # 1. France RappelConso (GTIN/EAN)
    try:
        parts = [f"limit={60 if gtin else min(25, limit)}", "order_by=date_publication%20desc"]
        if gtin:
            parts.append("where=" + urllib.parse.quote(f'search(identification_produits,"{gtin}")'))
        elif kw:
            parts.append("where=" + urllib.parse.quote(f'search(libelle,"{_clean_odsql(kw)}")'))
        fr = _get("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/rappelconso-v2-gtin-espaces/records?" + "&".join(parts))
        french = _page(fr, "results", _object(fr).get("total_count"))
        seen_references = set()
        for r in french:
            codes = _gtins(r)
            if not codes and not (r.get("numero_fiche") and (r.get("libelle") or r.get("modeles_ou_references"))):
                raise ValueError("Incomplete RappelConso notice.")
            if gtin and gtin not in codes:
                continue
            if "numero_fiche" in r and (not isinstance(r["numero_fiche"], str) or not r["numero_fiche"].strip()):
                raise ValueError("Invalid RappelConso identifier.")
            reference = str(r.get("numero_fiche") or "").strip()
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
        out.clear()
        missing.append("RappelConso")

    # 2. US CPSC (rolling 180-day window)
    if not gtin:
        try:
            since = (now_dt - timedelta(days=180)).strftime("%Y-%m-%d")
            until = now_dt.date().isoformat()
            qp = f"&RecallDescription={urllib.parse.quote(kw)}" if kw else ""
            us = _get(f"https://www.saferproducts.gov/RestWebServices/Recall?format=json&RecallDateStart={since}&RecallDateEnd={until}{qp}")
            out.extend(_cpsc_records(us, now_dt, now)[:min(15, limit)])
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
            missing.append("CPSC")
        try:
            rss = _get("https://webgate.ec.europa.eu/rasff-window/backend/public/consumer/rss/all/", as_text=True)
            out.extend(_rasff_records(rss, kw, now))
        except (OSError, ValueError, TypeError, AttributeError, ET.ParseError):
            missing.append("RASFF")
    if missing:
        message = "Incomplete recall coverage. Unavailable: " + ", ".join(missing) + "."
        if not out:
            raise RuntimeError(message)
        print(message, file=sys.stderr)

    return [{**row, "partial": bool(missing), "skipped_sources": missing,
             "timestamp_utc": row["scraped_utc"], "record_id": str(row["reference"]),
             "entity_or_brand": str(row["sponsor_or_brand"]), "published_or_start": str(row["published_date"]),
             "details": str(row["category_or_condition"])} for row in out[:limit]]


EVENT = 'regulatory-alert'
FREE_CAP = 20


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    """Use Apify's budget-aware dataset operation. A failed write must fail the run."""
    # Legacy offline barcode lookups can return a code without a French notice number.
    # Such a match is not a publishable RappelConso notice.
    if any(row.get("source") == "FR_RAPPELCONSO" and not row.get("reference") for row in rows):
        raise RuntimeError("A source notice lacks a reference. No records were published.")
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        batch = rows[confirmed:confirmed + size]
        result = await actor.push_data(batch, charged_event_name=EVENT)
        if type(result.charged_count) is not int or not 0 <= result.charged_count <= size:
            raise RuntimeError("Invalid charge receipt. Check the dataset before retrying.")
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
        if any(row.get("partial") for row in records):
            suffix += " Coverage incomplete. Check skipped_sources."
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 3}), indent=2))
    else:
        asyncio.run(run_apify())
