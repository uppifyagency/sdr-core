import pytest

from sdr_core.cli import main
from sdr_core.verify import REQUIRED_PATHS


@pytest.fixture
def skeleton(tmp_path):
    for required in REQUIRED_PATHS:
        path = tmp_path / required
        if required.endswith("/"):
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("clean\n")
    return tmp_path


def test_clean_skeleton_passes(skeleton, capsys):
    assert main(["verify", "--root", str(skeleton)]) == 0
    assert capsys.readouterr().out == "sdr verify: ok\n"


def test_missing_path_is_named(skeleton, capsys):
    (skeleton / ".github/workflows/ci.yml").unlink()
    assert main(["verify", "--root", str(skeleton)]) == 1
    assert ".github/workflows/ci.yml: required path is missing" in capsys.readouterr().out


def test_leaked_email_is_named_with_file_and_line(skeleton, capsys):
    (skeleton / "tests/fixtures").mkdir()
    (skeleton / "tests/fixtures/leak.txt").write_text("mario" + "@" + "azienda" + ".it\n")
    assert main(["verify", "--root", str(skeleton)]) == 1
    assert "tests/fixtures/leak.txt:1:1: EMAIL " in capsys.readouterr().out


def test_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == "sdr 0.0.1\n"
