#!/usr/bin/env python3
"""Build live Hugging Face Hub-ready Parquet + JSONL sample datasets & Dataset Cards.

Monetization Architecture (Hugging Face DaaS -> Apify Store & RapidAPI Hub):
  1. Publishes crisp, real daily sample Parquet feeds (`data/train-00000-of-00001.parquet`)
     that immediately activate Hugging Face's native SQL Dataset Viewer for organic ML/quant discovery.
  2. Never leaks full commercial history publicly — routes buyers to Apify Store (Pay-Per-Event) and RapidAPI Hub commercial API plans.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent.parent
ACTORS_DIR = ROOT / "apify_actors"
OUT_DIR = Path(__file__).resolve().parent / "datasets"
DEFAULT_MIN_LIVE_FEEDS = 7
FEED_TIMEOUT_SECONDS = 180
LIVE_FEED_MAX_WORKERS = 4

FEEDS: list[dict[str, Any]] = [
    {
        "dataset_slug": "ultrathink-ats-direct-jobs-sample",
        "pretty_name": "Direct Tech ATS Open Jobs (Greenhouse, Lever & Ashby) — Daily Sample",
        "actor_slug": "ats-direct-jobs-api",
        "cfg": {"companies": ["greenhouse:stripe", "ashby:linear"], "titleKeywords": [], "remoteOnly": False, "maxJobsPerCompany": 15},
        "tags": ["jobs", "hiring-signals", "hr-tech", "greenhouse", "ashby", "tabular"],
        "summary": "Live normalized open engineering & GTM roles pulled directly from company ATS JSON APIs (zero LinkedIn/Indeed staleness).",
    },
    {
        "dataset_slug": "ultrathink-biotech-phase3-catalysts-sample",
        "pretty_name": "Biotech Phase-3 Industry Clinical Trial Catalysts — Daily Sample",
        "actor_slug": "biotech-fda-catalyst-radar",
        "cfg": {"condition": "", "maxStudies": 20},
        "tags": ["biotech", "clinical-trials", "fda", "finance", "quant", "healthcare"],
        "summary": "Active industry-sponsored Phase-3 clinical trial primary completion catalysts structured directly from ClinicalTrials.gov v2.",
    },
    {
        "dataset_slug": "ultrathink-kalshi-lip-incentives-sample",
        "pretty_name": "Kalshi Zero-Maker-Fee Liquidity Incentive Pools (LIP) — Daily Sample",
        "actor_slug": "kalshi-lip-intelligence",
        "cfg": {"budgetPerMarketUsd": 200, "minDailyPoolUsd": 20, "maxMarketsToScan": 40, "onlyZeroMakerFee": True},
        "tags": ["prediction-markets", "kalshi", "market-making", "quant", "finance"],
        "summary": "Live Kalshi 0% maker-fee Liquidity Incentive Program market yields, spread constraints, and daily reward pool rankings.",
    },
    {
        "dataset_slug": "ultrathink-morpho-defi-liquidations-sample",
        "pretty_name": "Multi-Chain Morpho Blue Near-Liquidation Risk Radar — Daily Sample",
        "actor_slug": "defi-liquidation-radar",
        "cfg": {"chainIds": [8453, 42161, 143, 999], "maxHealthFactor": 1.08, "minBorrowUsd": 10000},
        "tags": ["defi", "morpho", "liquidations", "onchain", "quant", "crypto"],
        "summary": "Live cross-chain Morpho Blue borrow positions approaching liquidation threshold (Health Factor <= 1.08) across Base, Arbitrum, and emerging EVM chains.",
    },
    {
        "dataset_slug": "ultrathink-openfda-drug-recalls-sample",
        "pretty_name": "openFDA Pharmaceutical & Medical Recalls — Daily Sample",
        "actor_slug": "openfda-drug-device-recalls",
        "cfg": {"datasetType": "drug_recalls", "searchKeyword": "", "maxRecords": 20},
        "tags": ["fda", "healthcare", "regulatory", "recalls", "pharma", "compliance"],
        "summary": "Structured Class I/II/III pharmaceutical recall enforcement reports parsed directly from official openFDA APIs.",
    },
    {
        "dataset_slug": "ultrathink-taiwan-semi-revenue-sample",
        "pretty_name": "Taiwan TWSE Semiconductor Monthly Revenue (TSMC, Foxconn, MediaTek) — Daily Sample",
        "actor_slug": "taiwan-semiconductor-monthly-revenue",
        "cfg": {"symbols": ["2330", "2317", "2454", "2382", "2308", "3711", "2303", "3231", "6669", "3034"], "maxRecords": 15},
        "tags": ["taiwan", "semiconductors", "tsmc", "supply-chain", "quant", "finance"],
        "summary": "Official Taiwan Stock Exchange (TWSE) statutory monthly revenue filings translated from Traditional Chinese ROC-calendar JSON into clean English ISO-date records.",
    },
    {
        "dataset_slug": "ultrathink-eu-ted-tenders-sample",
        "pretty_name": "European Union TED v3 Public Procurement Software & IT Tenders — Daily Sample",
        "actor_slug": "eu-ted-procurement-tenders",
        "cfg": {"countries": [], "keyword": "software", "includeUkFindATender": False, "daysBack": 14, "maxNotices": 20},
        "tags": ["procurement", "tenders", "european-union", "govtech", "b2b", "tabular"],
        "summary": "Live official European Union Tenders Electronic Daily (TED v3) public software procurement contract notices across all 27 EU member states.",
    },
    {
        "dataset_slug": "ultrathink-eu-kyb-bodacc-sample",
        "pretty_name": "France BODACC Corporate Commercial Court Events (SIREN Entities) — Daily Sample",
        "actor_slug": "eu-latam-kyb-company-registry",
        "cfg": {"registry": "FR_BODACC", "query": "", "maxRecords": 20},
        "tags": ["kyb", "insolvency", "distressed-debt", "france", "europe", "finance"],
        "summary": "Official French DILA BODACC commercial court filings filtered strictly to corporate legal entities (SIREN / personnes morales, Licence Ouverte 2.0).",
    },
    {
        "dataset_slug": "ultrathink-eu-ctis-recalls-sample",
        "pretty_name": "European Medicines Agency EU CTIS Oncology Clinical Trials — Daily Sample",
        "actor_slug": "eu-ctis-global-recalls-radar",
        "cfg": {"mode": "EU_CTIS_TRIALS", "keyword": "oncology", "maxRecords": 20},
        "tags": ["clinical-trials", "eu-ctis", "pharma", "regulatory", "healthcare", "oncology"],
        "summary": "Official European Medicines Agency EU CTIS clinical trial filings structured for pharma competitive intelligence and regulatory tracking.",
    },
]


def load_actor_module(actor_slug: str):
    src = ACTORS_DIR / actor_slug / "src" / "main.py"
    spec = importlib.util.spec_from_file_location(f"hf_engine_{actor_slug.replace('-', '_')}", src)
    if not spec or not spec.loader:
        raise ImportError(f"Failed to load {src}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _scalar_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "str"
    return type(value).__name__


def normalize_for_parquet(rows: list[dict[str, Any]]) -> pd.DataFrame:
    cleaned: list[dict[str, Any]] = []
    col_kinds: dict[str, set[str]] = {}
    for row in rows:
        flat: dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, dict | list):
                v = json.dumps(v, ensure_ascii=False, allow_nan=False)
            flat[k] = v
            if v is not None:
                col_kinds.setdefault(k, set()).add(_scalar_kind(v))
        cleaned.append(flat)
    mixed_cols = {k for k, kinds in col_kinds.items() if len(kinds) > 1}
    if mixed_cols:
        for flat in cleaned:
            for k in mixed_cols:
                v = flat.get(k)
                if v is not None and not isinstance(v, str):
                    flat[k] = str(v)
    return pd.DataFrame(cleaned)


def render_dataset_card(feed: dict[str, Any], row_count: int, schema_fields: list[tuple[str, str]], built_utc: str) -> str:
    tags_yaml = "\n".join(f"  - {t}" for t in feed["tags"])
    schema_rows = "\n".join(f"| `{name}` | `{dtype}` |" for name, dtype in schema_fields)
    hf_namespace = os.environ.get("HF_NAMESPACE", "ijgc1020").strip() or "ijgc1020"
    return f"""---
