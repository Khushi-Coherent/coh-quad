# Vendor Intelligence — Project Handoff & Progress

This document summarizes **what exists today**, **what was built and fixed during setup**, and **how to continue** with Phase 2 and beyond. Use it as your single starting point after Phase 1 work.

**Related docs:** [PLANNING_HLD_LLD.md](PLANNING_HLD_LLD.md) (**master plan + full implementation status**) · [README.md](README.md) (quick start) · [LIVE_SETUP.md](LIVE_SETUP.md) (keys, Docker, troubleshooting)

---

## 1. What this project is

**Vendor Intelligence Pipeline** — you give a natural-language query (e.g. “leading pet food brands in USA”), and the system:

1. **Understands** the query (market + geography).
2. **Searches** the web with many tailored prompts (funnel + discovery).
3. **Scrapes** company sites and optional Google Alerts articles.
4. **Validates** candidates through gates (operational, geo, product, activity).
5. **Exports** a CSV company list with sources and scores.

**Cost model:** Free search (DuckDuckGo + optional SearXNG), one LLM call per run for query planning, no paid SerpAPI/Firecrawl.

---

## 2. Project layout (what matters)

```
project/
├── run_phase1.py          # Phase 1 only — query plan + search smoke test
├── run_phase2.py          # Phase 2 only — discovery + optional site scrape
├── run_cli.py             # Full pipeline Phases 2–4 (discovery → export)
├── setup.bat              # venv + pip install
├── requirements.txt       # All Python dependencies
├── .env / .env.example    # Your secrets and flags (never commit .env)
├── config/
│   ├── default.yaml       # Base settings
│   └── export_columns.yaml # CSV column spec (used in export phase)
├── output/
│   └── phase1/            # phase1_plan_*.json files
├── src/vendor_intel/
│   ├── phase1/runner.py   # Phase 1 entry
│   ├── phase2/runner.py   # Phase 2 entry (loads Phase 1 plan)
│   ├── stages/
│   │   ├── a_compiler.py  # LLM query compiler (1 call)
│   │   └── b_discovery.py # Phase 2 discovery search
│   ├── funnel/
│   │   ├── query_intent.py    # Parse market + geo from query
│   │   └── prompt_builder.py  # Build search prompts (generic)
│   ├── clients/
│   │   ├── duckduckgo.py      # Primary search (+ retries)
│   │   ├── search_router.py   # DDG + SearXNG
│   │   └── search_relevance.py # Filter junk results
│   └── orchestrator.py    # Full pipeline coordinator
├── scripts/run_alerts_worker.py  # Google Alerts collector (optional)
└── tests/test_query_intent.py    # Unit tests for parsing/prompts
```

---

## 3. Pipeline phases (plan vs built)

| Phase | Goal | Status |
|-------|------|--------|
| **1** | Query plan, funnel L0–L2, up to 9 discovery prompts (incl. competitors), ~12 search smoke tests → JSON | **Built & tested** |
| **2** | Discovery — run all prompts, dedupe candidates, optional site scrape → JSON | **Built** (`run_phase2.py` + `run_cli.py`) |
| **3** | Scrape company websites + gates | **Built** (in `run_cli.py`) |
| **4** | Rank, parent groups, CSV export | **Built** (in `run_cli.py`) |
| **5** | Formal test phase (Days 4–5 per plan) | **Not started** |

**Important:** Phase 1 alone does **not** produce `company_list.csv`. That comes from `run_cli.py --live`.

---

## 4. What Phase 2 does (and what it outputs)

### Command (recommended: reuse Phase 1 plan)

```powershell
.venv\Scripts\python.exe run_phase2.py --live --from-plan output\phase1\phase1_plan_pharmaceutical_companies_india.json
```

### Flow

1. Load prompts + scope from Phase 1 JSON (or re-compile query if no plan).
2. Run **all** funnel + discovery searches (same as full pipeline stage B).
3. Dedupe hits → **candidates** with `funnel_levels_seen`, domains, sample URLs.
4. Optionally scrape top **25** company sites (`WEB_FETCH_ENABLED=true`; use `--no-scrape` to skip).
5. Write `output/phase2/phase2_discovery_<slug>.json`.

