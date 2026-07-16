"""classify_quadrants.py — classify any company list into a 4-quadrant Excel.

Give it ANY company CSV (or JSON) from a previous run; the LLM scores every company on
two 0-100 axes so the result is plottable as a Gartner-style Magic Quadrant:

    X = Completeness of Vision   (innovation, strategy, roadmap, market understanding)
    Y = Ability to Execute       (scale, revenue, market presence, operational strength)

The quadrant is derived from the scores (midpoint 50); companies that fit none are dropped:

    Leaders          — X >= 50 and Y >= 50   (high vision, high execution)
    Challengers      — X <  50 and Y >= 50   (high execution, lower vision)
    Trailblazers     — X >= 50 and Y <  50   (high vision, lower execution)
    Emerging Players — X <  50 and Y <  50   (still building on both)

Output is deliberately minimal — company name, quadrant, and the two plotting scores only
(no role / description / reasoning). A NEW folder  output/quadrants/<name>_<timestamp>/ holds:
    quadrants.xlsx   — one sheet per quadrant (Company, Vision_X, Execution_Y)
    quadrants.csv    — Company, Quadrant, Vision_X, Execution_Y
    <market>.json    — axes metadata + each company's {company, x, y}, grouped by quadrant

Usage:
    python classify_quadrants.py <path-to-company-list.csv>
    python classify_quadrants.py output/pharma_final/company_list.csv
    python classify_quadrants.py data.csv --name-col display_name --batch 25
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from vendor_intel.placeholders.load_keys import apply_env_overrides  # noqa: E402

apply_env_overrides()
from vendor_intel.placeholders import llm  # noqa: E402

QUADRANTS = ["Leaders", "Challengers", "Emerging Players", "Trailblazers"]


def _slug(text: str) -> str:
    """Filesystem-safe slug for a market name."""
    return "".join(c if c.isalnum() else "_" for c in str(text).lower()).strip("_")[:80] or "market"

# Columns we prefer when auto-detecting the company name (first match wins).
NAME_CANDIDATES = [
    "display_name", "Company", "company", "company_name", "name",
    "Company_From_Website", "Display Name", "Name",
]
# Columns that carry useful context for the LLM, if present (order = priority).
CONTEXT_CANDIDATES = [
    "company_description", "short_rationale", "description", "Description",
    "Role", "company_type", "Industry", "industry_name", "Geography",
    "country_presence", "tier", "score", "Confidence", "Quality_Score",
    "Company_From_Website",
]

QUADRANT_FILL = {
    "Leaders": "C6EFCE",
    "Challengers": "BDD7EE",
    "Emerging Players": "FFF2CC",
    "Trailblazers": "E4DFEC",
}

# Axis definitions for the plottable quadrant chart (Gartner Magic Quadrant style).
AXIS_X = "Completeness of Vision"   # innovation, strategy, roadmap, market understanding
AXIS_Y = "Ability to Execute"       # scale, revenue, market presence, operational strength
MIDPOINT = 50                        # 0-100 scale; >= midpoint = "high"

SYSTEM = (
    "You are a market analyst scoring companies for a plottable four-quadrant competitive "
    "landscape (a Gartner Magic Quadrant). Each company gets TWO scores from 0 to 100, judged "
    "from the supplied context:\n"
    f"- vision (X axis = {AXIS_X}): innovation, strategy, product roadmap, and market "
    "understanding. High = differentiated / forward-looking; low = follower / commodity.\n"
    f"- execution (Y axis = {AXIS_Y}): scale, revenue, market presence, breadth, and "
    "operational strength. High = large established operator; low = small / early.\n"
    f"The midpoint is {MIDPOINT}. The four quadrants follow from the two scores:\n"
    f"  Leaders          = vision >= {MIDPOINT} AND execution >= {MIDPOINT}\n"
    f"  Challengers      = vision <  {MIDPOINT} AND execution >= {MIDPOINT}\n"
    f"  Trailblazers     = vision >= {MIDPOINT} AND execution <  {MIDPOINT}\n"
    f"  Emerging Players = vision <  {MIDPOINT} AND execution <  {MIDPOINT}\n"
    "Use the full 0-100 range and spread companies out; avoid clustering everyone at the same value.\n"
    'If a company clearly does NOT belong on this landscape at all (a market-research / consulting / '
    'directory site, an aggregator, a non-company, or off-topic), set "include" to false so it is dropped.\n'
    "Base the scores on the evidence given; do not invent facts."
)


def _quadrant_from_scores(vision: float, execution: float) -> str:
    high_v = vision >= MIDPOINT
    high_e = execution >= MIDPOINT
    if high_v and high_e:
        return "Leaders"
    if not high_v and high_e:
        return "Challengers"
    if high_v and not high_e:
        return "Trailblazers"
    return "Emerging Players"


def _clamp_score(value, default: float = 50.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(100.0, round(v, 1)))


def _read_table(path: Path) -> pd.DataFrame:
    """Load a CSV or JSON file into a DataFrame of company rows."""
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = _find_record_list(data)
        if rows is None:
            raise SystemExit(f"Could not find a list of company records in {path}")
        return pd.DataFrame(rows)
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _find_record_list(data) -> list | None:
    """Best-effort: locate the first list-of-dicts inside an arbitrary JSON structure."""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data
    if isinstance(data, dict):
        for key in ("companies", "rows", "records", "items", "data", "results"):
            val = data.get(key)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return val
        for val in data.values():
            found = _find_record_list(val)
            if found is not None:
                return found
    return None


def _pick_name_column(df: pd.DataFrame, override: str | None) -> str:
    if override:
        if override not in df.columns:
            raise SystemExit(f"--name-col '{override}' not in columns: {list(df.columns)}")
        return override
    for cand in NAME_CANDIDATES:
        if cand in df.columns:
            return cand
    # Fall back to the first column.
    return df.columns[0]


def _context_columns(df: pd.DataFrame, name_col: str) -> list[str]:
    cols = [c for c in CONTEXT_CANDIDATES if c in df.columns and c != name_col]
    return cols


def _row_context(row: pd.Series, cols: list[str], limit: int = 600) -> str:
    parts: list[str] = []
    for c in cols:
        val = str(row.get(c, "")).strip()
        if not val or val.lower() in ("nan", "none"):
            continue
        if len(val) > limit:
            val = val[:limit] + "..."
        parts.append(f"{c}: {val}")
    return " | ".join(parts)


def _classify_batch(
    batch: list[tuple[int, str, str]],
) -> dict[int, tuple[str | None, float, float]]:
    """batch = [(idx, name, context)]. Returns {idx: (quadrant_or_None, vision_x, exec_y)}."""
    lines = []
    for idx, name, ctx in batch:
        lines.append(json.dumps({"id": idx, "company": name, "context": ctx}, ensure_ascii=False))
    user = (
        "Score each company below on the two axes (0-100), or set include=false to drop it.\n"
        'Return JSON: {"assignments": [{"id": <int>, "vision": <0-100>, "execution": <0-100>, '
        '"include": <true|false>}]}\n'
        "Include every id exactly once.\n\n"
        "Companies:\n" + "\n".join(lines)
    )
    resp = llm.llm_complete_json(SYSTEM, user, max_tokens=4096)
    out: dict[int, tuple[str | None, float, float]] = {}
    if isinstance(resp, dict) and resp.get("status") == "llm_failed":
        raise RuntimeError(f"LLM call failed: {resp.get('error')}")
    assignments = resp.get("assignments") if isinstance(resp, dict) else None
    if not isinstance(assignments, list):
        raise RuntimeError(f"Unexpected LLM response shape: {str(resp)[:300]}")
    for item in assignments:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        include = item.get("include", True)
        if isinstance(include, str):
            include = include.strip().lower() not in ("false", "no", "0", "none")
        vision = _clamp_score(item.get("vision"))
        execution = _clamp_score(item.get("execution"))
        quad = _quadrant_from_scores(vision, execution) if include else None
        out[idx] = (quad, vision, execution)
    return out


def build_quadrant_payload(df: pd.DataFrame, name_col: str, source: str) -> dict:
    """Build the minimal JSON: each quadrant -> [{company, x, y}]."""

    def _clean(val):
        s = "" if val is None else str(val)
        return s if s.lower() not in ("nan", "none") else ""

    quadrants: dict[str, list[dict]] = {q: [] for q in QUADRANTS}
    for _, row in df.iterrows():
        quad = str(row.get("Quadrant", "")).strip()
        if quad not in QUADRANTS:
            continue
        quadrants[quad].append({
            "company": _clean(row.get(name_col, "")),
            "x": _clamp_score(row.get("Vision_X")),
            "y": _clamp_score(row.get("Execution_Y")),
        })

    counts = {q: len(quadrants[q]) for q in QUADRANTS}
    counts["Dropped"] = int((df["Quadrant"] == "Dropped").sum()) if "Quadrant" in df else 0
    return {
        "source": source,
        "generated_at": datetime.now().isoformat(),
        "name_column": name_col,
        "axes": {
            "x": {"label": AXIS_X, "min": 0, "max": 100, "midpoint": MIDPOINT},
            "y": {"label": AXIS_Y, "min": 0, "max": 100, "midpoint": MIDPOINT},
            "quadrant_rule": {
                "Leaders": f"x>={MIDPOINT} and y>={MIDPOINT}",
                "Challengers": f"x<{MIDPOINT} and y>={MIDPOINT}",
                "Trailblazers": f"x>={MIDPOINT} and y<{MIDPOINT}",
                "Emerging Players": f"x<{MIDPOINT} and y<{MIDPOINT}",
            },
        },
        "counts": counts,
        "quadrants": quadrants,
    }


def _write_json(df: pd.DataFrame, name_col: str, source: str, out_path: Path) -> None:
    payload = build_quadrant_payload(df, name_col, source)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _autosize(ws) -> None:
    from openpyxl.utils import get_column_letter

    for i, col in enumerate(ws.columns, start=1):
        width = 0
        for cell in col:
            val = "" if cell.value is None else str(cell.value)
            width = max(width, len(val.split("\n")[0]))
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)


def _write_excel(df: pd.DataFrame, dropped: pd.DataFrame, out_path: Path) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    header_font = Font(bold=True)
    wrap = Alignment(wrap_text=True, vertical="top")

    with pd.ExcelWriter(out_path, engine="openpyxl") as xl:
        # Per-quadrant sheets.
        for quad in QUADRANTS:
            sub = df[df["Quadrant"] == quad].drop(columns=["Quadrant"])
            sheet = quad[:31]
            if sub.empty:
                pd.DataFrame({"(no companies)": []}).to_excel(xl, sheet_name=sheet, index=False)
                continue
            sub.to_excel(xl, sheet_name=sheet, index=False)

        # Style every sheet.
        for sheet_name in xl.book.sheetnames:
            ws = xl.book[sheet_name]
            fill_hex = QUADRANT_FILL.get(sheet_name)
            for cell in ws[1]:
                cell.font = header_font
                cell.alignment = wrap
                if fill_hex:
                    cell.fill = PatternFill("solid", fgColor=fill_hex)
            _autosize(ws)
            ws.freeze_panes = "A2"


def classify_file(
    in_path: str | Path,
    *,
    out_dir: str | Path | None = None,
    name_col: str | None = None,
    batch: int = 20,
    market_label: str | None = None,
) -> dict:
    """Discover-agnostic core: read a company CSV/JSON, score each company on the two axes,
    derive quadrants, and write quadrants.xlsx / classified.csv / <market>.json.

    Returns {"out_dir", "json", "xlsx", "csv", "df", "name_col"}.
    """
    in_path = Path(in_path)
    if not in_path.exists():
        raise SystemExit(f"Input file not found: {in_path}")

    df = _read_table(in_path)
    if df.empty:
        raise SystemExit("Input file has no rows.")
    df = df.reset_index(drop=True)

    name_col = _pick_name_column(df, name_col)
    ctx_cols = _context_columns(df, name_col)
    label = market_label or in_path.stem
    print(f"Loaded {len(df)} companies from {in_path}")
    print(f"  name column: {name_col}")
    print(f"  context columns: {', '.join(ctx_cols) or '(none — using name only)'}")
    print(f"  LLM provider: {llm.LLM_PROVIDER}")

    # Build classification batches.
    records: list[tuple[int, str, str]] = []
    for idx, row in df.iterrows():
        name = str(row.get(name_col, "")).strip()
        if not name:
            continue
        records.append((idx, name, _row_context(row, ctx_cols)))

    results: dict[int, tuple[str | None, float, float]] = {}
    total = len(records)
    for start in range(0, total, batch):
        chunk = records[start : start + batch]
        n = start // batch + 1
        print(f"  classifying batch {n} ({start + 1}-{min(start + len(chunk), total)} of {total})...")
        results.update(_classify_batch(chunk))

    # Slim output: company name + quadrant + the two plotting scores, nothing else.
    quad_series, x_series, y_series = [], [], []
    for idx in df.index:
        quad, vision, execution = results.get(idx, (None, MIDPOINT, MIDPOINT))
        quad_series.append(quad if quad else "Dropped")
        x_series.append(vision)
        y_series.append(execution)
    slim = pd.DataFrame({
        "Company": df[name_col].astype(str).str.strip(),
        "Quadrant": quad_series,
        "Vision_X": x_series,
        "Execution_Y": y_series,
    })

    kept = slim[slim["Quadrant"].isin(QUADRANTS)].copy()
    dropped = slim[slim["Quadrant"] == "Dropped"].copy()

    # Output folder.
    if out_dir:
        out_dir = Path(out_dir)
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = ROOT / "output" / "quadrants" / f"{_slug(label)}_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    xlsx_path = out_dir / "quadrants.xlsx"
    csv_path = out_dir / "quadrants.csv"
    json_path = out_dir / f"{_slug(label)}.json"  # JSON named after the market
    _write_excel(kept, dropped, xlsx_path)
    slim.to_csv(csv_path, index=False, encoding="utf-8-sig")
    _write_json(slim, "Company", market_label or str(in_path), json_path)

    print("\nDone.")
    for quad in QUADRANTS:
        print(f"  {quad:<18} {int((kept['Quadrant'] == quad).sum())}")
    print(f"  {'Dropped':<18} {len(dropped)}")
    print(f"\nExcel: {xlsx_path}")
    print(f"CSV:   {csv_path}")
    print(f"JSON:  {json_path}")
    return {"out_dir": out_dir, "json": json_path, "xlsx": xlsx_path,
            "csv": csv_path, "df": slim, "name_col": "Company"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Classify a company list into a 4-quadrant Excel.")
    ap.add_argument("input", help="Path to a company list CSV (or JSON).")
    ap.add_argument("--out", help="Output directory (default: output/quadrants/<name>_<timestamp>).")
    ap.add_argument("--name-col", help="Column holding the company name (auto-detected if omitted).")
    ap.add_argument("--batch", type=int, default=20, help="Companies per LLM call (default 20).")
    args = ap.parse_args()
    classify_file(args.input, out_dir=args.out, name_col=args.name_col, batch=args.batch)


if __name__ == "__main__":
    main()
