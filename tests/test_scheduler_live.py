"""Install, read back and remove a real job; the system must end as it started.

cron: Linux, when CI or SDR_SCHEDULER_LIVE=1 is set; a missing crontab fails the test.
launchd: macOS with SDR_SCHEDULER_LIVE=1.
"""

import os
import shutil
import subprocess
import sys
import uuid
from datetime import timedelta

import pytest

from sdr_core.adapters.scheduler import select_backend

LIVE = os.environ.get("SDR_SCHEDULER_LIVE") == "1"
ARGV = ("/bin/true",)
EVERY = timedelta(minutes=30)


def _name():
    return f"pytest-{uuid.uuid4().hex[:8]}"


def _crontab():
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    return result.returncode, result.stdout


def _sdr_labels():
    out = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=True).stdout
    return {line.split("\t")[-1] for line in out.splitlines() if "sdr-core" in line}


@pytest.mark.skipif(
    not (sys.platform == "linux" and (LIVE or os.environ.get("CI"))),
    reason="live cron test: Linux with CI or SDR_SCHEDULER_LIVE=1",
)
def test_cron_live(tmp_path):
    # On a CI runner a missing crontab must fail, not skip: this test is the Linux proof.
    assert shutil.which("crontab"), "crontab is not on PATH"
    name, before = _name(), _crontab()
    cron = select_backend(name, "cron", tmp_path)
    try:
        cron.install(EVERY, ARGV)
        cron.install(EVERY, ARGV)
        assert _crontab()[1].count(f" # sdr-core:{name}\n") == 1
        status = cron.status()
        assert (status.installed, status.every, status.argv) == (True, EVERY, ARGV)
    finally:
        cron.uninstall()
    assert _crontab() == before


@pytest.mark.skipif(
    not (sys.platform == "darwin" and LIVE), reason="live launchd test: macOS, SDR_SCHEDULER_LIVE=1"
)
def test_launchd_live(tmp_path):
    name, before = _name(), _sdr_labels()
    launchd = select_backend(name, "launchd", tmp_path)
    try:
        launchd.install(EVERY, ARGV)
        launchd.install(EVERY, ARGV)
        assert _sdr_labels() - before == {f"local.sdr-core.{name}"}
        status = launchd.status()
        assert (status.installed, status.every, status.argv) == (True, EVERY, ARGV)
    finally:
        launchd.uninstall()
    assert _sdr_labels() == before
    assert not launchd.plist.exists()