### What Phase 2 does NOT do

- No validation gates (Phase 3).
- No CSV export (Phase 4 / `run_cli.py`).

---

## 5. What Phase 1 does (and what it outputs)

### Command

```powershell
cd c:\Users\anish\Desktop\project
.venv\Scripts\python.exe run_phase1.py --live "your query here"
```

### Flow

1. Load `.env` (must have `USE_MOCK_DATA=false` and an LLM key for live).
2. **One LLM call** (OpenCode / Anthropic / Gemini / Groq) to compile query — or **regex fallback** if LLM fails.
3. **Parse** market + geography from your words (no hardcoded country lists).
4. **Build** 3 funnel prompts (L0–L2) + up to 9 discovery prompts (P1–P9; competitor angles first).
5. **Run** up to ~12 DuckDuckGo searches (smoke test) and save top sample URLs per prompt.
6. Write JSON to `output/phase1/phase1_plan_<slug>.json`.

### What Phase 1 does NOT do

- No final company list or CSV.
- No website scraping.
- No Google Alerts ingestion (only a warning if enabled but empty).

---

## 6. Phase 1 JSON — field guide

Example file: `output/phase1/phase1_plan_tv_white_space_rural_broadband_equipment_manufacturers_k.json`

| Section | Purpose |
|---------|---------|
| `query` | Your original sentence (audit trail). |
| `scope.market` | Full interpreted product/industry phrase. |
| `scope.search_topic` | **Short phrase optimized for web search** (used by filters + Phase 2). |
| `scope.geographies` | Where to search, e.g. `["Kenya"]`, `["Assam, India"]`. |
| `scope.anchor_company` | Optional — when query names a brand for competitor search. |
| `scope.intent` | e.g. `market_map`, `competitor_set`. |
| `scope_source` | `llm` or `regex_fallback` — how the plan was built. |
| `funnel_prompts` | L0, L1, L2 — broad → competitors (L2). |
| `discovery_prompts` | P1–P9 — competitor + supplier/company angles. |
| `search_smoke_test` | Per-prompt `result_count` + 3 sample links — **quality check before Phase 2**. |
| `export_column_spec` | Schema for future CSV (not data from this run). |
| `warnings` | Config issues (SearXNG down, OpenCode model, Alerts empty). |
| `search_status` | Optional: `offline_dns` if network failed. |

**Rule of thumb:** If `geographies` is wrong or `search_smoke_test` samples are junk, fix Phase 1 before running the full pipeline.

---

## 7. Everything implemented / fixed (chronological summary)

### A. Project setup & live mode

- Consolidated dependencies in `requirements.txt` (includes `ddgs` / DuckDuckGo search).
- `.env` support with `apply_env_overrides()` so `.env` wins over `default.yaml`.
- Live validation fixed (was failing with “LLM key missing” when key was only in `.env`).
- Support for multiple LLM providers: `opencode`, `anthropic`, `gemini`, `groq`.

### B. Phase 1 runner

- New `run_phase1.py` and `src/vendor_intel/phase1/runner.py`.
- Writes plans to `output/phase1/`.
- Smarter output filenames: `phase1_plan_<market>_<geo>.json`.

### C. Query understanding (no hardcoded countries/industries)

- **`query_intent.py`** — parses `in <Region>, <Country>` and `in <Place>` generically.
- Splits **market** vs **geography** (fixes old bug where everything became `global`).
- **`scope.search_topic`** added for search-optimized phrasing.

### D. Prompt quality (generic, not niche-specific)

