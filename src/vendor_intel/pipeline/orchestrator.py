"""Pipeline: Plan → Discovery → SSC enrich → Quality classify → CSV (~20 min)."""
from __future__ import annotations

import asyncio
import json
import os
import re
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
from vendor_intel.pipeline.csv_fields import (
    extract_company_summary,
    extract_operational_presence,
    format_data_sources,
)
from vendor_intel.pipeline.quality_export import filter_for_export


def _build_query(query_context: dict[str, Any]) -> str:
    industry = str(query_context.get("industry") or "").strip()
    country = str(query_context.get("country") or "global").strip()
    functions = query_context.get("functions") or []
    fn = ", ".join(str(f) for f in functions[:5] if str(f).strip())
    parts = [p for p in [industry, f"in {country}" if country and country != "global" else "", fn] if p]
    return " ".join(parts).strip() or industry or "market companies"


def _industry_keywords(query_context: dict[str, Any], scope: dict[str, Any]) -> list[str]:
    from vendor_intel.pipeline.participant_domains import filter_industry_match_terms

    kws: list[str] = []
    kws.append(str(query_context.get("industry") or ""))
    kws.extend(str(f) for f in query_context.get("functions") or [])
    for field in ("relevance_keywords", "industry_terms"):
        kws.extend(str(x) for x in (scope.get(field) or []))
    out: list[str] = []
    seen: set[str] = set()
    for k in filter_industry_match_terms(
        [x.strip().lower() for x in kws if x and str(x).strip()]
    ):
        if k not in seen:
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


_REJECT_FRIENDLY: dict[str, str] = {
    "not_relevant": "the site did not clearly mention this market - relevance could not be confirmed",
    "non_product_site": "not a company/product site (directory, blog, marketplace, or aggregator)",
    "market_research_site": "a market-research / news / data site, not a market participant",
    "consulting_not_participant": "appears to be consulting/advisory, not a market participant",
    "below_quality_threshold": "too little evidence on the site to confirm",
    "weak_product_fit": "products shown on the site did not match the market closely enough",
    "off_topic_pharma": "site content pointed to a different (pharma) domain",
    "off_topic_pharma_cdmo": "site content pointed to a different (pharma) domain",
    "duplicate_domain": "duplicate of another listed company",
}


def _friendly_reject(code: str) -> str:
    code = (code or "").strip()
    if not code:
        return "could not confirm this company operates in the market"
    if code.startswith("geo_mismatch"):
        return (
            f"headquartered in {code.split(':', 1)[-1]} with no detected operations in the "
            f"target geography"
        )
    return _REJECT_FRIENDLY.get(code, f"could not confirm ({code})")


