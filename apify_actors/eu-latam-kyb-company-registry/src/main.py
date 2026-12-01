#!/usr/bin/env python3
"""Pan-EU & LATAM KYB Registry + Live EU VIES VAT Validator (128 MB Pure-HTTP)."""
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

UA = "UltrathinkKYB/1.0"


def _req(url: str, body: dict | None = None) -> Any:
    h = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    method = "GET"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
        method = "POST"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method), timeout=18) as r:
        return json.loads(r.read().decode("utf-8"))


def collect_records(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    reg = str(cfg.get("registry") or "FR_INSEE").upper()
    q = str(cfg.get("query") or "mistral").strip()
    vat_cc = str(cfg.get("vatCountryCode") or "IE").strip().upper()
    limit = max(1, min(50, int(cfg.get("maxRecords", 15))))
    now_iso = datetime.now(timezone.utc).isoformat()
    out: list[dict[str, Any]] = []

    if reg == "EU_VIES_VAT":
        clean_vat = re.sub(r"[^A-Za-z0-9]", "", q)
        d = _req("https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number", {"countryCode": vat_cc, "vatNumber": clean_vat})
        out.append({
            "timestamp_utc": now_iso, "registry": reg, "entity_id": f"{vat_cc}{clean_vat}",
            "legal_name": str(d.get("name") or ""), "country": vat_cc,
            "status": "VALID" if d.get("valid") else "INVALID",
            "city": str(d.get("address") or "")[:120], "activity_or_role": "EU VIES VAT",
            "extra_details": str(d.get("requestDate") or ""),
        })
    elif reg == "FR_BODACC":
        url = f"https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/annonces-commerciales/records?limit={limit}&order_by=dateparution%20desc"
        if q:
            url += "&where=" + urllib.parse.quote(f'search(commercant,"{q}")')
        d = _req(url)
        for r in d.get("results") or []:
            siren = r["registre"][0] if isinstance(r.get("registre"), list) and r.get("registre") else str(r.get("registre") or "")
            out.append({
                "timestamp_utc": now_iso, "registry": reg, "entity_id": str(siren or r.get("id") or ""),
                "legal_name": str(r.get("commercant") or ""), "country": "FR",
                "status": str(r.get("familleavis_lib") or ""), "city": str(r.get("ville") or ""),
                "activity_or_role": str(r.get("typeavis_lib") or ""), "extra_details": str(r.get("url_complete") or ""),
            })
    elif reg == "PL_BIALA_LISTA":
        nip = re.sub(r"\D", "", q)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        d = _req(f"https://wl-api.mf.gov.pl/api/search/nip/{nip}?date={today}")
        s = ((d.get("result") or {}).get("subject")) or {}
        if s:
            out.append({
                "timestamp_utc": now_iso, "registry": reg, "entity_id": str(s.get("nip") or nip),
                "legal_name": str(s.get("name") or ""), "country": "PL",
                "status": str(s.get("statusVat") or ""), "city": str(s.get("workingAddress") or s.get("residenceAddress") or "")[:120],
                "activity_or_role": f"KRS:{s.get('krs','')} REGON:{s.get('regon','')}",
                "extra_details": ", ".join((s.get("accountNumbers") or [])[:5]),
            })
    elif reg == "CZ_ARES":
        ico = re.sub(r"\D", "", q)
        d = _req(f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}")
        out.append({
            "timestamp_utc": now_iso, "registry": reg, "entity_id": str(d.get("ico") or ico),
            "legal_name": str(d.get("obchodniJmeno") or ""), "country": "CZ", "status": "ACTIVE",
            "city": str((d.get("sidlo") or {}).get("textovaAdresa") or "")[:120],
            "activity_or_role": str(d.get("dic") or ""), "extra_details": ", ".join((d.get("czNace") or [])[:6]),
        })
    elif reg == "NO_BRREG":
        d = _req(f"https://data.brreg.no/enhetsregisteret/api/enheter?navn={urllib.parse.quote(q)}&size={limit}")
        for e in ((d.get("_embedded") or {}).get("enheter")) or []:
            out.append({
                "timestamp_utc": now_iso, "registry": reg, "entity_id": str(e.get("organisasjonsnummer") or ""),
                "legal_name": str(e.get("navn") or ""), "country": "NO",
                "status": "BANKRUPT" if e.get("konkurs") else "ACTIVE",
                "city": str((e.get("forretningsadresse") or {}).get("poststed") or ""),
                "activity_or_role": str((e.get("organisasjonsform") or {}).get("beskrivelse") or ""),
                "extra_details": f"employees={e.get('antallAnsatte', 0)} vat={e.get('registrertIMvaregisteret', False)}",
            })
    elif reg == "BR_CNPJ":
        cnpj = re.sub(r"\D", "", q)
        d = _req(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}")
        partners = ", ".join(p.get("nome_socio", "") for p in (d.get("qsa") or [])[:5])
        out.append({
            "timestamp_utc": now_iso, "registry": reg, "entity_id": str(d.get("cnpj") or cnpj),
            "legal_name": str(d.get("razao_social") or ""), "country": "BR",
            "status": str(d.get("descricao_situacao_cadastral") or ""), "city": f"{d.get('municipio','')}/{d.get('uf','')}",
            "activity_or_role": str(d.get("cnae_fiscal_descricao") or "")[:140], "extra_details": partners[:200],
        })
    elif reg == "GLEIF_LEI":
        d = _req(f"https://api.gleif.org/api/v1/lei-records?filter[entity.legalName]={urllib.parse.quote(q)}&page[size]={limit}")
        for rec in d.get("data") or []:
            ent = (rec.get("attributes") or {}).get("entity") or {}
            out.append({
                "timestamp_utc": now_iso, "registry": reg, "entity_id": str(rec.get("id") or ""),
                "legal_name": str((ent.get("legalName") or {}).get("name") or ""),
                "country": str((ent.get("headquartersAddress") or {}).get("country") or ""),
                "status": str(ent.get("status") or ""),
                "city": str((ent.get("headquartersAddress") or {}).get("city") or ""),
                "activity_or_role": str(ent.get("jurisdiction") or ""),
                "extra_details": str(((rec.get("attributes") or {}).get("registration") or {}).get("status") or ""),
            })
    else:
        d = _req(f"https://recherche-entreprises.api.gouv.fr/search?q={urllib.parse.quote(q)}&per_page={limit}")
        for c in d.get("results") or []:
            dirs = ", ".join(f"{x.get('prenoms','')} {x.get('nom') or x.get('denomination','')}".strip() for x in (c.get("dirigeants") or [])[:4])
            out.append({
                "timestamp_utc": now_iso, "registry": "FR_INSEE", "entity_id": str(c.get("siren") or ""),
                "legal_name": str(c.get("nom_complet") or ""), "country": "FR",
                "status": str(c.get("categorie_entreprise") or "ACTIVE"),
                "city": str((c.get("siege") or {}).get("libelle_commune") or ""),
                "activity_or_role": str(c.get("activite_principale") or ""), "extra_details": dirs[:200],
            })
    return out


async def run_apify() -> None:
    from apify import Actor  # type: ignore

    async with Actor:
        cfg = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        rows = collect_records(cfg)
        if not is_paying and len(rows) > 20:
            rows = rows[:20]
        for rec in rows:
            await Actor.push_data(rec)
            try:
                res = await Actor.charge(event_name="kyb-record", count=1)
                if getattr(res, "event_charge_limit_reached", False):
                    break
            except Exception:
                pass
        await Actor.set_status_message(f"Verified {len(rows)} cross-border KYB/VAT records.")


if __name__ == "__main__":
    if "--local" in sys.argv or not os.environ.get("APIFY_IS_AT_HOME"):
        out = collect_records({"registry": "FR_INSEE", "query": "mistral", "maxRecords": 3})
        print(json.dumps({"actor": "eu-latam-kyb-company-registry", "count": len(out), "top2": out[:2]}, indent=2))
    else:
        asyncio.run(run_apify())