- **`prompt_builder.py`** — builds all prompts from market + geo only:
  - Removes duplicate role words (`suppliers suppliers`).
  - Drops ambiguous modifiers (`modular`, `industrial`, …) from search topic using **English word lists**, not industry names.
  - Picks best 2–3 word phrase from query text.
  - Generates **topic variants** (synonym swap, short form, acronym) for discovery prompts.
  - **Competitor searches** (generic): `{topic} competitors {geo}`, `top {topic} competitors {geo}`, etc.
  - If query names a company (`competitors of X`, `alternatives to X`, `X competitors`), adds **`anchor_company`** prompts: `{X} competitors {geo}`, `competitors of {X} {geo}`.
  - Funnel **L2** is now `top {topic} competitors {geo}`.
  - Up to **9 discovery** prompts (competitor angles first, then companies/suppliers/…).
  - **No** industry-specific `if wasabi` / `if kelp` branches.

### E. Search reliability

- **`duckduckgo.py`** — prefers `ddgs` package, 3 retries, no crash on API errors; detects offline DNS and stops spamming logs.
- **`search_relevance.py`** — three-pass adaptive filter (strict → relaxed → fallback); blocks dictionary/social junk generically.
- Network preflight warning in Phase 1 when DNS is down.

### F. Phase 2 alignment (important for next steps)

- **`b_discovery.py`** updated to:
  - Run **funnel (L0–L2) + discovery (P1–P7)** — same 10 searches as Phase 1 smoke test.
  - Pass **`search_topic`** into search (not only long `market` string).
  - Use generic **`build_widen_prompts()`** when too few companies found (replaces bad “emerging tier 2” strings).

### G. Tests

- `tests/test_query_intent.py` — 7 unit tests for geo parsing, topic refinement, prompt dedup.

### H. Cleanup (earlier in project)

- Removed obsolete docs and old outputs.
- Phase 1 export column spec in `config/export_columns.yaml`.

---

## 8. How to run (cheat sheet)

### First-time setup

```powershell
cd c:\Users\anish\Desktop\project
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
# Edit .env: USE_MOCK_DATA=false, LLM_PROVIDER, API key
```

### Phase 1 only (recommended before full pipeline)

```powershell
.venv\Scripts\python.exe run_phase1.py --live "TV white space rural broadband equipment manufacturers in Kenya"
```

Open the JSON under `output/phase1/` and check `scope`, `discovery_prompts`, and `search_smoke_test` samples.

### Full pipeline (Phases 2–4 → CSV)

```powershell
.venv\Scripts\python.exe run_cli.py --live "your query here"
```

Expect long runtime (many searches + scrapes).

### Optional: SearXNG backup

```powershell
docker run -d -p 8080:8080 --name searxng searxng/searxng
```

### Optional: Google Alerts

```powershell
.venv\Scripts\python.exe scripts/run_alerts_worker.py
```

Set `GOOGLE_ALERTS_RSS_URLS` or run worker with browser login — see [LIVE_SETUP.md](LIVE_SETUP.md).

### Unit tests

```powershell
.venv\Scripts\python.exe -m unittest tests.test_query_intent -v
```

---

## 9. Your five niche test queries (quality snapshot)

You ran five Phase 1 plans. Approximate readiness for **full pipeline**:

| Query | Plan (scope/geo) | Search smoke test | Ready for Phase 2? |
|-------|------------------|-------------------|---------------------|
| Wasabi / Shizuoka | Good | Good (farms, local sites) | **Yes** |
| Eri silk / Assam | Good | Good (IndiaMART, Assam) | **Yes** |
| TV white space / Kenya | Good | Good on P1/P2 (e.g. Mawingu) | **Yes** (some regulation noise) |
| Iceland / liquid cooling | Good topic | Mixed (Iceland DCs, global cooling articles) | **Conditional** |
| Kelp equipment / Nova Scotia | Good | Thin (PDFs, few vendors) | **Risky** — re-run after latest generic fixes |

Re-run Phase 1 after pulling latest code to see improved kelp/Iceland prompts and relaxed filtering.

---

## 10. Known limitations (honest)

| Topic | Detail |
|-------|--------|
| **LLM compile** | Often `scope_source: regex_fallback` if OpenCode returns invalid JSON or rate limits. Plan still works via rules. |
| **SearXNG** | Usually not running locally — only DuckDuckGo used. |
| **Smoke test ≠ perfect list** | Samples are top 3 links per prompt; Phase 2 collects more. |
| **Thin markets** | Very niche B2B (kelp equipment in one province) may have few web results — no code can invent vendors. |
| **Phase 5 testing** | Formal test plan in HLD not executed yet. |

