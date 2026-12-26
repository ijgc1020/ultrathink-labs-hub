#!/usr/bin/env python3
"""Discovery signals on a fixed panel of 100 brands, including EuroCompliance Studio."""
import concurrent.futures
import http.client
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
import urllib.response
from urllib.parse import urlsplit
from datetime import date, datetime, timezone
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

# This is a discovery snapshot, not conformance testing. Only explicit absence
# (404/410) is a negative. A failed or untrusted probe must never become a zero.
ABSENT = (404, 410)
MAX_BYTES = 512 * 1024
MAX_PARTIAL_FRACTION = 0.25
SIGNALS = {"ucp": "has_ucp", "llms_txt": "has_llms_txt",
           "robots": "blocked_ai_bots", "a2a": "has_a2a"}


_TLS_CTX = ssl.create_default_context()
_THREAD_CONNS = threading.local()


def _conn_pool():
    pool = getattr(_THREAD_CONNS, "conns", None)
    if pool is None:
        pool = {}
        _THREAD_CONNS.conns = pool
    return pool


def _close_thread_connections():
    pool = getattr(_THREAD_CONNS, "conns", None)
    if not pool:
        return
    for conn in list(pool.values()):
        try:
            conn.close()
        except Exception:
            pass
    pool.clear()


class _PooledResponseStream:
    """Wrap an HTTPResponse so closing returns or drops the keep-alive socket cleanly."""

    def __init__(self, conn, resp, pool, key):
        self._conn = conn
        self._resp = resp
        self._pool = pool
        self._key = key
        self._closed = False

    @property
    def closed(self):
        return self._closed

    def read(self, amt=None):
        return self._resp.read(amt)

    def readline(self, limit=-1):
        return self._resp.readline(limit)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._resp.will_close:
                self._conn.close()
                if self._pool.get(self._key) is self._conn:
                    self._pool.pop(self._key, None)
                return
            if self._resp.length is None:
                if not self._resp.isclosed():
                    self._conn.close()
                    if self._pool.get(self._key) is self._conn:
                        self._pool.pop(self._key, None)
                    return
            elif not self._resp.isclosed():
                rem = self._resp.length
                if 0 <= rem <= 65_536:
                    self._resp.read(rem)
                else:
                    self._conn.close()
                    if self._pool.get(self._key) is self._conn:
                        self._pool.pop(self._key, None)
                    return
            self._resp.close()
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
            if self._pool.get(self._key) is self._conn:
                self._pool.pop(self._key, None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class _KeepAliveHTTPSHandler(urllib.request.HTTPSHandler):
    """Per-thread HTTPSConnection keep-alive pool for multi-probe brand audits."""

    def https_open(self, req):
        parts = urlsplit(req.full_url)
        host = parts.hostname
        port = parts.port or 443
        key = (host, port)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        headers = {k: v for k, v in req.header_items() if k.lower() not in ("host", "accept-encoding")}
        headers.setdefault("Connection", "keep-alive")
        headers["Accept-Encoding"] = "identity"
        headers["Host"] = parts.netloc
        pool = _conn_pool()
        last_exc = None
        for attempt in range(2):
            conn = pool.get(key)
            reused = conn is not None
            if conn is None:
                conn = http.client.HTTPSConnection(host, port, timeout=req.timeout, context=_TLS_CTX)
                pool[key] = conn
            else:
                conn.timeout = req.timeout
                if conn.sock is not None:
                    conn.sock.settimeout(req.timeout)
            try:
                conn.request(req.get_method(), target, body=req.data, headers=headers)
                raw_resp = conn.getresponse()
                stream = _PooledResponseStream(conn, raw_resp, pool, key)
                wrapped = urllib.response.addinfourl(stream, raw_resp.msg, req.full_url, code=raw_resp.status)
                wrapped.msg = raw_resp.reason
                return wrapped
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError) as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
                if pool.get(key) is conn:
                    pool.pop(key, None)
                if reused and attempt == 0:
                    continue
                raise urllib.error.URLError(exc) from exc
            except (OSError, http.client.HTTPException) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                if pool.get(key) is conn:
                    pool.pop(key, None)
                raise urllib.error.URLError(exc) from exc
        raise urllib.error.URLError(last_exc)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Inspect redirect locations before following or reading an unbounded body."""

    def redirect_request(self, *args):
        return None


def _www_alias(url, target):
    # Allow exactly one HTTPS apex/www redirect. Retain the benchmark path,
    # forbid credentials, ports, query strings and arbitrary subdomains.
    origin = urlsplit(url)
    host = origin.hostname
    alias = host[4:] if host.startswith("www.") else "www." + host
    return target == f"https://{alias}{origin.path}"


def _incomplete(headers):
    return ("Content-Range" in headers or "cf-mitigated" in headers
            or headers.get("Content-Encoding", "identity").lower() != "identity")


def fetch_text(url, accept="*/*", timeout=6.5, retries=1):
    req = urllib.request.Request(url, headers={
        "User-Agent": "UltrathinkLabsBenchmark/3.2 (+https://eurocompliancestudio.com/ucp-leaderboard)",
        "Accept": accept,
    })
    opener = urllib.request.build_opener(_NoRedirect(), _KeepAliveHTTPSHandler())
    unknown = (0, "", "")
    attempt = 0
    while True:
        try:
            with opener.open(req, timeout=timeout) as response:
                headers = response.headers
                if response.status != 200 or _incomplete(headers):
                    return unknown
                cl_values = (
                    headers.get_all("Content-Length")
                    if hasattr(headers, "get_all")
                    else ([headers["Content-Length"]] if "Content-Length" in headers else None)
                )
                length = None
                if cl_values:
                    normalized_lengths = [str(v).strip() for v in cl_values]
                    if len(set(normalized_lengths)) != 1:
                        return unknown
                    length = normalized_lengths[0]
                    if not length.isascii() or not length.isdecimal() or int(length) > MAX_BYTES:
                        return unknown
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES or (length is not None and int(length) != len(raw)):
                    return unknown
                return 200, headers.get("Content-Type", ""), raw.decode("utf-8-sig")
        except urllib.error.HTTPError as error:
            with error:
                if error.headers is None or _incomplete(error.headers):
                    return unknown
                # Respect denials and Retry-After. Let the next scheduled run
                # collect a fresh observation rather than probing alternate URLs.
                if "Retry-After" in error.headers:
                    return unknown
                if error.code in (301, 302, 303, 307, 308):
                    target = error.headers.get("Location")
                    if req.full_url != url or not _www_alias(url, target):
                        return unknown
                    req = urllib.request.Request(
                        target,
                        headers={k: v for k, v in req.header_items() if k.lower() != "host"},
                    )
                    continue
                if error.code not in (500, 502, 503, 504):
                    return error.code, "", ""
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            pass
        except ValueError:  # Invalid redirect, length, or UTF-8.
            return unknown
        if attempt >= retries:
            return unknown
        attempt += 1
        time.sleep(0.35 * attempt)


def parse_blocked_bots(robots_txt):
    """Look for a root disallow in specific groups, falling back to * groups."""
    rules = {}
    group = []
    saw_rule = False
    for raw in robots_txt.splitlines():
        line = raw.partition("#")[0].strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if not sep:
            return None
        if key == "user-agent":
            if not value:
                return None
            if saw_rule:
                group = []
                saw_rule = False
            group.append(value.lower())
        elif key in ("allow", "disallow"):
            if not group:
                return None
            saw_rule = True
            for agent in group:
                directives = rules.setdefault(agent, set())
                if value in ("/", "/*"):
                    directives.add(key)
    if not rules:
        return None
    return sorted(bot for bot in AI_BOTS if rules.get(bot, rules.get("*")) == {"disallow"})


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_number(token):
    raise ValueError("invalid JSON number")


def _usable_object(value):
    if not isinstance(value, dict) or "error" in value or value.get("errors"):
        return False
    if any(value.get(key) is False for key in ("ok", "success", "complete")):
        return False
    if any(value.get(key) for key in ("partial", "incomplete", "truncated")):
        return False
    return str(value.get("status", "")).lower() not in ("failed", "error", "denied", "unavailable")


def _json_object(text):
    try:
        doc = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        return None
    return doc if _usable_object(doc) else None


def _string(value):
    return isinstance(value, str) and bool(value.strip())


def _descriptors(value):
    # Older profiles list named capabilities. Current profiles key one or
    # more descriptor objects by capability or service name.
    if isinstance(value, list):
        return bool(value) and all(_usable_object(d) and _string(d.get("name")) for d in value)
    if not isinstance(value, dict) or not value:
        return False
    for name, entries in value.items():
        entries = entries if isinstance(entries, list) else [entries]
        if not _string(name) or not entries:
            return False
        for entry in entries:
            keys = ("version", "name", "spec", "schema", "transport", "endpoint")
            if not _usable_object(entry) or not any(_string(entry.get(k)) for k in keys):
                return False
    return True


LATEST_UCP_VERSION = "2026-08-25"
_DECLARED_CURVES = {
    "P-256": ("EC", "ES256", 32),
    "P-384": ("EC", "ES384", 48),
    "Ed25519": ("OKP", "EdDSA", 32),
}
_PRIVATE_JWK_FIELDS = ("d", "p", "q", "dp", "dq", "qi", "oth", "k")
_B64URL_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def _public_key(key):
    if not isinstance(key, dict) or any(field in key for field in _PRIVATE_JWK_FIELDS):
        return False
    if not _string(key.get("kid")) or not _string(key.get("kty")):
        return False
    if any(field in key and not isinstance(key[field], str) for field in ("use", "alg", "crv", "x", "y")):
        return False
    kty = key["kty"]
    if kty in ("EC", "OKP"):
        crv, x, y = key.get("crv"), key.get("x"), key.get("y")
        if (not isinstance(crv, str) or not _B64URL_RE.match(crv)
                or not isinstance(x, str) or not _B64URL_RE.match(x)
                or (kty == "EC" and (not isinstance(y, str) or not _B64URL_RE.match(y)))):
            return False
        curve = _DECLARED_CURVES.get(crv)
        if not curve:
            return None
        expected_kty, expected_alg, num_bytes = curve
        if expected_kty != kty or (key.get("alg") is not None and key["alg"] != expected_alg):
            return False
        def _valid_width(val):
            return (len(val) == 43 and val[-1] in "AEIMQUYcgkosw048") if num_bytes == 32 else len(val) == 64
        if not _valid_width(x) or (expected_kty == "EC" and not _valid_width(y)):
            return False
    elif kty == "RSA":
        n, e = key.get("n"), key.get("e")
        if (not isinstance(n, str) or not _B64URL_RE.match(n) or len(n) < 342
                or not isinstance(e, str) or not _B64URL_RE.match(e)):
            return False
        alg = key.get("alg")
        if alg is not None and not re.fullmatch(r"(?:PS|RS)(?:256|384|512)", alg):
            return None
    else:
        return None
    return True if key.get("use") in (None, "sig") else None


def _ucp_signing_key_count(doc, version):
    current = version >= LATEST_UCP_VERSION
    if "keys" in doc:
        if not isinstance(doc["keys"], list):
            return 0
        keys = doc["keys"]
    elif not current and isinstance(doc.get("signing_keys"), list):
        keys = doc["signing_keys"]
    else:
        keys = []
    seen = set()
    usable = set()
    for key in keys:
        accepted = _public_key(key)
        kid = key.get("kid") if isinstance(key, dict) else None
        if accepted is False or (isinstance(kid, str) and kid in seen):
            return 0
        if accepted is True:
            usable.add(kid)
        if isinstance(kid, str) and kid:
            seen.add(kid)
    return len(usable)


def _ucp_profile(text):
    doc = _json_object(text)
    profile = doc and doc.get("ucp")
    if not _usable_object(profile):
        return None
    version = profile.get("version")
    if not _string(version) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
        return None
    try:
        date.fromisoformat(version)
    except ValueError:
        return None
    sections = [profile[k] for k in ("services", "capabilities") if k in profile and profile[k] not in ([], {})]
    if sections and all(_descriptors(section) for section in sections):
        return version, _ucp_signing_key_count(doc, version)
    return None


def _ucp_version(text):
    profile = _ucp_profile(text)
    return profile[0] if profile is not None else None


def _agent_card(text):
    doc = _json_object(text)
    if not doc or not _string(doc.get("name")) or not _string(doc.get("version")):
        return None
    skills = doc.get("skills")
    if isinstance(skills, list) and skills and all(
        _usable_object(skill) and _string(skill.get("id")) and _string(skill.get("name"))
        for skill in skills
    ):
        return True
    return None


def _llms(text):
    # Accept a Markdown H1 plus content. A JSON error or generic HTML page
    # returned with HTTP 200 is not evidence of a published discovery file.
    first, _, body = text.partition("\n")
    if (re.match(r"^#[ \t]+\S", first) and body.strip()
            and not re.search(r"access denied|forbidden|captcha|just a moment|not found|rate limit|error\b",
                              first, re.I)):
        return True
    return None


def _probe(url, parse, absent, *, json_doc=False):
    status, content_type, raw = fetch_text(url, "application/json" if json_doc else "*/*")
    if status in ABSENT:
        return absent
    if status != 200:
        return None
    text = raw.strip()
    mime = content_type.partition(";")[0].strip().lower()
    if mime and mime not in ("text/plain", "application/octet-stream"):
        if json_doc and mime != "application/json" and not mime.endswith("+json"):
            return None
        if not json_doc and mime not in ("text/markdown", "text/x-markdown"):
            return None
    if not text or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]|<\s*(?:html\b|!doctype|head\b|body\b|script\b)",
                             text, re.I):
        return None
    return parse(text)


def audit_brand(item):
    domain, brand, sector, region = item
    origin = f"https://{domain}"
    try:
        ucp = _probe(f"{origin}/.well-known/ucp", _ucp_profile, ("", 0), json_doc=True)
        version, key_count = (None, None) if ucp is None else ucp
        llms = _probe(f"{origin}/llms.txt", _llms, False)
        blocked = _probe(f"{origin}/robots.txt", parse_blocked_bots, [])
        a2a = _probe(f"{origin}/.well-known/agent-card.json", _agent_card, False, json_doc=True)
        if a2a is False:  # Only a confirmed missing modern card warrants the legacy probe.
            a2a = _probe(f"{origin}/.well-known/agent.json", _agent_card, False, json_doc=True)
    finally:
        _close_thread_connections()

    values = {"ucp": version, "llms.txt": llms, "robots.txt": blocked, "a2a": a2a}
    unavailable = [label for label, value in values.items() if value is None]
    score = None
    if not unavailable:
        score = 25 + 40 * bool(version) + 5 * bool(key_count) + 20 * llms
        score += 10 if not blocked else -min(20, len(blocked) * 7)

    return {
        "domain": domain, "brand": brand, "sector": sector, "region": region,
        "score": score, "has_ucp": None if version is None else bool(version),
        "ucp_version": version, "has_llms_txt": llms, "has_a2a": a2a,
        "blocked_ai_bots": blocked, "partial": bool(unavailable), "unavailable": unavailable,
    }


def benchmark(rows):
    n = len(rows)
    if not n or n != len(BRANDS) or sorted(r["domain"] for r in rows) != sorted(b[0] for b in BRANDS):
        raise RuntimeError("Benchmark roster mismatch.")
    complete = [row for row in rows if not row["partial"]]
    partial_count = n - len(complete)
    if partial_count > n * MAX_PARTIAL_FRACTION:
        raise RuntimeError(f"Aborting benchmark overwrite: {partial_count}/{n} brands had unavailable checks.")
    ranked = sorted(rows, key=lambda r: (r["partial"], -(r["score"] or 0), not r["has_ucp"],
                                        not r["has_llms_txt"], r["brand"].lower()))
    meta = {
        "partial": bool(partial_count),
        "measured_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "brands_audited": n, "complete_count": len(complete), "partial_count": partial_count,
        "coverage": {k: sum(r[field] is not None for r in rows) for k, field in SIGNALS.items()},
        "avg_score": round(sum(r["score"] for r in complete) / len(complete), 1),
    }
    for label, field in (("ucp_adopted", "has_ucp"), ("llms_txt", "has_llms_txt"),
                         ("a2a_agent_card", "has_a2a"), ("blocking_ai_bots", "blocked_ai_bots")):
        count = sum(bool(r[field]) for r in rows)
        meta[f"{label}_count"] = count
        meta[f"{label}_pct"] = round(count * 100.0 / n, 1)
    return {"meta": meta, "rows": ranked}


def main():
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        out = benchmark(list(pool.map(audit_brand, BRANDS)))
    out_path = Path(__file__).resolve().parent.parent / "data" / "ucp_geo_benchmark_top100.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    draft = out_path.with_suffix(".json.tmp")
    draft.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    draft.replace(out_path)
    print("META:", json.dumps(out["meta"]))


if __name__ == "__main__":
    main()
