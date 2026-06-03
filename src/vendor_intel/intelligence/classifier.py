"""Phase 4 — LLM classification using smart_crawl data + rule signals."""
from __future__ import annotations

import json
import re
from typing import Any

from vendor_intel.clients.claude import ClaudeClient
from vendor_intel.config import Settings
from vendor_intel.intelligence.signal_extractor import extract_signals

_SYSTEM = """You classify companies for market landscape research.
Use ONLY the provided company info, crawl summary, signals, and query context.
Return JSON only with this exact shape:
{
  "company": "canonical name",
  "domain": "domain.com",
  "is_relevant": true or false,
  "role": "Manufacturer" or "Supplier" or "Distributor" or "Research / Consulting" or "Industry Body",
  "country_match": true or false,
  "confidence": 0.0 to 1.0
}
is_relevant=true for real operating companies in the target industry (e.g. chemical/plastic producers).
is_relevant=false for news sites, market research reports, directories, academia, stock tickers.
role MUST be one of: Manufacturer, Supplier, Distributor, Research / Consulting, Industry Body (never Other).
Set is_relevant=false for news, directories, market reports, government, universities, marketplaces."""

_SYSTEM_QUALITY = """You classify companies for a market landscape (QUALITY mode).
Return JSON only with the schema given.
Target: companies that participate in the market named in query_context (producers, suppliers, distributors, feedstock, polymers).
is_relevant=true for real operating companies in the value chain: petrochemical/chemical/plastic/energy firms that make or supply ethylene, polymers, biofuels, or related chemicals — even if the homepage does not say the exact product phrase.
is_relevant=false ONLY for clear non-participants: news sites, market research reports, directories, universities, government, marketplaces, pure consultancies.
role MUST be one of: Manufacturer, Supplier, Distributor, Research / Consulting, Industry Body.
Use confidence 0.75+ when the site clearly describes manufacturing/supply; 0.55-0.74 when plausible chemical company but thin page; below 0.5 only for non-companies."""

_VALID_ROLES = frozenset(
    {
        "Manufacturer",
        "Supplier",
        "Distributor",
        "Research / Consulting",
        "Industry Body",
    }
)

_SYSTEM_RECALL = """You classify companies for a BROAD market landscape list (recall mode).
Include companies that might be tangentially related — noise is acceptable.
Return JSON only with this exact shape:
{
  "company": "canonical name",
  "domain": "domain.com",
  "is_relevant": true or false,
  "role": "Manufacturer" or "Distributor" or "Supplier" or "Other",
  "country_match": true or false,
  "confidence": 0.0 to 1.0
}
Set is_relevant=true for almost any real company website (chemical, plastic, sugar, ethanol, energy, ag, trade).
Only set is_relevant=false for obvious non-companies: news-only, pure directories, Wikipedia, stock quote pages."""

_HARD_BLOCK_DOMAIN = re.compile(
    r"(wikipedia\.org|facebook\.com|twitter\.com|x\.com|instagram\.com|"
    r"youtube\.com|tiktok\.com|pinterest\.com)",
    re.I,
)

_MEDIA_RESEARCH_DOMAIN = re.compile(
    r"(researchgate|marketresearch|nasdaq|sphericalinsights|intentmarket|datainsights|"
    r"expertmarket|chemdive|chemanalyst|packaginginsights|process-worldwide|wikipedia|"
    r"worldatlas|bloomberg|handwiki|geocountries|marketizer|industrysourcing|indexbox|"
    r"emergenresearch|coherentmarketinsights|freyrsolutions|travelbrazil|nationsonline|"
    r"bakingbusiness|materialpalette|theclimatedrive|masuuglobal|"
    r"linkedin|facebook|medium\.com|substack|\.edu$|\.gov\.br$|brazil\.gov)",
    re.I,
)

_ROLE_FROM_DOMAIN: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"distribu|wholesale|supplier|trader|trading", re.I), "Distributor"),
    (re.compile(r"export|import|trade\b", re.I), "Supplier"),
    (re.compile(r"university|unicamp|fapesp|cnpem|\.edu|lab\b|agencia\.", re.I), "Research / Consulting"),
    (re.compile(r"consortium|sugarcane\.org|biconsortium|unica|association", re.I), "Industry Body"),
    (re.compile(r"braskem|dow\.|solvay|raizen|oxiteno|petro|manufactur|plant|ethylene", re.I), "Manufacturer"),
]

