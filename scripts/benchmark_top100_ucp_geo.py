#!/usr/bin/env python3
"""Live Top-100 Global Brand Benchmark: Google UCP (/.well-known/ucp), Google A2A, /llms.txt & AI Bot Crawl Rules."""
import concurrent.futures
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BRANDS = [
    # Shopify Plus / DTC Ecommerce (20)
    ("allbirds.com", "Allbirds", "DTC Ecommerce (Shopify)", "US"),
    ("brooklinen.com", "Brooklinen", "DTC Ecommerce (Shopify)", "US"),
    ("colourpop.com", "ColourPop", "DTC Ecommerce (Shopify)", "US"),
    ("glossier.com", "Glossier", "DTC Ecommerce (Shopify)", "US"),
    ("gymshark.com", "Gymshark", "DTC Ecommerce (Shopify)", "UK/Global"),
    ("bombas.com", "Bombas", "DTC Ecommerce (Shopify)", "US"),
    ("chubbiesshorts.com", "Chubbies", "DTC Ecommerce (Shopify)", "US"),
    ("mvmt.com", "MVMT", "DTC Ecommerce (Shopify)", "US"),
    ("ridge.com", "Ridge", "DTC Ecommerce (Shopify)", "US"),
    ("kyliecosmetics.com", "Kylie Cosmetics", "DTC Ecommerce (Shopify)", "US"),
    ("fashionnova.com", "Fashion Nova", "DTC Ecommerce (Shopify)", "US"),
    ("ruggable.com", "Ruggable", "DTC Ecommerce (Shopify)", "US"),
    ("hexclad.com", "HexClad", "DTC Ecommerce (Shopify)", "US"),
    ("vuoriclothing.com", "Vuori", "DTC Ecommerce (Shopify)", "US"),
    ("aloyoga.com", "Alo Yoga", "DTC Ecommerce (Shopify)", "US"),
    ("cotopaxi.com", "Cotopaxi", "DTC Ecommerce (Shopify)", "US"),
    ("awaytravel.com", "Away", "DTC Ecommerce (Shopify)", "US"),
    ("casper.com", "Casper", "DTC Ecommerce (Shopify)", "US"),
    ("warbyparker.com", "Warby Parker", "DTC Ecommerce", "US"),
    ("eurocompliancestudio.com", "EuroCompliance Studio", "Compliance & AI Tools", "EU/Global"),
    # Global Marketplaces & Mass Retail (20)
    ("amazon.com", "Amazon", "Global Marketplace", "US/Global"),
    ("ebay.com", "eBay", "Marketplace", "US/Global"),
    ("etsy.com", "Etsy", "Marketplace", "US/Global"),
    ("walmart.com", "Walmart", "US Retail", "US"),
    ("target.com", "Target", "US Retail", "US"),
    ("bestbuy.com", "Best Buy", "US Electronics", "US"),
    ("homedepot.com", "Home Depot", "US Retail", "US"),
    ("costco.com", "Costco", "US Retail", "US"),
    ("wayfair.com", "Wayfair", "Home Ecommerce", "US/EU"),
    ("chewy.com", "Chewy", "Pet Ecommerce", "US"),
    ("sephora.com", "Sephora", "Beauty Retail", "US/EU"),
    ("ulta.com", "Ulta Beauty", "Beauty Retail", "US"),
    ("nike.com", "Nike", "Global Retail", "US/Global"),
    ("adidas.com", "Adidas", "EU/Global Retail", "DE/Global"),
    ("lululemon.com", "Lululemon", "Global Retail", "CA/Global"),
    ("patagonia.com", "Patagonia", "Outdoor Retail", "US/Global"),
    ("rei.com", "REI", "Outdoor Retail", "US"),
    ("apple.com", "Apple", "Consumer Tech", "US/Global"),
    ("samsung.com", "Samsung", "Consumer Tech", "KR/Global"),
    ("sony.com", "Sony", "Consumer Tech", "JP/Global"),
    # EU / UK / DACH / FR Retail & Commerce (20)
    ("zalando.de", "Zalando", "EU Fashion Retail", "DE/EU"),
    ("otto.de", "OTTO", "DE Ecommerce", "DE"),
    ("decathlon.fr", "Decathlon", "FR/EU Retail", "FR/EU"),
    ("ikea.com", "IKEA", "EU/Global Retail", "EU/Global"),
    ("asos.com", "ASOS", "UK/EU Fashion", "UK/EU"),
    ("boohoo.com", "Boohoo", "UK Fashion", "UK"),
    ("hm.com", "H&M", "EU Fashion Retail", "SE/EU"),
    ("zara.com", "Zara", "EU Fashion Retail", "ES/EU"),
    ("uniqlo.com", "Uniqlo", "Global Apparel", "JP/Global"),
    ("mediamarkt.de", "MediaMarkt", "DE Electronics", "DE"),
    ("thomann.de", "Thomann", "DE Music Retail", "DE/EU"),
    ("bol.com", "Bol.com", "Benelux Marketplace", "NL/EU"),
    ("coolblue.nl", "Coolblue", "Benelux Electronics", "NL/EU"),
    ("fnac.com", "Fnac", "FR Retail", "FR"),
    ("cdiscount.com", "Cdiscount", "FR Marketplace", "FR"),
    ("elcorteingles.es", "El Corte Inglés", "ES Retail", "ES"),
    ("argos.co.uk", "Argos", "UK Retail", "UK"),
    ("johnlewis.com", "John Lewis", "UK Retail", "UK"),
    ("marksandspencer.com", "M&S", "UK Retail", "UK"),
    ("boots.com", "Boots", "UK Health/Beauty", "UK"),
    # AI Labs, Platforms & Dev Cloud (20)
    ("openai.com", "OpenAI", "AI Labs", "US/Global"),
    ("anthropic.com", "Anthropic", "AI Labs", "US/Global"),
    ("perplexity.ai", "Perplexity", "AI Search", "US/Global"),
    ("huggingface.co", "Hugging Face", "AI Platform", "US/EU"),
    ("mistral.ai", "Mistral AI", "EU AI Labs", "FR/EU"),
    ("cohere.com", "Cohere", "AI Labs", "CA/Global"),
    ("replicate.com", "Replicate", "AI Cloud", "US/Global"),
    ("cursor.com", "Cursor", "AI DevTools", "US/Global"),
    ("cloudflare.com", "Cloudflare", "Cloud / Edge", "US/Global"),
    ("vercel.com", "Vercel", "Developer Cloud", "US/Global"),
    ("supabase.com", "Supabase", "Developer Cloud", "US/Global"),
    ("github.com", "GitHub", "Developer Platform", "US/Global"),
    ("gitlab.com", "GitLab", "Developer Platform", "US/Global"),
    ("apify.com", "Apify", "AI & Web Data", "EU/Global"),
    ("n8n.io", "n8n", "EU Automation", "DE/Global"),
    ("datadoghq.com", "Datadog", "Cloud Observability", "US/Global"),
    ("sentry.io", "Sentry", "Developer Tools", "US/Global"),
    ("postman.com", "Postman", "API Platform", "US/Global"),
    ("netlify.com", "Netlify", "Developer Cloud", "US/Global"),
    ("render.com", "Render", "Developer Cloud", "US/Global"),
    # Ecommerce Platforms, Fintech & SaaS (20)
    ("shopify.com", "Shopify", "Ecommerce Platform", "CA/Global"),
    ("woocommerce.com", "WooCommerce", "Ecommerce Platform", "US/Global"),
    ("bigcommerce.com", "BigCommerce", "Ecommerce Platform", "US/Global"),
    ("wix.com", "Wix", "Website Platform", "IL/Global"),
    ("squarespace.com", "Squarespace", "Website Platform", "US/Global"),
    ("webflow.com", "Webflow", "Web Platform", "US/Global"),
    ("stripe.com", "Stripe", "Fintech / Commerce", "US/Global"),
    ("paypal.com", "PayPal", "Fintech / Payments", "US/Global"),
    ("adyen.com", "Adyen", "EU Fintech / Payments", "NL/Global"),
    ("klarna.com", "Klarna", "EU BNPL / Commerce", "SE/Global"),
    ("polar.sh", "Polar", "Developer Commerce", "SE/Global"),
    ("linear.app", "Linear", "B2B SaaS", "US/Global"),
    ("notion.so", "Notion", "B2B SaaS", "US/Global"),
    ("figma.com", "Figma", "Design SaaS", "US/Global"),
    ("canva.com", "Canva", "Design SaaS", "AU/Global"),
    ("hubspot.com", "HubSpot", "CRM / SaaS", "US/Global"),
    ("klaviyo.com", "Klaviyo", "Ecommerce Marketing", "US/Global"),
    ("airbnb.com", "Airbnb", "Travel Marketplace", "US/Global"),
    ("booking.com", "Booking.com", "EU Travel Marketplace", "NL/Global"),
    ("doordash.com", "DoorDash", "Delivery Commerce", "US"),
]

