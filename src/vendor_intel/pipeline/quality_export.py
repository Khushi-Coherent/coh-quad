"""Post-classification quality gate — export only market participants."""
from __future__ import annotations

import json
import re
from typing import Any

from vendor_intel.pipeline.entity_gate import reject_reason

_PHARMA_OFF_TOPIC = re.compile(
    r"\b(?:pharma|pharmaceutical|cdmo|formulation|dosage|gmp\s+certif|"
    r"firstwordpharma|emergobyul|mai-cdmo|mrchub|markspark)\b",
    re.I,
)

_CONSULTING_ONLY = re.compile(
    r"\b(?:consulting|advisory|market\s+research|intelligence\s+platform|"
    r"valuespectrum|sgsystems)\b",
    re.I,
)


def _market_terms(query_context: dict[str, Any], scope: dict[str, Any] | None) -> list[str]:
    terms: list[str] = []
    for key in ("industry",):
        raw = str(query_context.get(key) or "")
        terms.extend(re.findall(r"[a-z]{4,}", raw.lower()))
    if scope:
        for field in ("relevance_keywords", "industry_terms"):
            for t in scope.get(field) or []:
                s = str(t).strip().lower()
                if len(s) >= 4:
                    terms.append(s)
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:24]


def _blob(verdict: dict[str, Any], smart_data: dict[str, Any]) -> str:
    parts = [
        str(verdict.get("company") or ""),
        str(verdict.get("domain") or ""),
        json.dumps(verdict.get("signals") or {}),
        json.dumps(smart_data or {}),
    ]
    return " ".join(parts).lower()


def _has_usable_enrichment(smart_data: dict[str, Any]) -> bool:
    if not smart_data or smart_data.get("error") == "no_crawl":
        return False
    err = str(smart_data.get("error") or "")
    if err in ("thin_content", "ssc_failed") and not smart_data.get("pages"):
        return False
    pages = smart_data.get("pages") or []
    if pages and isinstance(pages[0], dict) and len(str(pages[0].get("text") or "")) >= 120:
        return True
    data = smart_data.get("data") or {}
    if isinstance(data, dict) and len(json.dumps(data)) > 100:
        return True
    return False


def _export_strictness(query_context: dict[str, Any]) -> tuple[float, float, float]:
    """Return (min_confidence, thin_crawl_conf_floor, weak_fit_floor)."""
    from vendor_intel.pipeline.geo_limits import is_global_geography

    country = str(query_context.get("country") or "global")
    if is_global_geography(country):
        return 0.50, 0.65, 0.48
    return 0.52, 0.72, 0.55


def score_export_row(
    verdict: dict[str, Any],
    smart_data: dict[str, Any],
    query_context: dict[str, Any],
    *,
    scope: dict[str, Any] | None = None,
    is_seed: bool = False,
) -> tuple[float, str]:
    """
    Return (quality_score 0-1, reject_reason or '').
    """
    name = str(verdict.get("company") or "")
    domain = str(verdict.get("domain") or "")
    text = _blob(verdict, smart_data)

    gate = reject_reason(name, domain, text=text)
    if gate:
        return 0.0, gate

    if not verdict.get("is_relevant"):
        return 0.0, "not_relevant"

    conf = float(verdict.get("confidence") or 0)
    min_conf, thin_floor, weak_floor = _export_strictness(query_context)
    if conf < min_conf:
        return 0.0, "low_confidence"

    sig = verdict.get("signals") or {}
    market_terms = _market_terms(query_context, scope)
    industry = str(query_context.get("industry") or "").lower()
    market_hit = bool(sig.get("industry_match")) or any(t in text for t in market_terms if len(t) >= 5)

    if _PHARMA_OFF_TOPIC.search(text) and "pharma" not in industry and "pharmaceutical" not in industry:
        return 0.0, "off_topic_pharma"

    if _CONSULTING_ONLY.search(text) and not market_hit and not is_seed:
        return 0.0, "consulting_not_participant"

    role = str(verdict.get("role") or "")
    if role == "Research / Consulting" and not market_hit and not is_seed:
        return 0.0, "research_not_participant"

    usable = _has_usable_enrichment(smart_data)
    if not usable and not is_seed and conf < thin_floor:
        return 0.0, "no_usable_website_content"

    if is_seed:
        return min(0.95, conf + 0.1), ""

    score = conf * 0.5
    if market_hit:
        score += 0.25
    if usable:
        score += 0.15
    if sig.get("is_manufacturer") or sig.get("is_supplier") or sig.get("is_distributor"):
        score += 0.1
    if role == "Industry Body":
        score = min(score, 0.55)

    if score < weak_floor and not market_hit:
        return score, "weak_market_fit"

    return min(1.0, score), ""


def filter_for_export(
    classified: list[dict[str, Any]],
    enriched: dict[str, Any],
    query_context: dict[str, Any],
    *,
    scope: dict[str, Any] | None = None,
    seed_domains: set[str] | None = None,
    min_rows: int = 25,
    max_rows: int = 65,
    min_quality: float = 0.55,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (export_rows, rejected_rows)."""
    seed_domains = seed_domains or set()
    scored: list[tuple[float, dict[str, Any]]] = []
    rejected: list[dict[str, Any]] = []

    for v in classified:
        dom = str(v.get("domain") or "").lower()
        name = str(v.get("company") or "")
        smart = enriched.get(name) or enriched.get(dom) or {}
        is_seed = dom in seed_domains
        q, reason = score_export_row(
            v, smart, query_context, scope=scope, is_seed=is_seed
        )
        row = {**v, "quality_score": round(q, 3)}
        if reason:
            row["export_reject"] = reason
            rejected.append(row)
            continue
        if q < min_quality:
            row["export_reject"] = "below_quality_threshold"
            rejected.append(row)
            continue
        scored.append((q, row))

    scored.sort(key=lambda x: x[0], reverse=True)
    export = [r for _, r in scored[:max_rows]]

    if len(export) < min_rows:
        for q, r in scored[len(export) :]:
            if len(export) >= min_rows:
                break
            if q >= 0.48 and r.get("is_relevant"):
                export.append(r)

    return export, rejected
