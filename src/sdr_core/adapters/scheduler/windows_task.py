"""Windows backend: a Task Scheduler task registered from XML with schtasks.

The task runs as the interactive user with limited rights, skips a run while the previous one is
alive (IgnoreNew), catches up after sleep (StartWhenAvailable) and is stopped after one interval.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import datetime, timedelta

from sdr_core.adapters.scheduler.base import (
    LOCKED,
    Backend,
    Job,
    SchedulerError,
    SchedulerStatus,
    check,
    minutes,
    unwrap,
)
from sdr_core.adapters.scheduler.locked import decode_job, encode_job

NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
MAX_EVERY = timedelta(days=31)


def _add(parent: ET.Element, path: str, text: str | None = None, **attrib: str) -> ET.Element:
    for tag in path.split("/"):
        found = parent.find(tag)
        parent = found if found is not None else ET.SubElement(parent, tag)
    parent.attrib.update(attrib)
    parent.text = text
    return parent


def render_task_xml(job: Job, start: datetime) -> str:
    n = minutes(job.every)
    if not 1 <= n <= minutes(MAX_EVERY):
        raise SchedulerError(f"Task Scheduler repeats every 1 minute to 31 days; got {n} minutes")
    every = f"PT{n}M"
    task = ET.Element("Task", version="1.2", xmlns=NS)
    _add(task, "RegistrationInfo/Description", f"sdr-core job {job.name}")
    trigger = _add(task, "Triggers/TimeTrigger")
    _add(trigger, "Repetition/Interval", every)  # no Duration: repeat indefinitely
    _add(trigger, "StartBoundary", start.strftime("%Y-%m-%dT%H:%M:%S"))
    _add(trigger, "Enabled", "true")
    principal = _add(task, "Principals/Principal", id="Author")
    _add(principal, "LogonType", "InteractiveToken")
    _add(principal, "RunLevel", "LeastPrivilege")
    settings = _add(task, "Settings")
    for tag, value in [
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("StartWhenAvailable", "true"),
        ("Enabled", "true"),
        ("Hidden", "false"),
        ("ExecutionTimeLimit", every),
    ]:
        _add(settings, tag, value)
    _add(task, "Actions", Context="Author")
    payload = encode_job(str(job.lockfile), str(job.log), job.argv)
    args = subprocess.list2cmdline(["-I", str(LOCKED), "--job", payload])
    _add(task, "Actions/Exec/Command", job.python)
    _add(task, "Actions/Exec/Arguments", args)
    _add(task, "Actions/Exec/WorkingDirectory", str(job.workdir))
    ET.indent(task)
    body = ET.tostring(task, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-16"?>\n{body}\n'


def split_cmdline(line: str) -> list[str]:
    """Inverse of subprocess.list2cmdline: the Microsoft C runtime argument rules."""
    args: list[str] = []
    current: list[str] | None = None
    quoted, i = False, 0
    while i < len(line):
        char = line[i]
        if char in " \t" and not quoted:
            if current is not None:
                args.append("".join(current))
            current, i = None, i + 1
            continue
        current = [] if current is None else current
        if char == "\\":
            end = i
            while end < len(line) and line[end] == "\\":
                end += 1
            if end < len(line) and line[end] == '"':
                current.append("\\" * ((end - i) // 2))
                if (end - i) % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * (end - i))
            i = end
            continue
        if char == '"':
            quoted = not quoted
        else:
            current.append(char)
        i += 1
    if current is not None:
        args.append("".join(current))
    return args


def parse_task_xml(xml: str) -> tuple[timedelta, tuple[str, ...] | None]:
    task = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", xml))
    ns = {"t": NS}
    interval = task.findtext("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", "", ns)
    match = re.fullmatch(r"PT(\d+)M", interval)
    if not match:
        raise SchedulerError(f"unexpected repetition interval {interval!r} in the task")
    command = task.findtext("t:Actions/t:Exec/t:Command", "", ns)
    arguments = task.findtext("t:Actions/t:Exec/t:Arguments", "", ns)
    args = split_cmdline(arguments)
    if len(args) == 4 and args[2] == "--job":
        try:
            argv = tuple(decode_job(args[3])[2])
        except (ValueError, TypeError) as exc:
            raise SchedulerError("invalid task payload") from exc
    else:
        argv = unwrap([command, *args])
    return timedelta(minutes=int(match[1])), argv


def _missing(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode != 0 and "cannot find" in (result.stderr + result.stdout).lower()


class WindowsTaskScheduler(Backend):
    kind = "windows"

    @property
    def task_name(self) -> str:
        return f"sdr-core\\{self.name}"

    def install(self, every: timedelta, argv: Sequence[str]) -> None:
        job = self.job(every, argv)
        start = (datetime.now() + timedelta(minutes=1)).replace(second=0, microsecond=0)
        xml = render_task_xml(job, start)
        job.state_dir.mkdir(parents=True, exist_ok=True)
        handle, path = tempfile.mkstemp(suffix=".xml", dir=job.state_dir)
        try:
            with os.fdopen(handle, "w", encoding="utf-16") as file:
                file.write(xml)
            check(
                self.runner(
                    ["schtasks", "/Create", "/TN", self.task_name, "/XML", path, "/F"], None
                )
            )
        finally:
            os.unlink(path)

    def uninstall(self) -> None:
        result = self.runner(["schtasks", "/Delete", "/TN", self.task_name, "/F"], None)
        if not _missing(result):
            check(result)
        self.lockfile.unlink(missing_ok=True)

    def status(self) -> SchedulerStatus:
        result = self.runner(["schtasks", "/Query", "/TN", self.task_name, "/XML"], None)
        if _missing(result):
            return SchedulerStatus(False, None, None, f"no task {self.task_name}")
        every, argv = parse_task_xml(check(result).stdout)
        return SchedulerStatus(True, every, argv, f"task {self.task_name}")
