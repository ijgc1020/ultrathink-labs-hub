"""Company registries, BODACC filings and VIES VAT."""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib

MAX_BYTES = 5_000_000
AGENT = "UltrathinkLabs/1.1 (+https://apify.com/ultrathink-labs)"


class SourceError(RuntimeError):
    """A provider could not establish a result, including an empty result."""


class _BlockedUrlError(ValueError):
    """Raised when a URL or redirect violates HTTPS/public-host security policy."""


_BLOCKED_HOST_SUFFIXES = (
    ".localhost", ".local", ".internal", ".intranet", ".corp", ".lan", ".arpa", ".metadata.goog",
    ".nip.io", ".sslip.io", ".xip.io", ".localtest.me", ".lvh.me", ".vcap.me",
    ".traefik.me", ".localho.st", ".rbndr.us",
)
_BLOCKED_HOSTS = frozenset({
    "localhost", "metadata.google.internal", "metadata.goog", "metadata.azure.com",
    "localtest.me", "lvh.me", "vcap.me", "traefik.me", "localho.st", "rbndr.us",
})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_EXTRA_BLOCKED_V4 = (_CGNAT_NET, ipaddress.ip_network("192.88.99.0/24"))
_EXTRA_BLOCKED_V6 = (
    ipaddress.ip_network("fec0::/10"),
    ipaddress.ip_network("2001:20::/28"),
    ipaddress.ip_network("5f00::/16"),
    ipaddress.ip_network("3fff::/20"),
)


def _gunzip_bounded(raw: bytes, limit: int) -> bytes:
    if not raw:
        raise SourceError("invalid gzip stream")
    out = bytearray()
    buf = raw
    members = 0
    while buf:
        members += 1
        if members > 64:
            raise SourceError("gzip stream exceeded safe member limit")

        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            chunk = dec.decompress(buf, limit + 1 - len(out))
        except zlib.error as exc:
            raise SourceError("Source returned an unreadable gzip response.") from exc
        out.extend(chunk)
        if len(out) > limit or dec.unconsumed_tail:
            raise SourceError("Source response exceeds 5 MB. Narrow the input.")
        if not dec.eof:
            raise SourceError("Source returned a truncated gzip response.")
        buf = dec.unused_data
    return bytes(out)


def _parse_content_length(resp_headers, limit: int, err_cls, oversized_msg: str, invalid_msg: str) -> int | None:
    if hasattr(resp_headers, "get_all"):
        raw_values = resp_headers.get_all("Content-Length")
        values = [str(v).strip() for v in raw_values] if raw_values else []
    else:
        raw_v = resp_headers.get("Content-Length")
        values = [str(raw_v).strip()] if raw_v is not None else []
    if not values:
        return None
    parts = [p.strip() for v in values for p in v.split(",")]
    if any(not (p.isascii() and p.isdigit()) for p in parts):
        raise err_cls(invalid_msg)
    unique = {int(p) for p in parts}
    if len(unique) != 1:
        raise err_cls(invalid_msg)
    declared = next(iter(unique))
    if declared > limit:
        raise err_cls(oversized_msg)
    return declared


