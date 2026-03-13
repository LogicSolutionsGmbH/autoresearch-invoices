"""
Autoresearch entity resolution script. Single-file.
The agent modifies this file to experiment with different strategies.
Usage: uv run resolve.py
"""

import json
import os
import re
import time
from pathlib import Path

import httpx
from rapidfuzz import fuzz

from prepare import load_company_registry, load_split, evaluate, print_metrics

# ---------------------------------------------------------------------------
# Hyperparameters (edit these directly, no CLI flags needed)
# ---------------------------------------------------------------------------

OPENROUTER_MODEL = "google/gemma-3-12b-it:free"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
CONFIDENCE_THRESHOLD = 80.0

WEIGHTS = {
    "tax_id": 40,
    "eori": 35,
    "entity_name": 20,
    "country_code": 3,
    "city": 2,
}
FUZZY_NAME_MIN_SCORE = 70

LEGAL_SUFFIXES = [
    "S.A. DE C.V.", "SA DE CV", "S. DE R.L. DE C.V.",
    "S.A.S.", "S.A.", "GMBH & CO. KG", "GMBH & CO KG", "GMBH",
    "AG", "A/S", "B.V.", "N.V.", "OY", "AB",
    "LLC", "LTD", "LIMITED", "INC", "INCORPORATED",
    "CORP", "CORPORATION", "CO", "PLC", "PTY LTD",
    "S.R.L.", "SRL", "S.L.", "SAS", "SARL", "KK", "PTE LTD",
]

# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def normalize_id(value):
    if not value:
        return ""
    return re.sub(r"[\s.\-]", "", value).upper()


