"""Fields for pipeline CSV export — website extract and data provenance."""
from __future__ import annotations

import re
from typing import Any


def _one_line(text: str, max_len: int = 2000) -> str:
    s = re.sub(r"[\r\n\t]+", " ", (text or "").strip())
    s = re.sub(r"\s{2,}", " ", s)
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def extract_company_summary(smart_data: dict[str, Any] | None, *, max_len: int = 2000) -> str:
    """Short blurb from crawl/SSC/ddgs text for the CSV."""
    if not smart_data:
        return ""
    err = str(smart_data.get("error") or "")
    if err in ("no_crawl", "ssc_failed", "no_domain") and not smart_data.get("pages"):
        return ""

    bits: list[str] = []
    data = smart_data.get("data") or {}
    if isinstance(data, dict):
        co = data.get("company") or {}
        if isinstance(co, dict):
            for key in ("description", "about", "tagline", "overview"):
                val = co.get(key)
                if val and str(val).strip():
                    bits.append(str(val).strip())
            name = co.get("name")
            if name and str(name).strip() and str(name).strip().lower() not in bits[0:1]:
                pass
        biz = data.get("business") or {}
        if isinstance(biz, dict):
            for key in ("products", "services", "industries", "segments"):
                val = biz.get(key)
                if isinstance(val, list) and val:
                    label = key.replace("_", " ").title()
                    bits.append(f"{label}: {', '.join(str(x) for x in val[:10])}")
                elif val and not isinstance(val, list):
                    bits.append(f"{key}: {val}")
        intel = data.get("intel") or {}
        if isinstance(intel, dict):
            summary = intel.get("summary") or intel.get("synthesis")
            if summary and str(summary).strip():
                bits.append(str(summary).strip())

    pages = smart_data.get("pages") or []
    if pages and isinstance(pages[0], dict):
        page_text = str(pages[0].get("text") or "").strip()
        if page_text and len(page_text) >= 80:
            if not bits:
                bits.append(page_text[:1400])
            elif len(" ".join(bits)) < 200:
                bits.append(page_text[:800])

    if not bits and err:
        return _one_line(f"(enrichment: {err})", max_len=200)

    return _one_line(" ".join(bits), max_len=max_len)


def format_data_sources(
    discovery_source: str,
    enrichment_source: str,
    smart_data: dict[str, Any] | None,
) -> str:
    """Human-readable provenance: search → website fetch method → URL."""
    parts: list[str] = []
    disc = (discovery_source or "").strip()
    if disc:
        parts.append(f"discovery={disc}")

    enrich = (enrichment_source or "").strip()
    if enrich:
        parts.append(f"enrichment={enrich}")

    if smart_data:
        inner = smart_data.get("source")
        if not inner and isinstance(smart_data.get("data"), dict):
            inner = (smart_data.get("data") or {}).get("source")
        if inner and str(inner) not in enrich:
            parts.append(f"fetch={inner}")

        pages = smart_data.get("pages") or []
        if pages and isinstance(pages[0], dict):
            url = str(pages[0].get("url") or "").strip()
            if url:
                parts.append(f"page={url[:160]}")

        if not enrich and smart_data.get("error"):
            parts.append(f"enrichment_note={smart_data.get('error')}")

    return " | ".join(parts) if parts else "unknown"