def _assert_https(url: str, allowed_hosts: frozenset[str] | None = None) -> str:
    if not isinstance(url, str) or not url or "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise _BlockedUrlError("Blocked invalid URL.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise _BlockedUrlError(f"Blocked non-HTTPS URL scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise _BlockedUrlError("Blocked URL with embedded credentials.")
    if ":" in parsed.netloc.rsplit("]", 1)[-1] and parsed.netloc.rsplit(":", 1)[-1] == "":
        raise _BlockedUrlError("Blocked URL with empty port.")
    try:
        port = parsed.port
    except ValueError:
        raise _BlockedUrlError("Blocked URL with invalid port.") from None
    if port not in (None, 443):
        raise _BlockedUrlError(f"Blocked non-standard HTTPS port: {port}")
    raw_host = (parsed.hostname or "").lower()
    if not raw_host or ".." in raw_host or "%" in raw_host:
        raise _BlockedUrlError(f"Blocked disallowed host: {raw_host!r}")
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host or host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise _BlockedUrlError(f"Blocked disallowed host: {host!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise _BlockedUrlError(f"Blocked single-label host: {host!r}") from None
        last_label = host.rsplit(".", 1)[-1]
        if re.fullmatch(r"(?:\d+|0x[0-9a-f]+)", last_label):
            raise _BlockedUrlError(f"Blocked non-canonical numeric host: {host!r}") from None
    else:
        candidates = [ip]
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        for addr in candidates:
            if (not addr.is_global or getattr(addr, "is_site_local", False)
                    or addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_multicast or addr.is_reserved or addr.is_unspecified
                    or (isinstance(addr, ipaddress.IPv4Address) and any(addr in n for n in _EXTRA_BLOCKED_V4))
                    or (isinstance(addr, ipaddress.IPv6Address) and any(addr in n for n in _EXTRA_BLOCKED_V6))):
                raise _BlockedUrlError(f"Blocked non-public IP address: {host!r}")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise _BlockedUrlError(f"Blocked host outside allowlist: {host!r}")
    return url


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: frozenset[str] | None = None):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        try:
            _assert_https(target, allowed_hosts=self.allowed_hosts)
        except Exception:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


ALLOWED_HOSTS = frozenset({"recherche-entreprises.api.gouv.fr", "bodacc-datadila.opendatasoft.com", "ec.europa.eu", "ares.gov.cz", "wl-api.mf.gov.pl", "brasilapi.com.br", "api.gleif.org", "data.brreg.no"})
_DEFAULT_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=ALLOWED_HOSTS))


