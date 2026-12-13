#!/usr/bin/env python3
"""Build live Hugging Face Hub-ready Parquet + JSONL sample datasets & Dataset Cards.

Monetization Architecture (Hugging Face DaaS -> Apify Store & RapidAPI Hub):
  1. Publishes crisp, real daily sample Parquet feeds (`data/train-00000-of-00001.parquet`)
     that immediately activate Hugging Face's native SQL Dataset Viewer for organic ML/quant discovery.
  2. Never leaks full commercial history publicly — routes buyers to Apify Store (Pay-Per-Event) and RapidAPI Hub commercial API plans.
"""
from __future__ import annotations

import importlib.util
import json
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
    assert spec and spec.loader, f"Failed to load {src}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def normalize_for_parquet(rows: list[dict[str, Any]]) -> pd.DataFrame:
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        flat: dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, (dict, list)):
                flat[k] = json.dumps(v, ensure_ascii=False)
            else:
                flat[k] = v
        cleaned.append(flat)
    return pd.DataFrame(cleaned)


def render_dataset_card(feed: dict[str, Any], row_count: int, schema_fields: list[tuple[str, str]], built_utc: str) -> str:
    tags_yaml = "\n".join(f"  - {t}" for t in feed["tags"])
    schema_rows = "\n".join(f"| `{name}` | `{dtype}` |" for name, dtype in schema_fields)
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

ds = load_dataset("ijgc1020/{feed['dataset_slug']}", split="train")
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
"""


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    built_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt: list[dict[str, Any]] = []

    for feed in FEEDS:
        t0 = time.perf_counter()
        try:
            mod = load_actor_module(feed["actor_slug"])
            rows = mod.collect_records(feed["cfg"])
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            print(f"WARN {feed['dataset_slug']}: upstream exception ({exc}) ({elapsed_ms}ms)", file=sys.stderr)
            receipt.append({"dataset_slug": feed["dataset_slug"], "rows": 0, "status": "ERROR", "error": str(exc)[:180], "elapsed_ms": elapsed_ms})
            continue
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if not rows:
            print(f"WARN {feed['dataset_slug']}: 0 rows returned ({elapsed_ms}ms)", file=sys.stderr)
            receipt.append({"dataset_slug": feed["dataset_slug"], "rows": 0, "status": "EMPTY", "elapsed_ms": elapsed_ms})
            continue

        ds_dir = OUT_DIR / feed["dataset_slug"]
        data_dir = ds_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        df = normalize_for_parquet(rows)
        pq_path = data_dir / "train-00000-of-00001.parquet"
        jsonl_path = ds_dir / "sample.jsonl"
        card_path = ds_dir / "README.md"

        df.to_parquet(pq_path, index=False, engine="pyarrow", compression="snappy")
        with jsonl_path.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

        # Read back via PyArrow to prove non-corrupt Parquet schema & row count
        table = pq.read_table(pq_path)
        assert table.num_rows == len(rows), f"Parquet row mismatch: {table.num_rows} != {len(rows)}"
        schema_fields = [(f.name, str(f.type)) for f in table.schema]

        card_path.write_text(render_dataset_card(feed, table.num_rows, schema_fields, built_utc), encoding="utf-8")
        info = {
            "dataset_slug": feed["dataset_slug"],
            "actor_slug": feed["actor_slug"],
            "rows": table.num_rows,
            "columns": len(schema_fields),
            "parquet_bytes": pq_path.stat().st_size,
            "elapsed_ms": elapsed_ms,
            "status": "PASS",
        }
        receipt.append(info)
        print(f"PASS {feed['dataset_slug']}: {table.num_rows} rows, {len(schema_fields)} cols, {pq_path.stat().st_size} B ({elapsed_ms}ms)")

    # 10th Dataset: Global Top-100 Google UCP, A2A & /llms.txt Benchmark (from data/ucp_geo_benchmark_top100.json)
    ucp_json = ROOT / "data" / "ucp_geo_benchmark_top100.json"
    if ucp_json.exists():
        t0 = time.perf_counter()
        try:
            payload = json.loads(ucp_json.read_text(encoding="utf-8"))
            rows = payload.get("rows") or payload.get("brands") or []
            if rows:
                slug = "ultrathink-global-ucp-a2a-benchmark-2026"
                ds_dir = OUT_DIR / slug
                data_dir = ds_dir / "data"
                data_dir.mkdir(parents=True, exist_ok=True)
                df = normalize_for_parquet(rows)
                pq_path = data_dir / "train-00000-of-00001.parquet"
                jsonl_path = ds_dir / "sample.jsonl"
                card_path = ds_dir / "README.md"
                df.to_parquet(pq_path, index=False, engine="pyarrow", compression="snappy")
                with jsonl_path.open("w", encoding="utf-8") as fh:
                    for r in rows:
                        fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                table = pq.read_table(pq_path)
                schema_fields = [(f.name, str(f.type)) for f in table.schema]
                s = payload.get("meta") or payload.get("summary") or {}
                total_brands = s.get("brands_audited", s.get("total_brands", len(rows)))
                measured_utc = s.get("measured_at_utc") or payload.get("generated_utc") or built_utc
                ucp_count = s.get("ucp_adopted_count", s.get("ucp_live", sum(1 for r in rows if r.get("has_ucp"))))
                ucp_pct = s.get("ucp_adopted_pct", s.get("ucp_adoption_pct", round(ucp_count * 100.0 / max(1, total_brands), 1)))
                llms_count = s.get("llms_txt_count", s.get("llms_txt_live", sum(1 for r in rows if r.get("has_llms_txt"))))
                llms_pct = s.get("llms_txt_pct", round(llms_count * 100.0 / max(1, total_brands), 1))
                a2a_count = s.get("a2a_agent_card_count", s.get("a2a_live", sum(1 for r in rows if r.get("has_a2a"))))
                a2a_pct = s.get("a2a_agent_card_pct", s.get("a2a_pct", round(a2a_count * 100.0 / max(1, total_brands), 1)))
                blocking_count = s.get("blocking_ai_bots_count", s.get("blocking_ai_bots", sum(1 for r in rows if r.get("blocked_ai_bots"))))
                blocking_pct = s.get("blocking_ai_bots_pct", s.get("blocking_ai_pct", round(blocking_count * 100.0 / max(1, total_brands), 1)))
                avg_score = s.get("avg_score", s.get("mean_score", round(sum(float(r.get("score", 0)) for r in rows) / max(1, len(rows)), 1)))
                schema_rows = "\n".join(f"| `{name}` | `{dtype}` |" for name, dtype in schema_fields)
                card = f"""---
