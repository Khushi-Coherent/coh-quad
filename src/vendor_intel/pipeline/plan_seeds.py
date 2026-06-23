"""Inject Phase 1 LLM seed companies (priority, correct domains)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from vendor_intel.discovery.company_registry import normalize_seed_companies
from vendor_intel.funnel.scope_schema import normalize_run_scope


def load_scope_from_plan(plan_path: str | None) -> dict[str, Any]:
    if not plan_path:
        return {}
    p = Path(plan_path)
    if not p.is_file():
        return {}
    try:
        plan = json.loads(p.read_text(encoding="utf-8"))
        return normalize_run_scope(dict(plan.get("scope") or {}), str(plan.get("query") or ""))
    except Exception:
        return {}


def seed_companies_from_scope(scope: dict[str, Any]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for display, domain, fn in normalize_seed_companies(scope.get("seed_companies")):
        if not display or not domain:
            continue
        rows.append(
            {
                "name": display,
                "domain": domain.lower().removeprefix("www."),
                "discovery_source": "phase1_seed",
                "company_function": fn or "",
                "is_seed": True,
            }
        )
    return rows


async def resolve_user_seeds(
    names: list[str], settings: Any, country: str = "global"
) -> tuple[list[dict[str, str]], list[str]]:
    """Resolve analyst-provided company names to {canonical_name, primary_domain}.

    Returns (resolved, unresolved_names). One quick search per name finds the
    official domain so the company can be enriched/classified; names with no
    findable official site are returned in unresolved_names (reported to the user).
    """
    from vendor_intel.clients.search_router import FreeSearchRouter
    from vendor_intel.discovery.company_registry import (
        is_blocklisted_domain,
        resolve_official_domain,
    )
    from vendor_intel.utils.domains import domain_from_url

    clean = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not clean:
        return [], []
    router = FreeSearchRouter(settings)
    geo = (country or "global").strip()
    out: list[dict[str, str]] = []
    unresolved: list[str] = []
    for name in clean:
        q = f"{name} official website" + (f" {geo}" if geo and geo.lower() != "global" else "")
        try:
            rows = await router.search(q, market=name, geo=geo, search_topic=name, discovery_mode=False)
        except Exception:
            rows = []
        cands: list[str] = []
        for r in rows[:8]:
            d = domain_from_url(getattr(r, "link", "") or "")
            if d and not is_blocklisted_domain(d) and d not in cands:
                cands.append(d)
        # Only accept a domain that actually matches the company name — never grab the top
        # unrelated result (that put mercadopago.com.br under 'V-TEX', a directory under
        # 'Donadon'). Unmatched names are reported as unresolved (honest), not mis-attached.
        dom = resolve_official_domain(name, cands)
        if dom:
            out.append({"canonical_name": name, "primary_domain": dom, "company_function": ""})
            print(f"  [seeds] resolved '{name}' -> {dom}", flush=True)
        else:
            unresolved.append(name)
            print(f"  [seeds] could not resolve an official domain for '{name}'", flush=True)
    return out, unresolved


def merge_user_seeds_into_scope(scope: dict[str, Any], resolved: list[dict[str, str]]) -> dict[str, Any]:
    """Prepend analyst seeds to scope.seed_companies (deduped by domain)."""
    if not resolved:
        return scope
    existing = list(scope.get("seed_companies") or [])
    have = set()
    for s in existing:
        d = (s.get("primary_domain") if isinstance(s, dict) else "") or ""
        if d:
            have.add(d.lower().removeprefix("www."))
    merged = list(resolved)
    for s in existing:
        d = (s.get("primary_domain") if isinstance(s, dict) else "") or ""
        if d.lower().removeprefix("www.") not in {r["primary_domain"].lower().removeprefix("www.") for r in resolved}:
            merged.append(s)
    scope = dict(scope)
    scope["seed_companies"] = merged
    return scope


def merge_seeds_first(
    companies: list[dict[str, str]],
    scope: dict[str, Any],
) -> tuple[list[dict[str, str]], set[str]]:
    """Seeds at front; dedupe by domain."""
    seeds = seed_companies_from_scope(scope)
    seed_doms = {s["domain"] for s in seeds if s.get("domain")}
    by_dom: dict[str, dict[str, str]] = {}
    for s in seeds:
        dom = s.get("domain") or ""
        if dom:
            by_dom[dom] = s
    for c in companies:
        dom = (c.get("domain") or "").strip().lower()
        if not dom:
            continue
        if dom not in by_dom:
            by_dom[dom] = {**c, "is_seed": False}
    ordered = list(by_dom.values())
    ordered.sort(key=lambda x: (0 if x.get("is_seed") else 1, x.get("name", "")))
    return ordered, seed_doms
