"""What every scheduler backend shares: the job, its wrapped command and the backend interface."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Protocol

NAME_PATTERN = r"[a-z0-9][a-z0-9-]{0,40}"
LOCKED = Path(__file__).with_name("locked.py").resolve()
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

Runner = Callable[[Sequence[str], str | None], subprocess.CompletedProcess[str]]


class SchedulerError(Exception):
    """A failure the user can act on: a bad name or interval, or a backend command that failed."""


def _decode_windows(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if data[1:2] == b"\x00":
        return data.decode("utf-16-le")
    return data.decode("oem", errors="replace")


def run(argv: Sequence[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    if sys.platform == "win32" and argv[0] == "schtasks":
        result = subprocess.run(list(argv), capture_output=True, check=False)
        return subprocess.CompletedProcess(
            result.args,
            result.returncode,
            _decode_windows(result.stdout),
            _decode_windows(result.stderr),
        )
    return subprocess.run(list(argv), input=stdin, text=True, capture_output=True, check=False)


def check(result: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    if result.returncode != 0:
        command = " ".join(result.args[:2])
        message = (result.stderr or result.stdout).strip()
        raise SchedulerError(f"{command} failed (exit {result.returncode}): {message}")
    return result


def parse_name(name: str) -> str:
    if not re.fullmatch(NAME_PATTERN, name):
        raise SchedulerError(f"job name {name!r} must match {NAME_PATTERN}")
    return name


def parse_every(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([smhd])", text.strip())
    if not match:
        raise SchedulerError(f"interval {text!r} must look like 30m, 2h or 1d")
    seconds = int(match[1]) * _UNITS[match[2]]
    if seconds < 60 or seconds % 60:
        raise SchedulerError(f"interval {text!r} must be a whole number of minutes, at least 1m")
    return timedelta(seconds=seconds)


def resolve(argv: Sequence[str]) -> tuple[str, ...]:
    """argv with a bare program name made absolute: schedulers run jobs with a minimal PATH."""
    program = argv[0]
    if os.sep in program or (os.altsep and os.altsep in program):
        return tuple(argv)
    found = shutil.which(program)
    if found is None:
        raise SchedulerError(f"program {program!r} is not on PATH; give its full path")
    return (found, *argv[1:])


def minutes(every: timedelta) -> int:
    return int(every.total_seconds()) // 60


def default_python() -> str:
    """The interpreter that runs the job; on Windows pythonw.exe, which opens no console."""
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    return str(windowless if sys.platform == "win32" and windowless.exists() else python)


@dataclass(frozen=True)
class Job:
    name: str
    every: timedelta
    argv: tuple[str, ...]
    workdir: Path
    state_dir: Path
    python: str

    @property
    def lockfile(self) -> Path:
        return self.state_dir / f"{self.name}.lock"

    @property
    def log(self) -> Path:
        return self.state_dir / f"{self.name}.log"

    @property
    def command(self) -> tuple[str, ...]:
        """The argv the backend runs: locked.py skips the run while a previous one still holds
        the lock."""
        return (self.python, "-I", str(LOCKED), str(self.lockfile), "--", *self.argv)


def unwrap(command: Sequence[str]) -> tuple[str, ...] | None:
    """The user's argv inside a wrapped command, or None when it is not one of ours."""
    command = list(command)
    return tuple(command[command.index("--") + 1 :]) if "--" in command else None


@dataclass(frozen=True)
class SchedulerStatus:
    installed: bool
    every: timedelta | None
    argv: tuple[str, ...] | None
    detail: str


class Scheduler(Protocol):
    def install(self, every: timedelta, argv: Sequence[str]) -> None: ...
    def uninstall(self) -> None: ...
    def status(self) -> SchedulerStatus: ...


class Backend:
    """Constructor and job building shared by the concrete schedulers."""

    kind: ClassVar[str]

    def __init__(
        self, name: str, state_dir: Path, *, workdir: Path | None = None, runner: Runner = run
    ) -> None:
        self.name = parse_name(name)
        self.state_dir = Path(state_dir).expanduser().absolute()
        self.workdir = workdir
        self.runner = runner
        self.lockfile = self.state_dir / f"{self.name}.lock"

    def job(self, every: timedelta, argv: Sequence[str]) -> Job:
        if every < timedelta(minutes=1) or every.total_seconds() % 60:
            raise SchedulerError("interval must be a whole number of minutes, at least 1m")
        if not argv:
            raise SchedulerError("the command to schedule is empty")
        workdir = (self.workdir or Path.cwd()).absolute()
        return Job(self.name, every, tuple(argv), workdir, self.state_dir, default_python())
