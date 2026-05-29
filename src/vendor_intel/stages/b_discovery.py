from __future__ import annotations

from vendor_intel.clients.claude import ClaudeClient
from vendor_intel.clients.search_router import FreeSearchRouter
from vendor_intel.config import Settings
from vendor_intel.discovery.company_registry import seed_discovery_hits, set_registry_scope
from vendor_intel.funnel.scope_schema import scope_summary
from vendor_intel.discovery.entity_extract import (
    hits_from_search_result,
    is_valid_company,
    to_discovery_hits,
)
from vendor_intel.discovery.discovery_query_engine import (
    QueryYieldTracker,
    infer_sub_sector,
    mutate_low_yield_query,
    sub_sector_query_pool,
)
from vendor_intel.discovery.discovery_query_quality import (
    is_listicle_discovery_query,
    sanitize_discovery_query,
)
from vendor_intel.discovery.volume_prompts import build_volume_prompts
from vendor_intel.funnel.prompt_builder import build_widen_prompts
from vendor_intel.mock.fixtures import generate_mock_discovery_hits, is_mock_run
from vendor_intel.models import DiscoveryHit, RunConfig, RunState


def _sanitize_prompt_text(text: str) -> str:
    """Drop or rewrite listicle-style queries before DDG."""
    text = sanitize_discovery_query((text or "").strip())
    if not text or is_listicle_discovery_query(text):
        return ""
    return text


def _tag_prompt(p: dict[str, str]) -> dict[str, str]:
    text = str(p.get("text") or "")
    pid = str(p.get("id") or "")
    sector = str(p.get("sub_sector") or infer_sub_sector(text, pid))
    return {**p, "sub_sector": sector}


def all_search_prompts(config: RunConfig, settings: Settings | None = None) -> list[dict[str, str]]:
    """Funnel L0–L2, discovery P1–P9, plus volume prompts for ~100 companies."""
    funnel = list(config.funnel_prompts or [])
    discovery = [p for p in (config.prompts or []) if p.get("id") not in {"L0", "L1", "L2"}]
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for p in funnel + discovery:
        text = _sanitize_prompt_text((p.get("text") or "").strip())
        if not text:
            continue
        key = " ".join(text.lower().split())
        if key in seen:
            continue
        seen.add(key)
        out.append(_tag_prompt({**p, "text": text}))

    scope = config.scope or {}
    geo = (scope.get("geographies") or ["global"])[0]
    market = str(scope.get("market") or "")
    terms = scope.get("industry_terms") if isinstance(scope.get("industry_terms"), list) else []
    eco = scope.get("ecosystem_functions") if isinstance(scope.get("ecosystem_functions"), list) else []
    vol_n = settings.volume_prompt_count if settings else 22
    for p in build_volume_prompts(
        market, geo, industry_terms=terms, ecosystem_functions=eco, max_prompts=vol_n
    ):
        text = _sanitize_prompt_text((p.get("text") or "").strip())
        if not text:
            continue
        key = " ".join(text.lower().split())
        if key in seen:
            continue
        seen.add(key)
        out.append(_tag_prompt({**p, "text": text}))
    return out


def _unique_company_count(hits: list[DiscoveryHit]) -> int:
    return len({h.name_raw.lower() for h in hits if h.name_raw})


def _valid_unique_count(hits: list[DiscoveryHit], scope: dict) -> int:
    names: set[str] = set()
    for h in hits:
        if not h.name_raw:
            continue
        dom = h.source_domain or ""
        if is_valid_company(h.name_raw, dom, scope=scope):
            names.add(h.name_raw.lower())
    return len(names)


async def _run_prompt(
    router: FreeSearchRouter,
    p: dict,
    *,
    scope: dict,
    market: str,
    search_topic: str,
    geo: str,
    hits: list[DiscoveryHit],
    tracker: QueryYieldTracker,
) -> None:
    text = p.get("text", "")
    if not text:
        return
    pid = str(p.get("id", "P0"))
    sector = str(p.get("sub_sector") or infer_sub_sector(text, pid))
    uniq_before = _unique_company_count(hits)
    valid_before = _valid_unique_count(hits, scope)

    results = await router.search(
        text,
        market=market,
        geo=geo,
        search_topic=search_topic,
        discovery_mode=True,
    )
    funnel_level = pid if pid in {"L0", "L1", "L2"} else ""
    for r in results:
        extracted = hits_from_search_result(
            r.title,
            r.link,
            r.snippet,
            prompt_id=pid,
            funnel_level=funnel_level,
            backend=r.backend,
            search_theme=text,
            scope=scope,
        )
        hits.extend(
            to_discovery_hits(
                extracted,
                prompt_id=pid,
                funnel_level=funnel_level,
                backend=r.backend,
                snippet=r.snippet,
                search_theme=text,
                scope=scope,
            )
        )

    uniq_after = _unique_company_count(hits)
    valid_after = _valid_unique_count(hits, scope)
    tracker.record(
        query_id=pid,
        query=text,
        sub_sector=sector,
        raw_hits=len(results),
        unique_added=max(0, uniq_after - uniq_before),
        validated_added=max(0, valid_after - valid_before),
    )
    m = tracker.by_query.get(pid)
    yld = m.yield_score if m else 0.0
    print(
        f"  [discovery] {pid} ({sector}): {len(results)} hits, "
        f"+{max(0, uniq_after - uniq_before)} companies, "
        f"+{max(0, valid_after - valid_before)} validated "
        f"({valid_after} valid / {uniq_after} unique, yield={yld:.2f})",
        flush=True,
    )


