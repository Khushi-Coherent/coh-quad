"""Rule-based signals from smart_crawl output (no LLM)."""
from __future__ import annotations

import re
from typing import Any

_MANUFACTURER = re.compile(
    r"\b(?:manufactur(?:e|ing|er)|production\s+facility|plant\b|factory\b|"
    r"GMP\b|bulk\s+drug|API\b|formulation)\b",
    re.I,
)
_DISTRIBUTOR = re.compile(
    r"\b(?:distribut(?:or|ion)|wholesale|logistics\s+partner|supply\s+chain|"
    r"dealer|stockist|C&F\b)\b",
    re.I,
)
_SUPPLIER = re.compile(
    r"\b(?:supplier|vendor|procurement|sourcing|raw\s+material)\b",
    re.I,
)
_SERVICES = re.compile(
    r"\b(?:consulting|advisory|services?\s+provider|SaaS|software\s+solution)\b",
    re.I,
)
_PRODUCTS = re.compile(
    r"\b(?:products?|solutions?|portfolio|catalog|our\s+range|offerings?)\b",
    re.I,
)


def _flatten_smart_data(smart_data: dict[str, Any]) -> str:
    if not smart_data:
        return ""
    if smart_data.get("error") and not smart_data.get("data") and not smart_data.get("pages"):
        return ""
    parts: list[str] = []
    data = smart_data.get("data") or {}
    if isinstance(data, dict):
        for section in ("company", "business", "location", "intel"):
            block = data.get(section)
            if isinstance(block, dict):
                parts.append(str(block))
            elif block:
                parts.append(str(block))
        intel = data.get("intel")
        if isinstance(intel, dict) and intel.get("summary"):
            parts.append(str(intel.get("summary")))
    for page in smart_data.get("pages") or []:
        if isinstance(page, dict) and page.get("text"):
            parts.append(str(page.get("text"))[:8000])
    parts.append(str(smart_data.get("domain") or ""))
    return " ".join(parts).lower()


def _keyword_list(blob: str, limit: int = 24) -> list[str]:
    words = re.findall(r"[a-z]{4,}", blob)
    seen: set[str] = set()
    out: list[str] = []
    for w in words:
        if w in seen:
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def extract_signals(smart_data: dict[str, Any], *, industry_keywords: list[str] | None = None) -> dict[str, Any]:
    """
    Extract rule-based signals from smart_crawl output.

    Returns:
        has_products, is_manufacturer, is_distributor, is_supplier,
        is_services, keywords, industry_match
    """
    blob = _flatten_smart_data(smart_data or {})
    if len(blob) < 40:
        return {
            "has_products": False,
            "is_manufacturer": False,
            "is_distributor": False,
            "is_supplier": False,
            "is_services": False,
            "keywords": [],
            "industry_match": False,
        }

    industry_keywords = [str(k).strip().lower() for k in (industry_keywords or []) if str(k).strip()]
    # Match multi-word terms and tokens (bio-based ethylene, ethylene, sugarcane, etc.)
    industry_match = False
    for k in industry_keywords:
        if len(k) < 4:
            continue
        if k in blob or k.replace("-", " ") in blob or k.replace(" ", "-") in blob:
            industry_match = True
            break
    if not industry_match:
        for token in (
            "ethylene",
            "bioethylene",
            "bio-ethylene",
            "bio based",
            "bio-based",
            "green ethylene",
            "renewable ethylene",
            "biopolymer",
            "polyethylene",
            "petrochemical",
            "polymer",
            "bioethanol",
            "renewable fuel",
            "sustainable chemistry",
            "circular economy",
            "green chemistry",
        ):
            if token in blob:
                industry_match = True
                break

    return {
        "has_products": bool(_PRODUCTS.search(blob)),
        "is_manufacturer": bool(_MANUFACTURER.search(blob)),
        "is_distributor": bool(_DISTRIBUTOR.search(blob)),
        "is_supplier": bool(_SUPPLIER.search(blob)),
        "is_services": bool(_SERVICES.search(blob)),
        "keywords": _keyword_list(blob),
        "industry_match": industry_match,
    }
