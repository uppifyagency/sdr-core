"""One invocation and the diagnostics that can stop future invocations."""

import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class FailureClass(StrEnum):
    USAGE_LIMIT = "usage_limit"
    AUTH = "auth"
    TIMEOUT = "timeout"
    NETWORK = "network"
    CONFIGURATION = "configuration"
    INPUT_ENCODING = "input_encoding"
    OTHER = "other"


def count(value: object) -> int | None:
    """A token counter as reported, or None. Booleans, negatives and absurd sizes are not counts."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**15:
        return None
    return value


@dataclass(frozen=True)
class Usage:
    """Tokens of one invocation. `input` includes `cached`. None means not reported."""

    input: int | None = None
    cached: int | None = None
    output: int | None = None


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    usage: Usage | None = None
    # The model and effort that served the call, only when the runtime reports them.
    model: str | None = None
    effort: str | None = None

    @property
    def blocked(self) -> bool:
        return bool(re.match(r"^BLOCKED\b", self.stdout.lstrip(), re.I))

    @property
    def diagnostics(self) -> str:
        return self.stderr.strip() or self.stdout.strip()


class ModelRuntime(Protocol):
    def run(
        self, prompt: str, workdir: Path, timeout: timedelta, effort: str | None
    ) -> RunResult: ...
    def classify_failure(self, diagnostics: str) -> FailureClass: ...
    def resume_at(self, diagnostics: str, now: datetime) -> datetime | None: ...


_ERRORS = (
    (FailureClass.TIMEOUT, r"runtime timed out"),
    (FailureClass.INPUT_ENCODING, r"invalid UTF-8|not valid UTF-8|UTF-8 (?:decoding )?error"),
    (
        FailureClass.AUTH,
        r"\b401\b|unauthorized|not logged in|invalid api key|authentication failed",
    ),
    (FailureClass.USAGE_LIMIT, r"\b429\b|quota|rate.limit|usage.limit|hit your (?:[\w-]+ )?limit"),
    (FailureClass.NETWORK, r"certificat|\bssl\b|\btls\b|handshake|connection|network"),
    (FailureClass.CONFIGURATION, r"sandbox|configuration|cannot launch"),
)
_RESET = re.compile(
    r"(?:try again at|resets)\s+"
    r"(?:(\w{3}) (\d{1,2})(?:st|nd|rd|th)?(?:, (\d{4}),?)? )?"
    r"(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap]m)\b(?:\s*\(([^)]+)\))?",
    re.I,
)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _terminal(diagnostics: str) -> str:
    # CLI stderr may echo the prompt and unrelated tool output before the error.
    lines = diagnostics.strip().splitlines()
    if len(lines) >= 2 and lines[-2].strip().lower() == "tokens used":
        lines = lines[:-2]
    for i in reversed(range(len(lines))):
        if re.match(r"^\s*(?:\d{4}-\d\d-\d\dT\S+\s+)?(?:fatal )?error\b", lines[i], re.I):
            return "\n".join(lines[i:])
    return "\n".join(lines[-1:])


class Diagnostics:
    def classify_failure(self, diagnostics: str) -> FailureClass:
        for line in reversed(_terminal(diagnostics).splitlines()):
            for kind, pattern in _ERRORS:
                if re.search(pattern, line, re.I):
                    return kind
        return FailureClass.OTHER

    def resume_at(self, diagnostics: str, now: datetime) -> datetime | None:
        """Codex uses machine local time. Claude can specify an IANA zone."""
        matches = _RESET.findall(_terminal(diagnostics))
        if not matches:
            return None
        month, day, year, hour, minute, period, zone = matches[-1]
        try:
            local = now.astimezone(ZoneInfo(zone)) if zone else now
            reset = local.replace(
                year=int(year) if year else local.year,
                month=_MONTHS.index(month.lower()) + 1 if month else local.month,
                day=int(day) if day else local.day,
                hour=int(hour) % 12 + (12 if period.lower() == "pm" else 0),
                minute=int(minute or 0),
                second=0,
                microsecond=0,
            )
            if timedelta() <= local - reset < timedelta(minutes=5):
                # The notice rounds to the minute. The limit is ending now, not tomorrow.
                return local + timedelta(minutes=1)
            if reset <= local and not year:
                reset = reset.replace(year=reset.year + 1) if month else reset + timedelta(days=1)
            return reset if reset > local else None
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            return None


def invoke(
    argv: list[str], prompt: str, workdir: Path, timeout: timedelta, env: dict[str, str]
) -> RunResult:
    # Never forward the parent agent's environment, provider overrides or mail credentials.
    for name in ("PATH", "SystemRoot", "TEMP", "TMP", "LANG", "TZ"):
        if name in os.environ:
            env[name] = os.environ[name]
    try:
        completed = subprocess.run(
            argv,
            cwd=workdir,
            env=env,
            input=prompt,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout.total_seconds(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RunResult(124, stderr="Runtime timed out")
    except OSError as error:
        return RunResult(127, stderr=f"Cannot launch {argv[0]}: {error}")
    return RunResult(completed.returncode, completed.stdout, completed.stderr)
