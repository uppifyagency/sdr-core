import os
import subprocess
import sys
from datetime import timedelta

import pytest

from sdr_core.adapters.scheduler.base import SchedulerError
from sdr_core.adapters.scheduler.cron import CronScheduler

FOREIGN = "# m h dom mon dow command\n0 3 * * * /usr/bin/backup --to 'b%s'  \n"


class FakeCrontab:
    """A crontab binary with state: None means the user has no crontab."""

    def __init__(self, text=None):
        self.text = text
        self.calls = []

    def __call__(self, argv, stdin):
        self.calls.append(list(argv))
        out, err, code = "", "", 0
        if argv == ["crontab", "-l"]:
            if self.text is None:
                err, code = "crontab: no crontab for someone\n", 1
            else:
                out = self.text
        elif argv == ["crontab", "-"]:
            self.text = stdin
        elif argv == ["crontab", "-r"]:
            self.text = None
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, code, out, err)


def _cron(fake, tmp_path, name="default"):
    return CronScheduler(name, tmp_path / "state", workdir=tmp_path / "work dir", runner=fake)


def _marked(fake, name="default"):
    return [line for line in fake.text.splitlines() if line.endswith(f" # sdr-core:{name}")]


def test_install_twice_keeps_one_line_and_foreign_lines(tmp_path):
    fake = FakeCrontab(FOREIGN)
    cron = _cron(fake, tmp_path)
    cron.install(timedelta(minutes=30), ["sdr", "tick"])
    cron.install(timedelta(minutes=30), ["sdr", "tick"])
    assert len(_marked(fake)) == 1
    assert fake.text.startswith(FOREIGN)
    assert _marked(fake)[0].startswith("*/30 * * * * cd ")


def test_reinstall_with_new_interval_replaces(tmp_path):
    fake = FakeCrontab()
    cron = _cron(fake, tmp_path)
    cron.install(timedelta(minutes=30), ["a"])
    cron.install(timedelta(hours=2), ["b"])
    (line,) = _marked(fake)
    assert line.startswith("0 */2 * * * ")
    assert cron.status().every == timedelta(hours=2)
    assert cron.status().argv == ("b",)


def test_other_jobs_are_not_touched(tmp_path):
    fake = FakeCrontab()
    _cron(fake, tmp_path, "other").install(timedelta(minutes=5), ["x"])
    _cron(fake, tmp_path).install(timedelta(minutes=5), ["y"])
    _cron(fake, tmp_path).uninstall()
    assert len(_marked(fake, "other")) == 1
    assert _marked(fake) == []


def test_uninstall_only_line_removes_crontab(tmp_path):
    fake = FakeCrontab()
    cron = _cron(fake, tmp_path)
    cron.install(timedelta(minutes=1), ["a"])
    cron.uninstall()
    assert fake.calls[-1] == ["crontab", "-r"]
    assert fake.text is None
    assert not cron.status().installed


def test_uninstall_keeps_foreign_lines_byte_for_byte(tmp_path):
    fake = FakeCrontab(FOREIGN)
    cron = _cron(fake, tmp_path)
    cron.install(timedelta(minutes=1), ["a"])
    cron.uninstall()
    assert fake.text == FOREIGN


@pytest.mark.parametrize("text", [None, FOREIGN])
def test_uninstall_when_absent_is_a_no_op(tmp_path, text):
    fake = FakeCrontab(text)
    _cron(fake, tmp_path).uninstall()
    assert fake.text == text
    assert fake.calls == [["crontab", "-l"]]


def test_status_round_trips_spaces_and_percent(tmp_path):
    fake = FakeCrontab()
    cron = _cron(fake, tmp_path)
    argv = ["/bin/date", "+%Y-%m-%d %H", "it's 100%", "a\\%b", "c\\\\%d", "--", ">>"]
    cron.install(timedelta(minutes=15), argv)
    status = cron.status()
    assert (status.installed, status.every, status.argv) == (
        True,
        timedelta(minutes=15),
        tuple(argv),
    )


@pytest.mark.parametrize(
    ("every", "schedule"),
    [
        (timedelta(minutes=1), "* * * * *"),
        (timedelta(minutes=20), "*/20 * * * *"),
        (timedelta(hours=1), "0 * * * *"),
        (timedelta(hours=8), "0 */8 * * *"),
        (timedelta(days=1), "0 0 * * *"),
    ],
)
def test_schedules(tmp_path, every, schedule):
    fake = FakeCrontab()
    _cron(fake, tmp_path).install(every, ["a"])
    assert _marked(fake)[0].startswith(schedule + " cd ")
    assert _cron(fake, tmp_path).status().every == every


@pytest.mark.parametrize("every", [7, 45, 90, 300, 2880])
def test_uneven_intervals_are_refused(tmp_path, every):
    fake = FakeCrontab()
    with pytest.raises(SchedulerError, match="cron runs a job every"):
        _cron(fake, tmp_path).install(timedelta(minutes=every), ["a"])
    assert fake.text is None


def test_crontab_failure_is_reported(tmp_path):
    def broken(argv, stdin):
        return subprocess.CompletedProcess(argv, 1, "", "crontab: permission denied\n")

    with pytest.raises(SchedulerError, match="permission denied"):
        _cron(broken, tmp_path).status()


def _cronie(line):
    """The command cron hands to /bin/sh: cronie's do_command.c rule for % and \\%."""
    command = line.split(None, 5)[5]
    out, escaped = [], False
    for char in command:
        if escaped:
            out += [] if char == "%" else ["\\"]
            out.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "%":
            break
        else:
            out.append(char)
    return "".join(out)


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_cron_line_runs_with_the_exact_argv(tmp_path):
    fake = FakeCrontab()
    work = tmp_path / "work dir 'q' %x"
    work.mkdir()
    cron = CronScheduler("job", tmp_path / "state", workdir=work, runner=fake)
    argv = [sys.executable, "-c", "import os, sys; print(repr([os.getcwd(), *sys.argv[1:]]))"]
    argv += ["100%", "%%", "a\\%b", "c\\\\%d", "e\\\\\\%", "$(id)", "--", "tr\\", "q'u\"o"]
    cron.install(timedelta(minutes=30), argv)
    command = _cronie(_marked(fake, "job")[0]).split(" >> ")[0]
    out = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == repr([str(work), *argv[3:]])
