"""Interpret a free-form market brief into a structured scope using the LLM.

Supports three user intents, auto-detected:
  - "structured"  : user clearly states market + the segments to cover.
  - "detailed"    : user describes the value chain and which entities to INCLUDE / EXCLUDE for
                    market sizing (the analyst process). The LLM extracts sections + exclusions.
  - "standard"    : user gave only a bare market name -> default value-chain taxonomy is used.

The LLM is instructed to extract ONLY what the user stated (no invented requirements), so the
downstream run is scoped to the user's actual intent rather than a hallucinated one.
"""
from __future__ import annotations

from typing import Any

_SYS = (
    "You are a market-research scoping assistant. The user describes a market they want analysed - "
    "either briefly (just a market name) or in detail (value-chain entities, and which to include "
    "or exclude for market sizing). Interpret their intent and return a structured scope. "
    "CRITICAL: extract ONLY what the user actually stated or clearly implied - do NOT invent "
    "segments, exclusions, or requirements they did not express.\n\n"
    "Determine:\n"
    "- market: concise market name.\n"
    "- geography: the geography mentioned, else 'global'.\n"
    "- mode: 'detailed' if the user described value-chain segments and/or include-exclude rules; "
    "'structured' if they gave a market plus an explicit list of sections; 'standard' if they gave "
    "only a bare market name with no segmentation.\n"
    "- sections: EVERY functional entity / value-chain segment the brief describes - present the "
    "FULL value chain as sections (e.g. all of 'Manufacturers & Launch Providers', 'Satellite "
    "Operators', 'Ground Segment & Equipment Manufacturers', 'Network & Service Providers'), NOT "
    "only the ones kept for sizing. Concise headings of 2-6 words each; put examples/detail in "
    "'definition', NOT in the section names. Empty list for 'standard'.\n"
    "- exclude: the segments the user excludes from MARKET SIZING (counted elsewhere or to avoid "
    "double-counting), as short labels matching the section names (e.g. 'Satellite Manufacturers', "
    "'Launch Providers', 'Wholesale-Only Operators'). These STILL appear as sections - the label is "
    "used only to flag companies for the sizing note. Empty if none.\n"
    "- definition: a 2-4 sentence scope statement capturing what is IN and OUT, built only from what "
    "the user said. Empty for 'standard'.\n\n"
    'Return ONLY JSON: {"market":"","geography":"","mode":"","sections":[],"exclude":[],"definition":""}'
)


def interpret_brief(text: str, settings: Any, claude: Any | None = None) -> dict:
    """Return a scope dict. Falls back to a bare 'standard' scope if the LLM is unavailable
    or the input is empty."""
    raw = (text or "").strip()
    if not raw:
        return {"market": "", "geography": "global", "mode": "standard", "sections": [], "exclude": [], "definition": ""}
    if claude is None:
        from vendor_intel.clients.claude import ClaudeClient

        claude = ClaudeClient(settings)
    if not getattr(claude, "available", False):
        # no LLM: treat the whole input as the market name (standard run)
        return {"market": raw.split("\n")[0][:120], "geography": "global", "mode": "standard",
                "sections": [], "exclude": [], "definition": ""}

    model = getattr(settings, "market_map_model", None) or "claude-sonnet-4-6"
    try:
        out = claude.complete_json(_SYS, f"USER BRIEF:\n{raw[:6000]}", model=model, max_tokens=2048)
    except Exception:
        try:
            out = claude.complete_json(_SYS, f"USER BRIEF:\n{raw[:6000]}",
                                       model="claude-haiku-4-5-20251001", max_tokens=2048)
        except Exception:
            out = {}
    if not isinstance(out, dict):
        out = {}
    def _label(s: Any) -> str:
        # the LLM sometimes returns {name, definition} objects instead of plain strings
        if isinstance(s, dict):
            return str(s.get("name") or s.get("section") or s.get("label") or "").strip()
        return str(s).strip()

    market = str(out.get("market") or raw.split("\n")[0][:120]).strip()
    geo = str(out.get("geography") or "global").strip() or "global"
    mode = str(out.get("mode") or "standard").strip().lower()
    sections = [_label(s) for s in (out.get("sections") or []) if _label(s)]
    exclude = [_label(s) for s in (out.get("exclude") or []) if _label(s)]
    definition = str(out.get("definition") or "").strip()
    if mode not in ("detailed", "structured", "standard"):
        mode = "detailed" if (sections or exclude) else "standard"
    return {
        "market": market,
        "geography": geo,
        "mode": mode,
        "sections": sections,
        "exclude": exclude,
        "definition": definition,
    }
