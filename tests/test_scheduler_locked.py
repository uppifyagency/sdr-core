import fcntl
import subprocess
import sys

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
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        assert _run_locked(lock, *_touch(marker)).returncode == 0
    assert not marker.exists()


def test_free_lock_runs_the_command(tmp_path):
    marker = tmp_path / "ran"
    assert _run_locked(tmp_path / "new" / "dir" / "job.lock", *_touch(marker)).returncode == 0
    assert marker.exists()


def test_exit_code_is_propagated(tmp_path):
    result = _run_locked(tmp_path / "job.lock", sys.executable, "-c", "raise SystemExit(3)")
    assert result.returncode == 3


def test_missing_separator_is_a_usage_error(tmp_path):
    assert _run_locked(tmp_path / "job.lock").returncode == 2
