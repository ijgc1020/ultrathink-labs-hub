# Ultrathink Labs

[![Checked by What Agents Buy (Grade A)](https://whatagentsbuy.com/badge/api.eurocompliancestudio.com.svg)](https://whatagentsbuy.com/s/api.eurocompliancestudio.com?utm_source=badge) [![Glama MCP server](https://glama.ai/mcp/servers/ijgc1020/ultrathink-decision-desk/badges/score.svg)](https://glama.ai/mcp/servers/ijgc1020/ultrathink-decision-desk) [![Glama MCP connector](https://img.shields.io/badge/Glama-MCP_Connector-5B4FE9)](https://glama.ai/mcp/connectors/io.github.ijgc1020/ultrathink-api-gateway) [![TensorBlock MCP Index](https://img.shields.io/badge/TensorBlock-MCP_Index-111827)](https://www.tensorblock.co/mcp/servers/github-ijgc1020-ultrathink-api-gateway-bbe0a5d1) [![npm version](https://img.shields.io/npm/v/ultrathink-decision-desk.svg)](https://www.npmjs.com/package/ultrathink-decision-desk)

[EuroCompliance Studio](https://eurocompliancestudio.com/) brings document checks, store diagnostics and public data together. Start with an example in the browser. For a repeatable check, use the matching gateway request or workflow.

## Choose a task

| I need to | Start in the browser | Automate with |
| --- | --- | --- |
| Read SEC transactions | [Free preview and CSV](https://eurocompliancestudio.com/benchmarks?format=html) | [NVDA filing sample](https://api.eurocompliancestudio.com/v1/demo/equity-dd?ticker=NVDA&limit=5) |
| Read an electronic invoice | [XRechnung viewer](https://eurocompliancestudio.com/xrechnung-viewer) · [Factur-X](https://eurocompliancestudio.com/factur-x-validateur) | `POST /v1/compliance-validate?mode=einvoice` |
| Review a plot file | [CSV and KML converter](https://eurocompliancestudio.com/eudr-csv-kml-converter) | `POST /v1/compliance-validate?mode=eudr` |
| Inspect commerce discovery files | [UCP validator](https://eurocompliancestudio.com/ucp-validator) · [llms.txt](https://eurocompliancestudio.com/llms-txt-generator) | `GET /v1/ucp-audit` |
| Compare two stores | [Store comparison](https://eurocompliancestudio.com/compare) · [Benchmark](https://eurocompliancestudio.com/ucp-leaderboard) | [n8n comparison](n8n_templates/google_ucp_agentic_commerce_monitor_n8n.json) |
| Check product data | [Shopify HS codes](https://eurocompliancestudio.com/shopify-hts-csv-sanitizer) | [Catalog review workflow](n8n_templates/shopify_competitor_price_tracker_n8n.json) |
| Prepare an accessibility draft | [Statement editor](https://eurocompliancestudio.com/bfsg-statement-generator) | `GET /v1/bfsg-statement` |
| Track procurement notices | [Tender Actor](https://apify.com/link?actor=ultrathink-labs/eu-ted-procurement-tenders) | [Tender workflow](n8n_templates/eu_ted_tenders_procurement_radar_n8n.json) |

Studio is available in [English](https://eurocompliancestudio.com/), [Deutsch](https://eurocompliancestudio.com/de), [Français](https://eurocompliancestudio.com/fr) and [Español](https://eurocompliancestudio.com/es). Review findings and drafts before using them in a filing, public statement or commercial decision. A score reflects the checks performed and the data available at the time.

## Try the gateway

The following request retrieves a stored benchmark. Inspect the metadata and timestamps before comparing those rows to a new audit.

```sh
curl --fail --silent --show-error 'https://api.eurocompliancestudio.com/v1/ucp-leaderboard'
```

The benchmark returns its rows in `data[0].rows`. The SEC preview returns a single record with `insider_trades`. Check the HTTP status, item-level errors and partial coverage before interpreting a result. A single filing can contain several transactions.

- Use the [live OpenAPI schema](https://api.eurocompliancestudio.com/openapi.json) for current paths, parameters and response types. The repository keeps `openapi.json` as a compatibility snapshot for existing imports.
- Import the [Postman collection](postman_collection.json) into a private workspace. Start with one free sample. Review inputs and send only public or synthetic data. The unsigned x402 examples request a price and expect HTTP 402. Leave credentials and payment helpers off those requests.
- Use `X-API-Key` for a direct key when required. A successful HTTP response from `/v1/auth-check` still requires `valid` to be true for entitlement. Batch validation requires entitlement.
- [RapidAPI](https://rapidapi.com/IanG-0DoZ8MW2-/api/ultrathink-edge-data-seo-geo-api/pricing) uses its own proxy and credentials. Keep those separate from direct gateway keys.

## Read benchmark coverage

Use `data[0].measured_at_utc` for the observation date. This is a curated sample of 100 brands and includes EuroCompliance Studio. Each percentage counts detections in that full sample. `coverage` gives the number of recorded observations for each check. Absence of a detection cannot establish that a brand lacks the feature.

When `partial` is true, use `data[0].rows` to see which brands have unavailable checks. Only complete rows receive a score and contribute to the mean. A null score or signal means the check was unavailable. The December 15 correction preserved the original collection time and removed the fallback scores for five unavailable brands. Historical responses cannot be reclassified beyond the flags recorded at collection time.

## Build an n8n workflow

On self-hosted n8n, install [n8n-nodes-ultrathink-data@2.2.2](https://www.npmjs.com/package/n8n-nodes-ultrathink-data). Pick **Ultrathink Public Data** and run **Get the UCP Benchmark** with a manual trigger. This reads the saved benchmark without a key. Check its observation date before using the rows. [Import the inactive example](https://github.com/ijgc1020/n8n-nodes-ultrathink-data/blob/v2.2.2/examples/public-benchmark.json).

For a custom gateway or a saved API key, use **Ultrathink Data Intelligence**. The [workflow examples](n8n_templates) below use built-in HTTP and Code nodes and can be imported separately.

1. Import a workflow and leave it inactive. Inspect its trigger, timezone and sample inputs. For a local dry run, pin sample data at the input to the Code node and execute only that node.
2. For the storefront, website, tender and other templates that request Header Auth, select a saved **Header Auth** credential on the Apify step. Use the `Authorization` header and a bearer token in n8n's credential manager. Keep credentials out of URLs and exported files.
3. Review the Actor's current pricing before running it. Inspect both delivery branches. Replace or disconnect the alert and archive webhooks before enabling a schedule. Only send fields that belong at the destination.

The storefront workflow treats sitemap listings as incomplete inventory records. A missing price or unknown availability does not trigger a stock alert. The website workflow separates failed checks from low scores. The comparison workflow requires two scored results before it formats a summary.

## Connect an MCP client

Use this entry with clients that accept a Streamable HTTP server URL. Review the requested tool inputs before connecting sensitive data.

```json
{
  "mcpServers": {
    "ultrathink-edge": {
      "url": "https://api.eurocompliancestudio.com/mcp"
    }
  }
}
```

For local CLI lookups or desktop clients that require stdio MCP transport, use the standalone [ultrathink-decision-desk](https://www.npmjs.com/package/ultrathink-decision-desk) package via `npx`:

```sh
npx -y ultrathink-decision-desk equity NVDA --free --json
npx -y ultrathink-decision-desk quote insider-trades NVDA --json
npx -y ultrathink-decision-desk compliance Mistral FR --free
```

```json
{
  "mcpServers": {
    "ultrathink-decision-desk": {
      "command": "npx",
      "args": ["-y", "ultrathink-decision-desk", "mcp", "--free"]
    }
  }
}
```

[MCP Server Card (SEP-1649)](https://api.eurocompliancestudio.com/.well-known/mcp/server-card.json) · [Service discovery](https://eurocompliancestudio.com/.well-known/mcp.json) · [Agent card](https://eurocompliancestudio.com/.well-known/agent-card.json) · [Glama MCP connector](https://glama.ai/mcp/connectors/io.github.ijgc1020/ultrathink-api-gateway) · [Glama MCP server](https://glama.ai/mcp/servers/ijgc1020/ultrathink-decision-desk) · [TensorBlock MCP Index](https://www.tensorblock.co/mcp/servers/github-ijgc1020-ultrathink-api-gateway-bbe0a5d1) · [GitHub Action](https://github.com/ijgc1020/ultrathink-api-gateway)

## More ways to work

- **Apify** — Browse the [Ultrathink Labs Store](https://apify.com/ultrathink-labs) for current availability and pricing. Examples include [store catalogs](https://apify.com/link?actor=ultrathink-labs/shopify-store-catalog-intel), [document checks](https://apify.com/link?actor=ultrathink-labs/eu-einvoice-eudr-compliance-pro), [public roles](https://apify.com/link?actor=ultrathink-labs/ats-direct-jobs-api) and [app reviews](https://apify.com/link?actor=ultrathink-labs/appstore-reviews-intelligence). Some links are affiliate links.
- **Shopify** — [GEO & Recall Shield](https://app.eurocompliancestudio.com/) runs in a connected merchant account.
- **Data exports** — The [Parquet pipeline](multi_marketplace/hf_daas_pipeline/README.md) describes the available sample datasets and refresh process. Check each dataset's timestamp and license.
- **Browser extension** — GEO & llms.txt SEO Auditor checks the active page and can generate a draft from on-page links. Review any exported material before sharing it.

## Verify the examples

Run `node --test test/integrations.test.cjs` with Node.js 20 or later, plus `python -m unittest discover -s tests -v` and `python -m unittest discover -s test -p "test_benchmark.py" -v` with Python 3.12+. The offline suites check the Postman examples against the snapshot, verify workflow connections and template guardrails with fixtures, exercise the mirrored Apify actors offline and validate the UCP/GEO benchmark logic.

To compare the snapshot with the [live schema](https://api.eurocompliancestudio.com/openapi.json), run `node scripts/check-openapi.mjs`. It reads only the public schema. To refresh the local copy, run `node scripts/check-openapi.mjs --write`, review the changes and retest the examples.
