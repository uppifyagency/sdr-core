"""Run a command every N minutes with the operating system's own scheduler."""

from __future__ import annotations

import sys
from pathlib import Path

from sdr_core.adapters.scheduler.base import (
    Backend,
    Runner,
    Scheduler,
    SchedulerError,
    SchedulerStatus,
    parse_every,
    parse_name,
    run,
)
from sdr_core.adapters.scheduler.cron import CronScheduler
from sdr_core.adapters.scheduler.fake import FakeScheduler
from sdr_core.adapters.scheduler.launchd import LaunchdScheduler
from sdr_core.adapters.scheduler.windows_task import WindowsTaskScheduler

BACKENDS: dict[str, type[Backend]] = {
    "cron": CronScheduler,
    "launchd": LaunchdScheduler,
    "windows": WindowsTaskScheduler,
    "fake": FakeScheduler,
}
DEFAULT_STATE_DIR = Path("~/.sdr-core/scheduler")

__all__ = [
    "BACKENDS",
    "Scheduler",
    "SchedulerError",
    "SchedulerStatus",
    "parse_every",
    "parse_name",
    "select_backend",
]


def select_backend(
    name: str,
    backend: str = "auto",
    state_dir: Path = DEFAULT_STATE_DIR,
    *,
    workdir: Path | None = None,
    runner: Runner = run,
) -> Backend:
    if backend == "auto":
        platform = {"darwin": "launchd", "win32": "windows"}
        backend = platform.get(sys.platform, "cron")
    if backend not in BACKENDS:
        raise SchedulerError(f"unknown backend {backend!r}; use auto, {', '.join(BACKENDS)}")
    return BACKENDS[backend](name, state_dir, workdir=workdir, runner=runner)
