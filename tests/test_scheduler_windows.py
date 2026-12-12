import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

import pytest

from sdr_core.adapters.scheduler.base import LOCKED, Job, SchedulerError
from sdr_core.adapters.scheduler.windows_task import NS as TASK_NS
from sdr_core.adapters.scheduler.windows_task import (
    WindowsTaskScheduler,
    parse_task_xml,
    render_task_xml,
    split_cmdline,
)

NS = {"t": TASK_NS}
START = datetime(2027, 1, 4, 9, 31)
PYTHONW = r"C:\Program Files\Python312\pythonw.exe"


def _job(every=timedelta(minutes=30), argv=("sdr", "tick")):
    state = PureWindowsPath(r"C:\Users\someone\.sdr-core\scheduler")
    return Job("default", every, argv, PureWindowsPath(r"C:\work dir"), state, PYTHONW)


def _text(task, path):
    return task.findtext(path.replace("/", "/t:").join(["t:", ""]), None, NS)


def test_task_xml_key_fields():
    xml = render_task_xml(_job(), START)
    assert xml.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    task = ET.fromstring(xml.split("\n", 1)[1])
    assert task.tag == f"{{{NS['t']}}}Task" and task.get("version") == "1.2"
    assert _text(task, "RegistrationInfo/Description")
    assert _text(task, "Triggers/TimeTrigger/StartBoundary") == "2027-01-04T09:31:00"
    assert _text(task, "Triggers/TimeTrigger/Enabled") == "true"
    assert _text(task, "Triggers/TimeTrigger/Repetition/Interval") == "PT30M"
    assert _text(task, "Triggers/TimeTrigger/Repetition/Duration") is None
    principal = task.find("t:Principals/t:Principal", NS)
    assert principal.get("id") == "Author"
    assert _text(task, "Principals/Principal/LogonType") == "InteractiveToken"
    assert _text(task, "Principals/Principal/RunLevel") == "LeastPrivilege"
    assert _text(task, "Principals/Principal/UserId") is None
    for tag, value in {
        "MultipleInstancesPolicy": "IgnoreNew",
        "StartWhenAvailable": "true",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "ExecutionTimeLimit": "PT30M",
        "Enabled": "true",
        "Hidden": "false",
    }.items():
        assert _text(task, f"Settings/{tag}") == value, tag
    assert task.find("t:Actions", NS).get("Context") == "Author"
    assert _text(task, "Actions/Exec/Command") == PYTHONW
    assert _text(task, "Actions/Exec/WorkingDirectory") == r"C:\work dir"
    arguments = split_cmdline(_text(task, "Actions/Exec/Arguments"))
    lock = r"C:\Users\someone\.sdr-core\scheduler\default.lock"
    assert arguments == ["-I", str(LOCKED), lock, "--", "sdr", "tick"]


@pytest.mark.parametrize(
    "argv",
    [
        ("sdr", "tick"),
        ("with space", "", 'quote"inside', "trail\\", 'back\\"slash', "a\\\\b", "50%"),
    ],
)
def test_round_trip(argv):
    xml = render_task_xml(_job(timedelta(hours=2), argv), START)
    assert parse_task_xml(xml) == (timedelta(hours=2), argv)


@pytest.mark.parametrize("every", [timedelta(minutes=0), timedelta(days=31, minutes=1)])
def test_interval_limits(every):
    with pytest.raises(SchedulerError, match="1 minute to 31 days"):
        render_task_xml(_job(every), START)


class FakeSchtasks:
    def __init__(self):
        self.tasks = {}
        self.calls = []

    def __call__(self, argv, stdin):
        self.calls.append(list(argv))
        name = argv[argv.index("/TN") + 1]
        out, err, code = "", "", 0
        if argv[1] == "/Create":
            assert argv[-1] == "/F"
            raw = Path(argv[argv.index("/XML") + 1]).read_bytes()
            assert raw.startswith(b"\xff\xfe")  # UTF-16 little-endian BOM
            self.tasks[name] = raw.decode("utf-16")
        elif name not in self.tasks:
            code, err = 1, "ERROR: The system cannot find the file specified.\r\n"
        elif argv[1] == "/Delete":
            del self.tasks[name]
        elif argv[1] == "/Query":
            out = self.tasks[name]
        return subprocess.CompletedProcess(argv, code, out, err)


def _windows(fake, tmp_path):
    return WindowsTaskScheduler("default", tmp_path / "state", workdir=tmp_path, runner=fake)


def test_install_status_uninstall(tmp_path):
    fake = FakeSchtasks()
    windows = _windows(fake, tmp_path)
    windows.install(timedelta(minutes=30), ["a"])
    windows.install(timedelta(minutes=15), ["b", "c d"])
    assert list(fake.tasks) == ["sdr-core\\default"]
    create = fake.calls[-1]
    assert create[:4] == ["schtasks", "/Create", "/TN", "sdr-core\\default"]
    assert not Path(create[5]).exists()
    status = windows.status()
    assert (status.installed, status.every, status.argv) == (
        True,
        timedelta(minutes=15),
        ("b", "c d"),
    )
    windows.uninstall()
    assert fake.calls[-1] == ["schtasks", "/Delete", "/TN", "sdr-core\\default", "/F"]
    assert fake.tasks == {}
    assert not windows.status().installed


def test_uninstall_when_absent_is_a_no_op(tmp_path):
    _windows(FakeSchtasks(), tmp_path).uninstall()


def test_schtasks_failure_is_reported(tmp_path):
    def denied(argv, stdin):
        return subprocess.CompletedProcess(argv, 1, "", "ERROR: Access is denied.")

    with pytest.raises(SchedulerError, match="Access is denied"):
        _windows(denied, tmp_path).uninstall()
