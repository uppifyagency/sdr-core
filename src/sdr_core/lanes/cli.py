"""Operator switches and the one-shot scheduler entry point."""

import argparse
import json
import sys
from pathlib import Path

from sdr_core.adapters.runtime import ClaudeCLI, CodexExec, FakeRuntime
from sdr_core.core.codec import encode
from sdr_core.profile import ProfileError

from .cycle import Outcome, run_once
from .queue import load_queue
from .usage import instant, read_usage


def _instant(text: str):
    stamp = instant(text)
    if stamp is None:
        raise argparse.ArgumentTypeError(
            "expected ISO 8601 with a UTC offset, for example 2026-12-01T00:00:00+01:00"
        )
    return stamp


COMMANDS = {
    "activate": "allow runs after any quota pause expires",
    "suspend": "prevent future runs without interrupting the current run",
    "run": "run at most one lane from a queue snapshot",
    "usage": "total recorded runs and tokens per lane",
}


def add_parsers(commands: argparse._SubParsersAction) -> None:
    for name, help_text in COMMANDS.items():
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument("--state-dir", type=Path, default=Path.home() / ".sdr")
        if name == "run":
            parser.add_argument("--queue", type=Path, help="default: STATE_DIR/queue.json")
            parser.add_argument("--profile", type=Path, help="default: STATE_DIR/profile")
            parser.add_argument("--runtime", choices=("fake", "codex", "claude"), default="fake")
            parser.add_argument("--model", help="required for codex and claude")
        if name == "usage":
            parser.add_argument("--from", dest="start", type=_instant, help="first start, included")
            parser.add_argument("--to", dest="end", type=_instant, help="end, excluded")


def run(args: argparse.Namespace) -> int:
    directory = args.state_dir
    active = directory / "active"
    try:
        if args.command == "usage":
            print(json.dumps(read_usage(directory, args.start, args.end)))
            return 0
        if args.command == "activate":
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            active.touch(mode=0o600)
            outcome = Outcome("active")
        elif args.command == "suspend":
            active.unlink(missing_ok=True)
            outcome = Outcome("suspended")
        else:
            if args.runtime == "fake":
                runtime = FakeRuntime()
            else:
                adapter = CodexExec if args.runtime == "codex" else ClaudeCLI
                runtime = adapter(args.model or "")
            outcome = run_once(
                directory,
                args.profile or directory / "profile",
                lambda: load_queue(args.queue or directory / "queue.json"),
                runtime,
            )
    except (OSError, ValueError, ProfileError) as error:
        print(f"sdr {args.command}: {error}", file=sys.stderr)
        return 2
    print(json.dumps(encode(outcome)))
    return int(outcome.status == "failed")
