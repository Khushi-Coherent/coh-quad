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