def _verification_status(v: dict[str, Any]) -> tuple[bool, str]:
    """Is an exported row actually substantiated? Reason if not.

    Seeds / known players (we already resolved their official domain) are NEVER demoted to
    'Not Verified' for a mere crawl failure — a transient fetch error must not banish a
    recognised major. They only leave the list if classified clearly off-market.
    """
    src = str(v.get("enrichment_source") or "").lower()
    crawl_failed = (not src) or src in ("none", "no_crawl") or src.startswith("error") or "fail" in src
    if not v.get("is_relevant"):
        return False, _friendly_reject(str(v.get("reject_reason") or ""))
    if v.get("is_seed"):
        return True, ""  # known/pinned player with a resolved domain — keep it
    if crawl_failed:
        return (
            False,
            "website could not be retrieved - listed by name only; its site did not confirm "
            "activity in this market",
        )
    return True, ""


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
        f"  Geography: {geo_label} - discover<={discover_cap}, enrich<={enrich_cap}, "
        f"export up to {export_max} rows (no padding)",
        flush=True,
    )
    use_ssc = bool(getattr(settings, "pipeline_use_ssc", True)) and profile != "deep"
    print(f"  Enrichment: {'SSC server-side' if use_ssc else 'smart_crawl'}", flush=True)

    clear_enrichment_cache()

    # When the user specifies functional categories, steer discovery toward them:
    # the market-understanding LLM generates prompts for these company types only.
    focus_sections = [
        str(s).strip()
        for s in (query_context.get("sections") or [])
        if str(s).strip() and str(s).strip().lower() != "other"
    ]
    plan_query = query
    if focus_sections:
        plan_query = (
            f"{query} -- only include these company functions / types: "
            f"{'; '.join(focus_sections)}"
        )
        print(
            f"  [pipeline] discovery focused on {len(focus_sections)} requested company types",
            flush=True,
        )

    print("  [pipeline] Phase 1 — query plan", flush=True)
    plan = await run_phase1(plan_query, settings)
    get_meter().add_phase1()
    plan_path = plan.get("plan_path") or plan.get("output_path")
    scope = load_scope_from_plan(str(plan_path) if plan_path else None)
    industry_kws = _industry_keywords(query_context, scope)

    # Diagnostic: SEED AUDIT mode (SEED_AUDIT=1 or --seed-audit). Seeds are NOT pinned into the
    # run — the system discovers purely on its own — and at the end we report which seed companies
    # it found / kept / rejected. Temporary, for understanding the code's true recall.
    seed_audit = os.getenv("SEED_AUDIT", "").strip().lower() in ("1", "true", "yes", "on")
    audit_seed_names = [
        str(s).strip() for s in (query_context.get("seed_companies") or []) if str(s).strip()
    ]

    # Analyst-provided seed companies: resolve domains and guarantee them into the run.
    user_seed_names = audit_seed_names
    unresolved_seed_names: list[str] = []
    seed_domain_map: dict[str, str] = {}  # normalized seed name -> resolved domain
    if user_seed_names and not seed_audit:
        from vendor_intel.pipeline.plan_seeds import (
            merge_user_seeds_into_scope,
            resolve_user_seeds,
        )

        resolved_seeds, unresolved_seed_names = await resolve_user_seeds(
            user_seed_names, settings, country
        )
        seed_domain_map = {
            re.sub(r"[^a-z0-9]", "", str(s.get("canonical_name") or "").lower()): str(s.get("primary_domain") or "")
            for s in resolved_seeds
        }
        scope = merge_user_seeds_into_scope(scope, resolved_seeds)
        print(
            f"  [pipeline] {len(resolved_seeds)}/{len(user_seed_names)} analyst seeds "
            f"resolved and pinned into the run",
            flush=True,
        )
    elif seed_audit:
        print(
            f"  [pipeline] SEED AUDIT mode — {len(audit_seed_names)} curated seeds NOT pinned "
            f"(LLM enumeration still active); measuring whether the system surfaces them on its own",
            flush=True,
        )

    # Widen the REAL-company base from the LLM's own knowledge (what GPT/Google would list) —
    # the brand-majors plain search misses. Runs even in seed-audit mode (the audit only unpins
    # the curated seed FILE), so the audit measures whether the system surfaces majors on its own.
    if not recall and getattr(settings, "pipeline_enumerate_players", True):
        try:
            from vendor_intel.clients.claude import ClaudeClient
            from vendor_intel.funnel.market_understanding import enumerate_market_players
            from vendor_intel.pipeline.plan_seeds import merge_user_seeds_into_scope

            section_hints = [
                str(s).strip() for s in (query_context.get("sections") or []) if str(s).strip()
            ]
            players = enumerate_market_players(
                str(scope.get("market") or query_context.get("industry") or ""),
                country,
                section_hints,
                ClaudeClient(settings),
                settings,
                market_definition=str(scope.get("market_definition") or ""),
            )
            if players:
                # Cost control: cap how many LLM-enumerated companies enter the run (each one
                # later costs a classify call). Keep all majors, fill the rest up to the cap.
                MAX_LLM_PLAYERS = 120
                if len(players) > MAX_LLM_PLAYERS:
                    _maj = [p for p in players if p.get("is_major")]
                    _oth = [p for p in players if not p.get("is_major")]
                    players = (_maj + _oth)[:MAX_LLM_PLAYERS]
                before = len(scope.get("seed_companies") or [])
                # Keep CURATED seeds first so the processing cap never drops them for enumerated ones.
                existing = list(scope.get("seed_companies") or [])
                _have = {
                    str(s.get("primary_domain") or "").lower().removeprefix("www.")
                    for s in existing if isinstance(s, dict)
                }
                new_players = [
                    p for p in players
                    if str(p.get("primary_domain") or "").lower().removeprefix("www.") not in _have
                ]
                scope = dict(scope)
                scope["seed_companies"] = existing + new_players
                # Remember the brand-recognised majors so the export gate never silently drops them.
                scope["major_player_names"] = sorted(
                    {str(p.get("canonical_name") or "").strip() for p in players
                     if p.get("is_major") and str(p.get("canonical_name") or "").strip()}
                )
                get_meter().add_market_understanding()
                print(
                    f"  [pipeline] enumerated {len(players)} known market players (LLM, capped at "
                    f"{MAX_LLM_PLAYERS}) — seed pool {before} -> {len(scope.get('seed_companies') or [])}",
                    flush=True,
                )
        except Exception as exc:
            print(f"  [pipeline] player enumeration skipped: {exc}", flush=True)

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
    from vendor_intel.pipeline.quality_export import _export_domain

    for c in companies:
        dom = _export_domain(c)
        name = (c.get("name") or "").strip()
        if not dom or not name or dom in seen_dom:
            continue
        seen_dom.add(dom)
        cleaned.append(c)

    from vendor_intel.utils.domain_corrections import fix_company_list

    top = fix_company_list(cleaned[:classify_cap], country=country, recall_mode=recall)
    # DNS/alias fix can change host (e.g. braskem.com → www.braskem.com.br) — refresh seed_doms for export
    seed_doms = {
        (c.get("domain") or "").strip().lower()
        for c in top
        if c.get("is_seed") and (c.get("domain") or "").strip()
    }
    # Off-market pre-filter: drop candidates whose name/domain clearly signals a
    # different industry (scope-driven exclude/negative keywords) BEFORE enrichment,
    # so we don't waste crawls on obvious junk. Seeds are exempt.
    if not recall:
        from vendor_intel.pipeline.market_relevance import exclude_keyword_hit, keyword_profile

        prof = keyword_profile(scope, query_context)
        kept_top: list[dict[str, str]] = []
        off_market = 0
        for c in top:
            nm = (c.get("name") or "").strip()
            dom = (c.get("domain") or "").strip()
            if c.get("is_seed") or dom in seed_doms:
                kept_top.append(c)
                continue
            if exclude_keyword_hit(f"{nm} {dom}", dom, prof, name=nm):
                off_market += 1
                continue
            kept_top.append(c)
        if off_market:
            top = kept_top
            print(
                f"  [pipeline] off-market pre-filter dropped {off_market} before enrichment",
                flush=True,
            )
    print(f"  [pipeline] {len(top)} companies to process", flush=True)

    print("  [pipeline] Phase 3 — enrichment", flush=True)
    effective_enrich = min(len(top), max(enrich_cap, discover_cap))
    enrich_batch = top[:effective_enrich]
    enrich_concurrent = int(getattr(settings, "pipeline_enrich_concurrent", 8) or 8)
    enriched = await enrich_companies(
        enrich_batch,
        limit=effective_enrich,
        max_concurrent=enrich_concurrent,
        country=country,
        use_ssc=use_ssc,
    )

    print("  [pipeline] Phase 4 — classification (quality)", flush=True)
    from vendor_intel.clients.claude import ClaudeClient

    client = ClaudeClient(settings)
    from vendor_intel.pipeline.sections import build_section_taxonomy, main_product_label

    main_product = main_product_label(query_context, scope)
    custom_sections = [
        str(s).strip() for s in (query_context.get("sections") or []) if str(s).strip()
    ]
    if custom_sections:
        if not any(s.lower() == "other" for s in custom_sections):
            custom_sections = custom_sections + ["Other"]
        section_taxonomy = custom_sections
        print(f"  [pipeline] using {len(custom_sections)} custom CEO sections", flush=True)
    else:
        section_taxonomy = build_section_taxonomy(main_product)
    classify_ctx = {
        **query_context,
        "plan_keywords": industry_kws,
        "scope": scope,
        "market": str(scope.get("market") or query_context.get("industry") or ""),
        "main_product": main_product,
        "value_chain_sections": section_taxonomy,
    }
    classify_concurrent = int(getattr(settings, "pipeline_classify_concurrent", 8) or 8)
    print(
        f"  [pipeline] classifying {len(top)} companies "
        f"(concurrent={classify_concurrent})",
        flush=True,
    )
    sem = asyncio.Semaphore(max(1, classify_concurrent))
    done = 0

    async def _classify_one(c: dict[str, str]) -> dict[str, Any]:
        nonlocal done
        name = c["name"]
        dom = c["domain"]
        smart_data = enriched.get(name) or enriched.get(dom) or {"error": "no_crawl", "data": {}}
        is_seed = dom in seed_doms or bool(c.get("is_seed"))
        async with sem:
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
        supplemented = verdict.pop("_enriched", None)
        classify_signals = verdict.pop("_classify_signals", None)
        if supplemented is not None:
            smart_data = supplemented
            enriched[name] = supplemented
            enriched[dom] = supplemented
        done += 1
        if done % 10 == 0 or done == len(top):
            print(f"  [pipeline] classified {done}/{len(top)}", flush=True)
        verdict["signals"] = classify_signals or extract_signals(
            smart_data, industry_keywords=industry_kws
        )
        verdict["discovery_source"] = c.get("discovery_source", "search")
        verdict["enrichment_source"] = _enrichment_source(smart_data)
        verdict["website"] = _website_display(dom, smart_data)
        verdict["is_seed"] = is_seed
        verdict["company_function"] = (
            c.get("company_function") or verdict.get("company_function") or ""
        )
        # Summary comes from the LLM's clean prose field; the CSV layer composes a
        # clean fallback from role/products. We deliberately do NOT use raw scraped
        # page text here (it leaks nav menus, cookie banners, markdown, mojibake).
        verdict["company_summary"] = str(verdict.get("summary") or "")
        verdict["operational_presence"] = extract_operational_presence(
            smart_data,
            str(query_context.get("country") or ""),
            signals=signals,
        )
        verdict["data_sources"] = format_data_sources(
            str(c.get("discovery_source") or verdict.get("discovery_source") or ""),
            verdict["enrichment_source"],
            smart_data,
        )
        return verdict

    classified = list(await asyncio.gather(*[_classify_one(c) for c in top]))

    # Honor analyst-assigned sections for must-haves ("Name | Section" in the seed file):
    # the pinned company is placed in that exact section regardless of keyword routing.
    seed_sections = query_context.get("seed_sections") or {}
    if seed_sections:
        import re as _re

        def _ck(s: str) -> str:
            return _re.sub(r"[^a-z0-9]", "", str(s or "").lower())

        smap = {_ck(k): v for k, v in seed_sections.items() if v}
        for v in classified:
            cn = _ck(v.get("company") or v.get("brand") or "")
            if not cn:
                continue
            for sk, sec in smap.items():
                if sk and (sk in cn or cn in sk):
                    v["_forced_section"] = sec
                    break

    if recall:
        final = [v for v in classified if float(v.get("confidence") or 0) >= min_conf]
        if not final:
            final = list(classified)
        export_rejected: list[dict[str, Any]] = []
    else:
        from collections import Counter

        final, export_rejected = filter_for_export(
            classified,
            enriched,
            query_context,
            scope=scope,
            seed_domains=seed_doms,
            min_rows=export_min,
            max_rows=export_max,
            min_quality=min_quality,
            pad_to_min=False,
        )
        if export_rejected:
            reasons = Counter(
                str(r.get("export_reject") or "?") for r in export_rejected
            )
            top = ", ".join(f"{k}={v}" for k, v in reasons.most_common(4))
            print(f"  [pipeline] export rejects ({len(export_rejected)}): {top}", flush=True)
        roles = Counter(str(r.get("role") or "?") for r in final) if final else Counter()
        if roles:
            print(
                f"  [pipeline] export roles: "
                + ", ".join(f"{k}={v}" for k, v in roles.most_common()),
                flush=True,
            )

    if getattr(settings, "pipeline_shuffle_export", False):
        # Stable pseudo-random order (no quality clustering / seeds-first tell).
        import hashlib

        final.sort(
            key=lambda x: hashlib.md5(
                str(x.get("domain") or x.get("website") or x.get("company") or "").encode()
            ).hexdigest()
        )
    else:
        final.sort(
            key=lambda x: float(x.get("quality_score") or x.get("confidence") or 0), reverse=True
        )

    from vendor_intel.pipeline.quality_export import dedupe_export_rows

    before_dedupe = len(final)
    final = dedupe_export_rows(final)
    if before_dedupe != len(final):
        print(
            f"  [pipeline] deduped export rows: {before_dedupe} -> {len(final)}",
            flush=True,
        )

    # Strict geography: drop companies clearly headquartered outside the target region
    # (seeds exempt; companies with no geo signal are kept). Disabled via PIPELINE_STRICT_GEO
    # / --no-geo-filter to keep global players that operate in the target geography.
    if not recall and getattr(settings, "pipeline_strict_geo", True):
        from vendor_intel.pipeline.geo_filter import geo_mismatch_reason, resolve_target_countries

        if resolve_target_countries(country):
            kept: list[dict[str, Any]] = []
            geo_dropped: list[dict[str, Any]] = []
            for r in final:
                reason = geo_mismatch_reason(r, r.get("signals"), country)
                if reason:
                    r["export_reject"] = reason
                    geo_dropped.append(r)
                else:
                    kept.append(r)
            if geo_dropped:
                final = kept
                export_rejected = list(export_rejected) + geo_dropped
                from collections import Counter

                by_country = Counter(
                    str(r.get("export_reject") or "").split(":", 1)[-1] for r in geo_dropped
                )
                print(
                    f"  [pipeline] strict geo ({country}) dropped {len(geo_dropped)}: "
                    + ", ".join(f"{k}={v}" for k, v in by_country.most_common(5)),
                    flush=True,
                )

    # Confirmation pass: only keep companies the system actually substantiated in the
    # main list. Named/known companies it could NOT confirm are reported separately with
    # a reason (no website found, site unreachable, or relevance not confirmed).
    unverified_companies: list[dict[str, Any]] = []
    if not recall:
        from vendor_intel.utils.domains import normalize_name

        def _vdom(v: dict[str, Any]) -> str:
            d = str(v.get("domain") or v.get("website") or "").strip().lower()
            return d.removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]

        confirmed: list[dict[str, Any]] = []
        for v in final:
            ok, reason = _verification_status(v)
            if ok:
                confirmed.append(v)
            else:
                unverified_companies.append(
                    {
                        "company": v.get("company") or v.get("brand") or "",
                        "domain": _vdom(v),
                        "role": v.get("role") or "",
                        "reason": reason,
                    }
                )
        final = confirmed

        seed_name_set = {normalize_name(n).lower() for n in user_seed_names}
        final_doms = {_vdom(v) for v in final}
        listed = {(u["company"].lower(), u["domain"]) for u in unverified_companies}
        for r in export_rejected:
            nm = str(r.get("company") or "")
            if normalize_name(nm).lower() in seed_name_set and _vdom(r) not in final_doms:
                key = (nm.lower(), _vdom(r))
                if key not in listed:
                    unverified_companies.append(
                        {
                            "company": nm,
                            "domain": _vdom(r),
                            "role": r.get("role") or "",
                            "reason": _friendly_reject(
                                str(r.get("export_reject") or r.get("reject_reason") or "")
                            ),
                        }
                    )
                    listed.add(key)
        for nm in unresolved_seed_names:
            unverified_companies.append(
                {
                    "company": nm,
                    "domain": "",
                    "role": "",
                    "reason": "could not find an official website for this company",
                }
            )
        if unverified_companies:
            print(
                f"  [pipeline] {len(unverified_companies)} named/known companies could NOT be "
                f"confirmed — listed separately with reasons",
                flush=True,
            )

    elapsed = time.perf_counter() - t0
    meter = get_meter()
    llm_summary = meter.summary(
        provider=str(getattr(settings, "llm_provider", "opencode")),
        model=str(getattr(settings, "opencode_model", "")),
    )

    print(
        f"  [pipeline] {len(final)} exported (quality) of {len(classified)} classified "
        f"— no row padding",
        flush=True,
    )
    if not recall and len(final) < max(8, export_min or 0):
        print(
            f"  [pipeline] Thin result set ({len(final)} rows): discovery found limited "
            f"vetted companies; not inflating with low-quality fillers",
            flush=True,
        )
    if not recall and export_rejected:
        print(f"  [pipeline] {len(export_rejected)} rows dropped by quality_export", flush=True)

    # GUARANTEE: every curated seed lands in the final dataset, in its assigned section
    # (regardless of crawl/classification). Done before the role pass so they get summaries/roles.
    if not recall and not seed_audit:
        restored = _guarantee_seeds(final, unverified_companies, query_context, seed_domain_map)
        if restored:
            print(f"  [pipeline] guaranteed {restored} curated seed(s) into the final dataset", flush=True)

    # Clear market-specific role + market-alignment functionality for each company (one light
    # LLM pass). Companies the pass flags as clearly off-market are dropped from the export.
    if not recall and getattr(settings, "pipeline_market_roles", True):
        try:
            from vendor_intel.clients.claude import ClaudeClient
            from vendor_intel.pipeline.role_labels import (
                assign_market_roles,
                detect_multi_segments,
                is_excluded_segment,
                is_offmarket,
                place_unverified_in_sections,
            )

            client = ClaudeClient(settings)
            # Classify the not-yet-verified companies into their correct sections and fold them
            # into the main dataset (no separate "Not Verified" section).
            placed = place_unverified_in_sections(
                unverified_companies, final, query_context, settings, client
            )
            if placed:
                final.extend(placed)
            if getattr(client, "available", False):
                unverified_companies = []
            labelled = assign_market_roles(final, query_context, settings, client)
            # protect only the analyst's CURATED seed-file must-haves (not LLM-enumerated
            # "seeds", which can legitimately be off-market for this query)
            _curated_keys = {_nkey(n) for n in (query_context.get("seed_sections") or {})}

            def _is_curated(c: dict) -> bool:
                k = _nkey(c.get("company") or c.get("brand"))
                return any(
                    k and (k == cu or (len(k) >= 5 and k in cu) or (len(cu) >= 5 and cu in k))
                    for cu in _curated_keys
                )

            # Brief sizing-scope: companies the role pass flagged as belonging to an EXCLUDED
            # segment. Curated seeds are NEVER dropped (every seed must stay in the data); only
            # non-seed companies are pruned, conservatively (cap a couple). Everything flagged is
            # reported in the terminal so nothing leaves silently.
            exclude_active = bool(query_context.get("exclude_segments"))
            EXCLUDE_DROP_CAP = 2
            flagged_seed: list[dict] = []   # curated seeds in an excluded segment — always kept
            flagged_other: list[dict] = []  # non-seed, eligible for the capped prune

            dropped = 0
            for c in final:
                if not c.get("is_relevant"):
                    continue
                if exclude_active and is_excluded_segment(c):
                    (flagged_seed if _is_curated(c) else flagged_other).append(c)
                    continue
                if _is_curated(c):
                    continue
                if is_offmarket(c):
                    c["is_relevant"] = False
                    dropped += 1

            all_flagged = flagged_seed + flagged_other
            # capture the exclude reason before clearing labels (for the report)
            _why = {
                id(c): (str(c.get("market_role_detail") or "").strip() or "excluded segment")
                for c in all_flagged
            }
            excl_dropped = flagged_other[:EXCLUDE_DROP_CAP]
            for c in excl_dropped:
                c["is_relevant"] = False
            # kept-despite-flag (every seed + non-seeds beyond the cap): clear the 'Excluded-Segment'
            # label so they read as normal entries.
            for c in flagged_seed + flagged_other[EXCLUDE_DROP_CAP:]:
                c["market_role"] = ""
                c["market_role_detail"] = ""
            if all_flagged:
                print(
                    f"  [brief] {len(all_flagged)} company(ies) flagged outside the sizing scope "
                    f"(dropped {len(excl_dropped)}; {len(flagged_seed)} seed(s) always kept):",
                    flush=True,
                )
                for c in all_flagged:
                    nm = c.get("company") or c.get("brand") or ""
                    st = (
                        "DROPPED" if c in excl_dropped
                        else "KEPT (seed)" if c in flagged_seed
                        else "KEPT (cap reached - review for sizing)"
                    )
                    print(f"     - {nm}: {_why.get(id(c), '')} -> {st}", flush=True)

            multi = detect_multi_segments(final, query_context, settings, client)
            print(
                f"  [pipeline] market roles: {labelled} labelled"
                + (f", {dropped} off-market dropped" if dropped else "")
                + (f", {multi} multi-segment players" if multi else "")
                + (f", {len(placed)} unverified placed into sections" if placed else ""),
                flush=True,
            )
        except Exception as exc:
            print(f"  [pipeline] market-role labelling skipped: {exc}", flush=True)

    print(f"  [pipeline] Total time: {elapsed / 60:.1f} min ({elapsed:.0f}s)", flush=True)
    print(
        f"  [pipeline] LLM calls: {llm_summary['llm_calls_total']} "
        f"(phase1={llm_summary['phase1_compile_calls']}, classify={llm_summary['classify_calls']}) "
        f"est. ${llm_summary['estimated_cost_usd']}",
        flush=True,
    )

    recall_audit_md = ""
    if seed_audit and audit_seed_names:
        recall_audit_md = _print_seed_audit(
            audit_seed_names, final, classified, export_rejected, unverified_companies,
            market=str(scope.get("market") or query_context.get("industry") or ""),
        )

    return {
        "query": query,
        "recall_audit_md": recall_audit_md,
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
        "unverified_companies": unverified_companies,
    }


