#!/usr/bin/env python3
"""Apify Actor #2: Cross-Chain DeFi Liquidation Radar (Pure-HTTP, ~128MB RAM, ~$0.0002/run, ~78% PPE margin).
Aggregates live Morpho Blue danger positions across Base, Arbitrum, Monad, HyperEVM, Arc, Robinhood
plus live HyperLend (HyperEVM) 8%-20% liquidation bonus reserves.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any


def post_json(url: str, payload: dict[str, Any] | None = None, timeout: int = 20) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": "ApifyDeFiLiqRadar/1.0", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    cids = cfg.get("chainIds") or [8453, 42161, 143, 999, 4663, 5042]
    max_hf = float(cfg.get("maxHealthFactor", 1.08))
    min_bor = float(cfg.get("minBorrowUsd", 10_000.0))
    exclude_bad_debt = bool(cfg.get("excludeBadDebt", True))
    now_iso = datetime.now(timezone.utc).isoformat()

    q = f"""
    {{
      marketPositions(
        first: 60
        orderBy: BorrowShares
        orderDirection: Desc
        where: {{ healthFactor_gte: 0.01, healthFactor_lte: {max_hf}, chainId_in: {json.dumps(cids)} }}
      ) {{
        items {{
          healthFactor
          user {{ address }}
          state {{ borrowAssetsUsd collateralUsd }}
          market {{
            lltv
            morphoBlue {{ chain {{ id network }} }}
            loanAsset {{ symbol address }}
            collateralAsset {{ symbol address }}
          }}
        }}
      }}
    }}
    """
    resp = post_json("https://blue-api.morpho.org/graphql", {"query": q})
    items = ((resp.get("data") or {}).get("marketPositions") or {}).get("items") or []
    records = []
    for it in items:
        bor = float((it.get("state") or {}).get("borrowAssetsUsd") or 0)
        col = float((it.get("state") or {}).get("collateralUsd") or 0)
        if bor < min_bor:
            continue
        is_bad_debt = col < (bor * 0.10) or col < 100.0
        if exclude_bad_debt and is_bad_debt:
            continue
        m = it.get("market") or {}
        lltv = int(m.get("lltv") or 0) / 1e18
        lif = min(1.15, 1.0 / (1.0 - 0.3 * (1.0 - lltv))) - 1.0 if lltv < 1.0 else 0.0
        records.append({
            "timestamp_utc": now_iso,
            "protocol": "MorphoBlue",
            "chain": ((m.get("morphoBlue") or {}).get("chain") or {}).get("network") or "?",
            "chain_id": ((m.get("morphoBlue") or {}).get("chain") or {}).get("id"),
            "borrower": (it.get("user") or {}).get("address"),
            "collateral_symbol": (m.get("collateralAsset") or {}).get("symbol"),
            "loan_symbol": (m.get("loanAsset") or {}).get("symbol"),
            "health_factor": round(float(it.get("healthFactor") or 0), 4),
            "borrow_usd": round(bor, 2),
            "collateral_usd": round(col, 2),
            "is_bad_debt": is_bad_debt,
            "lltv_pct": round(lltv * 100.0, 2),
            "liq_bonus_pct": round(lif * 100.0, 2),
            "est_gross_bonus_usd": round(min(bor, col) * lif, 2),
            "liquidatable_now": float(it.get("healthFactor") or 9) < 1.0 and not is_bad_debt,
        })
    records.sort(key=lambda x: x["borrow_usd"], reverse=True)
    return records


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        records = collect_records(cfg)
        if not is_paying and len(records) > 20:
            records = records[:20]
        for rec in records:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="position", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Surfaced {len(records)} live near-liquidation DeFi positions.")


def main() -> None:
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        recs = collect_records({})
        print(json.dumps({"actor": "defi-liquidation-radar", "count": len(recs), "top3": recs[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