license: cc-by-nc-4.0
pretty_name: "{feed['pretty_name']}"
task_categories:
  - tabular-classification
  - text-classification
tags:
{tags_yaml}
size_categories:
  - n<1K
configs:
  - config_name: default
    data_files:
      - split: train
        path: "data/*.parquet"
---

# {feed['pretty_name']}

{feed['summary']}

- **Built UTC:** `{built_utc}`
- **Sample Rows:** `{row_count}`
- **Format:** Apache Parquet (`data/train-00000-of-00001.parquet`) + `sample.jsonl`
- **Source Engine:** `ultrathink-labs/{feed['actor_slug']}` (100% pure-HTTP, zero headless browser drift)

## Quickstart (`datasets` / DuckDB)

```python
from datasets import load_dataset

ds = load_dataset("{hf_namespace}/{feed['dataset_slug']}", split="train")
print(ds.to_pandas().head())
```

## Schema ({len(schema_fields)} Columns)

| Column | Arrow Type |
| :--- | :--- |
{schema_rows}

## Full Commercial Daily History & Live API Access

This public repository contains a rolling **daily evaluation sample** (non-commercial `CC-BY-NC-4.0`).
For commercial rights, **full historical Parquet partitions**, automated daily syncs, and real-time REST / MCP API access:

