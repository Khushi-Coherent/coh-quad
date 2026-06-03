"""Pipeline: Plan → Discovery → SSC enrich → Quality classify → CSV (~20 min)."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from vendor_intel.config import Settings
from vendor_intel.enrichment.smart_enrichment import clear_enrichment_cache, enrich_companies
from vendor_intel.intelligence.classifier import classify_company
from vendor_intel.intelligence.signal_extractor import extract_signals
from vendor_intel.phase1.runner import run_phase1
from vendor_intel.phase2.discovery_fast import run_phase2_fast
from vendor_intel.pipeline.entity_gate import filter_companies, reject_reason
from vendor_intel.pipeline.llm_meter import get_meter, reset_meter
from vendor_intel.pipeline.plan_seeds import load_scope_from_plan, merge_seeds_first
from vendor_intel.pipeline.csv_fields import extract_company_summary, format_data_sources
from vendor_intel.pipeline.quality_export import filter_for_export


def _build_query(query_context: dict[str, Any]) -> str:
    industry = str(query_context.get("industry") or "").strip()
    country = str(query_context.get("country") or "global").strip()
    functions = query_context.get("functions") or []
    fn = ", ".join(str(f) for f in functions[:5] if str(f).strip())
    parts = [p for p in [industry, f"in {country}" if country and country != "global" else "", fn] if p]
    return " ".join(parts).strip() or industry or "market companies"


def _industry_keywords(query_context: dict[str, Any], scope: dict[str, Any]) -> list[str]:
    kws: list[str] = []
    kws.append(str(query_context.get("industry") or ""))
    kws.extend(str(f) for f in query_context.get("functions") or [])
    for field in ("relevance_keywords", "industry_terms"):
        kws.extend(str(x) for x in (scope.get(field) or []))
    out: list[str] = []
    seen: set[str] = set()
    for k in kws:
        k = k.strip().lower()
        if len(k) >= 3 and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _profile_limits(
    settings: Settings, recall: bool, country: str | None = None
) -> tuple[int, int, float]:
    from vendor_intel.pipeline.geo_limits import pipeline_limits

    lim = pipeline_limits(settings, recall=recall, country=country)
    return int(lim["discover"]), int(lim["enrich"]), float(lim["min_conf"])


def _enrichment_source(smart_data: dict[str, Any]) -> str:
    if not smart_data:
        return "none"
    if smart_data.get("source"):
        return str(smart_data["source"])
    if smart_data.get("error"):
        return f"error:{smart_data.get('error')}"[:40]
    return "smart_crawl"


def _website_display(domain: str, smart_data: dict[str, Any]) -> str:
    dom = (domain or "").strip()
    if not dom:
        return ""
    data = smart_data.get("data") or {}
    if isinstance(data, dict):
        co = data.get("company") or {}
        if isinstance(co, dict) and co.get("website"):
            return str(co["website"])
    return dom if dom.startswith("http") else f"https://{dom}"


async def run_pipeline(
    query_context: dict[str, Any],
    settings: Settings | None = None,
    *,
    enrich_limit: int | None = None,
    classify_limit: int | None = None,
) -> dict[str, Any]:
    settings = settings or Settings.load()
    recall = bool(getattr(settings, "pipeline_recall_mode", False))
    profile = str(getattr(settings, "pipeline_profile", "quality") or "quality")
    quality = not recall and profile in ("quality", "balanced")
    country = str(query_context.get("country") or "global")
    from vendor_intel.pipeline.geo_limits import is_global_geography, pipeline_limits

    lim = pipeline_limits(settings, recall=recall, country=country)
    discover_cap, enrich_cap, min_conf = (
        int(lim["discover"]),
        int(lim["enrich"]),
        float(lim["min_conf"]),
    )
    classify_cap = classify_limit if classify_limit is not None else discover_cap
    enrich_cap = enrich_limit if enrich_limit is not None else enrich_cap
    export_max = int(lim["export_max"])
    export_min = int(lim["export_min"])
    min_quality = float(lim["min_quality"])
    geo_label = "global (higher volume)" if is_global_geography(country) else country

    reset_meter()
    t0 = time.perf_counter()
    query = _build_query(query_context)
    print(f"\n=== Pipeline start ===\n  Query: {query}", flush=True)
    print(
        f"  Profile: {profile}" + (" (recall/noisy)" if recall else " (quality)"),
        flush=True,
    )
    print(
        f"  Geography: {geo_label} — discover≤{discover_cap}, enrich≤{enrich_cap}, "
        f"export {export_min}–{export_max} rows",
        flush=True,
    )
    use_ssc = bool(getattr(settings, "pipeline_use_ssc", True)) and profile != "deep"
    print(f"  Enrichment: {'SSC server-side' if use_ssc else 'smart_crawl'}", flush=True)

    clear_enrichment_cache()

    print("  [pipeline] Phase 1 — query plan", flush=True)
    plan = await run_phase1(query, settings)
    get_meter().add_phase1()
    plan_path = plan.get("plan_path") or plan.get("output_path")
    scope = load_scope_from_plan(str(plan_path) if plan_path else None)
    industry_kws = _industry_keywords(query_context, scope)

    print("  [pipeline] Phase 2 — discovery + entity gate", flush=True)
    p2 = await run_phase2_fast(query, settings, phase1_plan_path=plan_path)
    companies: list[dict[str, str]] = list(p2.get("companies") or [])
    companies, seed_doms = merge_seeds_first(companies, scope)
    print(f"  [pipeline] {len(companies)} after seeds merge ({len(seed_doms)} seeds)", flush=True)

    if not recall:
        companies, rejected_p2 = filter_companies(companies)
        if rejected_p2:
            print(f"  [pipeline] entity_gate removed {len(rejected_p2)} non-participants", flush=True)

    cleaned: list[dict[str, str]] = []
    seen_dom: set[str] = set()
    for c in companies:
        dom = (c.get("domain") or "").strip().lower()
        name = (c.get("name") or "").strip()
        if not dom or not name or dom in seen_dom:
            continue
        seen_dom.add(dom)
        cleaned.append(c)

    from vendor_intel.utils.domain_corrections import fix_company_list

    top = fix_company_list(cleaned[:classify_cap], country=country, recall_mode=recall)
    print(f"  [pipeline] {len(top)} companies to process", flush=True)

    print("  [pipeline] Phase 3 — enrichment", flush=True)
    effective_enrich = min(len(top), enrich_cap)
    enrich_batch = top[:effective_enrich]
    enriched = await enrich_companies(
        enrich_batch,
        limit=effective_enrich,
        country=country,
        use_ssc=use_ssc,
    )

    print("  [pipeline] Phase 4 — classification (quality)", flush=True)
    from vendor_intel.clients.claude import ClaudeClient

    client = ClaudeClient(settings)
    classify_ctx = {
        **query_context,
        "plan_keywords": industry_kws,
        "scope": scope,
        "market": str(scope.get("market") or query_context.get("industry") or ""),
    }
    classified: list[dict[str, Any]] = []
    for c in top:
        name = c["name"]
        dom = c["domain"]
        smart_data = enriched.get(name) or enriched.get(dom) or {"error": "no_crawl", "data": {}}
        is_seed = dom in seed_doms or bool(c.get("is_seed"))
        signals = extract_signals(smart_data, industry_keywords=industry_kws)
        verdict = await classify_company(
            c,
            smart_data,
            classify_ctx,
            settings=settings,
            client=client,
            recall_mode=recall,
            quality_mode=quality,
            is_seed=is_seed,
        )
        verdict["signals"] = signals
        verdict["discovery_source"] = c.get("discovery_source", "search")
        verdict["enrichment_source"] = _enrichment_source(smart_data)
        verdict["website"] = _website_display(dom, smart_data)
        verdict["is_seed"] = is_seed
        verdict["company_summary"] = extract_company_summary(smart_data)
        verdict["data_sources"] = format_data_sources(
            str(c.get("discovery_source") or verdict.get("discovery_source") or ""),
            verdict["enrichment_source"],
            smart_data,
        )
        classified.append(verdict)

    if recall:
        final = [v for v in classified if float(v.get("confidence") or 0) >= min_conf]
        if not final:
            final = list(classified)
        export_rejected: list[dict[str, Any]] = []
    else:
        final, export_rejected = filter_for_export(
            classified,
            enriched,
            query_context,
            scope=scope,
            seed_domains=seed_doms,
            min_rows=export_min,
            max_rows=export_max,
            min_quality=min_quality,
        )

    final.sort(key=lambda x: float(x.get("quality_score") or x.get("confidence") or 0), reverse=True)

    elapsed = time.perf_counter() - t0
    meter = get_meter()
    llm_summary = meter.summary(
        provider=str(getattr(settings, "llm_provider", "opencode")),
        model=str(getattr(settings, "opencode_model", "")),
    )

    print(
        f"  [pipeline] {len(final)} exported (quality) of {len(classified)} classified",
        flush=True,
    )
    if not recall and export_rejected:
        print(f"  [pipeline] {len(export_rejected)} rows dropped by quality_export", flush=True)
    print(f"  [pipeline] Total time: {elapsed / 60:.1f} min ({elapsed:.0f}s)", flush=True)
    print(
        f"  [pipeline] LLM calls: {llm_summary['llm_calls_total']} "
        f"(phase1={llm_summary['phase1_compile_calls']}, classify={llm_summary['classify_calls']}) "
        f"est. ${llm_summary['estimated_cost_usd']}",
        flush=True,
    )

    return {
        "query": query,
        "query_context": query_context,
        "pipeline_profile": profile,
        "recall_mode": recall,
        "use_ssc": use_ssc,
        "scope": scope,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(elapsed, 1),
        "elapsed_minutes": round(elapsed / 60, 2),
        "llm_usage": llm_summary,
        "phase1_plan_path": plan_path,
        "phase2_path": p2.get("output_path"),
        "phase2_company_count": len(p2.get("companies") or []),
        "after_entity_gate": len(cleaned),
        "enriched_count": len(enriched),
        "classified_count": len(classified),
        "export_rejected_count": len(export_rejected) if not recall else 0,
        "relevant_companies": final,
        "all_classified": classified,
        "export_rejected": export_rejected if not recall else [],
    }


def save_pipeline_csv(result: dict[str, Any], path: str) -> str:
    """CSV with sources, website, quality score."""
    import csv
    from pathlib import Path

    ctx = result.get("query_context") or {}
    industry = str(ctx.get("industry") or "")
    country = str(ctx.get("country") or "global")
    rows = result.get("relevant_companies") or []

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    def _write_csv(target: Path) -> None:
        with target.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "Company",
                    "Website",
                    "Domain",
                    "Industry",
                    "Role",
                    "Geography",
                    "Confidence",
                    "Quality_Score",
                    "Is_Relevant",
                    "Company_From_Website",
                    "Data_Sources",
                    "Discovery_Source",
                    "Enrichment_Source",
                    "Country_Match",
                    "Seed",
                ]
            )
            for r in rows:
                w.writerow(
                    [
                        r.get("company", ""),
                        r.get("website", "") or r.get("domain", ""),
                        r.get("domain", ""),
                        industry,
                        r.get("role", "Supplier"),
                        country,
                        round(float(r.get("confidence") or 0), 3),
                        round(float(r.get("quality_score") or r.get("confidence") or 0), 3),
                        "yes" if r.get("is_relevant") else "no",
                        r.get("company_summary", ""),
                        r.get("data_sources", ""),
                        r.get("discovery_source", ""),
                        r.get("enrichment_source", ""),
                        "yes" if r.get("country_match") else "no",
                        "yes" if r.get("is_seed") else "no",
                    ]
                )

    try:
        _write_csv(out)
    except PermissionError:
        alt = out.with_name(
            f"{out.stem}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}{out.suffix}"
        )
        _write_csv(alt)
        print(
            f"  [pipeline] CSV locked ({out.name}) — saved: {alt.resolve()}",
            flush=True,
        )
        return str(alt.resolve())

    print(f"  [pipeline] CSV saved: {out.resolve()}", flush=True)
    return str(out.resolve())


def run_pipeline_sync(
    query_context: dict[str, Any],
    settings: Settings | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return asyncio.run(run_pipeline(query_context, settings, **kwargs))
