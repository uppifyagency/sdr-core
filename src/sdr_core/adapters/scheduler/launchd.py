"""launchd backend: a LaunchAgent plist loaded into the user's GUI domain.

launchd never starts a job while its previous run is alive; the lock in locked.py is a second
guard. Install and uninstall check what is loaded and what is on disk separately, so a plist left
without its loaded job, or the reverse, converges.
"""

from __future__ import annotations

import os
import plistlib
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

from sdr_core.adapters.scheduler.base import Backend, Runner, SchedulerStatus, check, run, unwrap


class LaunchdScheduler(Backend):
    kind = "launchd"

    def __init__(
        self,
        name: str,
        state_dir: Path,
        *,
        workdir: Path | None = None,
        runner: Runner = run,
        launch_agents_dir: Path | None = None,
        uid: int | None = None,
    ) -> None:
        super().__init__(name, state_dir, workdir=workdir, runner=runner)
        self.label = f"local.sdr-core.{self.name}"
        agents = launch_agents_dir or Path.home() / "Library" / "LaunchAgents"
        self.plist = agents / f"{self.label}.plist"
        self.domain = f"gui/{os.getuid() if uid is None else uid}"

    def _loaded(self) -> bool:
        return (
            self.runner(["launchctl", "print", f"{self.domain}/{self.label}"], None).returncode == 0
        )

    def _bootout(self) -> None:
        if self._loaded():
            check(self.runner(["launchctl", "bootout", f"{self.domain}/{self.label}"], None))

    def install(self, every: timedelta, argv: Sequence[str]) -> None:
        job = self.job(every, argv)
        definition = {
            "Label": self.label,
            "ProgramArguments": list(job.command),
            "StartInterval": int(every.total_seconds()),
            "WorkingDirectory": str(job.workdir),
            "StandardOutPath": str(job.log),
            "StandardErrorPath": str(job.log),
            "ProcessType": "Background",
        }
        self._bootout()
        job.state_dir.mkdir(parents=True, exist_ok=True)
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        partial = self.plist.with_name(self.plist.name + ".tmp")
        partial.write_bytes(plistlib.dumps(definition))
        partial.replace(self.plist)
        check(self.runner(["launchctl", "bootstrap", self.domain, str(self.plist)], None))

    def uninstall(self) -> None:
        self._bootout()
        self.plist.unlink(missing_ok=True)
        self.lockfile.unlink(missing_ok=True)

    def status(self) -> SchedulerStatus:
        loaded, present = self._loaded(), self.plist.exists()
        detail = f"{self.plist} {'present' if present else 'missing'}, "
        detail += f"{self.label} {'loaded' if loaded else 'not loaded'}"
        if not present:
            return SchedulerStatus(loaded, None, None, detail)
        definition = plistlib.loads(self.plist.read_bytes())
        every = timedelta(seconds=definition["StartInterval"])
        return SchedulerStatus(loaded, every, unwrap(definition["ProgramArguments"]), detail)
