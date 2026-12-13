# Ultrathink Labs

[EuroCompliance Studio](https://eurocompliancestudio.com/) brings document checks, store diagnostics and public data together. Start with an example in the browser. For a repeatable check, use the matching gateway request or workflow.

## Choose a task

| I need to | Start in the browser | Automate with |
| --- | --- | --- |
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

The response groups records in `data`. Here the first record contains `rows`. Other endpoints return one record for each result. Check the HTTP status, then review any item-level `error` before using the data. An empty list means no records were returned.

- [Postman collection](postman_collection.json) includes one request per path in the [repository schema](openapi.json). Import it into a private workspace. Choose a single request, review the sample body and send only public or synthetic inputs.
- [Deployed schema](https://api.eurocompliancestudio.com/openapi.json) describes the gateway. Use `X-API-Key` for a direct key when required. A successful HTTP response from `/v1/auth-check` still requires `valid` to be true for entitlement. Batch validation requires entitlement.
- [RapidAPI](https://rapidapi.com/IanG-0DoZ8MW2-/api/ultrathink-edge-data-seo-geo-api/pricing) uses its own proxy and credentials. Keep those separate from direct gateway keys.

## Build an n8n workflow

The [community node](https://github.com/ijgc1020/n8n-nodes-ultrathink-data) exposes gateway requests through the node editor. The [workflow examples](n8n_templates) use built-in HTTP and Code nodes. They can be imported separately.

1. Import a workflow and leave it inactive. Inspect its trigger, timezone and sample inputs. For a local dry run, pin sample data at the input to the Code node and execute only that node.
2. For the storefront, website, tender and other templates that request Header Auth, select a saved **Header Auth** credential on the Apify step. Use the `Authorization` header and a bearer token in n8n's credential manager. Keep credentials out of URLs and exported files.
3. Review the Actor's current pricing before running it. Inspect both delivery branches. Replace or disconnect the alert and archive webhooks before enabling a schedule. Only send fields that belong at the destination.

The storefront workflow treats sitemap listings as incomplete inventory records. A missing price or unknown availability does not trigger a stock alert. The website workflow separates failed checks from low scores. The comparison workflow requires two scored results before it formats a summary.

## Connect an MCP client

Use this entry with clients that accept an HTTP server URL. Review the requested tool inputs before connecting sensitive data.

```json
{
  "mcpServers": {
    "ultrathink-edge": {
      "url": "https://api.eurocompliancestudio.com/mcp"
    }
  }
}
```

[Service discovery](https://eurocompliancestudio.com/.well-known/mcp.json) · [Agent card](https://eurocompliancestudio.com/.well-known/agent-card.json) · [GitHub Action](https://github.com/ijgc1020/ultrathink-api-gateway)

## More ways to work

- **Apify** — Browse the [Ultrathink Labs Store](https://apify.com/ultrathink-labs) for current availability and pricing. Examples include [store catalogs](https://apify.com/link?actor=ultrathink-labs/shopify-store-catalog-intel), [document checks](https://apify.com/link?actor=ultrathink-labs/eu-einvoice-eudr-compliance-pro), [public roles](https://apify.com/link?actor=ultrathink-labs/ats-direct-jobs-api) and [app reviews](https://apify.com/link?actor=ultrathink-labs/appstore-reviews-intelligence). Some links are affiliate links.
- **Shopify** — [GEO & Recall Shield](https://app.eurocompliancestudio.com/) runs in a connected merchant account.
- **Data exports** — The [Parquet pipeline](multi_marketplace/hf_daas_pipeline/README.md) describes the available sample datasets and refresh process. Check each dataset's timestamp and license.
- **Browser extension** — GEO & llms.txt SEO Auditor checks the active page and can generate a draft from on-page links. Review any exported material before sharing it.

## Verify the examples

Run `node --test test/integrations.test.cjs` with Node.js 20 or later. The suite validates the collection against the local API schema, checks workflow connections and exercises the storefront, website and comparison logic with local fixtures. It sends no HTTP requests.
