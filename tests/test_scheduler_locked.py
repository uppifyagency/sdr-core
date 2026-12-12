import os
import subprocess
import sys
import time

import pytest

from sdr_core.adapters.scheduler.base import LOCKED


def _run_locked(lock, *argv):
    return subprocess.run(
        [sys.executable, "-I", str(LOCKED), str(lock), "--", *argv], check=False, timeout=30
    )


def _touch(path):
    return (sys.executable, "-c", f"open({str(path)!r}, 'w').close()")


def test_busy_lock_exits_0_without_running(tmp_path):
    lock, marker = tmp_path / "state" / "job.lock", tmp_path / "ran"
    lock.parent.mkdir()
    with open(lock, "a+b") as held:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        assert _run_locked(lock, *_touch(marker)).returncode == 0
    assert not marker.exists()
    assert _run_locked(lock, *_touch(marker)).returncode == 0
    assert marker.exists()


def test_free_lock_runs_the_command(tmp_path):
    marker = tmp_path / "ran"
    assert _run_locked(tmp_path / "new" / "dir" / "job.lock", *_touch(marker)).returncode == 0
    assert marker.exists()


def test_exit_code_is_propagated(tmp_path):
    result = _run_locked(tmp_path / "job.lock", sys.executable, "-c", "raise SystemExit(3)")
    assert result.returncode == 3


def test_missing_separator_is_a_usage_error(tmp_path):
    assert _run_locked(tmp_path / "job.lock").returncode == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor inheritance and pgrep")
def test_killed_wrapper_leaves_the_lock_with_its_command(tmp_path):
    # A kill -9 can stop the wrapper and orphan the command:
    # the next run must still wait for that command, not overlap it.
    lock, marker = tmp_path / "job.lock", tmp_path / "ran"
    slow = (sys.executable, "-c", "import time; time.sleep(5)")
    wrapper = subprocess.Popen([sys.executable, "-I", str(LOCKED), str(lock), "--", *slow])
    for _ in range(100):
        probe = subprocess.run(["pgrep", "-P", str(wrapper.pid)], capture_output=True, check=False)
        if probe.returncode == 0:
            break
        time.sleep(0.05)
    wrapper.kill()
    wrapper.wait()
    assert _run_locked(lock, *_touch(marker)).returncode == 0
    assert not marker.exists()
