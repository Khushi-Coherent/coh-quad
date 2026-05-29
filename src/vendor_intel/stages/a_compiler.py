from __future__ import annotations

import logging
import time
from typing import Any

from vendor_intel.clients.claude import ClaudeClient
from vendor_intel.config import Settings, _project_root
from vendor_intel.funnel.offline_compiler import build_offline_compiler_plan
from vendor_intel.funnel.query_intent import enrich_scope_from_query, parse_query_parts
from vendor_intel.funnel.scope_schema import normalize_run_scope, scope_summary
from vendor_intel.live_checks import LiveConfigError
from vendor_intel.mock.fixtures import MOCK_CONFIG_BASE, build_mock_compiler_config, is_mock_run
from vendor_intel.models import RunConfig

logger = logging.getLogger(__name__)

MOCK_CONFIG_DEFAULTS = {
    "evidence_policy": {"min_distinct_domains_final": 3, "min_domains_per_gate": 2},
    "freshness_policy": {"corporate_events_lookback_days": 7, "ma_cache_ttl_hours": 0},
}


def _as_config_dict(value: Any, default: dict[str, Any]) -> dict[str, Any]:
    """LLM sometimes returns gates/listing_rules as strings — coerce to dict."""
    if isinstance(value, dict) and value:
        return value
    if isinstance(value, dict):
        return dict(default)
    return dict(default)


def _load_compiler_system() -> str:
    path = _project_root() / "config" / "prompts" / "compiler_system.txt"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return (
        "You are a market research query compiler. Output JSON only with scope, "
        "funnel_prompts, discovery_prompts, and defaults."
    )


def _load_minimal_compiler_system() -> str:
    path = _project_root() / "config" / "prompts" / "compiler_minimal.txt"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return _load_compiler_system()


def _llm_failed(data: Any) -> bool:
    if not isinstance(data, dict):
        return True
    scope = data.get("scope")
    if isinstance(scope, dict) and (
        scope.get("market") or scope.get("ecosystem_functions")
    ):
        return False
    if data.get("error") or data.get("status") == "llm_failed":
        return True
    return True


def _llm_error_message(data: Any) -> str:
    if not isinstance(data, dict):
        return "invalid response"
    if data.get("error"):
        return str(data["error"])[:200]
    if data.get("raw_preview"):
        return str(data["raw_preview"])[:200]
    return "missing scope.market in JSON"


def _normalize_prompts(raw: Any, *, discovery_only: bool = False) -> list[dict[str, str]]:
    from vendor_intel.discovery.discovery_query_quality import (
        is_listicle_discovery_query,
        sanitize_discovery_query,
    )

    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for i, p in enumerate(raw, start=1):
        if not isinstance(p, dict) or not (p.get("text") or "").strip():
            continue
        pid = str(p.get("id", f"P{i}"))
        if discovery_only and pid in {"L0", "L1", "L2"}:
            continue
        text = sanitize_discovery_query(str(p["text"]).strip())
        if not text or is_listicle_discovery_query(text):
            continue
        out.append(
            {
                "id": pid,
                "level": str(p.get("level", "discovery" if pid.startswith("P") else pid)),
                "text": text,
            }
        )
    return out


def _merge_partial_llm(scope: dict[str, Any], data: dict[str, Any], query: str) -> tuple[dict, list, list]:
    """Use LLM scope fields even when prompts are incomplete."""
    llm_scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
    merged = {**scope, **llm_scope}
    merged["scope_source"] = (
        "llm_partial" if data.get("_salvaged") or data.get("status") == "llm_partial" else "llm"
    )
    funnel = _normalize_prompts(data.get("funnel_prompts") or [])
    discovery = _normalize_prompts(
        data.get("discovery_prompts") or data.get("prompts") or [],
        discovery_only=True,
    )
    merged = enrich_scope_from_query(merged, query)
    merged = normalize_run_scope(merged, query)
    return merged, funnel, discovery


def _resolve_compile_model(settings: Settings, claude: ClaudeClient, attempt: int) -> str | None:
    if settings.llm_provider != "opencode":
        return None
    from vendor_intel.placeholders.llm import opencode_models_for_attempt

    return opencode_models_for_attempt(attempt, claude._resolve_model())