_CHEM_COMPANY_HINT = re.compile(
    r"\b(?:braskem|dow|raizen|oxiteno|solvay|arkema|sabic|neste|basf|indorama|lyondell|"
    r"mitsubishi|totalenergies|biotimize|biopoly|petro|chem|plastic|"
    r"ethylene|polymer|resin|industr|manufactur|bio-?based|green\s+ethylene|renewable)\b",
    re.I,
)

_VALUE_CHAIN_MARKET = re.compile(
    r"\b(?:ethylene|bio[\s-]?based|renewable\s+chem|green\s+ethylene|polymer|petro|"
    r"plastic|bioethanol|feedstock|chemical)\b",
    re.I,
)


def _crawl_failed(smart_data: dict[str, Any]) -> bool:
    if smart_data.get("error"):
        return True
    data = smart_data.get("data")
    if not data:
        return True
    if isinstance(data, dict) and len(json.dumps(data)) < 80:
        return True
    return False


def _domain_is_media_or_research(domain: str) -> bool:
    low = (domain or "").lower()
    return bool(_MEDIA_RESEARCH_DOMAIN.search(low))


def _infer_role_from_name_domain(name: str, domain: str) -> str:
    blob = f"{name} {domain}"
    for pat, role in _ROLE_FROM_DOMAIN:
        if pat.search(blob):
            return role
    return "Manufacturer"


def _market_is_chemical(query_context: dict[str, Any]) -> bool:
    blob = " ".join(
        [
            str(query_context.get("industry") or ""),
            str(query_context.get("market") or ""),
            " ".join(str(k) for k in (query_context.get("plan_keywords") or [])),
        ]
    ).lower()
    return bool(_VALUE_CHAIN_MARKET.search(blob))


def _apply_quality_relevance_boost(
    result: dict[str, Any],
    *,
    name: str,
    domain: str,
    signals: dict[str, Any],
    query_context: dict[str, Any],
    is_seed: bool,
) -> dict[str, Any]:
    """Seeds and plausible chemical participants should not be dropped at 0.50 default."""
    from vendor_intel.discovery.company_registry import is_registry_company

    scope = query_context.get("scope") if isinstance(query_context.get("scope"), dict) else None
    registry = is_seed or is_registry_company(name, scope)
    chemical_market = _market_is_chemical(query_context)
    blob_ok = _looks_like_industrial_company(name, domain)
    participant = bool(
        signals.get("industry_match")
        or signals.get("is_manufacturer")
        or signals.get("is_supplier")
        or signals.get("is_distributor")
        or blob_ok
    )

    if registry:
        result["is_relevant"] = True
        result["confidence"] = max(float(result.get("confidence") or 0), 0.78)
        return result

    if not chemical_market:
        return result

    if participant and not result.get("is_relevant"):
        conf = float(result.get("confidence") or 0)
        if conf >= 0.35 or signals.get("is_manufacturer"):
            result["is_relevant"] = True
            result["confidence"] = max(conf, 0.62 if signals.get("industry_match") else 0.55)

    if result.get("is_relevant") and participant:
        result["confidence"] = max(float(result.get("confidence") or 0), 0.58)

    return result


def _looks_like_industrial_company(name: str, domain: str) -> bool:
    blob = f"{name} {domain}".lower()
    if _domain_is_media_or_research(domain):
        return False
    if _CHEM_COMPANY_HINT.search(blob):
        return True
    if any(x in domain for x in (".com.br", "petro", "chem", "plastic", "poly", "bio")):
        return True
    return False


