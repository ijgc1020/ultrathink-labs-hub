#!/usr/bin/env python3
"""Taiwan Semiconductor & TWSE Monthly Revenue API (128 MB Pure-HTTP)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any

TWSE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
IND_MAP = {
    "半導體業": "Semiconductor", "電腦及週邊設備業": "Computers & Peripherals",
    "電子零組件業": "Electronic Components", "通信網路業": "Communications & Networking",
    "光電業": "Optoelectronics", "其他電子業": "Other Electronics",
    "電子通路業": "Electronics Distribution", "資訊服務業": "Information Services",
    "金融保險業": "Financial & Insurance", "航運業": "Shipping & Transportation",
    "生技醫療業": "Biotech & Medical", "電機機械": "Electric Machinery",
}
SYM_EN = {
    "2330": "TSMC (Taiwan Semiconductor Manufacturing)", "2317": "Hon Hai Precision (Foxconn)",
    "2454": "MediaTek", "2382": "Quanta Computer", "6669": "Wiwynn Corporation",
    "2308": "Delta Electronics", "3711": "ASE Technology Holding", "2303": "UMC",
    "3231": "Wistron Corporation", "2376": "Gigabyte Technology", "2357": "ASUSTeK Computer",
}


def _to_num(v: Any) -> float:
    try:
        return float(str(v or "0").replace(",", "").strip())
    except ValueError:
        return 0.0


def _roc_to_iso(ym: str) -> str:
    s = str(ym or "").strip()
    if len(s) >= 4 and s[:-2].isdigit():
        return f"{int(s[:-2]) + 1911}-{s[-2:]}"
    return s


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    symbols = {str(x).strip() for x in (cfg.get("symbols") or []) if str(x).strip()}
    ind_filter = str(cfg.get("industryFilter") or "").strip().lower()
    limit = max(1, min(500, int(cfg.get("maxRecords", 50))))
    now_iso = datetime.now(timezone.utc).isoformat()

    req = urllib.request.Request(TWSE_URL, headers={"User-Agent": "UltrathinkTWSE/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.loads(r.read().decode("utf-8"))

    rows: list[dict[str, Any]] = []
    for it in raw if isinstance(raw, list) else []:
        code = str(it.get("公司代號") or "").strip()
        if symbols and code not in symbols:
            continue
        ind_zh = str(it.get("產業別") or "").strip()
        ind_en = IND_MAP.get(ind_zh, ind_zh)
        if ind_filter and ind_filter not in ind_en.lower() and ind_filter not in ind_zh.lower():
            continue
        rows.append({
            "timestamp_utc": now_iso,
            "ticker": f"{code}.TW",
            "company_code": code,
            "company_name_en": SYM_EN.get(code, str(it.get("公司名稱") or "")),
            "company_name_zh": str(it.get("公司名稱") or ""),
            "industry_en": ind_en,
            "period_iso": _roc_to_iso(it.get("資料年月")),
            "monthly_revenue_twd_thousands": _to_num(it.get("營業收入-當月營收")),
            "mom_change_pct": round(_to_num(it.get("營業收入-上月比較增減(%)")), 2),
            "yoy_change_pct": round(_to_num(it.get("營業收入-去年同月增減(%)")), 2),
            "ytd_revenue_twd_thousands": _to_num(it.get("累計營業收入-當月累計營收")),
            "ytd_change_pct": round(_to_num(it.get("累計營業收入-前期比較增減(%)")), 2),
            "note_zh": str(it.get("備註") or ""),
        })
    rows.sort(key=lambda x: x["monthly_revenue_twd_thousands"], reverse=True)
    return rows[:limit]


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
                res = await Actor.charge(event_name="revenue-record", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Extracted {len(rows)} normalized Taiwan TWSE monthly revenue rows.")


if __name__ == "__main__":
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        out = collect_records({"symbols": ["2330", "2317", "2454", "2382", "6669"], "maxRecords": 10})
        print(json.dumps({"actor": "taiwan-semiconductor-monthly-revenue", "count": len(out), "top2": out[:2]}, indent=2, ensure_ascii=False))
    else:
        asyncio.run(run_apify())