def normalize_name(name):
    if not name:
        return ""
    name = name.upper().strip()
    for suffix in sorted(LEGAL_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip().rstrip(",").strip()
            break
    return name

# ---------------------------------------------------------------------------
# Company registry index
# ---------------------------------------------------------------------------

class CompanyIndex:
    def __init__(self, companies):
        self.by_tax_id = {}
        self.by_eori = {}
        self.by_entity_id = {}
        self.all_companies = companies

        for c in companies:
            eid = str(c.get("entity_id", ""))
            if eid:
                self.by_entity_id.setdefault(eid, []).append(c)
            tax_id = normalize_id(c.get("tax_id"))
            if tax_id:
                self.by_tax_id.setdefault(tax_id, []).append(c)
            eori = normalize_id(c.get("eori"))
            if eori:
                self.by_eori.setdefault(eori, []).append(c)

    def lookup_tax_id(self, tax_id):
        n = normalize_id(tax_id)
        return self.by_tax_id.get(n, []) if n else []

    def lookup_eori(self, eori):
        n = normalize_id(eori)
        return self.by_eori.get(n, []) if n else []

    def fuzzy_name_search(self, name, limit=10):
        if not name:
            return []
        norm_query = normalize_name(name)
        if not norm_query:
            return []
        seen = {}
        for c in self.all_companies:
            eid = str(c.get("entity_id", ""))
            norm_name = normalize_name(c.get("entity_name", ""))
            if not norm_name:
                continue
            score = fuzz.token_set_ratio(norm_query, norm_name)
            if score >= FUZZY_NAME_MIN_SCORE:
                if eid not in seen or score > seen[eid][1]:
                    seen[eid] = (c, score)
        ranked = sorted(seen.values(), key=lambda x: -x[1])
        return ranked[:limit]

# ---------------------------------------------------------------------------
# Signal extraction — Phase 1
# ---------------------------------------------------------------------------

def extract_signals_llm(markdown):
    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key:
        return extract_signals_regex(markdown)

    prompt = f"""Extract the invoice issuer (seller/supplier) and recipient (buyer/customer) from this document.

For each party, extract:
- entity_name: the company name exactly as written
- tax_id: tax identification number (CIF, NIF, VAT, RFC, EIN, etc.)
- eori: EORI number if present
- country_code: ISO 2-letter country code
- city: city name

Return ONLY valid JSON, no markdown fences:
{{"issuer": {{"entity_name": "", "tax_id": "", "eori": "", "country_code": "", "city": ""}}, "recipient": {{"entity_name": "", "tax_id": "", "eori": "", "country_code": "", "city": ""}}}}

Document:
{markdown[:4000]}"""

    try:
        resp = httpx.post(
            f"{OPENROUTER_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENROUTER_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
                "max_tokens": 500,
            },
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        content = re.sub(r"^```json?\s*", "", content.strip())
        content = re.sub(r"\s*```$", "", content.strip())
        result = json.loads(content)
        usage = data.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
        result["cost_usd"] = (input_tokens * 0.0000001) + (output_tokens * 0.0000003)
        return result
    except Exception as e:
        print(f"  LLM extraction failed: {e}")
        return extract_signals_regex(markdown)


def extract_signals_regex(markdown):
    signals = {
        "issuer": {"entity_name": "", "tax_id": "", "eori": "", "country_code": "", "city": ""},
        "recipient": {"entity_name": "", "tax_id": "", "eori": "", "country_code": "", "city": ""},
        "cost_usd": 0.0,
    }
    tax_patterns = [
        r"(?:CIF|NIF|RFC|VAT|Tax\s*ID|R\.?F\.?C\.?)[:\s]*([A-Z0-9][\w\-\.]{4,18})",
        r"(?:EORI)[:\s]*([A-Z]{2}\w{6,15})",
    ]
    tax_ids_found = []
    for pattern in tax_patterns:
        tax_ids_found.extend(re.findall(pattern, markdown, re.IGNORECASE))
    if len(tax_ids_found) >= 1:
        signals["issuer"]["tax_id"] = tax_ids_found[0]
    if len(tax_ids_found) >= 2:
        signals["recipient"]["tax_id"] = tax_ids_found[1]
    return signals

# ---------------------------------------------------------------------------
# Entity resolution — Phase 2
# ---------------------------------------------------------------------------

def resolve_single(signals, index):
    if not signals:
        return None, 0.0

    best_id = None
    best_score = 0.0

    # Strategy 1: Exact tax_id match
    tax_id = signals.get("tax_id", "")
    if tax_id:
        matches = index.lookup_tax_id(tax_id)
        if len(matches) == 1:
            return int(matches[0]["entity_id"]), 100.0
        elif len(matches) > 1 and signals.get("entity_name"):
            for m in matches:
                ns = fuzz.token_set_ratio(
                    normalize_name(signals["entity_name"]),
                    normalize_name(m.get("entity_name", "")),
                )
                combined = WEIGHTS["tax_id"] + (ns / 100) * WEIGHTS["entity_name"]
                if combined > best_score:
                    best_score = combined
                    best_id = int(m["entity_id"])
            if best_id:
                return best_id, min(95.0, best_score)

    # Strategy 2: Exact EORI match
    eori = signals.get("eori", "")
    if eori:
        matches = index.lookup_eori(eori)
        if len(matches) == 1:
            return int(matches[0]["entity_id"]), 95.0
        elif len(matches) > 1 and signals.get("entity_name"):
            for m in matches:
                ns = fuzz.token_set_ratio(
                    normalize_name(signals["entity_name"]),
                    normalize_name(m.get("entity_name", "")),
                )
                combined = WEIGHTS["eori"] + (ns / 100) * WEIGHTS["entity_name"]
                if combined > best_score:
                    best_score = combined
                    best_id = int(m["entity_id"])
            if best_id:
                return best_id, min(90.0, best_score)

    # Strategy 3: Fuzzy name match
    entity_name = signals.get("entity_name", "")
    if entity_name:
        fuzzy_matches = index.fuzzy_name_search(entity_name, limit=5)
        if fuzzy_matches:
            top_match, top_score = fuzzy_matches[0]
            confidence = (top_score / 100) * WEIGHTS["entity_name"]
            if signals.get("country_code") and top_match.get("country_code"):
                if signals["country_code"].upper() == top_match["country_code"].upper():
                    confidence += WEIGHTS["country_code"]
            if signals.get("city") and top_match.get("city"):
                if fuzz.ratio(signals["city"].upper(), (top_match.get("city") or "").upper()) > 80:
                    confidence += WEIGHTS["city"]
            confidence = (confidence / sum(WEIGHTS.values())) * 100
            if confidence > best_score:
                best_id = int(top_match["entity_id"])
                best_score = confidence

    return best_id, round(best_score, 2)


def resolve_address(issuer_id, signals, index):
    if issuer_id is None:
        return None
    entries = index.by_entity_id.get(str(issuer_id), [])
    address_ids = [e.get("address_id") for e in entries if e.get("address_id")]
    if not address_ids:
        return None
    if len(address_ids) == 1:
        return int(address_ids[0])
    if signals.get("city"):
        for entry in entries:
            if entry.get("city") and entry.get("address_id"):
                if fuzz.ratio(signals["city"].upper(), entry["city"].upper()) > 80:
                    return int(entry["address_id"])
    return int(address_ids[0])

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def process_invoice(invoice, index):
    md_path = invoice.get("markdown_path", "")
    if not md_path or not Path(md_path).exists():
        return {
            "invoice_id": invoice["invoice_id"],
            "predicted_issuer_id": None,
            "predicted_recipient_id": None,
            "predicted_issuer_address_id": None,
            "issuer_confidence": 0.0,
            "recipient_confidence": 0.0,
            "confidence_threshold": CONFIDENCE_THRESHOLD,
            "cost_usd": 0.0,
        }

    markdown = Path(md_path).read_text(encoding="utf-8")
    signals = extract_signals_llm(markdown)

    issuer_id, issuer_conf = resolve_single(signals.get("issuer", {}), index)
    recipient_id, recipient_conf = resolve_single(signals.get("recipient", {}), index)
    address_id = resolve_address(issuer_id, signals.get("issuer", {}), index)

    return {
        "invoice_id": invoice["invoice_id"],
        "predicted_issuer_id": issuer_id,
        "predicted_recipient_id": recipient_id,
        "predicted_issuer_address_id": address_id,
        "issuer_confidence": issuer_conf,
        "recipient_confidence": recipient_conf,
        "confidence_threshold": CONFIDENCE_THRESHOLD,
        "cost_usd": signals.get("cost_usd", 0.0),
    }


t_start = time.time()

print("Loading company registry...")
companies = load_company_registry()
index = CompanyIndex(companies)
print(f"  {len(companies)} company rows indexed")
print(f"  {len(index.by_tax_id)} unique tax IDs")
print(f"  {len(index.by_eori)} unique EORIs")
print(f"  {len(index.by_entity_id)} unique entity IDs")

print("\nLoading validation set...")
val = load_split("val")
print(f"  {len(val)} invoices")

print("\nProcessing invoices...")
predictions = []
for i, invoice in enumerate(val):
    pred = process_invoice(invoice, index)
    predictions.append(pred)
    if (i + 1) % 50 == 0:
        print(f"  {i + 1}/{len(val)} processed")

elapsed = time.time() - t_start
print(f"\nAll {len(predictions)} invoices processed in {elapsed:.1f}s")

print("\nEvaluating...")
metrics = evaluate(predictions)
metrics["total_seconds"] = round(elapsed, 1)
metrics["model"] = OPENROUTER_MODEL
metrics["confidence_threshold"] = CONFIDENCE_THRESHOLD

print()
print_metrics(metrics)
