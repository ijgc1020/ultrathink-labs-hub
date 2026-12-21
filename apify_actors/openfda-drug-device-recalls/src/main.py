"""FDA drug recalls, device recalls and 510(k) decisions."""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 5_000_000
AGENT = "UltrathinkLabs/1.1 (+https://apify.com/ultrathink-labs)"


class SourceError(RuntimeError):
    """A provider could not establish a result, including an empty result."""


def _assert_https(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Blocked non-HTTPS URL scheme: {parsed.scheme!r}")
    return url


def _request(url, timeout=15, empty_fda=False):
    _assert_https(url)
    headers = {"User-Agent": AGENT, "Accept": "application/json"}
    req = urllib.request.Request(url, headers=headers)
    status = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            data = exc.read(2048) if status == 404 and empty_fda else b""
        finally:
            exc.close()
    except (OSError, ValueError):
        raise SourceError("Could not reach the selected data source. Retry later.") from None
    if status:
        if status == 404 and empty_fda:
            try:
                err = json.loads(data)["error"]
                if err.get("code") == "NOT_FOUND" and str(err.get("message", "")).lower().startswith("no matches found"):
                    return {"results": []}
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
        if status in (403, 429):
            raise SourceError("Access limited by the data source. Retry later.")
        raise SourceError(f"Source returned HTTP {status}. Check the input or try later.")
    if len(data) > MAX_BYTES:
        raise SourceError("Source response exceeds 5 MB. Narrow the input.")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise SourceError("Source returned an unreadable response.") from None
    if not isinstance(payload, dict) or payload.get("error") or payload.get("errors"):
        raise SourceError("Source did not return a usable result.")
    return payload


def _items(response, field):
    rows = response.get(field) if isinstance(response, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SourceError(f"Missing or invalid {field} list in the response.")
    return rows


def _limit(cfg, key, default, ceiling):
    value = cfg.get(key, default)
    if type(value) is not int or not 1 <= value <= ceiling:
        raise ValueError(f"{key} must be a whole number from 1 through {ceiling}.")
    return value


def _text(cfg, key, default="", max_length=256):
    value = cfg.get(key, default)
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise ValueError(f"{key} must be text with at most {max_length} characters.")
    return value.strip()


def _utc():
    return datetime.now(timezone.utc)


def _time():
    return _utc().isoformat().replace("+00:00", "Z")


SLUG = 'openfda-drug-device-recalls'
EVENT = 'fda-record'
FREE_CAP = 20
SAMPLE = {'datasetType': 'drug_recalls', 'maxRecords': 5}


ENDPOINTS = {
    "drug_recalls": ("https://api.fda.gov/drug/enforcement.json", "report_date"),
    "device_recalls": ("https://api.fda.gov/device/enforcement.json", "report_date"),
    "device_510k": ("https://api.fda.gov/device/510k.json", "decision_date"),
}


def _iso(raw):
    value = str(raw or "")
    if re.fullmatch(r"[0-9]{8}", value):
        value = value[:4] + "-" + value[4:6] + "-" + value[6:]
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def _record(item, dataset, stamp, last_update):
    device = dataset == "device_510k"
    endpoint, date_field = ENDPOINTS[dataset]
    key = "k_number" if device else "recall_number"
    if not device and not item.get(key):
        key = "event_id"
    identifier = str(item.get(key) or "").strip()
    if not re.fullmatch("[A-Za-z0-9-]+", identifier):
        raise SourceError("A source record lacks a usable identifier.")
    event_date = str(item.get(date_field) or "")
    expression = f'{key}:"{identifier}"'
    return {
        "timestamp_utc": stamp, "feed_type": dataset, "record_id": identifier, "id_type": key,
        "source_url": endpoint + "?" + urllib.parse.urlencode({"search":expression}),
        "source_last_updated": last_update,
        "firm_name": item.get("applicant" if device else "recalling_firm") or "",
        "classification": item.get("decision_description" if device else "classification") or "",
        "status": item.get("clearance_type" if device else "status") or "",
        "event_date": event_date, "event_date_iso": _iso(event_date), "date_type": date_field,
        "state": item.get("state") or "",
        "product_description": item.get("device_name" if device else "product_description") or "",
        "reason_or_specialty": item.get("advisory_committee_description" if device else "reason_for_recall") or "",
        "decision_code": item.get("decision_code") or "",
        "decision_description": item.get("decision_description") or "",
        "product_code": item.get("product_code") or "",
        "recall_initiated": _iso(item.get("recall_initiation_date")) if not device else "",
        "recall_event_id": str(item.get("event_id") or "") if not device else "",
    }


def collect_records(cfg):
    dataset = _text(cfg, "datasetType", "drug_recalls")
    if dataset not in ENDPOINTS:
        raise ValueError("Choose drug_recalls, device_recalls or device_510k.")
    keyword = _text(cfg, "searchKeyword", max_length=500)
    limit = _limit(cfg, "maxRecords", 25, 100)
    endpoint, date = ENDPOINTS[dataset]
    params = {"limit": limit, "sort": date + ":desc"}
    if keyword:
        params["search"] = keyword
    data = _request(endpoint + "?" + urllib.parse.urlencode(params), empty_fda=True)
    stamp = _time()
    updated = _iso((data.get("meta") or {}).get("last_updated"))
    records = {}
    for item in _items(data, "results"):
        row = _record(item, dataset, stamp, updated)
        key = (row["id_type"],row["record_id"])
        # An event can cover multiple products. Fall back to a per-product key.
        if key[0] == "event_id":
            key += (row["product_description"], row["firm_name"])
        records.setdefault(key, row)
        if len(records) == limit:
            break
    return list(records.values())


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        result = await actor.push_data(rows[confirmed:confirmed + size], charged_event_name=EVENT)
        if result.charged_count != size:
            if not result.event_charge_limit_reached or not 0 <= result.charged_count < size:
                raise RuntimeError("Unexpected charge count. Check the pricing and dataset before retrying.")
            return confirmed + result.charged_count, True
        confirmed += size
        if result.event_charge_limit_reached:
            return confirmed, True
    return confirmed, False


async def run_apify():
    from apify import Actor
    async with Actor:
        cfg = await Actor.get_input() or {}
        if not _budget(Actor, 1):
            await Actor.set_status_message("Run limit reached before processing any records.")
            return
        records = await asyncio.to_thread(collect_records, cfg)
        cap = FREE_CAP if os.environ.get("APIFY_USER_IS_PAYING") != "1" else len(records)
        count, limited = await _publish(Actor, records[:cap])
        suffix = " Run limit reached." if limited else (" Sample limit reached." if len(records) > cap else "")
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


def main():
    if "--local" in sys.argv:
        rows = collect_records(SAMPLE)
        print(json.dumps({"actor": SLUG, "count": len(rows), "top3": rows[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
