import subprocess
from pathlib import Path

import pytest

from sdr_core.privacy import main

REPO = Path(__file__).resolve().parents[1]
BAD_EMAIL = "mario" + "@" + "azienda" + ".it"
BAD_HOST = "acme" + ".com"
CALENDLY = "calendly" + ".com/" + "mario-rossi/30min"


def lint(tmp_path, text, name="sample.txt"):
    (tmp_path / name).write_text(text)
    return main([str(tmp_path / name), "--root", str(tmp_path)])


def test_clean_file_passes(tmp_path, capsys):
    assert lint(tmp_path, "Write to the team at sales@corp.example.\n") == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("text", "kind", "column"),
    [
        (f"mail {BAD_EMAIL} now", "EMAIL", 6),
        (f"see https://{BAD_HOST}/pricing", "DOMAIN", 13),
        (f"see www.{BAD_HOST}", "DOMAIN", 5),
        (f"see {BAD_HOST}.", "DOMAIN", 5),
        ("see https://" + "shop.acme" + ".shop/", "DOMAIN", 13),
        (f"book https://{CALENDLY}", "CALENDLY", 14),
    ],
)
def test_each_rule_names_file_line_and_column(tmp_path, capsys, text, kind, column):
    assert lint(tmp_path, f"first line\n{text}\n") == 1
    assert capsys.readouterr().out.startswith(f"sample.txt:2:{column}: {kind} ")


@pytest.mark.parametrize(
    "text",
    [
        "a@corp.example b@mail.corp.test c@x.invalid",
        "https://api.acme.test/v1 www.shop.example https://sub.domain.invalid",
        "http://127.0.0.1:8000 http://localhost:8000",
    ],
)
def test_reserved_names_pass(tmp_path, text):
    assert lint(tmp_path, text) == 0


def test_allowlisted_email_passes(tmp_path):
    (tmp_path / ".privacy-allowlist").write_text(f"# ok\n{BAD_EMAIL}\n")
    assert lint(tmp_path, f"contact {BAD_EMAIL}\n") == 0


def test_calendly_fails_even_when_allowlisted(tmp_path, capsys):
    (tmp_path / ".privacy-allowlist").write_text("calendly" + ".com\n" + CALENDLY + "\n")
    assert lint(tmp_path, f"book {CALENDLY}\n") == 1
    assert "CALENDLY" in capsys.readouterr().out


def test_code_and_file_names_are_not_hostnames(tmp_path):
    text = "os.path.join(a, b)\nsee cli.py and README.md\nlogger.info(x)\nself.items.sort()\n"
    assert lint(tmp_path, text, "sample.py") == 0


def test_binary_files_are_skipped(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\0\1" + BAD_EMAIL.encode())
    assert main([str(tmp_path), "--root", str(tmp_path)]) == 0


@pytest.mark.parametrize("encoding", ["cp1252", "utf-16"])
def test_excel_style_exports_are_linted(tmp_path, capsys, encoding):
    (tmp_path / "leads.csv").write_bytes(f"name,email\nNiccolò,{BAD_EMAIL}\n".encode(encoding))
    assert main([str(tmp_path), "--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out.startswith("leads.csv:2:")


def test_unified_diff_lines_are_linted_like_source(tmp_path, capsys):
    text = "\n".join(["+@pytest.fixture", "+noreply@anthropic.com", "+" + BAD_EMAIL])
    (tmp_path / ".privacy-allowlist").write_text("noreply@anthropic.com\n")
    assert lint(tmp_path, text, "change.diff") == 1
    assert capsys.readouterr().out.splitlines() == [
        f"change.diff:3:2: EMAIL {BAD_EMAIL} — real email address; use a name under "
        ".example, .test or .invalid, or add it to .privacy-allowlist"
    ]


def test_directory_is_walked(tmp_path, capsys):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text(f"ping {BAD_EMAIL}\n")
    assert main([str(tmp_path), "--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out.startswith("docs/notes.md:1:6: EMAIL ")


def test_missing_path_is_a_usage_error(tmp_path):
    assert main([str(tmp_path / "nope.txt")]) == 2


def git(repo, *args):
    ident = ["-c", "user.name=t", "-c", "user.email=t@t.example"]
    return subprocess.run(["git", "-C", str(repo), *ident, *args], check=True, capture_output=True)


def test_commit_messages(tmp_path, capsys):
    git(tmp_path, "init", "-q")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    trailer = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
    (tmp_path / ".privacy-allowlist").write_text("noreply@anthropic.com\n")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", f"feat: good\n\n{trailer}")
    assert main(["--root", str(tmp_path), "--commit-messages", "HEAD~1..HEAD"]) == 0
    git(
        tmp_path,
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        f"feat: bad\n\nCo-Authored-By: M <{BAD_EMAIL}>",
    )
    capsys.readouterr()
    assert main(["--root", str(tmp_path), "--commit-messages", "HEAD~2..HEAD"]) == 1
    sha = git(tmp_path, "rev-parse", "HEAD").stdout.decode()[:12]
    assert capsys.readouterr().out == f"commit {sha}:3:20: EMAIL {BAD_EMAIL} — " + (
        "real email address; use a name under .example, .test or .invalid, "
        "or add it to .privacy-allowlist\n"
    )


def test_repo_is_clean(capsys):
    assert main(["--root", str(REPO)]) == 0, capsys.readouterr().out
