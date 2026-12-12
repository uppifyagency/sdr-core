import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.runtime import ClaudeCLI, CodexExec, FailureClass, FakeRuntime, RunResult

# Observed terminal provider error, 2026-12-12, Claude Code 2.1.346.
CLAUDE_LIMIT = "You've hit your 5-hour limit · resets 1:20pm (Europe/Rome)"
# Scheduler reference test_regia.py, with the account upsell omitted.
CODEX_LIMIT = "ERROR: You\u2019ve hit your usage limit. Try again at Dec 8th, 2026 9:15 AM."
TIMEOUT = timedelta(seconds=42)


@pytest.mark.parametrize("adapter", [ClaudeCLI, CodexExec])
def test_explicit_model_required(adapter):
    with pytest.raises(ValueError):
        adapter(" ")


def test_claude_json_error_overrides_success_exit(monkeypatch, tmp_path):
    def capture(argv, **kwargs):
        assert argv[:4] == ["claude", "-p", "--model", "haiku"]
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert argv[argv.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
        assert argv[argv.index("--effort") + 1] == "medium"
        assert "ANTHROPIC_MODEL" not in kwargs["env"]
        assert kwargs["input"] == "test" and kwargs["timeout"] == 42
        data = json.dumps({"is_error": True, "result": CLAUDE_LIMIT})
        return subprocess.CompletedProcess(argv, 0, data, "warning")

    monkeypatch.setenv("ANTHROPIC_MODEL", "ignored")
    monkeypatch.setattr(subprocess, "run", capture)
    runtime = ClaudeCLI("haiku")
    result = runtime.run("test", tmp_path, TIMEOUT, "medium")
    assert result.returncode and result.diagnostics == CLAUDE_LIMIT
    assert runtime.classify_failure(result.diagnostics) == FailureClass.USAGE_LIMIT
    now = datetime(2026, 12, 12, 10, tzinfo=UTC)
    assert runtime.resume_at(result.diagnostics, now) == now.replace(hour=12, minute=20)


def test_codex_isolated_per_call(monkeypatch, tmp_path):
    homes = []

    def capture(argv, **kwargs):
        assert argv[:4] == ["codex", "exec", "--model", "test-model"]
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert "--ignore-user-config" in argv and argv[-1] == "-"
        assert kwargs["input"] == "café" and kwargs["cwd"] == tmp_path
        env = kwargs["env"]
        home = Path(env["HOME"])
        assert home.is_dir() and home != tmp_path
        assert Path(env["CODEX_HOME"]).parent == home
        assert not (home / ".agents").exists()
        assert "MAIL_TOKEN" not in env and env["CODEX_API_KEY"] == "test"
        homes.append(home)
        return subprocess.CompletedProcess(argv, 1, "", CODEX_LIMIT)

    monkeypatch.setattr(subprocess, "run", capture)
    monkeypatch.setenv("MAIL_TOKEN", "private")
    monkeypatch.setenv("CODEX_API_KEY", "test")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    runtime = CodexExec("test-model")
    for _ in range(2):
        result = runtime.run("café", tmp_path, TIMEOUT)
        assert runtime.classify_failure(result.diagnostics) == FailureClass.USAGE_LIMIT
        now = datetime(2026, 12, 7, tzinfo=UTC)
        assert runtime.resume_at(result.diagnostics, now) == now.replace(day=8, hour=9, minute=15)
    assert len(set(homes)) == 2 and not any(home.exists() for home in homes)


def test_reset_dates():
    now = datetime(2026, 12, 8, 23, tzinfo=UTC)
    parse = FakeRuntime().resume_at
    assert parse("try again at 12:05 AM", now) == now.replace(day=9, hour=0, minute=5)
    assert parse(CODEX_LIMIT, now) is None
    assert parse("resets 1pm (Bad/Zone)", now) is None
    assert parse("try again later", now) is None


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ("ERROR: 401 unauthorized", FailureClass.AUTH),
        ("ERROR: TLS handshake failed", FailureClass.NETWORK),
        ("ERROR: sandbox unavailable", FailureClass.CONFIGURATION),
        ("ERROR: invalid UTF-8", FailureClass.INPUT_ENCODING),
        ("ERROR: unknown", FailureClass.OTHER),
    ],
)
def test_ignore_earlier_errors_and_token_counts(error, kind):
    diagnostic = f"{CODEX_LIMIT}\n{error}\ntokens used\n429"
    runtime = FakeRuntime()
    assert runtime.classify_failure(diagnostic) == kind
    assert runtime.resume_at(diagnostic, datetime(2026, 1, 1, tzinfo=UTC)) is None


def test_timeout(monkeypatch, tmp_path):
    def expire(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expire)
    runtime = CodexExec("test-model")
    result = runtime.run("probe", tmp_path, TIMEOUT)
    assert result == RunResult(124, stderr="Runtime timed out")
    assert runtime.classify_failure(result.diagnostics) == FailureClass.TIMEOUT


def test_json_business_block(monkeypatch, tmp_path):
    def capture(argv, **kwargs):
        data = json.dumps({"is_error": False, "result": "BLOCKED: unavailable"})
        return subprocess.CompletedProcess(argv, 0, data, "")

    monkeypatch.setattr(subprocess, "run", capture)
    assert ClaudeCLI("haiku").run("test", tmp_path, TIMEOUT).blocked
