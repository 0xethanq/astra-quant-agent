"""Run offline demo archive review, A/G/E execution simulation, or Strategy P dry-run comparison."""
from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sys

from .metrics import compare_arms
from .prompt_experiment import run_paired_prompt_comparison, select_stratified_cycles
from .report import review
from .repository import epoch_ms
from .simulator import run_site_simulation


def _timestamp(text: str) -> int:
    instant = datetime.fromisoformat(text)
    if instant.tzinfo is None:
        raise argparse.ArgumentTypeError("include the timezone offset or Z")
    return epoch_ms(instant)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--venue", required=True)
    parser.add_argument("--start", required=True, type=_timestamp)
    parser.add_argument("--until", required=True, type=_timestamp, help="exclusive end")


def main(argv: list[str] | None = None) -> None:
    args_in = list(sys.argv[1:] if argv is None else argv)
    subcommands = {"review", "simulate", "prompt-compare"}
    if not args_in or args_in[0] not in subcommands:
        # Backward-compatible default mode: `python3 -m direction_review --venue ...`
        args_in = ["review", *args_in]

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_review = sub.add_parser("review", help="Attribute observed closed legs to archived plans")
    _add_common_args(p_review)

    p_sim = sub.add_parser("simulate", help="Simulate frozen baseline A vs G1/G2/E/G+E on 1m archive")
    _add_common_args(p_sim)
    p_sim.add_argument("--initial-equity", type=Decimal, default=None, help="override initial equity in USDT")
    p_sim.add_argument("--stress", action="store_true", help="include 2x slippage, +1m delay, and touch-fill arms")

    p_prompt = sub.add_parser("prompt-compare", help="Prepare/run paired A vs P prompt comparison")
    _add_common_args(p_prompt)
    p_prompt.add_argument("--prompt-library", required=True, type=Path)
    p_prompt.add_argument("--profile-id", default="allpattern_swing")
    p_prompt.add_argument("--max-cycles", type=int, default=24)
    p_prompt.add_argument("--max-calls", type=int, default=20)
    p_prompt.add_argument("--max-cost-usd", type=float, default=1.0)
    p_prompt.add_argument("--dry-run", action="store_true", default=True)

    args = parser.parse_args(args_in)
    if args.command == "review":
        result = review(args.data_dir, args.venue, args.start, args.until)
    elif args.command == "simulate":
        raw_sim = run_site_simulation(
            args.data_dir, args.venue, args.start, args.until,
            initial_equity=args.initial_equity, include_stress=args.stress,
        )
        result = compare_arms(raw_sim)
    else:
        lib = json.loads(args.prompt_library.read_text(encoding="utf-8"))
        base_prof = (lib.get("profiles") or {}).get(args.profile_id)
        if not isinstance(base_prof, dict):
            raise SystemExit(f"Profile {args.profile_id!r} not found in {args.prompt_library}")
        cycles = select_stratified_cycles(
            args.data_dir, args.venue, args.start, args.until, max_cycles=args.max_cycles,
        )
        result = run_paired_prompt_comparison(
            cycles=cycles,
            base_profile=base_prof,
            max_calls=args.max_calls,
            max_cost_usd=args.max_cost_usd,
            dry_run=True,
        )

    json.dump(result, sys.stdout, ensure_ascii=False, default=str, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
