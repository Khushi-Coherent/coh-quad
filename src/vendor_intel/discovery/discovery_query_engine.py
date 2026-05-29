"""
Adaptive discovery — query yield tracking, sub-sector diversity, mutation.

Precision-first: prioritizes queries that yield valid company names,
mutates low-yield queries with intent suffixes (never listicle phrasing).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from vendor_intel.discovery.discovery_query_quality import (
    is_listicle_discovery_query,
    sanitize_discovery_query,
)
from vendor_intel.funnel.prompt_builder import _q, geo_search_label, refine_search_topic

# Intent suffixes for mutation (never "top", "best", "list")
_MUTATION_SUFFIXES: tuple[str, ...] = (
    "headquarters official website",
    "corporate site GMP certified",
    "company profile ISO",
    "official website registered",
    "manufacturing plant facility",
)

_SUB_SECTOR_KEYWORDS: dict[str, tuple[str, ...]] = {
    "manufacturers": ("manufacturer", "formulation", "generics", "plant"),
    "api_manufacturers": ("api", "bulk drug", "active pharmaceutical"),
    "cdmo": ("contract manufacturing", "cdmo", "cmo", "gmp"),
    "exporters": ("exporter", "export", "who gmp"),
    "distributors": ("distributor", "authorized distributor", "wholesale"),
    "biotech": ("biotech", "biosimilar", "r&d"),
    "cyber_vendors": ("security vendor", "endpoint", "siem", "mssp"),
    "integrators": ("system integrator", "managed security"),
    "general": (),
}


def infer_sub_sector(query_text: str, prompt_id: str = "") -> str:
    low = f"{query_text} {prompt_id}".lower()
    for sector, keys in _SUB_SECTOR_KEYWORDS.items():
        if sector == "general":
            continue
        if any(k in low for k in keys):
            return sector
    return "general"


def mutate_low_yield_query(query: str, attempt: int = 0) -> str:
    """Rewrite a weak query with an intent suffix — not listicle keywords."""
    base = sanitize_discovery_query(query)
    if not base:
        return ""
    suffix = _MUTATION_SUFFIXES[attempt % len(_MUTATION_SUFFIXES)]
    mutated = sanitize_discovery_query(f"{base} {suffix}")
    if not mutated or is_listicle_discovery_query(mutated):
        return ""
    if mutated.lower() == base.lower():
        return ""
    return mutated


def sub_sector_query_pool(
    sector: str,
    market: str,
    geo: str,
    *,
    count: int = 2,
) -> list[dict[str, str]]:
    """Generate 2–3 extra queries for an under-covered sub-sector."""
    g = geo_search_label(geo)
    topic = refine_search_topic(market, geo)
    templates: dict[str, list[str]] = {
        "manufacturers": [
            _q(topic, "manufacturer", g, "formulation", "official", "site"),
            _q(topic, "manufacturing", g, "corporate", "website"),
            _q("formulation", topic, g, "GMP", "certified"),
        ],
        "api_manufacturers": [
            _q("API manufacturers", g, topic, "GMP", "official", "site"),
            _q("bulk drug", "API", "producer", g, "plant"),
            _q("active pharmaceutical ingredient", g, "manufacturer"),
        ],
        "cdmo": [
            _q("contract manufacturing", topic, g, "GMP", "CDMO"),
            _q("CDMO", topic, g, "official", "website"),
            _q(topic, "contract manufacturer", g, "ISO", "certified"),
        ],
        "exporters": [
            _q(topic, "exporter", g, "WHO", "GMP", "certified"),
            _q("pharmaceutical export", g, "company", "corporate", "site"),
        ],
        "distributors": [
            _q("authorized", topic, "distributor", g, "firm", "official"),
            _q(topic, "wholesale", "distributor", g, "corporate"),
        ],
        "biotech": [
            _q("biotech", topic, g, "R&D", "pipeline"),
            _q(topic, "biosimilar", g, "company", "official"),
        ],
        "general": [
            _q(topic, g, "headquarters", "corporate", "website"),
            _q(topic, "company", g, "official", "site"),
        ],
    }
    rows: list[dict[str, str]] = []
    for i, text in enumerate(templates.get(sector, templates["general"])[:count]):
        text = sanitize_discovery_query(text)
        if not text or is_listicle_discovery_query(text):
            continue
        rows.append(
            {
                "id": f"M{i + 1}_{sector[:4]}",
                "level": "mutation",
                "text": text,
                "sub_sector": sector,
            }
        )
    return rows


@dataclass
class QueryMetrics:
    query: str
    query_id: str
    sub_sector: str = "general"
    raw_hits: int = 0
    unique_companies: int = 0
    validated_companies: int = 0

    @property
    def yield_score(self) -> float:
        return self.validated_companies / max(self.raw_hits, 1)


@dataclass
class QueryYieldTracker:
    """Per-query and per-sub-sector metrics for one discovery run."""

    by_query: dict[str, QueryMetrics] = field(default_factory=dict)
    sector_validated: dict[str, int] = field(default_factory=dict)

    def record(
        self,
        *,
        query_id: str,
        query: str,
        sub_sector: str,
        raw_hits: int,
        unique_added: int,
        validated_added: int,
    ) -> None:
        key = query_id or query[:40]
        m = self.by_query.get(key)
        if m is None:
            m = QueryMetrics(query=query, query_id=key, sub_sector=sub_sector)
            self.by_query[key] = m
        m.raw_hits += raw_hits
        m.unique_companies += unique_added
        m.validated_companies += validated_added
        if validated_added > 0:
            self.sector_validated[sub_sector] = (
                self.sector_validated.get(sub_sector, 0) + validated_added
            )

    def priority_for_prompt(self, prompt: dict[str, str]) -> float:
        """Higher = run sooner. Boost weak sub-sectors; deprioritize saturated ones."""
        text = str(prompt.get("text") or "")
        pid = str(prompt.get("id") or "")
        sector = str(prompt.get("sub_sector") or infer_sub_sector(text, pid))
        base = 1.0

        sector_count = self.sector_validated.get(sector, 0)
        if sector_count < 5:
            base += 2.0
        elif sector_count > 10:
            base -= 1.5

        m = self.by_query.get(pid)
        if m:
            if m.validated_companies >= 10:
                base -= 1.0
            elif m.yield_score < 0.2 and m.raw_hits >= 5:
                base -= 2.0
            elif 0.2 <= m.yield_score <= 0.4:
                base += 0.5
            elif m.yield_score > 0.4:
                base += 1.0

        if prompt.get("level") == "mutation":
            base += 0.3
        return base

    def prioritize(self, prompts: list[dict[str, str]]) -> list[dict[str, str]]:
        return sorted(
            prompts,
            key=lambda p: self.priority_for_prompt(p),
            reverse=True,
        )

    def low_yield_queries(self, *, max_items: int = 5) -> list[QueryMetrics]:
        weak = [
            m
            for m in self.by_query.values()
            if m.raw_hits >= 3 and m.yield_score < 0.2
        ]
        weak.sort(key=lambda m: m.yield_score)
        return weak[:max_items]

    def undercovered_sectors(self, *, target: int = 5) -> list[str]:
        seen = set(_SUB_SECTOR_KEYWORDS) - {"general"}
        out = [s for s in seen if self.sector_validated.get(s, 0) < target]
        out.sort(key=lambda s: self.sector_validated.get(s, 0))
        return out

    def summary(self) -> list[dict]:
        rows = []
        for m in sorted(self.by_query.values(), key=lambda x: -x.validated_companies):
            rows.append(
                {
                    "query_id": m.query_id,
                    "query": m.query[:80],
                    "sub_sector": m.sub_sector,
                    "raw_hits": m.raw_hits,
                    "unique_companies": m.unique_companies,
                    "validated_companies": m.validated_companies,
                    "yield_score": round(m.yield_score, 3),
                }
            )
        return rows
