import json
import shutil

import pytest

from sdr_core.cli import main


@pytest.fixture
def sdr(tmp_path, capsys):
    def sdr(*args):
        code = main(
            ["schedule", *args[:1], "--backend", "fake", "--state-dir", str(tmp_path), *args[1:]]
        )
        out, err = capsys.readouterr()
        return code, json.loads(out) if out else None, err

    return sdr


def test_install_status_uninstall_round_trip(sdr, tmp_path):
    code, report, _ = sdr("install", "--every", "30m", "--", "/opt/sdr", "tick", "-v", "--", "x y")
    assert code == 0
    assert report["installed"] and report["every"] == 1800
    assert report["argv"] == ["/opt/sdr", "tick", "-v", "--", "x y"]
    assert (report["backend"], report["name"]) == ("fake", "default")
    assert sdr("status")[1] == report
    code, report, _ = sdr("uninstall")
    assert code == 0 and report["installed"] is False and report["every"] is None
    assert list(tmp_path.iterdir()) == []


def test_double_install_keeps_one_entry(sdr, tmp_path):
    sdr("install", "--every", "5m", "--name", "a1", "--", "/bin/one")
    sdr("install", "--every", "1h", "--name", "a1", "--", "/bin/two")
    assert [p.name for p in tmp_path.iterdir()] == ["fake-a1.json"]
    report = sdr("status", "--name", "a1")[1]
    assert (report["every"], report["argv"]) == (3600, ["/bin/two"])


def test_uninstall_when_absent_succeeds(sdr):
    code, report, _ = sdr("uninstall", "--name", "nothing")
    assert code == 0 and not report["installed"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("install", "--every", "30m", "--"), "command to schedule"),
        (("install", "--every", "30m"), "command to schedule"),
        (("install", "--every", "90s", "--", "x"), "whole number of minutes"),
        (("install", "--every", "30m", "--name", "Bad Name", "--", "x"), "job name"),
    ],
)
def test_bad_input_exits_2_with_message(sdr, tmp_path, args, message):
    code, report, err = sdr(*args)
    assert (code, report) == (2, None)
    assert message in err
    assert list(tmp_path.iterdir()) == []


def test_bare_program_is_made_absolute(sdr):
    # cron and launchd run jobs with a minimal PATH: the CLI stores the full path at install.
    code, report, _ = sdr("install", "--every", "30m", "--", "sh", "-c", "true")
    assert code == 0 and report["argv"][0] == shutil.which("sh")


def test_bare_program_not_on_path_is_refused(sdr):
    code, report, err = sdr("install", "--every", "30m", "--", "no-such-program-sdr")
    assert code == 2 and report is None and "not on PATH" in err