def _alpha_name(r: dict) -> str:
    from vendor_intel.utils.domains import fix_mojibake

    return fix_mojibake(str(r.get("company") or r.get("brand") or "")).strip().lower()


def _nkey(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _guarantee_seeds(
    final: list[dict], unverified: list[dict], query_context: dict, seed_domain_map: dict
) -> int:
    """Guarantee every curated seed appears in the final dataset, in its assigned section -
    regardless of crawl/classification outcome. Seeds in 'unverified' are moved into their
    section; seeds missing entirely are added as a row. Returns count added/restored."""
    seed_sections = query_context.get("seed_sections") or {}  # name -> assigned section
    if not seed_sections:
        return 0

    def _fuzzy(a: str, b: str) -> bool:
        return bool(a) and bool(b) and (a == b or (len(a) >= 5 and a in b) or (len(b) >= 5 and b in a))

    restored = 0
    for name, section in seed_sections.items():
        k = _nkey(name)
        if not k:
            continue
        existing = next((c for c in final if _fuzzy(k, _nkey(c.get("company") or c.get("brand")))), None)
        if existing is not None:
            # already in final — make sure it's kept and pinned to its section
            existing["is_relevant"] = True
            existing["is_seed"] = True
            if not str(existing.get("_forced_section") or "").strip():
                existing["_forced_section"] = section
            continue
        # not in final — add it (use a resolved domain if we have one)
        dom = seed_domain_map.get(k, "")
        final.append(
            {
                "company": name,
                "brand": name,
                "domain": dom,
                "website": dom,
                "role": "Manufacturer",
                "is_relevant": True,
                "is_seed": True,
                "is_major": True,
                "_forced_section": section,
                "confidence": 0.7,
                "quality_score": 0.7,
                "data_sources": "curated seed (guaranteed)",
            }
        )
        restored += 1
    # drop any guaranteed seeds out of the Not-Verified list (no double-listing)
    seed_keys = {_nkey(n) for n in seed_sections}
    unverified[:] = [
        u for u in unverified if not any(_fuzzy(_nkey(u.get("company")), sk) for sk in seed_keys)
    ]
    return restored


def _section_family(section_name: str) -> str | None:
    """Map a section heading to its value-chain family, or None if ambiguous."""
    s = (section_name or "").lower()
    # service / integration / connectivity sections (e.g. 'SATCOM Service Providers / Integrators')
    if any(w in s for w in ("service provider", "integrator", "integration", "connectivity", "managed service")):
        return "service"
    # network / capacity / operator sections
    if any(w in s for w in ("network", "capacity", "operator", "carrier")):
        return "operator"
    if any(w in s for w in ("distributor", "distribution", "trader", "wholesale")):
        return "distributor"
    if any(w in s for w in ("supplier", "raw material", "feedstock", "grower")):
        return "supplier"
    if any(w in s for w in ("manufacturer", "producer", "processing", "processor", "oem", "equipment",
                            "re-refin", "refining", "refiner")):
        return "manufacturer"
    if "brand" in s:
        return "brand"
    return None


_FAMILY_WORDS = {
    "distributor": ("distributor", "wholesal", "trader", "reseller", "retail", "marketer", "supplier", "brand", "offtaker"),
    "supplier": ("supplier", "grower", "feedstock", "raw", "farm", "producer", "cultivat"),
    "manufacturer": ("manufacturer", "producer", "processor", "maker", "refiner", "oem", "extractor", "miller", "production", "equipment"),
    "brand": ("brand", "marketer", "retail"),
    "service": ("service", "integrator", "integration", "provider", "managed", "solution", "aggregator", "reseller", "connectivity", "operator"),
    "operator": ("operator", "network", "capacity", "carrier", "fleet", "constellation", "provider", "infrastructure"),
}
_FAMILY_LABEL = {
    "distributor": "Distributor",
    "supplier": "Supplier",
    "manufacturer": "Producer",
    "brand": "Brand",
    "service": "Service Provider",
    "operator": "Operator",
}


def _consistent_role(market_role: str, section_name: str, main_product: str) -> str:
    """Keep the LLM role if it fits the section's family; otherwise replace it with a
    section-appropriate label (so a Distributors section never shows 'Processor')."""
    role = str(market_role or "").strip()
    fam = _section_family(section_name)
    if not fam:
        return role  # custom/ambiguous section — trust the LLM role
    if role and any(w in role.lower() for w in _FAMILY_WORDS[fam]):
        return role  # already consistent
    prod = (main_product or "").strip()
    label = _FAMILY_LABEL[fam]
    return f"{prod} {label}".strip() if prod else label


def _print_seed_audit(
    seed_names: list[str],
    final: list[dict],
    classified: list[dict],
    export_rejected: list[dict],
    unverified: list[dict],
    market: str = "",
) -> str:
    """Independent-recall audit: with the research-team list NOT pinned, report which of their
    companies the system re-discovered on its own (found / kept / rejected / missed, with reasons)
    and how many NET-NEW companies it surfaced beyond their list. Prints to console AND returns a
    CEO-facing markdown report string."""
    import re

    def _k(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", str(s or "").lower())

    def _match(name: str, pool: list[tuple[str, dict]]) -> dict | None:
        k = _k(name)
        if not k:
            return None
        for disp, rec in pool:
            d = _k(disp)
            if d and (d == k or (len(k) >= 5 and k in d) or (len(d) >= 5 and d in k)):
                return rec
        return None

    def _pool(rows: list[dict], name_key: str = "company") -> list[tuple[str, dict]]:
        return [((c.get(name_key) or c.get("brand") or ""), c) for c in rows]

    final_relevant = [c for c in final if c.get("is_relevant")]
    final_pool = _pool(final_relevant)
    rej_pool = _pool(export_rejected)
    unv_pool = _pool(unverified)
    allc_pool = _pool(classified)

    kept, rejected, unverif, found_not_kept, missed = [], [], [], [], []
    matched_records: list[dict] = []
    for s in seed_names:
        if (rec := _match(s, final_pool)) is not None:
            kept.append(s)
            matched_records.append(rec)
        elif (r := _match(s, rej_pool)) is not None:
            rejected.append((s, str(r.get("reject_reason") or r.get("reason") or "dropped by quality gate")))
        elif (u := _match(s, unv_pool)) is not None:
            unverif.append((s, str(u.get("reason") or "could not confirm")))
        elif _match(s, allc_pool):
            found_not_kept.append(s)
        else:
            missed.append(s)

    # NET-NEW: companies the system exported that are NOT on the research-team benchmark list.
    matched_ids = {id(r) for r in matched_records}
    net_new = [
        (c.get("company") or c.get("brand") or "") for c in final_relevant if id(c) not in matched_ids
    ]
    net_new = [n for n in net_new if n]

    n = len(seed_names)
    found = n - len(missed)
    pct = round(100 * found / n) if n else 0
    kept_pct = round(100 * len(kept) / n) if n else 0

    print("\n" + "=" * 64, flush=True)
    print("  INDEPENDENT RECALL AUDIT (benchmark list NOT pinned)", flush=True)
    print("=" * 64, flush=True)
    print(f"  research-team companies     : {n}", flush=True)
    print(f"  re-discovered on its own    : {found}/{n} ({pct}%)", flush=True)
    print(f"    -> KEPT in final output   : {len(kept)}", flush=True)
    print(f"    -> REJECTED (with reason) : {len(rejected)}", flush=True)
    print(f"    -> UNVERIFIED (with reason): {len(unverif)}", flush=True)
    print(f"    -> found, not exported    : {len(found_not_kept)}", flush=True)
    print(f"  MISSED (not found at all)   : {len(missed)}", flush=True)
    print(f"  NET-NEW beyond their list   : {len(net_new)}", flush=True)
    if missed:
        print("  -- MISSED:", flush=True)
        for s in missed:
            print(f"       x {s}", flush=True)
    print("=" * 64 + "\n", flush=True)

    # ---- CEO-facing markdown report ----
    def _bullets(items: list[str]) -> str:
        return "\n".join(f"- {x}" for x in items) if items else "_(none)_"

    md: list[str] = []
    title = market.strip() or "Market"
    md.append(f"# Independent Recall Audit — {title}\n")
    md.append(
        f"The research team identified **{n} companies** in this market. To test the system's *own* "
        f"discovery power, **their list was withheld from the run** — the engine received only the "
        f"market definition and had to find these companies through its AI market knowledge and "
        f"multi-source web search.\n"
    )
    md.append(
        f"## Result: the system independently re-discovered **{found} of {n} ({pct}%)**\n"
    )
    md.append("| Outcome | Companies |")
    md.append("|---|---:|")
    md.append(f"| Re-discovered and exported | {len(kept)} ({kept_pct}%) |")
    md.append(f"| Found, held for manual review (unverified) | {len(unverif)} |")
    md.append(f"| Found, filtered by the quality gate | {len(rejected)} |")
    md.append(f"| Found, not exported | {len(found_not_kept)} |")
    md.append(f"| Not found by the engine | {len(missed)} |")
    md.append("")
    md.append(
        f"Beyond the benchmark, the system also surfaced **{len(net_new)} additional companies** that "
        f"were not on the research team's list.\n"
    )
    md.append("### Re-discovered and exported\n" + _bullets(kept) + "\n")
    if unverif:
        md.append("### Found, held for review\n" + _bullets([f"{s} — {why}" for s, why in unverif]) + "\n")
    if rejected:
        md.append("### Found, filtered by quality gate\n" + _bullets([f"{s} — {why}" for s, why in rejected]) + "\n")
    if found_not_kept:
        md.append("### Found, not exported\n" + _bullets(found_not_kept) + "\n")
    md.append("### Not found by the engine\n" + _bullets(missed) + "\n")
    md.append("### Net-new companies (beyond the research team's list)\n" + _bullets(net_new) + "\n")
    return "\n".join(md)


def _alpha_sort_sections(grouped: list) -> list:
    """Order companies strictly A->Z within each section (one clean alphabetical list)."""
    return [(name, sorted(rows, key=_alpha_name)) for name, rows in grouped]


def _multi_segs(r: dict) -> list:
    return [s for s in (r.get("multi_segments") or []) if isinstance(s, dict) and str(s.get("role") or "").strip()]


def _partition_multisegment(rows: list) -> tuple[list, list]:
    """Split into (multi-segment players, single). Multi = operates in 2+ sections; lifted to a
    top block ordered most-segments-first then A->Z. Multi companies appear ONCE, at the top."""
    multi = [r for r in rows if len(_multi_segs(r)) >= 2]
    multi_ids = {id(r) for r in multi}
    single = [r for r in rows if id(r) not in multi_ids]
    multi.sort(key=lambda r: (-len(_multi_segs(r)), _alpha_name(r)))
    return multi, single


def _multi_role_label(r: dict) -> str:
    """Join a multi-segment company's distinct roles with ' + ' (e.g. 'Re-Refiner + Offtaker')."""
    return " + ".join(dict.fromkeys(str(s["role"]).strip() for s in _multi_segs(r)))


def save_pipeline_csv(result: dict[str, Any], path: str) -> str:
    """CSV with sources, website, quality score."""
    import csv
    from pathlib import Path

    ctx = result.get("query_context") or {}
    industry = str(ctx.get("industry") or result.get("query") or "")
    scope = ctx.get("scope") if isinstance(ctx.get("scope"), dict) else result.get("scope")
    country = str(ctx.get("country") or "global")
    rows = [
        r for r in (result.get("relevant_companies") or []) if r.get("is_relevant")
    ]
    from vendor_intel.pipeline.quality_export import dedupe_export_rows

    rows = dedupe_export_rows(rows)

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    from vendor_intel.pipeline.sections import (
        build_section_taxonomy,
        group_into_sections,
        main_product_label,
    )

    _scope = scope if isinstance(scope, dict) else None
    main_product = main_product_label(ctx, _scope)
    custom_sections = [
        str(s).strip() for s in (ctx.get("sections") or []) if str(s).strip()
    ]
    multi_rows, single_rows = _partition_multisegment(rows)
    if custom_sections:
        taxonomy = custom_sections
        grouped = group_into_sections(single_rows, taxonomy, main_product, custom=True)
    else:
        taxonomy = build_section_taxonomy(main_product)
        grouped = group_into_sections(single_rows, taxonomy, main_product)
    grouped = _alpha_sort_sections(grouped)
    if multi_rows:
        grouped = [("Multi-Segment Players", multi_rows)] + grouped

    _HEADER = [
        "#",
        "Company",
        "Brand",
        "Parent_or_Independent",
        "Website",
        "Industry",
        "Functionality",
        "Geography",
        "Is_Relevant",
        "Summary",
    ]

    def _row_cells(i: int, r: dict, section_name: str = "") -> list:
        from vendor_intel.pipeline.csv_fields import (
            company_summary_cell,
            format_csv_functionality,
        )

        from vendor_intel.utils.domains import fix_mojibake

        kp_raw = r.get("key_products", "") or r.get("product_system_types", "")
        role = str(r.get("role") or "Other")
        role_desc = str(r.get("role_description", "") or r.get("role_detail", ""))
        company = fix_mojibake(str(r.get("company", "")))
        brand = fix_mojibake(str(r.get("brand", "") or "")) or company
        # Functionality is composed from the market-role detail when the role pass ran,
        # else from the generic classifier role + key products.
        mr_detail = str(r.get("market_role_detail") or "").strip()
        functionality = mr_detail or format_csv_functionality(
            role,
            role_desc,
            kp_raw,
            market=industry,
            company_function=str(r.get("company_function") or ""),
            scope=_scope,
        )
        return [
            i,
            company,
            brand,
            r.get("parent", "") or r.get("parent_or_independent", ""),
            r.get("website", "") or r.get("domain", ""),
            industry,
            functionality,
            country,
            "yes" if r.get("is_relevant") else "no",
            company_summary_cell(
                str(r.get("company_summary") or ""),
                company=str(r.get("company") or ""),
                role=role,
                role_description=role_desc,
                key_products=kp_raw,
                max_sentences=4,
                max_len=460,
            ),
        ]

    unverified = sorted(
        result.get("unverified_companies") or [],
        key=lambda u: str(u.get("company") or "").lower(),
    )

    def _write_csv(target: Path) -> None:
        from vendor_intel.utils.domains import fix_mojibake

        with target.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(_HEADER)
            for sect_idx, (section_name, section_rows) in enumerate(grouped):
                if sect_idx > 0:
                    w.writerow([])  # blank spacer row between sections
                w.writerow([f"=== {section_name} ({len(section_rows)}) ==="])
                for i, r in enumerate(section_rows, 1):
                    w.writerow(_row_cells(i, r, section_name))
            if unverified:
                w.writerow([])
                w.writerow([f"=== Not Verified - Could Not Confirm ({len(unverified)}) ==="])
                for i, u in enumerate(unverified, 1):
                    w.writerow(
                        [
                            i,
                            fix_mojibake(str(u.get("company") or "")),
                            "", "",
                            u.get("domain", ""),
                            industry,
                            "(unverified)",
                            country, "no",
                            str(u.get("reason") or ""),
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


def save_pipeline_docx(result: dict[str, Any], path: str) -> str:
    """CEO Word doc: market heading → section sub-headings → numbered companies
    with each company's functionality in brackets. Mirrors the CSV sectioning."""
    from pathlib import Path

    from docx import Document
    from docx.shared import Pt

    from vendor_intel.pipeline.csv_fields import format_csv_functionality
    from vendor_intel.pipeline.quality_export import dedupe_export_rows
    from vendor_intel.pipeline.sections import (
        build_section_taxonomy,
        group_into_sections,
        main_product_label,
    )
    from vendor_intel.utils.domains import fix_mojibake

    ctx = result.get("query_context") or {}
    industry = str(ctx.get("industry") or result.get("query") or "")
    scope = ctx.get("scope") if isinstance(ctx.get("scope"), dict) else result.get("scope")
    _scope = scope if isinstance(scope, dict) else None
    country = str(ctx.get("country") or "global")
    rows = [r for r in (result.get("relevant_companies") or []) if r.get("is_relevant")]
    rows = dedupe_export_rows(rows)

    main_product = main_product_label(ctx, _scope)
    custom_sections = [str(s).strip() for s in (ctx.get("sections") or []) if str(s).strip()]
    multi_rows, single_rows = _partition_multisegment(rows)
    if custom_sections:
        grouped = group_into_sections(single_rows, custom_sections, main_product, custom=True)
    else:
        grouped = group_into_sections(single_rows, build_section_taxonomy(main_product), main_product)
    grouped = _alpha_sort_sections(grouped)
    if multi_rows:
        grouped = [("Multi-Segment Players", multi_rows)] + grouped

    doc = Document()
    doc.add_heading(industry or main_product or "Market Landscape", level=0)
    meta = doc.add_paragraph()
    meta.add_run(f"Geography: {country}     Companies: {len(rows)}").italic = True

    for section_name, section_rows in grouped:
        doc.add_heading(f"{section_name} ({len(section_rows)})", level=1)
        for i, r in enumerate(section_rows, 1):
            company = fix_mojibake(str(r.get("company") or r.get("brand") or "")).strip()
            role = str(r.get("role") or "Other")
            kp_raw = r.get("key_products", "") or r.get("product_system_types", "")
            # Functionality only in the brackets (no role label) — what the company does.
            func = str(r.get("market_role_detail") or "").strip() or format_csv_functionality(
                role,
                str(r.get("role_description", "") or r.get("role_detail", "")),
                kp_raw,
                market=industry,
                company_function=str(r.get("company_function") or ""),
                scope=_scope,
            )
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Pt(18)
            p.add_run(f"{i}. ")
            p.add_run(company).bold = True
            if func:
                p.add_run(f" ({func})")

    unverified = sorted(
        result.get("unverified_companies") or [],
        key=lambda u: str(u.get("company") or "").lower(),
    )
    if unverified:
        doc.add_heading(f"Not Verified - Could Not Confirm ({len(unverified)})", level=1)
        note = doc.add_paragraph()
        note.add_run(
            "Named/known companies the system could not substantiate. Reason given per company."
        ).italic = True
        for i, u in enumerate(unverified, 1):
            company = fix_mojibake(str(u.get("company") or "")).strip()
            reason = str(u.get("reason") or "")
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Pt(18)
            p.add_run(f"{i}. ")
            p.add_run(company).bold = True
            if reason:
                p.add_run(f" - {reason}")

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        doc.save(str(out))
    except PermissionError:
        alt = out.with_name(
            f"{out.stem}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}{out.suffix}"
        )
        doc.save(str(alt))
        print(f"  [pipeline] DOCX locked ({out.name}) — saved: {alt.resolve()}", flush=True)
        return str(alt.resolve())
    print(f"  [pipeline] DOCX saved: {out.resolve()}", flush=True)
    return str(out.resolve())


def run_pipeline_sync(
    query_context: dict[str, Any],
    settings: Settings | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return asyncio.run(run_pipeline(query_context, settings, **kwargs))
