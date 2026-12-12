"""`sdr schedule install|status|uninstall`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sdr_core.adapters.scheduler import (
    BACKENDS,
    DEFAULT_STATE_DIR,
    SchedulerError,
    parse_every,
    parse_name,
    select_backend,
)
from sdr_core.adapters.scheduler.base import resolve


def add_parser(commands: argparse._SubParsersAction) -> None:
    schedule = commands.add_parser("schedule", help="run a command every N minutes")
    actions = schedule.add_subparsers(dest="action", required=True)
    for action in ("install", "status", "uninstall"):
        parser = actions.add_parser(action)
        parser.add_argument("--name", default="default", help="job name (default: default)")
        parser.add_argument("--backend", default="auto", choices=["auto", *BACKENDS])
        parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
        if action == "install":
            parser.add_argument("--every", required=True, help="interval: 30m, 2h, 1d")
            parser.add_argument("argv", nargs=argparse.REMAINDER, help="-- COMMAND ARGS...")


def run(args: argparse.Namespace) -> int:
    try:
        scheduler = select_backend(parse_name(args.name), args.backend, args.state_dir)
        if args.action == "install":
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if not argv:
                raise SchedulerError("give the command to schedule after --")
            scheduler.install(parse_every(args.every), resolve(argv))
        elif args.action == "uninstall":
            scheduler.uninstall()
        status = scheduler.status()
    except SchedulerError as error:
        print(f"sdr schedule: {error}", file=sys.stderr)
        return 2
    every = None if status.every is None else int(status.every.total_seconds())
    report = {"installed": status.installed, "every": every, "argv": status.argv}
    report |= {"backend": scheduler.kind, "name": scheduler.name, "detail": status.detail}
    print(json.dumps(report))
    return 0
