"""Privacy lint: real email addresses, hostnames and Calendly links must not enter the repo."""

from __future__ import annotations

import argparse
import codecs
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

ALLOWLIST_FILE = ".privacy-allowlist"
RESERVED_TLDS = frozenset({"example", "test", "invalid"})
# A bare token such as name.tld counts as a hostname only when its TLD is in this set. A TLD
# stays out when it is also a common file extension (py, md, sh, rs, ts) or a common Python
# attribute or word (at, app, so, in, info as in logger.info), so file names and attribute
# chains never match. Hosts in URLs or after "www." are checked whatever their TLD.
BARE_TLDS = frozenset(
    {"com", "net", "org", "it", "eu", "de", "fr", "es", "uk", "ch", "nl", "io", "co", "biz", "us"}
)
SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"})
SNIFF_BYTES = 8192
HOST = r"[a-z0-9-]+(?:\.[a-z0-9-]+)+"
FIX = "use a name under .example, .test or .invalid, or add it to " + ALLOWLIST_FILE


class Kind(Enum):
    EMAIL = "email"
    DOMAIN = "domain"
    CALENDLY = "calendly"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    column: int
    kind: Kind
    value: str
    message: str

    def __str__(self) -> str:
        return (
            f"{self.path}:{self.line}:{self.column}: {self.kind.name} {self.value} — {self.message}"
        )


@dataclass(frozen=True)
class Rule:
    kind: Kind
    pattern: re.Pattern[str]
    allowed: Callable[[str, frozenset[str]], bool]
    message: str


def _reserved(host: str) -> bool:
    tld = host.rstrip(".").rsplit(".", 1)[-1]
    return tld in RESERVED_TLDS or tld.isdigit()


# Order matters: a match inside the span of an earlier rule's match is not reported again.
RULES = (
    Rule(
        Kind.CALENDLY,
        re.compile(r"calendly\.com/[^\s'\"<>)\]]+", re.I),
        lambda value, allow: False,
        "Calendly links are never allowed, not even through the allowlist",
    ),
    Rule(
        Kind.EMAIL,
        re.compile(rf"[a-z0-9][\w.+-]*@{HOST}", re.I),
        lambda value, allow: value in allow or _reserved(value),
        "real email address; " + FIX,
    ),
    Rule(
        Kind.DOMAIN,
        re.compile(
            rf"[a-z][a-z0-9+.-]*://(?:[^\s/@]*@)?({HOST})"
            rf"|\b(www\.{HOST})"
            rf"|(?<![\w.@/-])((?:[a-z0-9-]+\.)+(?:{'|'.join(sorted(BARE_TLDS))}))(?![\w-]|\.\w)",
            re.I,
        ),
        lambda value, allow: value in allow or _reserved(value),
        "real hostname; " + FIX,
    ),
)


def lint_text(text: str, path: str, allow: frozenset[str]) -> list[Finding]:
    findings = []
    for lineno, line in enumerate(text.splitlines(), 1):
        claimed: list[tuple[int, int]] = []
        for rule in RULES:
            for match in rule.pattern.finditer(line):
                if any(start < match.end() and match.start() < end for start, end in claimed):
                    continue
                claimed.append(match.span())
                group = match.lastindex or 0
                value = match.group(group)
                if not rule.allowed(value.lower(), allow):
                    column = match.start(group) + 1
                    findings.append(Finding(path, lineno, column, rule.kind, value, rule.message))
    return findings


def lint_file(path: Path, display: str, allow: frozenset[str]) -> list[Finding]:
    try:
        data = path.read_bytes()
    except OSError:
        return []
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", errors="replace")
    elif b"\0" in data[:SNIFF_BYTES]:
        return []
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    return lint_text(text, display, allow)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def find_root(cwd: Path | None = None) -> Path:
    cwd = cwd or Path.cwd()
    try:
        return Path(git(cwd, "rev-parse", "--show-toplevel").strip())
    except (OSError, subprocess.CalledProcessError):
        return cwd


def load_allowlist(root: Path) -> frozenset[str]:
    try:
        lines = (root / ALLOWLIST_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return frozenset()
    entries = (line.split("#", 1)[0].strip().lower() for line in lines)
    return frozenset(entry for entry in entries if entry)


def walk(directory: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        yield from (Path(dirpath, name) for name in sorted(filenames))


def repo_files(root: Path) -> list[Path]:
    try:
        out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    except (OSError, subprocess.CalledProcessError):
        return list(walk(root))
    return [root / name for name in out.split("\0") if name]


def display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def scan(root: Path, paths: Iterable[Path] | None = None) -> list[Finding]:
    """Lint the given files and directories, or every repo file when none are given."""
    allow = load_allowlist(root)
    files = repo_files(root) if paths is None else []
    for path in paths or ():
        files.extend(walk(path) if path.is_dir() else [path])
    return [f for path in files for f in lint_file(path, display_path(path, root), allow)]


def scan_commits(root: Path, rev_range: str) -> list[Finding]:
    allow = load_allowlist(root)
    fields = git(root, "log", "--format=%H%x00%B%x00", rev_range).split("\0")
    return [
        finding
        for sha, body in zip(fields[0::2], fields[1::2], strict=False)
        for finding in lint_text(body, f"commit {sha.strip()[:12]}", allow)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sdr-privacy", description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, help="files or directories to lint")
    parser.add_argument("--root", type=Path, help="repo root (default: git toplevel or cwd)")
    parser.add_argument("--commit-messages", metavar="REV_RANGE", help="lint commit messages")
    args = parser.parse_args(argv)
    root = args.root or find_root()
    missing = [str(path) for path in args.paths if not path.exists()]
    if missing:
        print(f"sdr-privacy: no such file or directory: {', '.join(missing)}", file=sys.stderr)
        return 2
    findings = []
    if args.commit_messages:
        try:
            findings += scan_commits(root, args.commit_messages)
        except subprocess.CalledProcessError as error:
            print(f"sdr-privacy: git log failed: {error.stderr.strip()}", file=sys.stderr)
            return 2
    if args.paths or not args.commit_messages:
        findings += scan(root, args.paths or None)
    for finding in findings:
        print(finding)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
