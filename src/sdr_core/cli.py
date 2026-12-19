"""The `sdr` command."""

import argparse
from pathlib import Path

from sdr_core import __version__, ghost, operations_cli
from sdr_core.adapters.scheduler import cli as schedule
from sdr_core.bench import cli as bench
from sdr_core.core.store import WriterBusy
from sdr_core.delivery import cli as delivery
from sdr_core.http import serve
from sdr_core.lanes import cli as lanes
from sdr_core.verify import verify


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sdr", description="sdr-core command line")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    verify_parser = commands.add_parser("verify", help="check the repository or a company profile")
    verify_parser.add_argument(
        "--root",
        type=Path,
        help="check this repository (default without --profile: git root or cwd)",
    )
    verify_parser.add_argument(
        "--profile",
        type=Path,
        help="validate a profile directory or TOML file only, unless --root is given",
    )
    serve_parser = commands.add_parser("serve", help="serve the local HTTP API on 127.0.0.1")
    serve_parser.add_argument("--data-dir", type=Path, required=True, help="data directory")
    serve_parser.add_argument("--port", type=int, default=8765, help="port (default: 8765)")
    ghost.add_parser(commands)
    bench.add_parser(commands)
    schedule.add_parser(commands)
    operations_cli.add_parsers(commands)
    delivery.add_parsers(commands)
    lanes.add_parsers(commands)
    args = parser.parse_args(argv)
    if args.command == "ghost":
        return ghost.run(args)
    if args.command in delivery.COMMANDS:
        return delivery.run(args)
    if args.command in operations_cli.COMMANDS:
        return operations_cli.run(args)
    if args.command == "bench":
        return bench.run(args)
    if args.command in lanes.COMMANDS:
        return lanes.run(args)
    if args.command == "schedule":
        return schedule.run(args)
    if args.command == "serve":
        try:
            serve(args.data_dir, args.port)
        except (WriterBusy, OSError) as error:
            parser.exit(1, f"sdr serve: {error}\n")
        return 0
    return verify(args.root, args.profile)
