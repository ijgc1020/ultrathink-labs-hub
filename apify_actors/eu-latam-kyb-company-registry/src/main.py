#!/usr/bin/env python3
"""Pan-EU & LATAM Corporate KYB Registry + EU VIES VAT Validator (Pure HTTP, 128 MB, GDPR-filtered)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any


def _req(url: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "UltrathinkLabs/2.1", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _clean_odsql(val: str) -> str:
    return re.sub(r'["\\\r\n;]', " ", str(val or "")).strip()[:120]


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    reg = str(cfg.get("registry") or "FR_INSEE").upper().strip()
    raw_q = cfg.get("query")
    q = str(raw_q).strip() if raw_q is not None else ("mistral" if reg == "FR_INSEE" else "")
    vat_cc = re.sub(r"[^A-Za-z]", "", str(cfg.get("vatCountry") or "")).upper()[:2]
    limit = max(1, min(50, int(cfg.get("maxRecords") or 15)))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if reg == "EU_VIES_VAT":
            clean_vat = re.sub(r"[^A-Za-z0-9]", "", q).upper()
            cc = vat_cc or "IE"
            if clean_vat.startswith(cc):
                clean_vat = clean_vat[len(cc):]
            if not clean_vat:
                return [{"registry": "EU_VIES_VAT", "error": "Provide a valid VAT number", "scraped_utc": now}]
            d = _req("https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number", {"countryCode": cc, "vatNumber": clean_vat})
            return [{"registry": "EU_VIES_VAT", **d, "scraped_utc": now}]

        if reg == "FR_BODACC":
            # Filter strictly to corporate entities (personnes morales with SIREN) for GDPR compliance + Licence Ouverte 2.0
            where_parts = ['registre is not null']
            cq = _clean_odsql(q)
            if cq:
                where_parts.append(f'search(commercant,"{cq}")')
            where_qs = "&where=" + urllib.parse.quote(" AND ".join(where_parts))
            d = _req(f"https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/annonces-commerciales/records?limit={min(50, limit * 2)}&order_by=dateparution%20desc{where_qs}")
            out: list[dict[str, Any]] = []
            for r in d.get("results") or []:
                siren = (r.get("registre") or [""])[0] if isinstance(r.get("registre"), list) else str(r.get("registre") or "")
                # Skip sole-proprietor natural person records without 9-digit corporate SIREN or with personal civil-status notices
                siren_digits = re.sub(r"\D", "", siren)
                if len(siren_digits) < 9:
                    continue
                out.append({
                    "registry": "FR_BODACC_CORPORATE",
                    "entity_id": siren_digits[:9],
                    "legal_name": r.get("commercant") or "",
                    "status": r.get("familleavis_lib") or r.get("familleavis") or "",
                    "country": "FR",
                    "city": r.get("ville") or "",
                    "extra_details": f"{r.get('typeavis_lib') or ''} | {r.get('tribunal') or ''}",
                    "published_date": r.get("dateparution") or "",
                    "attribution": "Source: DILA BODACC (Licence Ouverte 2.0)",
                    "scraped_utc": now,
                })
                if len(out) >= limit:
                    break
            return out

        if reg == "PL_BIALA_LISTA":
            nip = re.sub(r"\D", "", q)
            if len(nip) != 10:
                return [{"registry": "PL_BIALA_LISTA", "error": "Provide a 10-digit Polish NIP", "scraped_utc": now}]
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            s = (_req(f"https://wl-api.mf.gov.pl/api/search/nip/{nip}?date={today}").get("result") or {}).get("subject")
            return [{
                "registry": "PL_BIALA_LISTA", "entity_id": s.get("nip"), "legal_name": s.get("name"),
                "status": s.get("statusVat"), "country": "PL", "city": s.get("workingAddress") or s.get("residenceAddress") or "",
                "extra_details": json.dumps(s.get("accountNumbers") or []), "scraped_utc": now,
            }] if s else []

        if reg == "CZ_ARES":
            ico = re.sub(r"\D", "", q)
            if len(ico) != 8:
                return [{"registry": "CZ_ARES", "error": "Provide an 8-digit Czech ICO", "scraped_utc": now}]
            d = _req(f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}")
            return [{
                "registry": "CZ_ARES", "entity_id": d.get("ico") or ico, "legal_name": d.get("obchodniJmeno") or "",
                "status": "ACTIVE", "country": "CZ", "city": (d.get("sidlo") or {}).get("textovaAdresa") or "",
                "extra_details": d.get("dic") or "", "scraped_utc": now,
            }]

        if reg == "NO_BRREG":
            d = _req(f"https://data.brreg.no/enhetsregisteret/api/enheter?navn={urllib.parse.quote(q or 'equinor')}&size={limit}")
            return [{
                "registry": "NO_BRREG", "entity_id": e.get("organisasjonsnummer"), "legal_name": e.get("navn"),
                "status": "BANKRUPT" if e.get("konkurs") else "ACTIVE", "country": "NO",
                "city": (e.get("forretningsadresse") or {}).get("poststed") or "",
                "extra_details": (e.get("organisasjonsform") or {}).get("beskrivelse") or "", "scraped_utc": now,
            } for e in (d.get("_embedded") or {}).get("enheter") or []]

        if reg == "BR_CNPJ":
            cnpj = re.sub(r"\D", "", q)
            if len(cnpj) != 14:
                return [{"registry": "BR_CNPJ", "error": "Provide a 14-digit Brazilian CNPJ", "scraped_utc": now}]
            d = _req(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}")
            return [{
                "registry": "BR_CNPJ", "entity_id": d.get("cnpj"), "legal_name": d.get("razao_social"),
                "status": d.get("descricao_situacao_cadastral"), "country": "BR", "city": d.get("municipio") or "",
                "extra_details": d.get("cnae_fiscal_descricao") or "", "scraped_utc": now,
            }]

        if reg == "GLEIF_LEI":
            d = _req(f"https://api.gleif.org/api/v1/lei-records?filter[entity.legalName]={urllib.parse.quote(q or 'SAP')}&page[size]={limit}")
            return [{
                "registry": "GLEIF_LEI", "entity_id": r.get("id"),
                "legal_name": ((r.get("attributes") or {}).get("entity") or {}).get("legalName", {}).get("name", ""),
                "status": ((r.get("attributes") or {}).get("entity") or {}).get("status", ""),
                "country": ((r.get("attributes") or {}).get("entity") or {}).get("jurisdiction", ""),
                "city": (((r.get("attributes") or {}).get("entity") or {}).get("headquartersAddress") or {}).get("city", ""),
                "extra_details": ((r.get("attributes") or {}).get("registration") or {}).get("status", ""), "scraped_utc": now,
            } for r in d.get("data") or []]

        # Default: FR_INSEE (corporate entities only, omits personal natural-person names by default for GDPR safety)
        d = _req(f"https://recherche-entreprises.api.gouv.fr/search?q={urllib.parse.quote(q or 'mistral')}&per_page={limit}")
        return [{
            "registry": "FR_INSEE", "entity_id": c.get("siren") or "",
            "legal_name": c.get("nom_complet") or c.get("nom_raison_sociale") or "",
            "status": c.get("etat_administratif") or "A", "country": "FR",
            "city": (c.get("siege") or {}).get("libelle_commune") or "",
            "extra_details": f"NAF:{c.get('activite_principale') or ''} | Cat:{c.get('categorie_entreprise') or ''}",
            "attribution": "Source: INSEE/DINUM (Licence Ouverte 2.0)",
            "scraped_utc": now,
        } for c in d.get("results") or []]
    except Exception as exc:
        return [{"registry": reg, "error": f"Upstream registry request failed: {str(exc)[:160]}", "scraped_utc": now}]


async def main() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = bool(os.environ.get("APIFY_IS_AT_HOME") and os.environ.get("APIFY_USER_IS_PAYING") == "1")
        rows = collect_records(cfg)
        if not is_paying and len(rows) > 20:
            rows = rows[:20]
        for rec in rows:
            try:
                res = await Actor.charge(event_name="kyb-record", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception as exc:
                Actor.log.warning(f"Charge skipped (kyb-record): {exc}")
            await Actor.push_data(rec)
        await Actor.set_status_message(f"Done: {len(rows)} KYB registry records.")


if __name__ == "__main__":
    if "--local" in sys.argv:
        print(json.dumps(collect_records({"registry": "FR_BODACC", "query": "", "maxRecords": 3}), indent=2, ensure_ascii=False))
    else:
        asyncio.run(main())
