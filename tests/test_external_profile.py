from pathlib import Path
from shutil import copytree

import pytest

from sdr_core import verify
from sdr_core.cli import main

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles" / "corvino-labs"


@pytest.fixture
def external(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return copytree(EXAMPLE, tmp_path / "company")


@pytest.mark.parametrize("target", ["company", "company/profile.toml"])
def test_profile_only_never_discovers_or_scans_a_repository(external, monkeypatch, capsys, target):
    def forbidden(*args, **kwargs):
        pytest.fail("profile validation touched the repository")

    for name in ("find_root", "_exists", "scan", "lint_skills"):
        monkeypatch.setattr(verify, name, forbidden)
    assert main(["verify", "--profile", target]) == 0
    assert capsys.readouterr().out == "sdr verify: ok\n"


@pytest.mark.parametrize("file", ["dossier.toml", "segments/workspaces.json"])
def test_profile_only_validates_companion_files(external, file, capsys):
    (external / file).write_text("?", encoding="utf-8")
    assert main(["verify", "--profile", str(external)]) == 1
    assert Path(file).name in capsys.readouterr().out


def test_explicit_root_still_checks_repository_with_profile(external, capsys):
    assert main(["verify", "--root", ".", "--profile", str(external)]) == 1
    assert "LICENSE: required path is missing" in capsys.readouterr().out


def test_no_flags_still_checks_repository(external, capsys):
    assert main(["verify"]) == 1
    assert "LICENSE: required path is missing" in capsys.readouterr().out