---

## 11. Recommended next steps (in order)

### Step 1 — Verify environment

1. `.env` has `USE_MOCK_DATA=false` and valid `OPENCODE_API_KEY` (or other provider).
2. `pip install -r requirements.txt` (includes `ddgs`).
3. Internet/DNS works (`nslookup duckduckgo.com`).

### Step 2 — Re-run Phase 1 on 1–2 queries

Pick one strong (Kenya or Eri silk) and one hard (kelp or Iceland):

```powershell
.venv\Scripts\python.exe run_phase1.py --live "top industrial kelp harvesting equipment suppliers in Nova Scotia, Canada"
```

Confirm:

- `scope.geographies` is correct.
- `scope.search_topic` is short and sensible.
- `search_smoke_test` has non-zero counts and relevant samples.

### Step 3 — Run full pipeline on one “good” query

```powershell
.venv\Scripts\python.exe run_cli.py --live "best Eri silk handloom yarn exporters in Assam, India"
```

Inspect output CSV and `inclusion_sources` URLs.

### Step 4 — Optional infrastructure

- Start SearXNG Docker for backup search.
- Configure Google Alerts RSS + worker for activity gate.

### Step 5 — Continue build per HLD

Follow [PLANNING_HLD_LLD.md](PLANNING_HLD_LLD.md):

- **Days 1–3:** Phases 2–4 hardening if anything breaks in live runs.
- **Days 4–5:** Phase 5 formal testing only.

### Step 6 — If you change prompt/search logic

- Edit only **`prompt_builder.py`** and **`search_relevance.py`** (keep generic).
- Run `unittest tests.test_query_intent`.
- Re-run `run_phase1.py --live` before `run_cli.py`.

---

## 12. Key files to read when debugging

| Problem | Look at |
|---------|---------|
| Wrong country/geo | `funnel/query_intent.py` |
| Bad search prompts | `funnel/prompt_builder.py` |
| Too few / junk search hits | `clients/search_relevance.py`, `clients/duckduckgo.py` |
| Phase 1 output | `phase1/runner.py` |
| Phase 2 not using funnel | `stages/b_discovery.py` |
| LLM not compiling | `stages/a_compiler.py`, `placeholders/llm.py`, `.env` |
| Full pipeline flow | `orchestrator.py` |

---

## 13. Architecture diagram (end-to-end)

```mermaid
flowchart TB
  Q[User query] --> P1[Phase 1: run_phase1.py]
  P1 --> JSON[phase1_plan_*.json]
  JSON --> Scope[scope + funnel + discovery prompts]
  Q --> CLI[run_cli.py --live]
  Scope --> CLI
  CLI --> D[Phase 2: Discovery search]
  D --> S[Phase 3: Scrape sites + gates]
  S --> E[Phase 4: Rank + CSV export]
  Alerts[Google Alerts worker] -.-> S
  DDG[DuckDuckGo / SearXNG] --> D
```

---

## 14. Quick reference — commands

| Task | Command |
|------|---------|
| Phase 1 plan | `.venv\Scripts\python.exe run_phase1.py --live "query"` |
| Phase 2 discovery | `.venv\Scripts\python.exe run_phase2.py --live --from-plan output\phase1\phase1_plan_....json` |
| Full pipeline | `.venv\Scripts\python.exe run_cli.py --live "query"` |
| Mock demo | add `--mock` instead of `--live` |
| Tests | `.venv\Scripts\python.exe -m unittest tests.test_query_intent -v` |
| Alerts worker | `.venv\Scripts\python.exe scripts/run_alerts_worker.py` |

---

*Last updated: reflects Phase 1 completion, generic prompt/search improvements, and Phase 2 discovery wiring. For day-by-day build goals, see [PLANNING_HLD_LLD.md](PLANNING_HLD_LLD.md).*