1. **Apify Store (Pay-Per-Event):** `https://apify.com/ultrathink-labs/{feed['actor_slug']}`
2. **RapidAPI Hub (Commercial REST API Plans):** `https://rapidapi.com/IanG-0DoZ8MW2-/api/ultrathink-edge-data-seo-geo-api/pricing`
3. **EuroCompliance Studio & Remote MCP (50 REST APIs, 41 MCP Tools):** `https://eurocompliancestudio.com` · `https://api.eurocompliancestudio.com/mcp`
4. **x402 & Tempo MPP Pay-Per-Call Agent APIs (Base/Solana USDC & Tempo MPP):** `https://api.eurocompliancestudio.com/.well-known/x402`
"""


BENCHMARK_SLUG = "ultrathink-global-ucp-a2a-benchmark-2026"
BENCHMARK_SIGNALS = {
    "ucp": ("ucp", "has_ucp"),
    "llms.txt": ("llms_txt", "has_llms_txt"),
    "robots.txt": ("robots", "blocked_ai_bots"),
    "a2a": ("a2a", "has_a2a"),
}


def benchmark_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the original placeholder values and the current nullable snapshot."""
    source = payload.get("rows") or payload.get("brands")
    if not isinstance(source, list) or len(source) != 100:
        raise ValueError("Expected 100 benchmark rows")
    rows = []
    seen = set()
    for item in source:
        row = dict(item)
        domain = row.get("domain")
        if not isinstance(domain, str) or not domain.strip() or domain.casefold() in seen:
            raise ValueError("Missing or duplicate benchmark domain")
        seen.add(domain.casefold())
        missing = row.setdefault("unavailable", [])
        if (not isinstance(missing, list) or any(name not in BENCHMARK_SIGNALS for name in missing)
                or len(set(missing)) != len(missing)
                or row.setdefault("partial", bool(missing)) is not bool(missing)):
            raise ValueError("Invalid benchmark coverage")
        for check, (_, field) in BENCHMARK_SIGNALS.items():
            value = row.get(field)
            if check in missing:
                # Older snapshots encoded unavailable checks as false or [].
                row[field] = None
            elif field == "blocked_ai_bots":
                if not isinstance(value, list) or not all(isinstance(bot, str) and bot for bot in value):
                    raise ValueError("Expected a crawler list for measured robots.txt")
            elif not isinstance(value, bool):
                raise ValueError(f"Missing or invalid measurement for {check}")
        if "ucp" in missing:
            row["ucp_version"] = None
        elif not isinstance(row.get("ucp_version"), str):
            raise ValueError("Expected a string for a measured UCP version")
        if missing:
            row["score"] = None
        elif type(row.get("score")) is not int or not 0 <= row["score"] <= 100:
            raise ValueError("A complete row requires an integer score from 0 to 100")
        rows.append(row)
    if sum(row["partial"] for row in rows) > 25:
        raise ValueError("Fewer than 75 complete benchmark rows")
    return sorted(rows, key=lambda row: (row["partial"], -(row["score"] or 0)))


