import plistlib
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.scheduler.base import LOCKED, SchedulerError
from sdr_core.adapters.scheduler.launchd import LaunchdScheduler

LABEL = "local.sdr-core.default"


class FakeLaunchctl:
    """launchctl with a loaded-labels set for domain gui/501; bootstrap reads the plist."""

    def __init__(self):
        self.loaded = {}

    def __call__(self, argv, stdin):
        verb, target = argv[1], argv[2]
        code, err = 0, ""
        if verb == "print":
            code = 0 if target.removeprefix("gui/501/") in self.loaded else 113
        elif verb == "bootout":
            if self.loaded.pop(target.removeprefix("gui/501/"), None) is None:
                code, err = 3, "Boot-out failed: 3: No such process"
        elif verb == "bootstrap":
            assert target == "gui/501"
            definition = plistlib.loads(Path(argv[3]).read_bytes())
            if definition["Label"] in self.loaded:
                code, err = 5, "Bootstrap failed: 5: Input/output error"
            else:
                self.loaded[definition["Label"]] = definition
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, code, "", err)


@pytest.fixture
def fake():
    return FakeLaunchctl()


def _launchd(fake, tmp_path):
    return LaunchdScheduler(
        "default",
        tmp_path / "state",
        workdir=tmp_path / "work",
        runner=fake,
        launch_agents_dir=tmp_path / "LaunchAgents",
        uid=501,
    )


def test_install_twice_one_plist_one_loaded_label(fake, tmp_path):
    launchd = _launchd(fake, tmp_path)
    launchd.install(timedelta(minutes=30), ["sdr", "tick"])
    launchd.install(timedelta(minutes=30), ["sdr", "tick"])
    assert [p.name for p in (tmp_path / "LaunchAgents").iterdir()] == [f"{LABEL}.plist"]
    assert list(fake.loaded) == [LABEL]


def test_plist_fields(fake, tmp_path):
    _launchd(fake, tmp_path).install(timedelta(minutes=30), ["sdr", "tick"])
    plist = plistlib.loads((tmp_path / "LaunchAgents" / f"{LABEL}.plist").read_bytes())
    state = tmp_path / "state"
    assert plist["Label"] == LABEL
    assert plist["ProgramArguments"][1:] == [
        "-I",
        str(LOCKED),
        str(state / "default.lock"),
        "--",
        "sdr",
        "tick",
    ]
    assert plist["StartInterval"] == 1800
    assert plist["WorkingDirectory"] == str(tmp_path / "work")
    assert plist["StandardOutPath"] == plist["StandardErrorPath"] == str(state / "default.log")
    assert plist["ProcessType"] == "Background"
    assert fake.loaded[LABEL] == plist


def test_reinstall_replaces_and_status_round_trips(fake, tmp_path):
    launchd = _launchd(fake, tmp_path)
    launchd.install(timedelta(minutes=30), ["a"])
    launchd.install(timedelta(hours=2), ["b", "with space", "50%"])
    status = launchd.status()
    assert status.installed
    assert (status.every, status.argv) == (timedelta(hours=2), ("b", "with space", "50%"))
    assert fake.loaded[LABEL]["StartInterval"] == 7200


def test_uninstall_removes_plist_label_and_lock(fake, tmp_path):
    launchd = _launchd(fake, tmp_path)
    launchd.install(timedelta(minutes=5), ["a"])
    (tmp_path / "state" / "default.lock").touch()
    launchd.uninstall()
    assert fake.loaded == {}
    assert not (tmp_path / "LaunchAgents" / f"{LABEL}.plist").exists()
    assert not (tmp_path / "state" / "default.lock").exists()
    assert not launchd.status().installed


def test_uninstall_when_absent_is_a_no_op(fake, tmp_path):
    _launchd(fake, tmp_path).uninstall()
    assert fake.loaded == {}


def test_plist_without_loaded_job_converges(fake, tmp_path):
    launchd = _launchd(fake, tmp_path)
    launchd.install(timedelta(minutes=5), ["a"])
    fake.loaded.clear()
    assert not launchd.status().installed
    launchd.install(timedelta(minutes=5), ["a"])
    assert launchd.status().installed
    fake.loaded.clear()
    launchd.uninstall()
    assert not (tmp_path / "LaunchAgents" / f"{LABEL}.plist").exists()


def test_loaded_job_without_plist_converges(fake, tmp_path):
    launchd = _launchd(fake, tmp_path)
    launchd.install(timedelta(minutes=5), ["a"])
    (tmp_path / "LaunchAgents" / f"{LABEL}.plist").unlink()
    launchd.install(timedelta(minutes=10), ["b"])
    assert fake.loaded[LABEL]["StartInterval"] == 600
    (tmp_path / "LaunchAgents" / f"{LABEL}.plist").unlink()
    launchd.uninstall()
    assert fake.loaded == {}


def test_bootstrap_failure_is_reported(tmp_path):
    def broken(argv, stdin):
        code = 113 if argv[1] == "print" else 5
        return subprocess.CompletedProcess(argv, code, "", "Bootstrap failed: 5: I/O error")

    with pytest.raises(SchedulerError, match="launchctl bootstrap failed"):
        _launchd(broken, tmp_path).install(timedelta(minutes=5), ["a"])