async def _discover_live(
    router: FreeSearchRouter,
    prompts: list[dict],
    *,
    scope: dict,
    fallback_query: str,
    settings: Settings | None = None,
    tracker: QueryYieldTracker | None = None,
    allow_mutations: bool = True,
) -> tuple[list[DiscoveryHit], QueryYieldTracker]:
    tracker = tracker or QueryYieldTracker()
    set_registry_scope(scope)
    hits: list[DiscoveryHit] = list(seed_discovery_hits(scope))
    if hits:
        n_co = len({h.name_raw for h in hits})
        print(
            f"  [discovery] LLM seed companies: {n_co} names, {len(hits)} hits "
            f"({scope_summary(scope)})",
            flush=True,
        )
    market = str(scope.get("market") or fallback_query)
    search_topic = str(scope.get("search_topic") or market)
    geo = (scope.get("geographies") or ["global"])[0]

    ordered = [p for p in prompts if p.get("id") in {"L0", "L1", "L2"}]
    ordered.sort(key=lambda p: p.get("id", ""))
    rest = [p for p in prompts if p not in ordered]
    tagged = [_tag_prompt(p) for p in ordered + rest]
    prioritized = tracker.prioritize(tagged)

    stop_at = 180
    min_prompts_run = 15
    if settings:
        stop_at = max(80, int(settings.target_unique_companies))
        total_prompts = len(prioritized)
        min_prompts_run = min(32, max(20, total_prompts // 2))

    prompts_run = 0
    for p in prioritized:
        text = p.get("text", "")
        if not text:
            continue
        prompts_run += 1
        await _run_prompt(
            router,
            p,
            scope=scope,
            market=market,
            search_topic=search_topic,
            geo=geo,
            hits=hits,
            tracker=tracker,
        )
        n_after = _unique_company_count(hits)
        if n_after >= stop_at and prompts_run >= min_prompts_run:
            print(
                f"  [discovery] Early stop: {n_after} unique companies after "
                f"{prompts_run} prompts (target {stop_at})",
                flush=True,
            )
            break

    if allow_mutations and (settings is None or not is_mock_run(settings)):
        mutation_prompts: list[dict[str, str]] = []
        seen_mut: set[str] = set()
        for m in tracker.low_yield_queries(max_items=4):
            for attempt in range(2):
                mut_text = mutate_low_yield_query(m.query, attempt)
                if not mut_text:
                    continue
                key = mut_text.lower()
                if key in seen_mut:
                    continue
                seen_mut.add(key)
                mutation_prompts.append(
                    {
                        "id": f"MU{m.query_id[:6]}_{attempt}",
                        "level": "mutation",
                        "text": mut_text,
                        "sub_sector": m.sub_sector,
                    }
                )

        for sector in tracker.undercovered_sectors(target=5)[:3]:
            for row in sub_sector_query_pool(sector, market, geo, count=2):
                key = row["text"].lower()
                if key in seen_mut:
                    continue
                seen_mut.add(key)
                mutation_prompts.append(row)

        if mutation_prompts:
            print(
                f"  [discovery] Running {len(mutation_prompts[:10])} mutation / "
                f"sub-sector boost queries",
                flush=True,
            )
            for p in mutation_prompts[:10]:
                await _run_prompt(
                    router,
                    p,
                    scope=scope,
                    market=market,
                    search_topic=search_topic,
                    geo=geo,
                    hits=hits,
                    tracker=tracker,
                )

    return hits, tracker


async def run_discovery(
    state: RunState,
    config: RunConfig,
    claude: ClaudeClient,
    settings: Settings,
    *,
    search_router: FreeSearchRouter,
) -> None:
    del claude
    scope = config.scope or {}
    prompts = all_search_prompts(config, settings)
    if not prompts:
        prompts = [{"id": "P1", "level": "discovery", "text": state.query, "sub_sector": "general"}]

    tracker = QueryYieldTracker()

    if is_mock_run(settings):
        funnel = config.funnel_prompts or [{"id": "L0", "level": "L0", "text": state.query}]
        hits = generate_mock_discovery_hits(state.query, funnel + prompts[:3], "mock")
    else:
        hits, tracker = await _discover_live(
            search_router,
            prompts,
            scope=scope,
            fallback_query=state.query,
            settings=settings,
            tracker=tracker,
        )

    target = settings.target_unique_companies
    geo = (scope.get("geographies") or ["global"])[0]
    market = str(scope.get("market") or state.query)
    eco = scope.get("ecosystem_functions") if isinstance(scope.get("ecosystem_functions"), list) else []
    max_widen = settings.widen_loop_max

    while _unique_company_count(hits) < settings.widen_if_unique_lt and state.widen_loops < max_widen:
        state.widen_loops += 1
        anchor = (scope.get("anchor_company") or "").strip() or None
        extra = build_widen_prompts(market, geo, anchor_company=anchor)
        terms = scope.get("industry_terms") if isinstance(scope.get("industry_terms"), list) else []
        extra.extend(
            build_volume_prompts(
                market,
                geo,
                industry_terms=terms,
                ecosystem_functions=eco,
                max_prompts=10,
            )[state.widen_loops * 2 : (state.widen_loops + 1) * 2 + 10]
        )
        extra = [_tag_prompt(p) for p in extra if _sanitize_prompt_text(p.get("text", ""))]
        if is_mock_run(settings):
            hits.extend(generate_mock_discovery_hits(state.query, extra, "widen"))
        else:
            widen_hits, tracker = await _discover_live(
                search_router,
                extra,
                scope=scope,
                fallback_query=state.query,
                settings=settings,
                tracker=tracker,
                allow_mutations=False,
            )
            hits.extend(widen_hits)
        if _unique_company_count(hits) >= target:
            break

    state.discovery_hits = [h for h in hits if h.name_raw and h.source_url]
    state.query_yield_metrics = tracker.summary()
    state.query_sector_validated = dict(tracker.sector_validated)