def build_benchmark(source: Path, output: Path) -> dict[str, Any]:
    """Build the stored snapshot without running any storefront checks."""
    payload = json.loads(source.read_text(encoding="utf-8"))
    rows = benchmark_rows(payload)
    meta = payload.get("meta") or payload.get("summary") or {}
    measured = meta.get("measured_at_utc") or payload.get("generated_utc")
    if not isinstance(measured, str):
        raise ValueError("Missing benchmark measurement time")
    datetime.strptime(measured, "%Y-%m-%dT%H:%M:%SZ")
    scores = [row["score"] for row in rows if not row["partial"]]
    average = round(sum(scores) / len(scores), 1)
    coverage = {}
    metrics = []
    for label, (key, field) in BENCHMARK_SIGNALS.items():
        known = [row[field] for row in rows if row[field] is not None]
        coverage[key] = len(known)
        detected = sum(bool(value) for value in known)
        metrics.append(f"| `{label}` | {len(known)} | {detected} | {100 * detected / len(rows):.1f}% |")

    metric_rows = "\n".join(metrics)
    serialized_rows = [json.dumps(row, ensure_ascii=False, allow_nan=False) for row in rows]
    data = output / "data"
    data.mkdir(parents=True, exist_ok=True)
    parquet = data / "train-00000-of-00001.parquet"
    tmp_parquet = data / ".train-00000-of-00001.parquet.tmp"
    jsonl_path = output / "sample.jsonl"
    tmp_jsonl = output / ".sample.jsonl.tmp"
    card_path = output / "README.md"
    tmp_card = output / ".README.md.tmp"
    # Keep nullable integers and flags stable even when every site was measured.
    frame = normalize_for_parquet(rows).astype({
        "score": "Int64", "has_ucp": "boolean", "has_llms_txt": "boolean", "has_a2a": "boolean",
    })
    try:
        frame.to_parquet(tmp_parquet, index=False, engine="pyarrow", compression="snappy")
        table = pq.read_table(tmp_parquet)
        readback = table.to_pylist()
        for row in readback:
            for field in ("blocked_ai_bots", "unavailable"):
                if row[field] is not None:
                    row[field] = json.loads(row[field])
        if readback != rows:
            raise ValueError("Benchmark values changed during Parquet export")
        tmp_jsonl.write_text("\n".join(serialized_rows) + "\n", encoding="utf-8")
        schema = "\n".join(f"| `{field.name}` | `{field.type}` |" for field in table.schema)
        bench_year = str(measured or "2026")[:4]
        card = f"""---
license: cc-by-4.0
pretty_name: "{bench_year} UCP, A2A and llms.txt benchmark for 100 brands"
task_categories:
  - tabular-classification
  - text-classification
tags:
  - google-ucp
  - agentic-commerce
  - a2a
  - llms-txt
  - ecommerce
  - tabular
size_categories:
  - n<1K
configs:
  - config_name: default
    data_files:
      - split: train
        path: "data/*.parquet"
---

# UCP, A2A and llms.txt benchmark for 100 brands

Ultrathink Labs measured this sample at **{measured}**. The daily export preserves that measurement time.
Of {len(rows)} brands, **{len(scores)}** had complete checks and **{len(rows) - len(scores)}** had missing checks.
The mean score across complete rows was **{average:.1f} / 100**.

| Check | Measured | Detected | Share of all {len(rows)} brands |
| --- | ---: | ---: | ---: |
{metric_rows}

For `robots.txt`, detection means at least one tracked AI crawler was blocked.
Each percentage uses all sampled brands as its denominator. A null result means the check was unavailable.
Use `partial = false` for score comparisons. Partial rows retain measured signals and have a null `score`.
The `blocked_ai_bots` and `unavailable` fields are arrays in JSONL and JSON strings in Parquet.
An empty crawler list means the check found no tracked blocks. A null crawler list means the check was unavailable.

[View the benchmark](https://eurocompliancestudio.com/ucp-leaderboard) · [Read the snapshot as JSON](https://api.eurocompliancestudio.com/v1/ucp-leaderboard)

## Schema

| Column | Arrow type |
| --- | --- |
{schema}
"""
        tmp_card.write_text(card, encoding="utf-8")
        os.replace(tmp_parquet, parquet)
        os.replace(tmp_jsonl, jsonl_path)
        os.replace(tmp_card, card_path)
    except Exception:
        for tmp in (tmp_parquet, tmp_jsonl, tmp_card):
            tmp.unlink(missing_ok=True)
        raise
    return {
        "dataset_slug": BENCHMARK_SLUG, "actor_slug": "global-ucp-a2a-benchmark", "kind": "benchmark",
        "rows": table.num_rows, "columns": table.num_columns, "parquet_bytes": parquet.stat().st_size,
        "measured_at_utc": measured, "complete_count": len(scores), "partial_count": len(rows) - len(scores),
        "partial": len(scores) != len(rows), "avg_score": average, "coverage": coverage, "status": "PASS",
    }


