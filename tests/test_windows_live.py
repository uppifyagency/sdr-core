"""The live task is restricted to the disposable GitHub-hosted Windows job."""

import os
import subprocess
import sys
import time
import uuid
from datetime import timedelta

import pytest

from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.adapters.scheduler.windows_task import WindowsTaskScheduler


@pytest.mark.skipif(os.environ.get("SDR_WINDOWS_LIVE") != "1", reason="Windows CI only")
def test_windows_live(tmp_path):
    assert sys.platform == "win32"
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("SDR_RUNNER") == "github-hosted"

    name = f"pytest-{uuid.uuid4().hex}"
    state = tmp_path / "caffè 東京"
    scheduler = WindowsTaskScheduler(name, state, workdir=tmp_path)
    log = state / f"{name}.log"
    script = tmp_path / "probe.py"
    script.write_text(
        "import sys\nprint(sys.argv[1], flush=True)\nprint('stderr', file=sys.stderr)\n",
        encoding="utf-8",
    )
    marker = "caffè 東京 %SystemRoot%"
    argv = (sys.executable, "-X", "utf8", script.name, marker)
    every = timedelta(minutes=15)
    assert not scheduler.status().installed
    try:
        scheduler.install(every, argv)
        status = scheduler.status()
        assert (status.installed, status.every, status.argv) == (True, every, argv)
        subprocess.run(["schtasks", "/Run", "/TN", scheduler.task_name], check=True, timeout=30)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if log.exists() and b"stderr" in log.read_bytes():
                # Wait until pythonw has released its handle before uninstalling.
                with scheduler.lockfile.open("a+b") as handle:
                    if _try_lock(handle):
                        break
            time.sleep(0.25)
        else:
            pytest.fail("scheduled command did not finish and release its lock")
        assert log.read_text(encoding="utf-8").splitlines()[:2] == [marker, "stderr"]
    finally:
        scheduler.uninstall()
        assert not scheduler.status().installed
        assert not scheduler.lockfile.exists()
        assert not list(state.glob("*.xml"))
