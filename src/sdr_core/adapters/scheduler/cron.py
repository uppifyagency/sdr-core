"""cron backend: one line in the user's crontab, found again by its trailing marker comment."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from datetime import timedelta

from sdr_core.adapters.scheduler.base import (
    Backend,
    Job,
    SchedulerError,
    SchedulerStatus,
    check,
    minutes,
    unwrap,
)


def _schedule(n: int) -> str | None:
    """The crontab schedule for every n minutes, or None when cron cannot express it evenly."""
    if n == 1:
        return "* * * * *"
    if n < 60 and 60 % n == 0:
        return f"*/{n} * * * *"
    if n == 60:
        return "0 * * * *"
    if n % 60 == 0 and n < 1440 and 24 % (n // 60) == 0:
        return f"0 */{n // 60} * * *"
    return "0 0 * * *" if n == 1440 else None


SCHEDULES = {s: n for n in range(1, 1441) if (s := _schedule(n))}
ALLOWED = "1, 2, 3, 4, 5, 6, 10, 12, 15, 20 or 30 minutes, 1, 2, 3, 4, 6, 8 or 12 hours, or 1 day"


def render_line(job: Job) -> str:
    schedule = _schedule(minutes(job.every))
    if schedule is None:
        raise SchedulerError(f"cron runs a job every {ALLOWED}; got {minutes(job.every)} minutes")
    command = " ".join(shlex.quote(part) for part in job.command)
    line = f"{schedule} cd {shlex.quote(str(job.workdir))} && {command}"
    line += f" >> {shlex.quote(str(job.log))} 2>&1"
    # cron turns an unescaped % into a newline and drops the backslash of \%. A backslash already
    # before % would turn that escape into \\ followed by a bare %: an empty '' (a no-op for the
    # shell) separates them first.
    line = re.sub(r"(?<=\\)%", "''%", line)
    return line.replace("%", "\\%") + f" # sdr-core:{job.name}\n"


def parse_line(line: str) -> tuple[timedelta, tuple[str, ...]] | None:
    fields = line.rsplit(" # sdr-core:", 1)[0].replace("\\%", "%").split(None, 5)
    every = SCHEDULES.get(" ".join(fields[:5]))
    try:
        tokens = shlex.split(fields[5]) if len(fields) == 6 else []
    except ValueError:
        return None
    # tokens: cd WORKDIR && PYTHON -I LOCKED LOCKFILE -- ARGV... >> LOG 2>&1
    argv = unwrap(tokens[3:-3])
    return None if every is None or argv is None else (timedelta(minutes=every), argv)


class CronScheduler(Backend):
    kind = "cron"

    @property
    def marker(self) -> str:
        return f" # sdr-core:{self.name}"

    def _lines(self) -> list[str]:
        result = self.runner(["crontab", "-l"], None)
        if result.returncode != 0 and "no crontab" in result.stderr.lower():
            return []
        lines = check(result).stdout.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        return lines

    def _split(self) -> tuple[list[str], list[str]]:
        lines = self._lines()
        ours = [line for line in lines if line.rstrip("\n").endswith(self.marker)]
        return [line for line in lines if line not in ours], ours

    def install(self, every: timedelta, argv: Sequence[str]) -> None:
        job = self.job(every, argv)
        line = render_line(job)
        foreign, _ = self._split()
        job.state_dir.mkdir(parents=True, exist_ok=True)
        check(self.runner(["crontab", "-"], "".join([*foreign, line])))

    def uninstall(self) -> None:
        foreign, ours = self._split()
        if ours:
            if foreign:
                check(self.runner(["crontab", "-"], "".join(foreign)))
            else:
                check(self.runner(["crontab", "-r"], None))
        self.lockfile.unlink(missing_ok=True)

    def status(self) -> SchedulerStatus:
        _, ours = self._split()
        if not ours:
            return SchedulerStatus(False, None, None, "no crontab line")
        parsed = parse_line(ours[-1])
        if parsed is None:
            return SchedulerStatus(True, None, None, f"unreadable crontab line: {ours[-1].strip()}")
        return SchedulerStatus(True, *parsed, f"{len(ours)} crontab line(s)")