AI_BOTS = ["gptbot", "claudebot", "anthropic-ai", "perplexitybot", "oai-searchbot", "google-extended"]

def fetch_text(url, accept="*/*", timeout=6.5, retries=1):
    req = urllib.request.Request(url, headers={"User-Agent": "UltrathinkLabsBenchmark/3.2 (+https://eurocompliancestudio.com/ucp-leaderboard)", "Accept": accept})
    last = (0, "", "")
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ct = r.headers.get("Content-Type", "")
                return r.status, ct, r.read(120_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = (e.code, "", "")
            if e.code not in (429, 500, 502, 503, 504):
                return last
        except Exception:
            last = (0, "", "")
        if attempt < retries:
            time.sleep(0.35 * (attempt + 1))
    return last

def _is_transient_failure(status):
    return status == 0 or status == 429 or status >= 500

def parse_blocked_bots(robots_txt):
    blocked = set()
    cur_agents = []
    saw_rule = False
    for raw in robots_txt.splitlines():
        if not raw.strip():
            cur_agents = []
            saw_rule = False
            continue
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = [p.strip() for p in line.split(":", 1)]
        kl = k.lower()
        if kl == "user-agent":
            if saw_rule:
                cur_agents = []
                saw_rule = False
            cur_agents.append(v.lower())
        else:
            saw_rule = True
            if kl == "disallow" and v in ("/", "/*"):
                for ag in cur_agents:
                    if ag in AI_BOTS:
                        blocked.add(ag)
    return sorted(blocked)

def audit_brand(item):
    domain, brand, sector, region = item
    origin = f"https://{domain}"
    unavailable = []
    st_u, _, txt_u = fetch_text(f"{origin}/.well-known/ucp", accept="application/json")
    if _is_transient_failure(st_u):
        unavailable.append("ucp")
    has_ucp = False
    ucp_ver = ""
    if st_u == 200 and txt_u.strip().startswith("{"):
        try:
            doc = json.loads(txt_u)
            ucp_obj = doc.get("ucp") if isinstance(doc, dict) else None
            if isinstance(ucp_obj, dict) and ucp_obj.get("version") and (ucp_obj.get("services") or ucp_obj.get("capabilities")):
                has_ucp = True
                ucp_ver = str(ucp_obj["version"])
        except Exception:
            pass
    st_l, _, txt_l = fetch_text(f"{origin}/llms.txt")
    if _is_transient_failure(st_l):
        unavailable.append("llms.txt")
    has_llms = bool(st_l == 200 and len(txt_l.strip()) > 20 and not re.search(r"<html|<!doctype", txt_l[:220], re.I))
    st_r, _, txt_r = fetch_text(f"{origin}/robots.txt")
    if _is_transient_failure(st_r):
        unavailable.append("robots.txt")
    blocked = parse_blocked_bots(txt_r) if st_r == 200 else []
    st_a, _, txt_a = fetch_text(f"{origin}/.well-known/agent-card.json", accept="application/json")
    has_a2a = bool(st_a == 200 and txt_a.strip().startswith("{") and ("skills" in txt_a[:800] or "name" in txt_a[:800]))
    if not has_a2a:
        st_a2, _, txt_a2 = fetch_text(f"{origin}/.well-known/agent.json", accept="application/json")
        has_a2a = bool(st_a2 == 200 and txt_a2.strip().startswith("{") and ("skills" in txt_a2[:800] or "name" in txt_a2[:800]))
        if not has_a2a and (_is_transient_failure(st_a) or _is_transient_failure(st_a2)):
            unavailable.append("a2a")

    score = 25  # baseline HTTPS
    if has_ucp:
        score += 45
    if has_llms:
        score += 20
    if not blocked:
        score += 10
    else:
        score -= min(20, len(blocked) * 7)
    score = max(0, min(100, score))

    return {
        "domain": domain,
        "brand": brand,
        "sector": sector,
        "region": region,
        "score": score,
        "has_ucp": has_ucp,
        "ucp_version": ucp_ver,
        "has_llms_txt": has_llms,
        "has_a2a": has_a2a,
        "blocked_ai_bots": blocked,
        "partial": bool(unavailable),
        "unavailable": unavailable,
    }

def main():
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        rows = list(ex.map(audit_brand, BRANDS))

    n = len(rows)
    partial_cnt = sum(1 for r in rows if r["partial"])
    if partial_cnt > n * 0.25:
        raise RuntimeError(f"Aborting benchmark overwrite: {partial_cnt}/{n} brands had transient transport failures.")
    rows.sort(key=lambda r: (-r["score"], -int(r["has_ucp"]), -int(r["has_llms_txt"]), r["brand"].lower()))
    ucp_cnt = sum(1 for r in rows if r["has_ucp"])
    llms_cnt = sum(1 for r in rows if r["has_llms_txt"])
    a2a_cnt = sum(1 for r in rows if r["has_a2a"])
    blk_cnt = sum(1 for r in rows if r["blocked_ai_bots"])
    avg_sc = round(sum(r["score"] for r in rows) / n, 1)

    out = {
        "meta": {
            "measured_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "brands_audited": n,
            "ucp_adopted_count": ucp_cnt,
            "ucp_adopted_pct": round(ucp_cnt * 100.0 / n, 1),
            "llms_txt_count": llms_cnt,
            "llms_txt_pct": round(llms_cnt * 100.0 / n, 1),
            "a2a_agent_card_count": a2a_cnt,
            "a2a_agent_card_pct": round(a2a_cnt * 100.0 / n, 1),
            "blocking_ai_bots_count": blk_cnt,
            "blocking_ai_bots_pct": round(blk_cnt * 100.0 / n, 1),
            "avg_score": avg_sc,
        },
        "rows": rows,
    }
    out_path = Path(__file__).resolve().parent.parent / "data" / "ucp_geo_benchmark_top100.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(f"BENCHMARK TOP-100 DONE in {time.time() - t0:.1f}s -> {out_path}")
    print("META:", json.dumps(out["meta"]))
    print("UCP LIVE BRANDS:", [r["brand"] for r in rows if r["has_ucp"]])
    print("A2A LIVE BRANDS:", [r["brand"] for r in rows if r["has_a2a"]])
    print("AI-BOT BLOCKERS:", [(r["brand"], len(r["blocked_ai_bots"])) for r in rows if r["blocked_ai_bots"]])


if __name__ == "__main__":
    main()
