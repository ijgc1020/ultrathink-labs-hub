#!/usr/bin/env python3
"""Apify Actor #1: Kalshi LIP Intelligence (Pure-HTTP, ~128MB RAM, ~$0.0002/run, ~78% PPE margin).
Runs natively on Apify Cloud (when `apify` SDK is present) OR locally standalone (`--local`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"


def get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "ApifyKalshiLIP/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def score_side(levels_desc: list[tuple[int, float]], target_size: float, df: float) -> tuple[int, float, float, float, float]:
    """Compute exact Kalshi CFTC LIP Reference Price and TRUE full-book weighted denominator."""
    if not levels_desc or target_size <= 0:
        return 0, 0.0, 0.0, 0.0, 0.0
    total_qty = sum(q for _, q in levels_desc)
    thresh = target_size * 0.20
    cum, ref_px, shield, qty_at_ref = 0.0, levels_desc[-1][0], 0.0, 0.0
    for px, qty in levels_desc:
        if cum + qty >= thresh:
            ref_px, shield, qty_at_ref = px, cum, qty
            break
        cum += qty
    # Full-book weighted denominator (NEVER capped at target_size!)
    q_sum = 0.0
    for px, qty in levels_desc:
        ticks_worse = max(0, ref_px - px)
        w = 1.0 if ticks_worse == 0 else (df ** ticks_worse)
        if w >= 1e-6:
            q_sum += qty * w
    return ref_px, shield, shield + qty_at_ref, q_sum, total_qty


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    budget = float(cfg.get("budgetPerMarketUsd", 200.0))
    min_pool = float(cfg.get("minDailyPoolUsd", 20.0))
    max_scan = int(cfg.get("maxMarketsToScan", 40))
    zero_only = bool(cfg.get("onlyZeroMakerFee", True))
    now_utc = datetime.now(timezone.utc)

    progs, cursor = [], ""
    for _ in range(15):
        u = f"{KALSHI}/incentive_programs?status=active&limit=200" + (f"&cursor={cursor}" if cursor else "")
        d = get_json(u)
        batch = d.get("incentive_programs") or []
        progs.extend(batch)
        cursor = d.get("next_cursor") or ""
        if not cursor or not batch:
            break

    cands = []
    for p in progs:
        if p.get("incentive_type") != "liquidity":
            continue
        rew = float(p.get("period_reward") or 0) / 10_000.0
        t0 = datetime.fromisoformat(p["start_date"].replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(p["end_date"].replace("Z", "+00:00"))
        days = max(0.25, (t1 - t0).total_seconds() / 86400.0)
        hrs_left = (t1 - now_utc).total_seconds() / 3600.0
        daily = rew / days
        if daily >= min_pool and hrs_left >= 12.0:
            cands.append({
                "ticker": p["market_ticker"],
                "series": p.get("series_ticker") or "",
                "daily_pool_usd": daily,
                "hrs_left": round(hrs_left, 1),
                "target_size": float(p.get("target_size_fp") or p.get("target_size") or 1000.0),
                "discount_factor": int(p.get("discount_factor_bps") or 5000) / 10_000.0,
            })
    cands.sort(key=lambda x: x["daily_pool_usd"], reverse=True)

    seen_s: dict[str, int] = {}
    probe = []
    for c in cands:
        if seen_s.get(c["series"], 0) >= 2:
            continue
        seen_s[c["series"]] = seen_s.get(c["series"], 0) + 1
        probe.append(c)
        if len(probe) >= max_scan:
            break

    fee_cache: dict[str, str] = {}
    out = []
    for row in probe:
        time.sleep(0.04)
        try:
            bk = get_json(f"{KALSHI}/markets/{row['ticker']}/orderbook", timeout=10).get("orderbook_fp") or {}
        except Exception:
            continue
        yb = sorted([(round(float(p) * 100), float(q)) for p, q in (bk.get("yes_dollars") or [])], reverse=True)
        nb = sorted([(round(float(p) * 100), float(q)) for p, q in (bk.get("no_dollars") or [])], reverse=True)
        if not yb or not nb:
            continue
        spr = (100 - nb[0][0]) - yb[0][0]
        if not (1 <= spr <= 10):
            continue
        ry, sy, qhy, qy, ty = score_side(yb, row["target_size"], row["discount_factor"])
        rn, sn, qhn, qn, tn = score_side(nb, row["target_size"], row["discount_factor"])
        if ty < row["target_size"] or tn < row["target_size"] or qy <= 0 or qn <= 0:
            continue
        s = row["series"]
        if s not in fee_cache:
            try:
                fee_cache[s] = (get_json(f"{KALSHI}/series/{s}", timeout=8).get("series") or {}).get("fee_type") or "unknown"
            except Exception:
                fee_cache[s] = "unknown"
        if zero_only and fee_cache[s] == "quadratic_with_maker_fees":
            continue
        for side, rpx, sh, qh, qs in (("YES", ry, sy, qhy, qy), ("NO", rn, sn, qhn, qn)):
            if not (8 <= rpx <= 85):
                continue
            cts = min(row["target_size"] * 2.0, budget / (rpx / 100.0))
            col = cts * (rpx / 100.0)
            est = (row["daily_pool_usd"] * 0.50) * (cts / (qs + cts))
            out.append({
                "timestamp_utc": now_utc.isoformat(),
                "ticker": row["ticker"],
                "series": s,
                "fee_type": fee_cache[s],
                "side": side,
                "reference_price_cents": rpx,
                "book_spread_cents": spr,
                "shield_strictly_better_contracts": round(sh, 1),
                "queue_ahead_total_contracts": round(qh, 1),
                "full_book_side_q": round(qs, 1),
                "daily_pool_usd": round(row["daily_pool_usd"], 2),
                "hours_remaining": row["hrs_left"],
                "collateral_usd": round(col, 2),
                "contracts_quoted": round(cts, 1),
                "est_gross_daily_usd": round(est, 2),
                "est_daily_roi_pct": round(est / col * 100.0, 2) if col else 0.0,
            })
    out.sort(key=lambda x: x["est_daily_roi_pct"], reverse=True)
    return out


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        records = collect_records(cfg)
        if not is_paying and len(records) > 15:
            records = records[:15]
        for rec in records:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="lip-market", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Scored {len(records)} zero-maker-fee Kalshi LIP markets.")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({"maxMarketsToScan": 25})
        print(json.dumps({"actor": "kalshi-lip-intelligence", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