def compile_query(query: str, claude: ClaudeClient, settings: Settings) -> RunConfig:
    if is_mock_run(settings):
        return build_mock_compiler_config(query)

    from vendor_intel.placeholders.load_keys import apply_env_overrides

    apply_env_overrides()

    if not claude.available:
        raise LiveConfigError(
            "Live mode requires an LLM API key in .env "
            "(OPENCODE_API_KEY, GEMINI_API_KEY, GROQ_API_KEY, or ANTHROPIC_API_KEY). "
            "See LIVE_SETUP.md."
        )

    system_full = _load_compiler_system()
    system_minimal = _load_minimal_compiler_system()
    user = f"User query:\n{query}\n"
    user_minimal = f"Query: {query}\nFill the JSON template for this market and geography."

    data: Any = {"status": "llm_failed"}
    last_err = ""
    consecutive_server_errors = 0

    for attempt in range(2):
        if attempt == 1 and consecutive_server_errors >= 1:
            print("  [llm] Skipping extra API call after server error — using offline plan", flush=True)
            break
        use_minimal = attempt >= 1
        system = system_minimal if use_minimal else system_full
        prompt_user = user_minimal if use_minimal else user
        model = _resolve_compile_model(settings, claude, attempt)
        max_tok = 2048 if use_minimal else 4096
        if model:
            print(f"  [llm] Compile attempt {attempt + 1} model={model}", flush=True)

        data = claude.complete_json(
            system, prompt_user, model=model, max_tokens=max_tok
        )
        if not _llm_failed(data):
            if data.get("_salvaged"):
                print("  [llm] Recovered partial JSON from broken LLM response", flush=True)
            break

        raw_text = data.get("_raw_text") if isinstance(data, dict) else None
        if raw_text:
            try:
                from vendor_intel.placeholders.llm import _extract_json, salvage_compiler_payload

                salvaged = salvage_compiler_payload(str(raw_text))
                if salvaged.get("scope"):
                    data = {**salvaged, "status": "llm_partial", "_salvaged": True}
                    print("  [llm] Salvaged scope from raw LLM text", flush=True)
                    break
                repaired = _extract_json(str(raw_text))
                if isinstance(repaired, dict) and repaired.get("scope"):
                    data = repaired
                    print("  [llm] Recovered JSON via local repair", flush=True)
                    break
            except Exception:
                pass

        last_err = _llm_error_message(data)
        if "http_5" in last_err or "empty_response" in last_err:
            consecutive_server_errors += 1
        logger.warning("LLM compile attempt %s failed: %s", attempt + 1, last_err)
        if attempt < 1:
            time.sleep(2.0 if consecutive_server_errors else 0.5)

    scope: dict[str, Any] = {}
    funnel_prompts: list[dict[str, str]] = []
    discovery_prompts: list[dict[str, str]] = []

    if not _llm_failed(data):
        scope = dict(data.get("scope") or {})
        scope["scope_source"] = (
            "llm_partial" if data.get("_salvaged") or data.get("status") == "llm_partial" else "llm"
        )
        funnel_prompts = _normalize_prompts(data.get("funnel_prompts") or [])
        discovery_prompts = _normalize_prompts(
            data.get("discovery_prompts") or data.get("prompts") or [],
            discovery_only=True,
        )
        print(
            f"  [llm] Compiler OK ({settings.llm_provider} / {claude._resolve_model()}) — "
            f"{len(funnel_prompts)} funnel + {len(discovery_prompts)} discovery prompts",
            flush=True,
        )
    elif isinstance(data, dict) and isinstance(data.get("scope"), dict):
        parsed_market, parsed_geo = parse_query_parts(query)
        scope = {
            "market": parsed_market,
            "geographies": [parsed_geo],
            "scope_source": "regex_fallback",
        }
        scope, funnel_prompts, discovery_prompts = _merge_partial_llm(scope, data, query)
        print(
            f"  [llm] Partial LLM scope; prompts from fallback merge. Last error: {last_err}",
            flush=True,
        )
    else:
        parsed_market, parsed_geo = parse_query_parts(query)
        scope = {
            "market": parsed_market,
            "geographies": [parsed_geo],
            "interpretation_summary": f"Market map: {parsed_market} in {parsed_geo}"
            if parsed_geo != "global"
            else f"Market map: {parsed_market}",
            "scope_source": "regex_fallback",
        }
        print(
            f"  [llm] Compiler API failed ({settings.llm_provider}) — building offline plan. "
            f"Reason: {last_err}",
            flush=True,
        )

    scope = enrich_scope_from_query(scope, query)
    scope = normalize_run_scope(scope, query)

    if not funnel_prompts or not discovery_prompts or not scope.get("ecosystem_functions"):
        scope, funnel_prompts, discovery_prompts = build_offline_compiler_plan(query, scope)
        n_seeds = len(scope.get("seed_companies") or [])
        print(
            f"  [llm] Offline plan: {len(scope.get('ecosystem_functions') or [])} roles, "
            f"{n_seeds} seed companies, "
            f"{len(funnel_prompts)} funnel + {len(discovery_prompts)} discovery prompts",
            flush=True,
        )
        if n_seeds == 0:
            print(
                "  [llm] Tip: OpenCode returned empty — set OPENCODE_MODEL=nemotron-3-super-free in .env "
                "and re-run Phase 1 for LLM seeds, or continue (Phase 2 still runs).",
                flush=True,
            )

    if not scope.get("relevance_keywords"):
        print(
            "  [llm] Warning: scope missing relevance_keywords — offline/LLM merge issue",
            flush=True,
        )
    print(f"  [llm] Run scope: {scope_summary(scope)}", flush=True)

    raw = data if isinstance(data, dict) else {}
    gates = _as_config_dict(raw.get("gates"), MOCK_CONFIG_BASE["gates"])
    listing_rules = _as_config_dict(
        raw.get("listing_rules"), MOCK_CONFIG_BASE["listing_rules"]
    )
    ranking = _as_config_dict(raw.get("ranking"), MOCK_CONFIG_BASE.get("ranking", {}))
    evidence_policy = _as_config_dict(
        raw.get("evidence_policy"), MOCK_CONFIG_DEFAULTS["evidence_policy"]
    )
    freshness_policy = _as_config_dict(
        raw.get("freshness_policy"), MOCK_CONFIG_DEFAULTS["freshness_policy"]
    )
    if not isinstance(raw.get("gates"), dict):
        logger.warning(
            "LLM returned non-dict gates=%r — using defaults", raw.get("gates")
        )

    return RunConfig(
        scope=scope,
        funnel_prompts=funnel_prompts,
        prompts=discovery_prompts,
        gates=gates,
        listing_rules=listing_rules,
        ranking=ranking,
        evidence_policy=evidence_policy,
        freshness_policy=freshness_policy,
    )