def _rule_fallback_recall(
    company: dict[str, str],
    smart_data: dict[str, Any],
    query_context: dict[str, Any],
) -> dict[str, Any]:
    """Permissive fallback — keep almost all discovered companies."""
    name = company.get("name") or ""
    domain = company.get("domain") or ""
    if _HARD_BLOCK_DOMAIN.search(domain or ""):
        return {
            "company": name,
            "domain": domain,
            "is_relevant": False,
            "role": "Other",
            "country_match": False,
            "confidence": 0.9,
        }

    industry_kws = list(query_context.get("functions") or []) + [query_context.get("industry") or ""]
    sig = extract_signals(smart_data, industry_keywords=industry_kws)
    crawl_ok = not _crawl_failed(smart_data)
    blob = _flatten_blob(smart_data, name, domain)

    relevant = True
    if sig.get("is_manufacturer"):
        role = "Manufacturer"
    elif sig.get("is_distributor"):
        role = "Distributor"
    elif sig.get("is_supplier"):
        role = "Supplier"
    else:
        role = _infer_role_from_name_domain(name, domain)

    country = (query_context.get("country") or "").strip().lower()
    country_match = (
        not country
        or country == "global"
        or country in blob
        or (country == "brazil" and ".br" in domain)
    )
    conf = 0.75 if crawl_ok and sig.get("industry_match") else (0.6 if crawl_ok else 0.5)

    return {
        "company": name,
        "domain": domain,
        "is_relevant": relevant,
        "role": role,
        "country_match": country_match,
        "confidence": conf,
    }


def _flatten_blob(smart_data: dict[str, Any], name: str, domain: str) -> str:
    return (json.dumps(smart_data).lower() + f" {name} {domain}").lower()


