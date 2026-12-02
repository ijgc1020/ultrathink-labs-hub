# Hugging Face Parquet Dataset-as-a-Service (DaaS) Pipeline

Automated daily builder that converts 5 live Ultrathink Labs pure-HTTP intelligence feeds into **Hugging Face Hub-native Apache Parquet** repositories (`data/train-00000-of-00001.parquet`) with YAML Dataset Cards (`README.md`) ready for instant SQL Dataset Viewer indexing.

## Monetization Strategy (Sample-Public + Gated-Full)
1. **Never publish full commercial history publicly.** Push only rolling daily evaluation samples (`CC-BY-NC-4.0`) to public Hugging Face repositories to rank in ML/quant search and Hugging Face Dataset Viewer.
2. **Route commercial buyers to Apify Store & RapidAPI Hub** (or direct Stripe Billing), granting access to full commercial API tiers and automated daily pipelines.

## Run Locally
```bash
python3 multi_marketplace/hf_daas_pipeline/build_daily_feeds.py
```

## Automate Daily Push (Zero-Cost GitHub Actions)
Run `build_daily_feeds.py` on a daily GitHub Actions cron and upload each generated folder under `datasets/<slug>/` via `huggingface-cli upload ultrathink-labs/<slug> ... --repo-type dataset`.
