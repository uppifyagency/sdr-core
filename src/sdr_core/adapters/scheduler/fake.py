"""Fake backend: the job as a JSON file in the state dir. Used by CLI tests and as a dry run."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

from sdr_core.adapters.scheduler.base import Backend, SchedulerStatus, unwrap


class FakeScheduler(Backend):
    kind = "fake"

    @property
    def path(self) -> Path:
        return self.state_dir / f"fake-{self.name}.json"

    def install(self, every: timedelta, argv: Sequence[str]) -> None:
        job = self.job(every, argv)
        entry = {"every": int(every.total_seconds()), "command": job.command}
        entry["workdir"] = str(job.workdir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(entry, indent=2) + "\n")

    def uninstall(self) -> None:
        self.path.unlink(missing_ok=True)
        self.lockfile.unlink(missing_ok=True)

    def status(self) -> SchedulerStatus:
        if not self.path.exists():
            return SchedulerStatus(False, None, None, f"{self.path} missing")
        entry = json.loads(self.path.read_text())
        every = timedelta(seconds=entry["every"])
        return SchedulerStatus(True, every, unwrap(entry["command"]), str(self.path))
