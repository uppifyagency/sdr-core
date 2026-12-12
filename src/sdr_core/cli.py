"""The `sdr` command."""

import argparse
from pathlib import Path

from sdr_core import __version__
from sdr_core.privacy import find_root
from sdr_core.verify import verify


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sdr", description="sdr-core command line")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    verify_parser = commands.add_parser("verify", help="check repo structure and privacy")
    verify_parser.add_argument("--root", type=Path, help="repo root (default: git toplevel or cwd)")
    verify_parser.add_argument("--profile", type=Path, help="also validate this company profile")
    args = parser.parse_args(argv)
    return verify(args.root or find_root(), args.profile)
