# Hugging Face Sample Parquet Datasets Pipeline

Local and CI builder that converts **10 live Ultrathink Labs datasets** (9 pure-HTTP Actor sample feeds + the 2026 Top-100 Global Google UCP, A2A & `/llms.txt` Brand Benchmark) into **Hugging Face Hub-native Apache Parquet** sample dataset repositories (`data/train-00000-of-00001.parquet`) under `ijgc1020/<slug>` with YAML Dataset Cards (`README.md`) ready for instant SQL Dataset Viewer indexing.

## Published Datasets (`10` under `ijgc1020/<slug>`)
1. `ijgc1020/ultrathink-ats-direct-jobs-sample` — Direct Greenhouse, Lever & Ashby Open Jobs
2. `ijgc1020/ultrathink-biotech-phase3-catalysts-sample` — ClinicalTrials.gov Phase-3 Catalysts
3. `ijgc1020/ultrathink-kalshi-lip-incentives-sample` — Kalshi Zero-Maker-Fee LIP Incentives
4. `ijgc1020/ultrathink-morpho-defi-liquidations-sample` — Multi-Chain Morpho Blue Liquidation Radar
5. `ijgc1020/ultrathink-openfda-drug-recalls-sample` — openFDA Drug & Medical Recalls
6. `ijgc1020/ultrathink-taiwan-semi-revenue-sample` — Taiwan TWSE Semiconductor Monthly Revenue
7. `ijgc1020/ultrathink-eu-ted-tenders-sample` — EU TED v3 Public Procurement Software Tenders
8. `ijgc1020/ultrathink-eu-kyb-bodacc-sample` — France BODACC Corporate Court Events (SIREN)
9. `ijgc1020/ultrathink-eu-ctis-recalls-sample` — EMA EU CTIS Oncology Clinical Trials
10. `ijgc1020/ultrathink-global-ucp-a2a-benchmark-2026` — 2026 Global Top-100 Google UCP, A2A & `/llms.txt` Brands Benchmark

## Monetization Strategy (Sample-Public + Gated-Full)
1. **Never publish full commercial history publicly.** Push only rolling daily evaluation samples (`CC-BY-NC-4.0`) and the open Top-100 UCP/A2A benchmark (`CC-BY-4.0`) to public Hugging Face repositories to rank in ML/quant search and Hugging Face Dataset Viewer.
2. **Route commercial buyers to Apify Store (`29` live public Actors), RapidAPI Hub, and EuroCompliance Studio** (`https://eurocompliancestudio.com`, `50` Edge API endpoints, `41` Remote MCP tools, `6` pay-per-call x402 Base/Solana USDC & Tempo MPP endpoints), granting access to full commercial API tiers and automated daily pipelines.

## Run Locally
```bash
python3 multi_marketplace/hf_daas_pipeline/build_daily_feeds.py
```

## Optional Hub Upload Workflow
`.github/workflows/daily-hf-parquet-sync.yml` runs `build_daily_feeds.py --allow-partial` and uploads each generated sample folder under `multi_marketplace/hf_daas_pipeline/datasets/<slug>/` to `ijgc1020/<slug>` (`--repo-type dataset`) when a valid Hugging Face write token is configured.
