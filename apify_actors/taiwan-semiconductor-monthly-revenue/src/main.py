#!/usr/bin/env python3
"""Taiwan TWSE Semiconductor & AI Supply-Chain Monthly Revenue API (Pure HTTP, 128 MB)."""
from __future__ import annotations

import asyncio
import json
import math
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
    "電子通路業": "Electronic Distribution", "資訊服務業": "Information Services",
    "金融保險業": "Financial & Insurance", "航運業": "Shipping & Transport",
    "生技醫療業": "Biotech & Medical", "電機機械": "Electric Machinery",
}
SYM_EN = {
    "2330": "TSMC", "2317": "Hon Hai (Foxconn)", "2454": "MediaTek", "2382": "Quanta Computer",
    "6669": "Wiwynn", "2308": "Delta Electronics", "3711": "ASE Technology", "2303": "UMC",
    "3231": "Wistron", "2376": "Gigabyte", "2357": "ASUSTeK", "3034": "Novatek",
    "2379": "Realtek", "3037": "Unimicron", "2356": "Inventec", "4938": "Pegatron",
    "2324": "Compal", "2345": "Accton Technology", "3661": "Alchip Technologies",
    "3443": "Global Unichip (GUC)", "2408": "Nanya Technology", "2344": "Winbond",
    "5347": "Vanguard International", "8299": "Phison Electronics", "2395": "Advantech",
    "2301": "Lite-On Technology", "2385": "Chicony Electronics", "2474": "Catcher Technology",
    "3008": "Largan Precision", "2412": "Chunghwa Telecom",
}


def _to_num(v: Any) -> float:
    try:
        n = float(str(v or "").replace(",", "").strip())
        return n if math.isfinite(n) else 0.0
    except Exception:
        return 0.0


def _roc_to_iso(roc_ym: str) -> str:
    s = str(roc_ym or "").strip()
    if len(s) >= 4 and s[:-2].isdigit() and s[-2:].isdigit():
        return f"{int(s[:-2]) + 1911}-{s[-2:]}"
    return s


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw_syms = cfg.get("symbols") or []
    if isinstance(raw_syms, str):
        raw_syms = [s.strip() for s in raw_syms.split(",") if s.strip()]
    syms = {str(s).strip() for s in raw_syms if str(s).strip()}
    ind_filter = str(cfg.get("industryFilter") or cfg.get("industry") or "").lower().strip()
    limit = max(1, min(200, int(cfg.get("maxRecords") or 50)))
    req = urllib.request.Request(TWSE_URL, headers={"User-Agent": "UltrathinkLabs/2.1", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = str(item.get("公司代號") or "").strip()
        if syms and code not in syms:
            continue
        ind_zh = str(item.get("產業別") or "").strip()
        ind_en = IND_MAP.get(ind_zh, ind_zh)
        if ind_filter and ind_filter not in ind_en.lower() and ind_filter not in ind_zh.lower():
            continue
        rows.append({
            "ticker": f"{code}.TW",
            "company_code": code,
            "company_name_en": SYM_EN.get(code) or f"{item.get('公司名稱') or code} ({code}.TW)",
            "company_name_zh": item.get("公司名稱") or "",
            "industry_en": ind_en,
            "industry_zh": ind_zh,
            "period_iso": _roc_to_iso(str(item.get("資料年月") or "")),
            "monthly_revenue_twd_thousands": _to_num(item.get("營業收入-當月營收")),
            "prior_month_twd_thousands": _to_num(item.get("營業收入-上月營收")),
            "mom_change_pct": round(_to_num(item.get("營業收入-上月比較增減(%)")), 2),
            "yoy_change_pct": round(_to_num(item.get("營業收入-去年同月增減(%)")), 2),
            "ytd_revenue_twd_thousands": _to_num(item.get("累計營業收入-當月累計營收")),
            "scraped_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    rows.sort(key=lambda r: r["monthly_revenue_twd_thousands"], reverse=True)
    return rows[:limit]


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
                res = await Actor.charge(event_name="revenue-record", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception as exc:
                Actor.log.warning(f"Charge skipped (revenue-record): {exc}")
            await Actor.push_data(rec)
        await Actor.set_status_message(f"Done: {len(rows)} Taiwan TWSE monthly revenue records.")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"symbols": ["2330", "2317", "2454"], "maxRecords": 5}), indent=2, ensure_ascii=False))
    else:
        asyncio.run(main())
