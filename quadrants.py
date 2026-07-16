#!/usr/bin/env python3
"""quadrants.py — give a market name, get its four quadrant companies.

One command runs the whole thing end to end:
  1. discovery — the vendor-intelligence pipeline finds & verifies the market's companies
  2. classification — each company is scored on two axes and placed into one of four quadrants:
       Leaders · Challengers · Emerging Players · Trailblazers   (off-landscape companies dropped)

Usage:
  python quadrants.py "Avocado Oil Market"
  python quadrants.py "Rupture Disc Market" --country Brazil
  python quadrants.py "Drone Battery Market | global" --cap broad

Output: output/quadrants/<market>_<timestamp>/  with quadrants.xlsx, classified.csv, <market>.json
        (the four quadrants are also printed to the screen).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import run_query as rq  # noqa: E402  (reuses the existing discovery entry point)
from classify_quadrants import QUADRANTS, classify_file  # noqa: E402


def discover(market: str, country: str, cap: str | None, profile: str) -> str | None:
    """Run the discovery pipeline for one market; return the company-list CSV path."""
    from vendor_intel.placeholders.load_keys import apply_env_overrides
    from vendor_intel.pipeline.geo_limits import pipeline_limits
    from vendor_intel.utils.output_filter import install_stderr_filter

    install_stderr_filter()
    apply_env_overrides()
    rq._refresh_output_dir()  # sets the module OUTPUT_DIR that run_one_query writes into

    settings = rq._load_settings(profile)
    if cap:
        from vendor_intel.pipeline.cap_profiles import apply_cap, cap_describe
        settings = apply_cap(settings, cap)
        print(f"  Cap: {cap_describe(cap)}")

    lim = pipeline_limits(settings, recall=(profile == "recall"), country="global")
    print(f"  Profile: {profile} | discover cap: {int(lim['discover'])} | enrich cap: {int(lim['enrich'])}")
    print(f"\n  [1/2] Discovering companies for \"{market}\" ({country}) — this takes ~15-25 min...\n")

    result = rq.run_one_query(
        market, country, settings,
        enrich_limit=int(lim["enrich"]),
        classify_limit=int(lim["discover"]),
    )
    return result.get("_csv_path")


def print_quadrants(json_path: Path) -> None:
    """Pretty-print the four quadrants and their companies to the console."""
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    quads = data.get("quadrants", {})
    counts = data.get("counts", {})
    bar = "=" * 64
    print(f"\n{bar}\n  FOUR-QUADRANT LANDSCAPE\n{bar}")
    for q in QUADRANTS:
        companies = quads.get(q, [])
        print(f"\n  {q}  ({len(companies)})")
        print("  " + "-" * (len(q) + 8))
        if not companies:
            print("    (none)")
            continue
        for c in companies:
            name = c.get("company", "")
            x, y = c.get("x"), c.get("y")
            print(f"    • {name}    [vision {x} · execution {y}]")
    if counts.get("Dropped"):
        print(f"\n  Dropped (off-landscape): {counts['Dropped']}")
    print(f"\n{bar}\n")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Give a market name, get its four quadrant companies (discovery + classification).",
    )
    ap.add_argument("market", help='Market name, e.g. "Avocado Oil Market" (optionally "Market | Country").')
    ap.add_argument("--country", "-c", default="global", help="Geography (default: global).")
    ap.add_argument("--cap", choices=("focused", "standard", "broad", "maximum"), default=None,
                    help="How many companies to discover (focused to maximum).")
    ap.add_argument("--profile", "-p", choices=("quality", "balanced", "recall"), default="quality",
                    help="Discovery profile (default: quality).")
    ap.add_argument("--batch", type=int, default=20, help="Companies per classification LLM call.")
    args = ap.parse_args()

    market, country, _ = rq._parse_input(args.market)
    if args.country and args.country != "global":
        country = args.country

    t0 = time.perf_counter()
    try:
        csv_path = discover(market, country, args.cap, args.profile)
        if not csv_path or not Path(csv_path).exists():
            raise SystemExit("Discovery produced no company list — cannot classify.")

        print(f"\n  [2/2] Classifying {Path(csv_path).name} into four quadrants...\n")
        res = classify_file(csv_path, market_label=market, batch=args.batch)
        print_quadrants(res["json"])
        print(f"  Total time: {(time.perf_counter() - t0) / 60:.1f} min")
        print(f"  Files: {res['out_dir']}")
    finally:
        try:
            from vendor_intel.clients.ddg_worker_pool import shutdown_ddg_pool
            shutdown_ddg_pool(wait=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