def _run_one_feed(feed: dict[str, Any], built_utc: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        mod = load_actor_module(feed["actor_slug"])
        rows = mod.collect_records(feed["cfg"])
        if not rows:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            print(f"WARN {feed['dataset_slug']}: 0 rows returned ({elapsed_ms}ms)", file=sys.stderr)
            return {
                "dataset_slug": feed["dataset_slug"],
                "actor_slug": feed["actor_slug"],
                "kind": "live",
                "rows": 0,
                "status": "EMPTY",
                "elapsed_ms": elapsed_ms,
            }

        # Validate scalar NaN/Infinity across every row BEFORE creating or writing Parquet artifacts.
        serialized_rows = [json.dumps(r, ensure_ascii=False, allow_nan=False) for r in rows]

        df = normalize_for_parquet(rows)
        ds_dir = OUT_DIR / feed["dataset_slug"]
        data_dir = ds_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        pq_path = data_dir / "train-00000-of-00001.parquet"
        tmp_pq = data_dir / ".train-00000-of-00001.parquet.tmp"
        jsonl_path = ds_dir / "sample.jsonl"
        tmp_jsonl = ds_dir / ".sample.jsonl.tmp"
        card_path = ds_dir / "README.md"
        tmp_card = ds_dir / ".README.md.tmp"

        try:
            df.to_parquet(tmp_pq, index=False, engine="pyarrow", compression="snappy")
            # Read back via PyArrow BEFORE replacing any prior live dataset on disk
            table = pq.read_table(tmp_pq)
            if table.num_rows != len(rows):
                raise ValueError(f"Parquet row mismatch: {table.num_rows} != {len(rows)}")
            schema_fields = [(f.name, str(f.type)) for f in table.schema]

            tmp_jsonl.write_text("\n".join(serialized_rows) + "\n", encoding="utf-8")
            tmp_card.write_text(render_dataset_card(feed, table.num_rows, schema_fields, built_utc), encoding="utf-8")
            os.replace(tmp_pq, pq_path)
            os.replace(tmp_jsonl, jsonl_path)
            os.replace(tmp_card, card_path)
        except Exception:
            for tmp in (tmp_pq, tmp_jsonl, tmp_card):
                tmp.unlink(missing_ok=True)
            raise
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        info = {
            "dataset_slug": feed["dataset_slug"],
            "actor_slug": feed["actor_slug"],
            "kind": "live",
            "rows": table.num_rows,
            "columns": len(schema_fields),
            "parquet_bytes": pq_path.stat().st_size,
            "elapsed_ms": elapsed_ms,
            "status": "PASS",
        }
        print(f"PASS {feed['dataset_slug']}: {table.num_rows} rows, {len(schema_fields)} cols, {pq_path.stat().st_size} B ({elapsed_ms}ms)")
        return info
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        print(f"WARN {feed['dataset_slug']}: feed build exception ({exc}) ({elapsed_ms}ms)", file=sys.stderr)
        return {
            "dataset_slug": feed["dataset_slug"],
            "actor_slug": feed["actor_slug"],
            "kind": "live",
            "rows": 0,
            "status": "ERROR",
            "error": str(exc)[:180],
            "elapsed_ms": elapsed_ms,
        }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build daily Hugging Face Parquet sample datasets.")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow partial feed failures while still requiring --min-live-feeds live feeds to succeed.",
    )
    parser.add_argument(
        "--min-live-feeds",
        type=int,
        default=DEFAULT_MIN_LIVE_FEEDS,
        help=f"Minimum live network feeds that must pass under --allow-partial (default: {DEFAULT_MIN_LIVE_FEEDS}).",
    )
    args = parser.parse_args(argv)
    if args.min_live_feeds < 0:
        parser.error("--min-live-feeds must be >= 0")
    return args