def _rule_fallback(
    company: dict[str, str],
    smart_data: dict[str, Any],
    query_context: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic fallback when LLM unavailable or crawl failed."""
    name = company.get("name") or ""
    domain = company.get("domain") or ""
    industry_kws = list(query_context.get("functions") or []) + [query_context.get("industry") or ""]
    sig = extract_signals(smart_data, industry_keywords=industry_kws)

    if _domain_is_media_or_research(domain):
        return {
            "company": name,
            "domain": domain,
            "is_relevant": False,
            "role": "Research / Consulting",
            "country_match": False,
            "confidence": 0.85,
        }

    crawl_ok = not _crawl_failed(smart_data)
    relevant = crawl_ok and len(json.dumps(smart_data.get("data") or {})) > 80
    if sig.get("industry_match"):
        relevant = True

    # Quality mode: do not mark relevant on name alone without content (reduces junk)
    if not crawl_ok and _looks_like_industrial_company(name, domain):
        if sig.get("industry_match"):
            relevant = True
        else:
            relevant = False

    if sig.get("is_manufacturer"):
        role = "Manufacturer"
    elif sig.get("is_distributor"):
        role = "Distributor"
    elif sig.get("is_supplier"):
        role = "Supplier"
    elif _looks_like_industrial_company(name, domain):
        role = _infer_role_from_name_domain(name, domain)
    elif re.search(r"consortium|association|council|federation", blob, re.I):
        role = "Industry Body"
    elif re.search(r"consult|advisory|research|insights", blob, re.I):
        role = "Research / Consulting"
    else:
        role = "Supplier"

    country = (query_context.get("country") or "").strip().lower()
    blob = json.dumps(smart_data).lower() + " " + domain.lower()
    country_match = (
        not country
        or country == "global"
        or country in blob
        or (country == "brazil" and ".br" in domain)
    )

    conf = 0.72 if relevant and crawl_ok else (0.55 if relevant else 0.25)

    return {
        "company": name,
        "domain": domain,
        "is_relevant": relevant,
        "role": role,
        "country_match": country_match,
        "confidence": conf,
    }


def _smart_summary(smart_data: dict[str, Any], max_chars: int = 2500) -> str:
    if not smart_data:
        return ""
    if smart_data.get("error"):
        return f"crawl_error: {smart_data.get('error')}"
    data = smart_data.get("data") or {}
    try:
        text = json.dumps(data, ensure_ascii=False)[:max_chars]
    except Exception:
        text = str(data)[:max_chars]
    return text


async def classify_company(
    company: dict[str, str],
    smart_data: dict[str, Any],
    query_context: dict[str, Any],
    *,
    settings: Settings | None = None,
    client: ClaudeClient | None = None,
    recall_mode: bool = False,
    quality_mode: bool = False,
    is_seed: bool = False,
) -> dict[str, Any]:
    """
    Classify one company.

    company: {name, domain}
    query_context: {industry, country, functions: list[str]}
    """
    settings = settings or Settings.load()
    recall_mode = recall_mode or bool(getattr(settings, "pipeline_recall_mode", False))
    profile = str(getattr(settings, "pipeline_profile", "quality") or "quality")
    quality_mode = quality_mode or (
        not recall_mode and profile in ("quality", "balanced")
    )
    name = str(company.get("name") or "").strip()
    domain = str(company.get("domain") or "").strip()

    from vendor_intel.pipeline.entity_gate import reject_reason as entity_reject

    gate = entity_reject(name, domain, text=_smart_summary(smart_data))
    if gate:
        return {
            "company": name,
            "domain": domain,
            "is_relevant": False,
            "role": "Research / Consulting",
            "country_match": False,
            "confidence": 0.9,
            "reject_reason": gate,
        }

    if recall_mode and _HARD_BLOCK_DOMAIN.search(domain):
        return _rule_fallback_recall(company, smart_data, query_context)

    if not recall_mode and _domain_is_media_or_research(domain):
        return _rule_fallback(company, smart_data, query_context)

    industry_kws = list(query_context.get("plan_keywords") or []) or list(
        query_context.get("functions") or []
    ) + [query_context.get("industry") or ""]
    signals = extract_signals(smart_data, industry_keywords=industry_kws)

    client = client or ClaudeClient(settings)

    if recall_mode and not client.available:
        return _rule_fallback_recall(company, smart_data, query_context)

    if recall_mode:
        system = _SYSTEM_RECALL
    elif quality_mode:
        system = _SYSTEM_QUALITY
    else:
        system = _SYSTEM

    # Quality: thin crawl — only seeds or strong industry signals get LLM; others rejected
    if quality_mode and _crawl_failed(smart_data) and not is_seed:
        if not signals.get("industry_match") and not _looks_like_industrial_company(name, domain):
            print(f"  [classify] {name[:35]} — thin crawl, skip (quality)", flush=True)
            return {
                "company": name,
                "domain": domain,
                "is_relevant": False,
                "role": _infer_role_from_name_domain(name, domain),
                "country_match": False,
                "confidence": 0.25,
            }
        if not client.available:
            return _rule_fallback(company, smart_data, query_context)

    if _crawl_failed(smart_data) and client.available and not recall_mode and not quality_mode:
        print(f"  [classify] {name[:35]} — crawl thin, LLM classify (name/domain)", flush=True)
        user = json.dumps(
            {
                "company": {"name": name, "domain": domain},
                "query_context": query_context,
                "signals": signals,
                "crawl_summary": _smart_summary(smart_data) or "no_website_content",
                "note": "Classify from company name and domain when crawl data is missing.",
            },
            indent=2,
        )[:6000]
        try:
            raw = client.complete_json(_SYSTEM, user, max_tokens=512)
            out = raw if isinstance(raw, dict) else {}
            co_out = out.get("company")
            if isinstance(co_out, dict):
                co_out = co_out.get("name") or name
            result = {
                "company": str(co_out or name).strip(),
                "domain": str(out.get("domain") or domain),
                "is_relevant": bool(out.get("is_relevant")),
                "role": str(out.get("role") or "Other"),
                "country_match": bool(out.get("country_match")),
                "confidence": float(out.get("confidence") or 0.45),
            }
            if result["role"] not in _VALID_ROLES:
                result["role"] = _infer_role_from_name_domain(name, domain)
            result["confidence"] = min(result["confidence"], 0.65)
            from vendor_intel.pipeline.llm_meter import get_meter

            get_meter().add_classify()
            if quality_mode:
                result = _apply_quality_relevance_boost(
                    result,
                    name=name,
                    domain=domain,
                    signals=signals,
                    query_context=query_context,
                    is_seed=is_seed,
                )
            print(
                f"  [classify] {name[:35]} → relevant={result['is_relevant']} "
                f"role={result['role']} conf={result['confidence']:.2f} (thin)",
                flush=True,
            )
            return result
        except Exception as exc:
            print(f"  [classify] thin LLM failed for {name[:40]}: {exc}", flush=True)

    if _crawl_failed(smart_data) and recall_mode:
        fb = _rule_fallback_recall(company, smart_data, query_context)
        print(
            f"  [classify] {name[:35]} → relevant={fb['is_relevant']} "
            f"role={fb['role']} conf={fb['confidence']:.2f} (recall)",
            flush=True,
        )
        return fb

    if _crawl_failed(smart_data):
        print(f"  [classify] {name[:35]} — crawl thin, using rules", flush=True)
        fb = _rule_fallback(company, smart_data, query_context)
        if quality_mode:
            fb = _apply_quality_relevance_boost(
                fb,
                name=name,
                domain=domain,
                signals=signals,
                query_context=query_context,
                is_seed=is_seed,
            )
        return fb

    if not client.available:
        print(f"  [classify] LLM off — rule fallback for {name[:40]}", flush=True)
        return (
            _rule_fallback_recall(company, smart_data, query_context)
            if recall_mode
            else _rule_fallback(company, smart_data, query_context)
        )

    user = json.dumps(
        {
            "company": {"name": name, "domain": domain},
            "query_context": query_context,
            "signals": signals,
            "crawl_summary": _smart_summary(smart_data),
            "recall_mode": recall_mode,
            "quality_mode": quality_mode,
            "is_seed": is_seed,
            "note": (
                "Phase 1 seed or discovered chemical company — treat as market participant "
                "unless the site is clearly news/directory/research-only."
                if (is_seed or _market_is_chemical(query_context))
                else ""
            ),
        },
        indent=2,
    )[:6000]

    try:
        raw = client.complete_json(system, user, max_tokens=512)
        out = raw if isinstance(raw, dict) else {}
        co_out = out.get("company")
        if isinstance(co_out, dict):
            co_out = co_out.get("name") or name
        result = {
            "company": str(co_out or name).strip(),
            "domain": str(out.get("domain") or domain),
            "is_relevant": bool(out.get("is_relevant")),
            "role": str(out.get("role") or "Other"),
            "country_match": bool(out.get("country_match")),
            "confidence": float(out.get("confidence") or 0.5),
        }
        if recall_mode and not result["is_relevant"] and _looks_like_industrial_company(name, domain):
            result["is_relevant"] = True
            result["confidence"] = max(result["confidence"], 0.45)
        if recall_mode and result["is_relevant"] is False and not _HARD_BLOCK_DOMAIN.search(domain):
            result["is_relevant"] = True
            result["confidence"] = max(result["confidence"], 0.4)
        result = _apply_quality_relevance_boost(
            result,
            name=name,
            domain=domain,
            signals=signals,
            query_context=query_context,
            is_seed=is_seed,
        )
        if quality_mode and result["is_relevant"] and not is_seed:
            if (
                not signals.get("industry_match")
                and float(result["confidence"]) < 0.55
                and not (
                    signals.get("is_manufacturer")
                    or signals.get("is_supplier")
                    or signals.get("is_distributor")
                )
                and not _looks_like_industrial_company(name, domain)
            ):
                result["is_relevant"] = False
                result["confidence"] = min(float(result["confidence"]), 0.4)
        if result["role"] not in _VALID_ROLES:
            result["role"] = _infer_role_from_name_domain(name, domain)
        from vendor_intel.pipeline.llm_meter import get_meter

        get_meter().add_classify()
        tag = " recall" if recall_mode else ""
        print(
            f"  [classify] {name[:35]} → relevant={result['is_relevant']} "
            f"role={result['role']} conf={result['confidence']:.2f}{tag}",
            flush=True,
        )
        return result
    except Exception as exc:
        print(f"  [classify] LLM failed for {name[:40]}: {exc}", flush=True)
        fb = (
            _rule_fallback_recall(company, smart_data, query_context)
            if recall_mode
            else _rule_fallback(company, smart_data, query_context)
        )
        if quality_mode:
            fb = _apply_quality_relevance_boost(
                fb,
                name=name,
                domain=domain,
                signals=signals,
                query_context=query_context,
                is_seed=is_seed,
            )
        elif not recall_mode:
            fb["confidence"] = min(float(fb["confidence"]), 0.4)
        return fb
