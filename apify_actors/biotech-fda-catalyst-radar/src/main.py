"""ClinicalTrials.gov Phase 3 completion calendar."""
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


def _request(url, timeout=15):
    _assert_https(url)
    headers = {"User-Agent": AGENT, "Accept": "application/json"}
    req = urllib.request.Request(url, headers=headers)
    status = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
    except (OSError, ValueError):
        raise SourceError("Could not reach the selected data source. Retry later.") from None
    if status:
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


def _count(raw):
    if type(raw) is int and raw >= 0:
        return raw
    if isinstance(raw, str) and re.fullmatch("[0-9]{1,18}", raw):
        return int(raw)
    return None


def _utc():
    return datetime.now(timezone.utc)


SLUG = 'biotech-fda-catalyst-radar'
EVENT = 'trial-catalyst'
FREE_CAP = 20
SAMPLE = {'maxStudies': 5}


CT_API = "https://clinicaltrials.gov/api/v2/studies"
FIELDS = ("NCTId,BriefTitle,OverallStatus,Phase,PrimaryCompletionDate,CompletionDate,"
          "EnrollmentCount,Condition,LeadSponsorName,LeadSponsorClass,LastUpdatePostDate")
STATUSES = ("ACTIVE_NOT_RECRUITING", "RECRUITING")
PAGE_CAP = 8


def fetch_json(url, timeout=20):
    return _request(url, timeout)


def _date(raw):
    value = str(raw or "")
    for fmt, length in (("%Y-%m-%d", 10), ("%Y-%m", 7)):
        if len(value) == length:
            try:
                return datetime.strptime(value, fmt).strftime(fmt)
            except ValueError:
                return ""
    return ""


def _study(study, now):
    ps = study.get("protocolSection") or {}
    identity = ps.get("identificationModule") or {}
    status = ps.get("statusModule") or {}
    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}
    design = ps.get("designModule") or {}
    nct = identity.get("nctId") or ""
    if not re.fullmatch(r"NCT[0-9]{8}", nct):
        raise SourceError("A study is missing its registry identifier.")
    phases = design.get("phases") or []
    if "PHASE3" not in phases or sponsor.get("class") != "INDUSTRY" or status.get("overallStatus") not in STATUSES:
        return None
    primary = status.get("primaryCompletionDateStruct") or {}
    when = _date(primary.get("date"))
    if not when or when < now.date().isoformat()[:len(when)]:
        return None
    enrolled = design.get("enrollmentInfo") or {}
    return {
        "timestamp_utc": now.isoformat().replace("+00:00", "Z"), "nct_id": nct,
        "study_url": f"https://clinicaltrials.gov/study/{nct}",
        "sponsor": sponsor.get("name") or "", "sponsor_class": sponsor["class"],
        "status": status["overallStatus"], "phases": phases,
        "primary_completion_date": when,
        "primary_completion_type": primary.get("type") or "",
        "date_precision": "day" if len(when) == 10 else "month",
        "completion_date": _date((status.get("completionDateStruct") or {}).get("date")),
        "last_updated": _date((status.get("lastUpdatePostDateStruct") or {}).get("date")),
        "enrollment": _count(enrolled.get("count")), "enrollment_type": enrolled.get("type") or "",
        "conditions": (ps.get("conditionsModule") or {}).get("conditions") or [],
        "interventions": [],
        "brief_title": identity.get("briefTitle") or "",
    }


def collect_records(cfg):
    condition = _text(cfg, "condition")
    limit = _limit(cfg, "maxStudies", 50, 200)
    now = _utc()
    params = {"filter.overallStatus": ",".join(STATUSES),
              "filter.advanced": "AREA[Phase]PHASE3 AND AREA[LeadSponsorClass]INDUSTRY",
              "fields": FIELDS, "pageSize": min(100, max(20, 2*limit)),
              "sort": "LastUpdatePostDate:desc", "format": "json"}
    if condition:
        params["query.cond"] = condition
    records, tokens = {}, set()
    for _ in range(PAGE_CAP):
        data = fetch_json(CT_API + "?" + urllib.parse.urlencode(params))
        for study in _items(data, "studies"):
            item = _study(study, now)
            if item:
                records.setdefault(item["nct_id"], item)
            if len(records) == limit:
                break
        token = data.get("nextPageToken")
        if not token or len(records) == limit:
            break
        if not isinstance(token, str) or token in tokens:
            raise SourceError("The registry returned a repeated or invalid page token.")
        tokens.add(token)
        params["pageToken"] = token
    else:
        print("Reached the eight-page search limit. Narrow the condition to review additional studies.", file=sys.stderr)
    return sorted(records.values(), key=lambda row: (row["primary_completion_date"], row["nct_id"]))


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