def _run_live_feeds(built_utc: str) -> tuple[list[dict[str, Any]], bool]:
    import threading
    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

    if not FEEDS:
        return [], False
    pool_size = max(1, min(LIVE_FEED_MAX_WORKERS, len(FEEDS)))
    started_lock = threading.Lock()
    started_at: dict[int, float] = {}
    results_by_idx: dict[int, dict[str, Any]] = {}
    timed_out = False

    def _timed_run(idx: int, feed: dict[str, Any]) -> dict[str, Any]:
        with started_lock:
            started_at[idx] = time.monotonic()
        return _run_one_feed(feed, built_utc)

    def _timeout_receipt(feed: dict[str, Any], elapsed_ms: float) -> dict[str, Any]:
        slug = feed["dataset_slug"]
        print(
            f"WARN {slug}: feed timed out after {FEED_TIMEOUT_SECONDS}s ({elapsed_ms}ms)",
            file=sys.stderr,
        )
        return {
            "dataset_slug": slug,
            "actor_slug": feed["actor_slug"],
            "kind": "live",
            "rows": 0,
            "status": "TIMEOUT",
            "error": f"Feed timed out after {FEED_TIMEOUT_SECONDS}s",
            "elapsed_ms": elapsed_ms,
        }

    pool = ThreadPoolExecutor(max_workers=pool_size)
    try:
        submitted_at = time.monotonic()
        overall_deadline = submitted_at + float(FEED_TIMEOUT_SECONDS) * max(1, len(FEEDS))
        future_meta: dict[Future[dict[str, Any]], tuple[int, dict[str, Any]]] = {}
        pending: set[Future[dict[str, Any]]] = set()
        timed_out_futures: set[Future[dict[str, Any]]] = set()

        for idx, feed in enumerate(FEEDS):
            fut = pool.submit(_timed_run, idx, feed)
            future_meta[fut] = (idx, feed)
            pending.add(fut)

        while pending:
            now = time.monotonic()
            for fut in [f for f in pending if f.done()]:
                idx, feed = future_meta[fut]
                pending.discard(fut)
                try:
                    results_by_idx[idx] = fut.result()
                except Exception as exc:
                    results_by_idx[idx] = {
                        "dataset_slug": feed["dataset_slug"],
                        "actor_slug": feed["actor_slug"],
                        "kind": "live",
                        "rows": 0,
                        "status": "ERROR",
                        "error": str(exc)[:180],
                        "elapsed_ms": round((now - submitted_at) * 1000.0, 1),
                    }

            if not pending:
                break

            now = time.monotonic()
            with started_lock:
                started_snapshot = dict(started_at)

            started_pending: list[tuple[Future[dict[str, Any]], int, dict[str, Any], float]] = []
            unstarted_pending: list[tuple[Future[dict[str, Any]], int, dict[str, Any]]] = []
            for fut in list(pending):
                if fut.done():
                    continue
                idx, feed = future_meta[fut]
                t_start = started_snapshot.get(idx)
                if t_start is None:
                    unstarted_pending.append((fut, idx, feed))
                elif now - t_start >= FEED_TIMEOUT_SECONDS:
                    timed_out = True
                    fut.cancel()
                    pending.discard(fut)
                    timed_out_futures.add(fut)
                    elapsed_ms = round((now - t_start) * 1000.0, 1)
                    results_by_idx[idx] = _timeout_receipt(feed, elapsed_ms)
                else:
                    started_pending.append((fut, idx, feed, t_start))

            live_stuck = {f for f in timed_out_futures if not f.done()}
            timed_out_futures = live_stuck
            all_workers_blocked = len(live_stuck) >= pool_size
            if unstarted_pending and (all_workers_blocked or now >= overall_deadline):
                remaining_unstarted: list[tuple[Future[dict[str, Any]], int, dict[str, Any]]] = []
                for fut, idx, feed in unstarted_pending:
                    if fut.done():
                        continue
                    if fut.cancel() or now >= overall_deadline:
                        timed_out = True
                        pending.discard(fut)
                        if not fut.done():
                            timed_out_futures.add(fut)
                        elapsed_ms = round((now - submitted_at) * 1000.0, 1)
                        results_by_idx[idx] = _timeout_receipt(feed, elapsed_ms)
                    else:
                        remaining_unstarted.append((fut, idx, feed))
                unstarted_pending = remaining_unstarted

            if not pending:
                break
            if any(f.done() for f in pending):
                continue

            remaining_deadlines = [
                max(0.0, FEED_TIMEOUT_SECONDS - (now - t_start))
                for _, _, _, t_start in started_pending
            ]
            overall_remaining = max(0.0, overall_deadline - now)
            if remaining_deadlines:
                wait_timeout = min(min(remaining_deadlines), overall_remaining)
            else:
                wait_timeout = min(float(FEED_TIMEOUT_SECONDS), overall_remaining)

            if unstarted_pending and len(started_pending) + len(live_stuck) < pool_size:
                wait_timeout = min(wait_timeout, 0.01)

            watch: set[Future[dict[str, Any]]] = pending | live_stuck
            wait(watch, timeout=max(0.001, wait_timeout), return_when=FIRST_COMPLETED)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    live_receipt = [results_by_idx[idx] for idx in range(len(FEEDS))]
    return live_receipt, timed_out