license: cc-by-4.0
pretty_name: "2026 Global Google UCP (/.well-known/ucp), A2A & /llms.txt Top-100 Brands Benchmark"
task_categories:
  - tabular-classification
  - text-classification
tags:
  - google-ucp
  - agentic-commerce
  - a2a
  - llms-txt
  - ecommerce
  - seo
  - geo
  - tabular
size_categories:
  - n<1K
configs:
  - config_name: default
    data_files:
      - split: train
        path: "data/*.parquet"
---

# 2026 Global Google UCP (`/.well-known/ucp`), Google A2A & `/llms.txt` Top-100 Brands Benchmark

Live-measured dataset of **{total_brands} iconic global ecommerce, retail, EU, fintech, SaaS, and AI brands** audited by **Ultrathink Labs — [EuroCompliance Studio](https://eurocompliancestudio.com/ucp-leaderboard)**.

- **Measured UTC:** `{measured_utc}`
- **Google UCP (`/.well-known/ucp`) Live:** **{ucp_pct}%** ({ucp_count}/{total_brands}) — including **PayPal**, **Chewy**, **IKEA**, and Shopify Plus DTC leaders
- **`/llms.txt` Live:** **{llms_pct}%** ({llms_count}/{total_brands})
- **Google A2A Agent Card (`/.well-known/agent-card.json`) Live:** **{a2a_pct}%** ({a2a_count}/{total_brands})
- **Actively Blocking AI Crawlers in `robots.txt`:** **{blocking_pct}%** ({blocking_count}/{total_brands})
- **Global Mean Readiness Score:** **{avg_score} / 100**

## Live Interactive Tools & Open APIs (Zero Server Storage)

- **Interactive Top-100 Leaderboard & CSV:** https://eurocompliancestudio.com/ucp-leaderboard
- **Head-to-Head Brand Battle Cards:** https://eurocompliancestudio.com/compare/allbirds-vs-amazon · https://eurocompliancestudio.com/compare/paypal-vs-stripe · https://eurocompliancestudio.com/compare/chewy-vs-amazon
- **Live JSON API:** `GET https://api.eurocompliancestudio.com/v1/ucp-leaderboard` · `GET https://api.eurocompliancestudio.com/v1/ucp-audit?url=https://allbirds.com`
- **Remote MCP Server (36 Read-Only Tools):** `POST https://api.eurocompliancestudio.com/mcp`

## Schema ({len(schema_fields)} Columns)

| Column | Arrow Type |
| :--- | :--- |
{schema_rows}
"""
                card_path.write_text(card, encoding="utf-8")
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                receipt.append({
                    "dataset_slug": slug,
                    "actor_slug": "global-ucp-a2a-benchmark",
                    "rows": table.num_rows,
                    "columns": len(schema_fields),
                    "parquet_bytes": pq_path.stat().st_size,
                    "elapsed_ms": elapsed_ms,
                    "status": "PASS",
                })
                print(f"PASS {slug}: {table.num_rows} rows, {len(schema_fields)} cols, {pq_path.stat().st_size} B ({elapsed_ms}ms)")
        except Exception as exc:
            print(f"WARN ultrathink-global-ucp-a2a-benchmark-2026: {exc}", file=sys.stderr)

    manifest_path = OUT_DIR / "manifest.json"
    manifest_path.write_text(json.dumps({"built_utc": built_utc, "feeds": receipt}, indent=2), encoding="utf-8")
    passed = sum(1 for r in receipt if r["status"] == "PASS")
    print(f"SUMMARY: {passed}/{len(receipt)} live Parquet datasets built & verified -> {manifest_path}")
    if "--allow-partial" not in sys.argv and passed < len(receipt):
        sys.exit(1)
    if passed == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
