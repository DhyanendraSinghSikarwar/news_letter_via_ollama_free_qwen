#!/usr/bin/env python3
"""CLI entry point + orchestrator for the agentic AI newsletter.

Pipeline (plain-Python sequential; no LangGraph — see README design notes):

    scout  ->  dedupe  ->  score  ->  select  ->  read  ->  summarize  ->
    edit   ->  render   ->  write files

Scoring runs on feed/search snippets so we only pay the network cost of
fetching the handful of articles that actually make the cut.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import yaml

from agents import analyst, editor, reader, scout
from core import llm, render
from core.state import IssueState, SeenStore

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
SEEN_PATH = BASE_DIR / "seen_articles.json"
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate a zero-cost AI newsletter.")
    p.add_argument("--dry-run", action="store_true",
                   help="Scout + rank only; print a table, no summaries/render.")
    p.add_argument("--days", type=int, default=None, help="Override lookback_days.")
    p.add_argument("--max", type=int, default=None, help="Override max_articles.")
    p.add_argument("--approve", action="store_true",
                   help="Write final files without the DRAFT_ prefix.")
    p.add_argument("--no-discovery", action="store_true",
                   help="Disable DuckDuckGo auto-discovery for this run.")
    return p.parse_args(argv)


def _print_table(articles) -> None:
    """Print a ranked candidate table for --dry-run."""
    print(f"\n{'#':>2}  {'SCORE':>5}  {'ORIGIN':<10}  {'SOURCE':<22}  TITLE")
    print("-" * 100)
    for i, a in enumerate(sorted(articles, key=lambda x: x.score, reverse=True), 1):
        title = (a.title[:52] + "…") if len(a.title) > 53 else a.title
        print(f"{i:>2}  {a.score:>5}  {a.origin:<10}  {a.source[:22]:<22}  {title}")
    print("-" * 100)
    print(f"{len(articles)} candidate(s).\n")


def run(args: argparse.Namespace) -> int:
    cfg = load_config()

    # Apply CLI overrides.
    if args.days is not None:
        cfg["issue"]["lookback_days"] = args.days
    if args.max is not None:
        cfg["issue"]["max_articles"] = args.max
    use_discovery = cfg["auto_discovery"].get("enabled", True) and not args.no_discovery

    # Fail fast with a clear message if Ollama is down (acceptance test #1).
    try:
        llm.check_available(OLLAMA_HOST)
    except llm.LLMUnavailableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    state = IssueState(
        lookback_days=cfg["issue"]["lookback_days"],
        max_articles=cfg["issue"]["max_articles"],
    )
    seen = SeenStore(SEEN_PATH)

    # 1. Scout ---------------------------------------------------------------
    print("Scouting sources…")
    candidates = scout.discover(cfg, use_discovery=use_discovery)
    print(f"  {len(candidates)} raw candidate(s).")

    # 2. Dedupe --------------------------------------------------------------
    candidates = analyst.dedupe(candidates, seen)
    print(f"  {len(candidates)} after dedupe/seen-filter.")

    # Cap the pool before scoring to bound the number of LLM calls.
    cap = cfg["issue"].get("max_candidates_to_score", 60)
    before = len(candidates)
    candidates = analyst.cap_candidates(candidates, cap)
    if len(candidates) < before:
        print(f"  capped to {len(candidates)} for scoring (max_candidates_to_score).")
    state.candidates = candidates

    if not candidates:
        print("No candidates found. Nothing to do.")
        return 0

    # 3. Score ---------------------------------------------------------------
    print("Scoring candidates (1 LLM call each)…")
    analyst.score(candidates, cfg)

    if args.dry_run:
        _print_table(candidates)
        _print_report()
        return 0

    # 4. Select --------------------------------------------------------------
    selected = analyst.select(candidates, cfg["issue"]["max_articles"])
    state.selected = selected
    print(f"Selected {len(selected)} article(s).")

    # 5. Read (fetch full text for selected only) ----------------------------
    print("Fetching article text (polite, robots-aware)…")
    reader.read_articles(selected)

    # 6. Summarize -----------------------------------------------------------
    print("Summarizing (1 LLM call each)…")
    analyst.summarize(selected, cfg)

    # 7. Edit ----------------------------------------------------------------
    print("Composing editorial…")
    editor.compose(state, cfg)

    # 8. Render --------------------------------------------------------------
    html, markdown = render.render_issue(state, cfg["issue"]["categories"])
    html_path, md_path = render.write_files(
        html, markdown, state.date_str, approved=args.approve
    )
    print(f"Wrote:\n  {html_path}\n  {md_path}")
    if not args.approve:
        print("Draft (DRAFT_ prefix). Re-run with --approve to write final files.")

    # Persist seen uids only after a successful render.
    seen.add_many([a.uid for a in selected])
    seen.save()

    _print_report()
    return 0


def _print_report() -> None:
    print("\n=== Run report ===")
    print(llm.STATS.summary_line())


def main() -> int:
    return run(parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