def main(argv: list[str] | None = None, *, _exit_on_timeout: bool = False) -> None:
    args = _parse_args(argv)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    built_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    live_receipt, timed_out = _run_live_feeds(built_utc)

    # A failed snapshot must appear in the manifest even with --allow-partial.
    t0 = time.perf_counter()
    try:
        benchmark_info = build_benchmark(ROOT / "data" / "ucp_geo_benchmark_top100.json", OUT_DIR / BENCHMARK_SLUG)
        print(f"PASS {BENCHMARK_SLUG}: {benchmark_info['rows']} brands, {benchmark_info['complete_count']} complete")
    except Exception as exc:
        benchmark_info = {
            "dataset_slug": BENCHMARK_SLUG,
            "actor_slug": "global-ucp-a2a-benchmark",
            "kind": "benchmark",
            "rows": 0,
            "status": "ERROR",
            "error": str(exc)[:180],
        }
        print(f"WARN {BENCHMARK_SLUG}: {exc}", file=sys.stderr)
    benchmark_info["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

    receipt = [*live_receipt, benchmark_info]
    live_total = len(live_receipt)
    live_passed = sum(1 for r in live_receipt if r["status"] == "PASS")
    total_passed = live_passed + (1 if benchmark_info["status"] == "PASS" else 0)

    manifest_path = OUT_DIR / "manifest.json"
    manifest_payload = {
        "built_utc": built_utc,
        "live_passed": live_passed,
        "live_total": live_total,
        "benchmark_status": benchmark_info["status"],
        "feeds": receipt,
    }
    tmp_manifest = manifest_path.with_name(f".{manifest_path.name}.tmp")
    tmp_manifest.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)
    print(
        f"SUMMARY: live={live_passed}/{live_total}, benchmark={benchmark_info['status']}, "
        f"total={total_passed}/{len(receipt)} Parquet datasets built & verified -> {manifest_path}"
    )

    exit_code = 0
    if benchmark_info["status"] != "PASS":
        print(
            f"ERROR: Deterministic benchmark dataset failed ({benchmark_info.get('error', 'unknown error')}).",
            file=sys.stderr,
        )
        exit_code = 1
    elif not args.allow_partial:
        if total_passed < len(receipt):
            exit_code = 1
    elif live_total > 0 and live_passed < args.min_live_feeds:
        print(
            f"ERROR: Only {live_passed}/{live_total} live feeds passed (minimum required: {args.min_live_feeds}).",
            file=sys.stderr,
        )
        exit_code = 1
    elif total_passed == 0:
        exit_code = 1

    if _exit_on_timeout and timed_out:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)
    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main(_exit_on_timeout=True)
