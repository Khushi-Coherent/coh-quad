"""Geography-aware pipeline caps — global runs aim for higher recall with fair quality."""
from __future__ import annotations

from vendor_intel.config import Settings

_GLOBAL_ALIASES = frozenset(
    {"global", "worldwide", "international", "all regions", "all", "world"}
)


def is_global_geography(geo: str | None) -> bool:
    g = (geo or "global").strip().lower()
    if not g:
        return True
    return g in _GLOBAL_ALIASES


def pipeline_limits(
    settings: Settings,
    *,
    recall: bool,
    country: str | None,
) -> dict[str, int | float]:
    """Resolved discover/enrich/export thresholds for this run."""
    if recall:
        return {
            "discover": 150,
            "enrich": 150,
            "min_conf": 0.0,
            "export_max": 200,
            "export_min": 0,
            "min_quality": 0.0,
            "smoke_prompts": 0,
            "volume_prompts": 50,
            "discovery_prompts": 24,
        }

    global_run = is_global_geography(country)
    if global_run:
        return {
            "discover": int(
                getattr(settings, "pipeline_global_discover_max", 120) or 120
            ),
            "enrich": int(getattr(settings, "pipeline_global_enrich_max", 90) or 90),
            "min_conf": float(
                getattr(settings, "pipeline_global_min_export_confidence", 0.48) or 0.48
            ),
            "export_max": int(
                getattr(settings, "pipeline_global_export_max_rows", 100) or 100
            ),
            "export_min": int(
                getattr(settings, "pipeline_global_export_min_rows", 55) or 55
            ),
            "min_quality": float(
                getattr(settings, "pipeline_global_min_quality", 0.48) or 0.48
            ),
            "smoke_prompts": int(
                getattr(settings, "phase1_global_smoke_max_prompts", 10) or 10
            ),
            "volume_prompts": int(
                getattr(settings, "pipeline_global_volume_prompt_count", 36) or 36
            ),
            "discovery_prompts": int(
                getattr(settings, "phase1_global_discovery_prompts", 20) or 20
            ),
        }

    return {
        "discover": int(getattr(settings, "pipeline_discover_max", 70) or 70),
        "enrich": int(getattr(settings, "pipeline_enrich_max", 50) or 50),
        "min_conf": float(
            getattr(settings, "pipeline_min_export_confidence", 0.55) or 0.55
        ),
        "export_max": int(getattr(settings, "pipeline_export_max_rows", 65) or 65),
        "export_min": int(getattr(settings, "pipeline_export_min_rows", 35) or 35),
        "min_quality": 0.55,
        "smoke_prompts": int(getattr(settings, "phase1_smoke_max_prompts", 4) or 4),
        "volume_prompts": int(getattr(settings, "volume_prompt_count", 25) or 25),
        "discovery_prompts": 12,
    }
