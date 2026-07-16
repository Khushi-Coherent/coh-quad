#!/usr/bin/env python3
"""
Vendor Intelligence — Streamlit UI

Run:
  .venv\\Scripts\\python.exe -m streamlit run app.py

Or:
  streamlit run app.py
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pandas as pd
import streamlit as st

# The pipeline runs in a background worker thread, which has no Streamlit ScriptRunContext.
# Streamlit logs a harmless WARNING for every widget/state touch from that thread, which floods
# the console during a run. These are explicitly documented as safe to ignore — quiet all
# Streamlit warnings (ERROR/CRITICAL still surface).
logging.getLogger("streamlit").setLevel(logging.ERROR)

from ui.bootstrap import (
    ROOT,
    env_warnings,
    init_env,
    live_validation_warnings,
    load_settings,
    output_dir,
    phase1_debug_dir,
    pipeline_caps,
)
from ui.services import (
    JobRunner,
    list_result_csvs,
    load_queries_file,
    load_session_log,
    pipeline_is_busy,
    slug,
)
from ui.styles import CUSTOM_CSS

st.set_page_config(
    page_title="Vendor Intelligence",
    page_icon="🔍",
    layout="wide",
    initial_sidebar_state="expanded",
)

init_env()

# ---------------------------------------------------------------------------
# Session defaults
# ---------------------------------------------------------------------------
if "active_job" not in st.session_state:
    st.session_state.active_job = {"running": False}
if "selected_csv" not in st.session_state:
    st.session_state.selected_csv = None

JOB_RUNNER = JobRunner("active_job")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
PROFILE_HELP = {
    "quality": "Highest-quality export — fewer, well-verified companies.",
    "balanced": "Balance between quality and coverage.",
    "recall": "Maximum coverage — more companies, lighter filtering.",
}

PHASES = [
    ("1", "Market plan", "AI maps the market and its value chain"),
    ("2", "Discovery", "Finds the companies active in the market"),
    ("3", "Enrichment", "Site crawl + signals extraction"),
    ("4", "Classification", "LLM assigns role & relevance"),
    ("5", "Export", "Quality filter → CSV"),
]


GEO_EXAMPLES = "global · United States · Europe · North America · Latin America · APAC · MENA · India · Germany"


def geography_input(label: str = "Geography", *, key: str | None = None) -> str:
    """Free-text geography — same as CLI --country."""
    if key and key not in st.session_state:
        st.session_state[key] = "global"
    kwargs: dict = {
        "label": label,
        "placeholder": "e.g. United States, Europe, North America",
        "help": 'Type any country or region. Use "global" for worldwide.',
    }
    if key:
        kwargs["key"] = key
    raw = st.text_input(**kwargs)
    if raw is None:
        raw = ""
    return raw.strip() or "global"


def render_hero(title: str, subtitle: str) -> None:
    st.markdown(
        f'<div class="hero"><h1>{title}</h1><p>{subtitle}</p></div>',
        unsafe_allow_html=True,
    )


def metric_card(label: str, value: str) -> None:
    st.markdown(
        f'<div class="metric-card"><div class="label">{label}</div>'
        f'<div class="value">{value}</div></div>',
        unsafe_allow_html=True,
    )


def render_phase_pills() -> None:
    pills = "".join(f'<span class="phase-pill">Phase {n}: {name}</span>' for n, name, _ in PHASES)
    st.markdown(pills, unsafe_allow_html=True)


def status_class(verdict: str) -> str:
    v = verdict.upper()
    if v == "GOOD":
        return "status-ok"
    if v in ("WARN", "PARTIAL"):
        return "status-warn"
    return "status-fail"


@st.fragment(run_every=3)
def _live_job_status() -> None:
    """Auto-refresh only this block while a job runs (avoids full-page rerun spam)."""
    job = st.session_state.get("active_job") or {}
    if not (job.get("running") or job.get("result") or job.get("error")):
        return

    st.markdown("### Run status")
    if job.get("running"):
        elapsed = int(time.time() - job.get("started_at", time.time()))
        st.progress(
            min(elapsed / 1500, 0.95),
            text=f"Running… {elapsed // 60}m {elapsed % 60}s elapsed",
        )
        st.info(
            "Keep this tab open. Do not click **Start** again or press **Ctrl+C** in the "
            "terminal until the run finishes (~15–25 min)."
        )
    elif job.get("error"):
        st.error(f"Pipeline failed: {job['error']}")
    elif job.get("result"):
        result = job["result"]
        if job.get("job_type") == "pipeline":
            companies = len(result.get("relevant_companies") or [])
            llm = result.get("llm_usage") or {}
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Exported", companies)
            m2.metric("Classified", len(result.get("all_classified") or []))
            m3.metric("LLM calls", llm.get("llm_calls_total", "—"))
            m4.metric("Est. cost", f"${llm.get('estimated_cost_usd', 0):.4f}")
            if result.get("_csv_path"):
                st.success(f"CSV saved: `{result['_csv_path']}`")
                try:
                    df = pd.read_csv(result["_csv_path"])
                    st.dataframe(df, width="stretch", hide_index=True)
                    st.download_button(
                        "Download CSV",
                        df.to_csv(index=False).encode("utf-8"),
                        file_name=Path(result["_csv_path"]).name,
                        mime="text/csv",
                        key="dl_pipeline_csv",
                    )
                except Exception as exc:
                    st.warning(str(exc))
        else:
            manifest = result.get("manifest") or {}
            report_md = result.get("report_md") or ""
            verdict, notes = JOB_RUNNER.verdict_badge(manifest)
            st.markdown(
                f'Verdict: <span class="{status_class(verdict)}">{verdict}</span>',
                unsafe_allow_html=True,
            )
            for note in notes:
                st.markdown(f"- {note}")
            scope = manifest.get("scope") or {}
            c1, c2, c3 = st.columns(3)
            c1.metric("Market segments", len(scope.get("value_chain_layers") or []))
            c2.metric("Search angles", len(manifest.get("discovery_prompts") or []))
            c3.metric("Market keywords", len(scope.get("include_keywords") or []))
            defn = str(scope.get("market_definition") or "").strip()
            if defn:
                st.markdown("**Market definition**")
                st.info(defn)
            with st.expander("Full Phase 1 report", expanded=False):
                st.markdown(report_md)
            if job.get("query") and job.get("country"):
                s = slug(job["query"], job["country"])
                st.caption(f"Saved to `output/phase1_debug/{s}.json`")

    if job.get("log"):
        st.markdown("**Live log**")
        st.markdown(f'<div class="log-box">{job["log"][-8000:]}</div>', unsafe_allow_html=True)

    if not job.get("running") and (job.get("result") or job.get("error")):
        if st.button("Clear run status", key="clear_job_status"):
            st.session_state.active_job = {"running": False}
            st.rerun()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
def page_home() -> None:
    render_hero(
        "Vendor Intelligence",
        "Discover market participants, classify their roles, and export CEO-quality landscape CSVs.",
    )

    csvs = list_result_csvs()
    log = load_session_log()
    ok_runs = [e for e in log if e.get("status") == "ok"]
    total_exported = sum(int(e.get("companies_exported") or 0) for e in ok_runs)

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        metric_card("Demo CSVs", str(len(csvs)))
    with c2:
        metric_card("Pipeline runs", str(len(log)))
    with c3:
        metric_card("Companies exported", str(total_exported))
    with c4:
        out = output_dir()
        metric_card("Output folder", out.name)

    st.markdown("### Pipeline at a glance")
    render_phase_pills()
    for n, name, desc in PHASES:
        st.markdown(f"**Phase {n} — {name}:** {desc}")

    st.markdown("### Recent runs")
    if not log:
        st.info("No runs yet. Go to **Run Pipeline** to start your first market query.")
    else:
        for entry in reversed(log[-8:]):
            status = entry.get("status", "?")
            q = entry.get("query", "?")
            c = entry.get("country", "global")
            n_co = entry.get("companies_exported", "—")
            t = entry.get("elapsed_minutes", "—")
            icon = "✅" if status == "ok" else "❌"
            st.markdown(
                f'<div class="result-card">{icon} <strong>{q}</strong> ({c}) '
                f"— {n_co} companies · {t} min</div>",
                unsafe_allow_html=True,
            )

    if csvs:
        st.markdown("### Latest results")
        latest = csvs[0]
        try:
            secs, _ = _parse_sectioned_csv(latest)
            n_companies = sum(len(rows) for n, rows in secs if "not verified" not in n.lower())
            seg_names = [n for n, rows in secs if rows and "not verified" not in n.lower()]
            st.markdown(
                f'<div class="result-card"><strong>{latest.name.replace(".csv", "").replace("_", " ").title()}</strong>'
                f" — {n_companies} companies across {len(seg_names)} segments</div>",
                unsafe_allow_html=True,
            )
            st.caption("Open **Market Landscape** to view and present the full breakdown.")
        except Exception as exc:
            st.warning(f"Could not preview {latest.name}: {exc}")


def _profile_cap_picker(key_prefix: str) -> tuple[str, str]:
    from vendor_intel.pipeline.cap_profiles import CAP_TIERS, DEFAULT_CAP, cap_keys

    colp, colc = st.columns(2)
    with colp:
        profile = st.selectbox(
            "Pipeline profile", ["quality", "balanced", "recall"], index=0,
            help=PROFILE_HELP["quality"], key=f"{key_prefix}profile",
        )
    with colc:
        _caps = cap_keys()
        cap = st.selectbox(
            "Result cap (how many companies)", _caps, index=_caps.index(DEFAULT_CAP),
            format_func=lambda k: f"{CAP_TIERS[k]['label']} — {CAP_TIERS[k]['approx']}",
            help="Bigger cap = more companies + more discovery, slower run.", key=f"{key_prefix}cap",
        )
    st.caption(PROFILE_HELP.get(profile, ""))
    _t = CAP_TIERS[cap]
    st.caption(f"**{_t['label']}** cap → {_t['approx']}, {_t['time']}.")
    return profile, cap


def page_run_pipeline() -> None:
    render_hero("Run Pipeline", "Full 5-phase run — typically 15–25 minutes per market query.")

    for w in env_warnings():
        st.warning(w)

    mode = st.radio(
        "How do you want to define the market?",
        [
            "Quick — market name (and, optionally, the segments)",
            "Detailed brief — describe the value chain & what to include / exclude",
        ],
        help="Quick: type the market (e.g. 'Atomic Clock Market') or 'Market | Country | Segment A; "
        "Segment B'. Detailed: paste a value-chain brief — the AI works out which segments to cover "
        "and which to exclude, and you review it before the run starts.",
    )
    is_brief = mode.startswith("Detailed")
    job = st.session_state.active_job

    # ---- Quick mode -------------------------------------------------------
    if not is_brief:
        st.session_state.pop("brief_spec", None)
        with st.form("pipeline_form_quick", border=True):
            col1, col2 = st.columns([2, 1])
            with col1:
                query = st.text_input(
                    "Market query",
                    placeholder='e.g. "Atomic Clock Market"  or  "Market | US | Segment A; Segment B"',
                )
            with col2:
                country = geography_input(key="run_country")
                st.caption(f"Examples: {GEO_EXAMPLES}")
            profile, cap = _profile_cap_picker("quick_")
            submitted = st.form_submit_button("Start pipeline run", type="primary", width="stretch")
        if submitted:
            if not query.strip():
                st.error("Enter a market query.")
            elif job.get("running") or pipeline_is_busy():
                st.warning("A pipeline is already running — wait for it to finish.")
            elif not JOB_RUNNER.start(
                st.session_state, job_type="pipeline", query=query.strip(),
                country=country, profile=profile, cap=cap,
            ):
                st.warning("Could not start — another pipeline may be running.")
            else:
                st.rerun()
        _live_job_status()
        return

    # ---- Detailed-brief mode: Step 1 interpret, Step 2 review & run --------
    st.markdown("**Step 1 — paste your market brief**")
    brief = st.text_area(
        "Market brief", height=240, label_visibility="collapsed", key="brief_text",
        placeholder=(
            "Describe the market and its value chain. List the functional entities (upstream "
            "manufacturers, operators, ground/equipment, service providers), and say which to "
            "INCLUDE and which to EXCLUDE for market sizing.\n\nThe AI reads this, then shows you "
            "its interpretation to confirm before the run starts."
        ),
    )
    if st.button("🔍 Interpret brief", type="secondary"):
        if not brief.strip():
            st.error("Paste a brief first.")
        else:
            with st.spinner("Reading your brief with the AI…"):
                from ui.bootstrap import load_settings
                from vendor_intel.funnel.brief_interpreter import interpret_brief

                st.session_state["brief_spec"] = interpret_brief(brief, load_settings("quality"))
            for k in ("sp_market", "sp_geo", "sp_inc", "sp_exc", "sp_def"):
                st.session_state.pop(k, None)
            st.rerun()

    spec = st.session_state.get("brief_spec")
    if spec:
        st.divider()
        st.markdown("**Step 2 — review the AI's interpretation, edit anything, then run**")
        st.caption(f"Detected mode: **{spec.get('mode', 'standard')}**")
        m = st.text_input("Market", value=spec.get("market", ""), key="sp_market")
        g = st.text_input("Geography", value=spec.get("geography", "global") or "global", key="sp_geo")
        c1, c2 = st.columns(2)
        with c1:
            inc = st.text_area(
                "Segments to INCLUDE (one per line)",
                value="\n".join(spec.get("sections") or []), height=150, key="sp_inc",
            )
        with c2:
            exc = st.text_area(
                "Segments to EXCLUDE (one per line)",
                value="\n".join(spec.get("exclude") or []), height=150, key="sp_exc",
            )
        defn = st.text_area("Scope definition", value=spec.get("definition", ""), height=90, key="sp_def")
        profile, cap = _profile_cap_picker("brief_")
        if st.button("✅ Looks right — start run", type="primary", width="stretch"):
            edited = {
                "market": m.strip(),
                "geography": g.strip() or "global",
                "sections": [x.strip() for x in inc.splitlines() if x.strip()],
                "exclude": [x.strip() for x in exc.splitlines() if x.strip()],
                "definition": defn.strip(),
            }
            if not edited["market"]:
                st.error("Market name is required.")
            elif job.get("running") or pipeline_is_busy():
                st.warning("A pipeline is already running — wait for it to finish.")
            elif not JOB_RUNNER.start(
                st.session_state, job_type="pipeline", query="",
                country=edited["geography"], profile=profile, cap=cap, scope=edited,
            ):
                st.warning("Could not start — another pipeline may be running.")
            else:
                st.session_state.pop("brief_spec", None)
                st.rerun()

    _live_job_status()


def page_phase1() -> None:
    render_hero(
        "Phase 1 Preview",
        "Fast market-understanding check (~1–3 min) before a full pipeline run.",
    )

    with st.form("phase1_form", border=True):
        col1, col2 = st.columns([2, 1])
        with col1:
            query = st.text_input("Market query", key="p1_query")
        with col2:
            country = geography_input(key="p1_country")
            st.caption(f"Examples: {GEO_EXAMPLES}")
        with_search = st.checkbox("Include search smoke test (slower)", value=False)
        go = st.form_submit_button("Run Phase 1 preview", type="primary")

    job = st.session_state.active_job
    if go:
        if not query.strip():
            st.error("Enter a market query.")
        elif job.get("running") or pipeline_is_busy():
            st.warning("A job is already running — wait for it to finish.")
        elif not JOB_RUNNER.start(
            st.session_state,
            job_type="phase1",
            query=query.strip(),
            country=country,
            with_search=with_search,
        ):
            st.warning("Could not start — another pipeline may be running.")
        else:
            st.rerun()

    _live_job_status()


def _parse_sectioned_csv(path: Path) -> tuple[list[tuple[str, list[dict]]], list[str]]:
    """Parse the export CSV into [(section_name, [company_dict, ...]), ...] respecting the
    '=== Section (N) ===' headers and blank spacer rows. Returns (sections, header)."""
    import csv

    rows = list(csv.reader(path.open(encoding="utf-8")))
    if not rows:
        return [], []
    header = rows[0]
    sections: list[tuple[str, list[dict]]] = []
    current: list[dict] | None = None
    for r in rows[1:]:
        if not r or not any(str(c).strip() for c in r):
            continue
        first = str(r[0]).strip()
        if first.startswith("==="):
            name = first.strip("= ").rsplit(" (", 1)[0].strip()
            current = []
            sections.append((name, current))
            continue
        if current is None:
            current = []
            sections.append(("Companies", current))
        current.append(dict(zip(header, r)))
    return sections, header


def page_results() -> None:
    render_hero("Market Landscape", "The company landscape by value-chain segment — ready to present.")

    csvs = list_result_csvs()
    if not csvs:
        st.info(f"No results yet. Run a market query first.")
        return

    names = [p.name for p in csvs]
    default_idx = names.index(st.session_state.selected_csv) if st.session_state.selected_csv in names else 0
    selected_name = st.selectbox("Market", names, index=default_idx, format_func=lambda n: n.replace(".csv", "").replace("_", " ").title())
    selected = output_dir() / selected_name
    st.session_state.selected_csv = selected_name

    sections, _ = _parse_sectioned_csv(selected)
    if not sections:
        st.error("Could not read this result file.")
        return

    market = (sections[0][1][0].get("Industry") if sections[0][1] else "") or selected_name.replace(".csv", "").replace("_", " ").title()
    company_sections = [(n, rows) for n, rows in sections if "not verified" not in n.lower()]
    total = sum(len(rows) for _, rows in company_sections)

    # ---- headline metrics ----
    c1, c2, c3 = st.columns(3)
    with c1:
        metric_card("Market", market)
    with c2:
        metric_card("Companies", str(total))
    with c3:
        metric_card("Segments", str(len(company_sections)))

    # ---- downloads ----
    dl1, dl2 = st.columns(2)
    with dl1:
        st.download_button("⬇ Download Excel (CSV)", selected.read_bytes(), file_name=selected_name, mime="text/csv", width="stretch")
    docx_path = selected.with_suffix(".docx")
    with dl2:
        if docx_path.exists():
            st.download_button("⬇ Download Word document", docx_path.read_bytes(), file_name=docx_path.name,
                               mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document", width="stretch")

    view = st.radio("View", ["Presentation", "Full table"], horizontal=True, label_visibility="collapsed")
    search = st.text_input("Search company", "", placeholder="Filter companies by name…")

    PRES_COLS = ["Company", "Role", "Functionality", "Summary", "Website"]

    def _section_df(rows: list[dict]) -> "pd.DataFrame":
        df = pd.DataFrame(rows)
        if search:
            mask = pd.Series(False, index=df.index)
            for col in ("Company", "Brand", "Functionality", "Summary"):
                if col in df.columns:
                    mask |= df[col].astype(str).str.contains(search, case=False, na=False)
            df = df[mask]
        return df

    if view == "Full table":
        df = pd.DataFrame([r for _, rows in sections for r in rows])
        df = _section_df(df.to_dict("records")) if search else df
        st.dataframe(df, width="stretch", hide_index=True,
                     column_config={"Website": st.column_config.LinkColumn("Website")})
        return

    # ---- presentation view: one clean table per section ----
    for name, rows in sections:
        df = _section_df(rows)
        if df.empty:
            continue
        is_nv = "not verified" in name.lower()
        st.markdown(f'<div class="section-head">{name} <span class="count">({len(df)})</span></div>', unsafe_allow_html=True)
        if is_nv:
            cols = [c for c in ("Company", "Summary", "Website") if c in df.columns]
            show = df[cols].rename(columns={"Summary": "Why it could not be confirmed"})
        else:
            cols = [c for c in PRES_COLS if c in df.columns]
            show = df[cols]
        st.dataframe(
            show, width="stretch", hide_index=True,
            column_config={"Website": st.column_config.LinkColumn("Website", display_text=r"https?://(?:www\.)?([^/]+)")},
        )


def page_batch() -> None:
    render_hero("Batch Runner", "Run multiple markets from `queries/markets.txt` or a custom list.")

    markets_path = ROOT / "queries" / "markets.txt"
    preset = load_queries_file(markets_path)

    source = st.radio("Query source", ["Preset markets.txt", "Custom list"], horizontal=True)

    if source == "Preset markets.txt":
        if not preset:
            st.warning(f"No queries in `{markets_path}`.")
            return
        st.markdown("**Queries to run:**")
        for i, (q, c) in enumerate(preset, 1):
            st.markdown(f"{i}. {q} · *{c}*")
        queries = preset
    else:
        raw = st.text_area(
            "One query per line",
            placeholder="Atomic Clock Market | global\nERP vendors | Europe",
            height=160,
        )
        queries = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            from ui.services import parse_query_line

            queries.append(parse_query_line(line))
        if not queries:
            st.caption("Enter at least one query.")

    profile = st.selectbox("Profile", ["quality", "balanced", "recall"], key="batch_profile")

    if st.button("Run batch (sequential)", type="primary", disabled=not queries):
        progress = st.progress(0.0)
        log_box = st.empty()
        results: list[dict] = []

        for i, (q, c) in enumerate(queries):
            progress.progress(i / len(queries), text=f"Running {i + 1}/{len(queries)}: {q}")
            log_lines = [f"=== {q} ({c}) ===\n"]

            def on_log(chunk: str, acc=log_lines) -> None:
                acc[0] += chunk
                log_box.markdown(
                    f'<div class="log-box">{"".join(acc)[-6000:]}</div>',
                    unsafe_allow_html=True,
                )

            try:
                from ui.services import run_full_pipeline, shutdown_search_pool

                result = run_full_pipeline(q, c, profile, log_callback=on_log)
                results.append(
                    {
                        "query": q,
                        "country": c,
                        "status": "ok",
                        "exported": len(result.get("relevant_companies") or []),
                        "csv": result.get("_csv_path", ""),
                    }
                )
            except Exception as exc:
                results.append({"query": q, "country": c, "status": "error", "error": str(exc)})
            finally:
                shutdown_search_pool()

        progress.progress(1.0, text="Batch complete")
        st.markdown("### Batch summary")
        for r in results:
            if r["status"] == "ok":
                st.success(f"{r['query']} ({r['country']}) — {r['exported']} rows → `{r['csv']}`")
            else:
                st.error(f"{r['query']} ({r['country']}) — {r.get('error', 'failed')}")

        summary_path = output_dir() / "run_summary.json"
        summary_path.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
        st.caption(f"Saved `{summary_path}`")


def page_health() -> None:
    render_hero("System Health", "Configuration and API readiness before live runs.")

    settings = load_settings()
    warnings = env_warnings() + live_validation_warnings(settings)

    if warnings:
        st.markdown("### Warnings")
        for w in warnings:
            st.warning(w)
    else:
        st.success("Configuration looks good for live runs.")

    st.markdown("### Environment")
    import os

    rows = [
        ("USE_MOCK_DATA", os.getenv("USE_MOCK_DATA", "true")),
        ("LLM_PROVIDER", os.getenv("LLM_PROVIDER", "anthropic")),
        ("PIPELINE_PROFILE", os.getenv("PIPELINE_PROFILE", "quality")),
        ("MARKET_QUERY_OUTPUT_DIR", os.getenv("MARKET_QUERY_OUTPUT_DIR", "output/demo")),
        ("DDG_WORKER_COUNT", os.getenv("DDG_WORKER_COUNT", "0")),
        ("WEB_FETCH_ENABLED", os.getenv("WEB_FETCH_ENABLED", "true")),
    ]
    st.dataframe(pd.DataFrame(rows, columns=["Variable", "Value"]), hide_index=True, width="stretch")

    classify_cap, enrich_cap = pipeline_caps(settings)
    st.markdown("### Pipeline caps (global)")
    c1, c2 = st.columns(2)
    c1.metric("Discover cap", classify_cap)
    c2.metric("Enrich cap", enrich_cap)

    st.markdown("### Output paths")
    st.code(
        f"Demo CSV/JSON : {output_dir()}\n"
        f"Phase 1 debug : {phase1_debug_dir()}\n"
        f"Project root   : {ROOT}",
        language="text",
    )


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

with st.sidebar:
    st.markdown('<div class="sidebar-brand">🔍 Vendor Intelligence</div>', unsafe_allow_html=True)
    page = st.radio(
        "Navigate",
        [
            "Home",
            "Run Pipeline",
            "Market Landscape",
            "Phase 1 Preview",
            "Batch Run",
            "System Health",
        ],
        label_visibility="collapsed",
    )
    st.divider()
    st.caption(f"Output: `{output_dir().name}/`")
    st.caption("Runs take ~15–25 min")

PAGES = {
    "Home": page_home,
    "Run Pipeline": page_run_pipeline,
    "Market Landscape": page_results,
    "Phase 1 Preview": page_phase1,
    "Batch Run": page_batch,
    "System Health": page_health,
}

PAGES[page]()