def _open_https(req: urllib.request.Request, timeout: int, allowed_hosts: frozenset[str] | None = ALLOWED_HOSTS):
    if allowed_hosts is ALLOWED_HOSTS:
        return _DEFAULT_HTTPS_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def _request(url, timeout=15, body=None):
    _assert_https(url, allowed_hosts=ALLOWED_HOSTS)
    headers = {"User-Agent": AGENT, "Accept": "application/json", "Accept-Encoding": "identity"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
    status = 0
    try:
        with _open_https(req, timeout=timeout) as response:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            if isinstance(final_url, str) and final_url:
                _assert_https(final_url, allowed_hosts=ALLOWED_HOSTS)
            resp_status = getattr(response, "status", None)
            if resp_status is None and hasattr(response, "getcode"):
                resp_status = response.getcode()
            resp_headers = getattr(response, "headers", None) or {}
            if resp_status != 200 or resp_headers.get("Content-Range"):
                raise SourceError("Source returned an incomplete response.")
            expected_len = _parse_content_length(
                resp_headers, MAX_BYTES, SourceError,
                'Source response exceeds 5 MB. Narrow the input.', 'Source returned conflicting or invalid Content-Length.',
            )
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise SourceError('Source response exceeds 5 MB. Narrow the input.')
            if expected_len is not None and len(data) != expected_len:
                raise SourceError('Source returned conflicting or invalid Content-Length.')
            encoding = str(resp_headers.get("Content-Encoding", "") or "").strip().lower()
            if encoding in ("gzip", "x-gzip"):
                data = _gunzip_bounded(data, MAX_BYTES)
            elif encoding not in ("", "identity"):
                raise SourceError("Source returned an unsupported content encoding.")
    except _BlockedUrlError:
        raise
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
    except (OSError, ValueError):
        raise SourceError("Could not reach the selected data source. Retry later.") from None
    if status:
        if status in (403, 429):
            raise SourceError("Access limited by the data source. Retry later.")
        raise SourceError(f"Source returned HTTP {status}. Check the input or try later.")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise SourceError("Source returned an unreadable response.") from None
    if not _complete(payload):
        raise SourceError("Source did not return a usable result.")
    return payload


def _complete(value):
    return (isinstance(value, dict) and not value.get("error") and not value.get("errors")
            and not value.get("partial") and not value.get("truncated") and not value.get("incomplete")
            and value.get("success") is not False and value.get("ok") is not False
            and value.get("complete") is not False)


def _items(response, field, *, allow_empty_page=False):
    rows = response.get(field) if isinstance(response, dict) else None
    if not _complete(response) or not isinstance(rows, list) or any(not _complete(row) for row in rows):
        raise SourceError(f"Missing or invalid {field} list in the response.")
    for key in ("total_results", "total_count"):
        total = response.get(key)
        if total is not None and (type(total) is not int or total < len(rows) or (total and not rows and not allow_empty_page)):
            raise SourceError("Registry returned inconsistent result counts.")
    return rows


def _limit(cfg, key, default, ceiling):
    value = cfg.get(key, default)
    if type(value) is not int or not 1 <= value <= ceiling:
        raise ValueError(f"{key} must be a whole number from 1 through {ceiling}.")
    return value


def _text(cfg, key, default="", max_length=256):
    value = cfg.get(key, default)
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise ValueError(f"{key} must be text with at most {max_length} characters.")
    return value.strip()


def _utc():
    return datetime.now(timezone.utc)


def _time():
    return _utc().isoformat().replace("+00:00", "Z")


SLUG = 'eu-latam-kyb-company-registry'
EVENT = 'kyb-record'
FREE_CAP = 20
SAMPLE = {'registry': 'FR_INSEE', 'query': 'mistral', 'maxRecords': 5}


SOURCES = {
    "FR_INSEE":"https://recherche-entreprises.api.gouv.fr/search",
    "FR_BODACC":"https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/annonces-commerciales/records",
    "EU_VIES_VAT":"https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number",
    "CZ_ARES":"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/",
    "PL_BIALA_LISTA":"https://wl-api.mf.gov.pl/api/search/nip/",
    "BR_CNPJ":"https://brasilapi.com.br/api/cnpj/v1/",
    "GLEIF_LEI":"https://api.gleif.org/api/v1/lei-records",
    "NO_BRREG":"https://data.brreg.no/enhetsregisteret/api/enheter",
}
COUNTRIES = set("AT BE BG HR CY CZ DE DK EE EL ES FI FR HU IE IT LT LU LV MT NL PL PT RO SE SI SK XI".split())


def _req(url, body=None):
    return _request(url, 15, body)


def _lookup(code, params):
    return _req(SOURCES[code] + "?" + urllib.parse.urlencode(params))


def _row(code, identifier, legal_name, country, stamp, **extra):
    if not identifier:
        raise SourceError("A source record lacks an identifier.")
    if code != "EU_VIES_VAT" and (not isinstance(legal_name, str) or not legal_name.strip()):
        raise SourceError("A source record lacks a legal name.")
    if not isinstance(identifier, (str, int)) or isinstance(identifier, bool):
        raise SourceError("Invalid source identifier.")
    record = {"registry":"FR_BODACC_CORPORATE" if code=="FR_BODACC" else code,
              "entity_id":str(identifier), "legal_name":legal_name or "", "country":country or "",
              "status":"","city":"","activity_or_role":"","extra_details":"",
              "published_date":"","attribution":"","notice_id":"",
              "timestamp_utc":stamp,"scraped_utc":stamp,"source_url":SOURCES[code]}
    record.update(extra)
    return record


def _compact(value):
    return re.sub(r"[\s./-]", "", str(value)).upper()


def _vat(cfg, query, stamp):
    code = "EU_VIES_VAT"
    current = _text(cfg,"vatCountryCode").upper()
    legacy = _text(cfg,"vatCountry").upper()
    if legacy and current and current != legacy:
        raise ValueError("The two VAT country fields disagree.")
    number = _compact(query)
    country = current or legacy or number[:2]
    if country == "GR":
        country = "EL"
    if country not in COUNTRIES:
        raise ValueError("Supply a supported VIES country code.")
    if number.startswith(country) or (country=="EL" and number.startswith("GR")):
        number = number[2:]
    elif number[:2] in COUNTRIES and not (country == "FR" and re.fullmatch("[A-Z]{2}[0-9]{9}", number)):
        raise ValueError("The VAT prefix disagrees with the selected country.")
    if not re.fullmatch("[A-Z0-9]{2,14}", number) or not re.search("[1-9]",number):
        raise ValueError("Enter the VAT number for the selected country.")
    response = _req(SOURCES[code],{"countryCode":country,"vatNumber":number})
    if not _complete(response):
        raise SourceError("VIES returned an incomplete response.")
    valid = response.get("valid", response.get("isValid"))
    if "isValid" in response and response["isValid"] is not valid:
        raise SourceError("VIES returned contradictory validity fields.")
    error = response.get("userError")
    if (type(valid) is not bool or response.get("faultString") or response.get("errorWrappers")
            or error not in (None,"","VALID","INVALID")):
        raise SourceError("VIES could not confirm the VAT result. Retry later.")
    if valid and country == "DE" and not re.fullmatch("[0-9]{9}", number):
        raise SourceError("VIES did not confirm a nine-digit German VAT number.")
    if (error=="VALID" and not valid) or (error=="INVALID" and valid):
        raise SourceError("VIES returned contradictory results.")
    if response.get("countryCode",country)!=country or _compact(response.get("vatNumber",number))!=number:
        raise SourceError("VIES returned a different registration.")
    name = response.get("name") or ""
    if name == "---":
        name = ""
    return [_row(code,country+number,name,country,stamp,status="VALID" if valid else "INVALID",
                 countryCode=country,vatNumber=number,valid=valid,name=name,
                 requestDate=str(response.get("requestDate") or ""),userError=error or "")]


def _identifier(code, query, stamp):
    pattern, message = {
        "BR_CNPJ":("[A-Z0-9]{12}[0-9]{2}","Use a 14-character CNPJ ending in two digits."),
        "CZ_ARES":("[0-9]{8}","Use an eight-digit Czech IČO."),
        "PL_BIALA_LISTA":("[0-9]{10}","Use a ten-digit Polish NIP."),
    }[code]
    value = _compact(query)
    if not re.fullmatch(pattern,value):
        raise ValueError(message)
    url = SOURCES[code]+value
    if code=="PL_BIALA_LISTA":
        result = _req(url+"?date="+stamp[:10]).get("result")
        if not isinstance(result,dict) or "subject" not in result:
            raise SourceError("The NIP service did not confirm the lookup.")
        item = result["subject"]
        if item is None:
            return []
        identifier, name, status = item.get("nip"),item.get("name"),item.get("statusVat")
        country,city,activity = "PL","",""
    elif code=="CZ_ARES":
        item = _req(url)
        identifier,name = item.get("ico"),item.get("obchodniJmeno")
        country,city,activity = "CZ",(item.get("sidlo") or {}).get("nazevObce") or "",item.get("pravniForma")
        status = "ENDED" if item.get("datumZaniku") else ""
    else:
        item = _req(url)
        identifier,name = item.get("cnpj"),item.get("razao_social")
        country,city,activity = "BR",item.get("municipio") or "",item.get("cnae_fiscal_descricao")
        status = item.get("descricao_situacao_cadastral")
    if _compact(identifier)!=value:
        raise SourceError("The source did not confirm the requested identifier.")
    return [_row(code,value,name,country,stamp,city=city,status=status or "",
                 activity_or_role=str(activity or ""), extra_details=str(activity or ""))]


def _fr_company(q, limit, stamp):
    code = "FR_INSEE"
    rows = {}
    for page in range(1,6):
        payload = _lookup(code,{"q":q, "page":page,"per_page":25})
        items = _items(payload,"results",allow_empty_page=page>1)
        if not items:
            break
        for item in items:
            siren = str(item.get("siren") or "")
            category = str(item.get("nature_juridique") or "")
            if (not re.fullmatch("[0-9]{9}",siren) or not re.fullmatch("[2-9][0-9]{3}",category)
                    or item.get("statut_diffusion") in ("N","P") or not item.get("nom_raison_sociale")):
                continue
            rows[siren]=_row(code,siren,item["nom_raison_sociale"],"FR",stamp,
                status=item.get("etat_administratif") or "",city=(item.get("siege") or {}).get("libelle_commune") or "",
                activity_or_role=item.get("activite_principale") or "",
                extra_details=item.get("categorie_entreprise") or "",
                attribution="INSEE/DINUM · Licence Ouverte 2.0",
                source_url="https://annuaire-entreprises.data.gouv.fr/entreprise/"+siren)
            if len(rows)==limit:
                return list(rows.values())
        if len(items)<25 or page >= (payload.get("total_pages") or 1):
            break
    return list(rows.values())


def _parties(item):
    parties = item.get("listepersonnes")
    if isinstance(parties,str):
        try:
            parties=json.loads(parties)
        except ValueError:
            return []
    if not isinstance(parties,dict):
        return []
    parties = parties.get("personne")
    return parties if isinstance(parties,list) else [parties]


def _fr_filings(q, limit, stamp):
    code = "FR_BODACC"
    if re.search(r'["\\\r\n;]',q):
        raise ValueError("Use a simple public company name for BODACC.")
    where = 'registre is not null'
    if q:
        where += f' AND search(commercant,"{q}")'
    rows = {}
    for offset in range(0,250,50):
        data = _lookup(code,{"where":where,"order_by":"dateparution desc","limit":50,"offset":offset})
        items = _items(data,"results",allow_empty_page=offset>0)
        if not items:
            break
        for notice in items:
            notice_id = str(notice.get("id") or "")
            for person in _parties(notice):
                if not isinstance(person,dict) or person.get("typePersonne")!="pm":
                    continue
                reg = person.get("numeroImmatriculation") or {}
                if not _complete(person) or not _complete(reg):
                    raise SourceError("Incomplete BODACC company.")
                identifier = _compact(reg.get("numeroIdentification") or "") if isinstance(reg,dict) else ""
                name = person.get("denomination")
                if not notice_id or not re.fullmatch(r"[0-9]{9}",identifier) or not isinstance(name,str) or not name.strip():
                    continue
                link = str(notice.get("url_complete") or "")
                rows[notice_id,identifier]=_row(code,identifier,name,"FR",stamp,notice_id=notice_id,
                    status=notice.get("familleavis_lib") or "",city=notice.get("ville") or "",
                    activity_or_role=person.get("formeJuridique") or "",
                    extra_details=notice.get("typeavis_lib") or "",
                    published_date=notice.get("dateparution") or "", attribution="DILA BODACC · Licence Ouverte 2.0",
                    source_url=link if link.startswith("https://www.bodacc.fr/") else SOURCES[code])
                if len(rows)==limit:
                    return list(rows.values())
        if len(items)<50 or offset+50 >= (data.get("total_count") or 0):
            break
    return list(rows.values())


def _check_total(total, rows, *, allow_empty_page=False):
    if total is not None and (type(total) is not int or total < len(rows) or (total and not rows and not allow_empty_page)):
        raise SourceError("Inconsistent registry count.")


def _international(code,query,limit,stamp):
    rows = {}
    if code=="NO_BRREG":
        payload = _lookup(code,{"navn":query,"size":limit})
        total = (payload.get("page") or {}).get("totalElements")
        if total == 0 and "_embedded" not in payload:
            return []
        entries = _items(payload.get("_embedded"), "enheter")
        _check_total(total, entries)
        for item in entries:
            reference = item.get("organisasjonsnummer")
            state = "BANKRUPT" if item.get("konkurs") is True else "LIQUIDATION" if item.get("underAvvikling") is True else ""
            rows[reference]=_row(code,reference,item.get("navn"),"NO",stamp,status=state,
                city=(item.get("forretningsadresse") or {}).get("poststed") or "",
                activity_or_role=(item.get("organisasjonsform") or {}).get("beskrivelse") or "",
                extra_details=(item.get("organisasjonsform") or {}).get("beskrivelse") or "")
    else:
        payload = _lookup(code,{"filter[entity.legalName]":query,"page[size]":limit})
        entries = _items(payload,"data")
        _check_total(((payload.get("meta") or {}).get("pagination") or {}).get("total"), entries)
        for item in entries:
            attrs = item.get("attributes") or {}
            entity = attrs.get("entity") or {}
            if not all(_complete(value) for value in (attrs, entity, entity.get("legalName"), attrs.get("registration", {}))):
                raise SourceError("Incomplete GLEIF record.")
            reference = item.get("id")
            rows[reference]=_row(code,reference,(entity.get("legalName") or {}).get("name"),
                entity.get("jurisdiction"),stamp,status=entity.get("status") or "",
                city=(entity.get("headquartersAddress") or {}).get("city") or "",
                extra_details=(attrs.get("registration") or {}).get("status") or "")
    return list(rows.values())[:limit]


def collect_records(cfg):
    code = _text(cfg,"registry","FR_INSEE").upper()
    if code not in SOURCES:
        raise ValueError("Select one of the eight supported registries.")
    query = _text(cfg,"query","mistral" if code=="FR_INSEE" else "",120)
    if not query and code!="FR_BODACC":
        raise ValueError("Supply the company name or identifier for this registry.")
    stamp = _time()
    limit = _limit(cfg,"maxRecords",15,50)
    if code == "EU_VIES_VAT":
        return _vat(cfg,query,stamp)
    if code in ("PL_BIALA_LISTA","CZ_ARES","BR_CNPJ"):
        return _identifier(code,query,stamp)
    if code=="FR_INSEE":
        return _fr_company(query,limit,stamp)
    if code=="FR_BODACC":
        return _fr_filings(query,limit,stamp)
    return _international(code,query,limit,stamp)


def _budget(actor, count):
    remaining = actor.get_charging_manager().calculate_max_event_charge_count_within_limit(EVENT)
    return count if remaining is None else max(0, min(remaining, count))


async def _publish(actor, rows):
    confirmed = 0
    while confirmed < len(rows):
        size = _budget(actor, min(25, len(rows) - confirmed))
        if not size:
            return confirmed, True
        result = await actor.push_data(rows[confirmed:confirmed + size], charged_event_name=EVENT)
        if type(result.charged_count) is not int or not 0 <= result.charged_count <= size:
            raise RuntimeError("Invalid charge receipt. Check the dataset before retrying.")
        if result.charged_count != size:
            if not result.event_charge_limit_reached or not 0 <= result.charged_count < size:
                raise RuntimeError("Unexpected charge count. Check the pricing and dataset before retrying.")
            return confirmed + result.charged_count, True
        confirmed += size
        if result.event_charge_limit_reached:
            return confirmed, True
    return confirmed, False


async def run_apify():
    from apify import Actor
    async with Actor:
        cfg = await Actor.get_input() or {}
        if not _budget(Actor, 1):
            await Actor.set_status_message("Run limit reached before processing any records.")
            return
        records = await asyncio.to_thread(collect_records, cfg)
        cap = FREE_CAP if os.environ.get("APIFY_USER_IS_PAYING") != "1" else len(records)
        count, limited = await _publish(Actor, records[:cap])
        suffix = " Run limit reached." if limited else (" Sample limit reached." if len(records) > cap else "")
        await Actor.set_status_message(f"Saved {count} records.{suffix}")


def main():
    if "--local" in sys.argv:
        rows = collect_records(SAMPLE)
        print(json.dumps({"actor": SLUG, "count": len(rows), "top3": rows[:3]}, indent=2))
    else:
        asyncio.run(run_apify())


if __name__ == "__main__":
    main()
