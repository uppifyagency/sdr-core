"""CLI for the offline bench."""

import argparse
import json
import sys
from pathlib import Path

from .blind import prepare
from .metrics import m1, measure
from .model import check_cohort, read_object, read_run
from .rules import signature


def add_parser(commands):
    bench = commands.add_parser(
        "bench", help="compare first contacts offline (see bench/README.md)"
    )
    actions = bench.add_subparsers(dest="action", required=True)
    pairs = actions.add_parser("pairs", help="write review.html and a separate key.json")
    for name in ("base", "new", "out"):
        pairs.add_argument(name, type=Path)
    score = actions.add_parser("m1", help="score a complete A/B ballot with at least five pairs")
    score.add_argument("key", type=Path)
    score.add_argument("answers", type=Path)
    compare = actions.add_parser(
        "measure", help="M2 rules and M3 tokens per email, compare 3+ runs with disjoint ranges"
    )
    for side in ("--base", "--new"):
        compare.add_argument(side, nargs="+", required=True, type=Path)
    actions.add_parser("signature", help="classify moves in a text body").add_argument(
        "body", type=Path
    )


def run(args: argparse.Namespace) -> int:
    try:
        if args.action == "pairs":
            base, new = read_run(args.base), read_run(args.new)
            check_cohort([base, new])
            prepare(base, new, args.out)
            result = {"pairs": len(base), "directory": str(args.out)}
        elif args.action == "m1":
            if args.key.samefile(args.answers):
                raise ValueError("key and answers must be separate files")
            result = m1(read_object(args.key), read_object(args.answers))
        elif args.action == "measure":
            paths = args.base + args.new
            if len({path.resolve() for path in paths}) != len(paths):
                raise ValueError("use a distinct file for each run")
            result = measure(
                [read_run(path, metered=True) for path in args.base],
                [read_run(path, metered=True) for path in args.new],
            )
        else:
            result = signature(args.body.read_text(encoding="utf-8"))
        print(json.dumps(result, indent=2))
    except (OSError, ValueError) as error:
        print(f"sdr bench: {error}", file=sys.stderr)
        return 2
    return 0
