import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.runtime import (
    ClaudeCLI,
    CodexExec,
    FailureClass,
    FakeRuntime,
    RunResult,
    Usage,
)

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
        assert "--ignore-user-config" in argv and "--json" in argv and argv[-1] == "-"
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
    # The same minute, or just after it, is not a day away.
    for late in (timedelta(0), timedelta(seconds=40), timedelta(minutes=4)):
        assert parse("resets 11pm", now + late) == now + late + timedelta(minutes=1)
    assert parse("resets 11pm", now + timedelta(minutes=6)) == now + timedelta(days=1)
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


def claude(monkeypatch, tmp_path, payload, returncode=0):
    def capture(argv, **kwargs):
        return subprocess.CompletedProcess(argv, returncode, json.dumps(payload), "")

    monkeypatch.setattr(subprocess, "run", capture)
    return ClaudeCLI("alias").run("test", tmp_path, TIMEOUT)


def test_claude_usage_counts_cache_inside_input_and_names_the_serving_model(monkeypatch, tmp_path):
    # Field names from the result message of Claude Code 2.1.347 and its cost tracking guide.
    one = {
        "inputTokens": 3,
        "cacheCreationInputTokens": 20,
        "cacheReadInputTokens": 100,
        "outputTokens": 7,
    }
    payload = {"is_error": False, "result": "ok", "modelUsage": {"model-a-1": one}}
    result = claude(monkeypatch, tmp_path, payload)
    assert (result.stdout, result.usage, result.model) == ("ok", Usage(123, 100, 7), "model-a-1")
    assert result.effort is None

    payload["modelUsage"]["helper-1"] = dict(one, outputTokens=1)
    result = claude(monkeypatch, tmp_path, payload)
    assert (result.usage, result.model) == (Usage(246, 200, 8), None)

    flat = {
        "input_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 9,
        "output_tokens": 2,
    }
    failed = claude(monkeypatch, tmp_path, {"is_error": True, "result": "429", "usage": flat})
    assert failed.returncode and failed.usage == Usage(12, 9, 2) and failed.model is None


@pytest.mark.parametrize(
    "payload",
    [
        {"is_error": False, "result": "ok"},
        {"is_error": False, "result": "ok", "modelUsage": {}, "usage": "private"},
        {"is_error": False, "result": "ok", "modelUsage": {"model-a-1": "private"}},
    ],
)
def test_claude_without_usage_reports_none(monkeypatch, tmp_path, payload):
    result = claude(monkeypatch, tmp_path, payload)
    assert (result.returncode, result.usage, result.model) == (0, None, None)


def test_claude_partial_counters_stay_unknown(monkeypatch, tmp_path):
    usage = {"input_tokens": 3, "cache_read_input_tokens": True, "output_tokens": 2}
    result = claude(monkeypatch, tmp_path, {"is_error": False, "result": "", "usage": usage})
    assert result.usage == Usage(None, None, 2)


def codex(monkeypatch, tmp_path, events, returncode=0, stderr=""):
    def capture(argv, **kwargs):
        lines = "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events)
        return subprocess.CompletedProcess(argv, returncode, lines, stderr)

    monkeypatch.setattr(subprocess, "run", capture)
    return CodexExec("alias").run("test", tmp_path, TIMEOUT)


def message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


def test_codex_json_events_give_final_answer_and_usage(monkeypatch, tmp_path):
    # Event shapes from the non-interactive mode guide for codex-cli 0.177.4.
    usage = {
        "input_tokens": 24763,
        "cached_input_tokens": 24448,
        "output_tokens": 122,
        "reasoning_output_tokens": 0,
    }
    events = [
        {"type": "thread.started", "thread_id": "t"},
        "not json",
        {"type": "turn.started"},
        message("draft"),
        {"type": "item.completed", "item": {"type": "command_execution", "text": "ls"}},
        message("BLOCKED: unavailable"),
        {"type": "turn.completed", "usage": usage},
    ]
    result = codex(monkeypatch, tmp_path, events)
    assert result.returncode == 0 and result.blocked
    assert result.usage == Usage(24763, 24448, 122)
    assert result.model is None and result.effort is None

    silent = codex(monkeypatch, tmp_path, [message("ok"), {"type": "turn.completed"}])
    assert (silent.returncode, silent.stdout, silent.usage) == (0, "ok", None)


def test_codex_success_without_a_completed_turn_is_a_failure(monkeypatch, tmp_path):
    result = codex(monkeypatch, tmp_path, [message("BLOCKED: unavailable")])
    assert result == RunResult(1, stderr="Invalid runtime JSON")


def test_codex_failure_is_classified_from_the_event_not_the_client_log(monkeypatch, tmp_path):
    # Observed with an invalid key on codex-cli 0.177.4: the log line is the last of stderr.
    log = "2026-12-15T16:22:59.5Z ERROR codex_api: failed to connect to Responses WebSocket"
    text = "unexpected status 401 Unauthorized: Incorrect API key provided"
    events = [
        {"type": "error", "message": "Reconnecting... 5/5"},
        {"type": "turn.failed", "error": {"message": text}},
    ]
    runtime = CodexExec("alias")
    result = codex(monkeypatch, tmp_path, events, 1, log)
    assert result.stdout == "" and result.stderr == f"ERROR: {text}"
    assert runtime.classify_failure(result.diagnostics) == FailureClass.AUTH

    limit = [{"type": "turn.failed", "error": {"message": CODEX_LIMIT.removeprefix("ERROR: ")}}]
    result = codex(monkeypatch, tmp_path, limit, 1, log)
    assert runtime.classify_failure(result.diagnostics) == FailureClass.USAGE_LIMIT
    now = datetime(2026, 12, 7, tzinfo=UTC)
    assert runtime.resume_at(result.diagnostics, now) == now.replace(day=8, hour=9, minute=15)


def test_codex_answer_keeps_unicode_line_breaks(monkeypatch, tmp_path):
    def capture(argv, **kwargs):
        lines = [message("Working on it"), message("BLOCKED\u2028no approved\x85draft")]
        text = "\n".join(json.dumps(e, ensure_ascii=False) for e in lines)
        return subprocess.CompletedProcess(argv, 0, text + '\n{"type":"turn.completed"}\n', "")

    monkeypatch.setattr(subprocess, "run", capture)
    result = CodexExec("alias").run("test", tmp_path, TIMEOUT)
    assert result.blocked and result.stdout.endswith("draft")


def test_codex_later_event_without_a_message_keeps_the_terminal_error(monkeypatch, tmp_path):
    events = [
        {"type": "turn.failed", "error": {"message": "429 quota"}},
        {"type": "error", "message": "Reconnecting... 1/5"},
        {"type": "error"},
        "[" * 100_000,
    ]
    runtime = CodexExec("alias")
    result = codex(monkeypatch, tmp_path, events, 1, "client log")
    assert result.stderr == "ERROR: 429 quota"
    assert runtime.classify_failure(result.diagnostics) == FailureClass.USAGE_LIMIT
    assert codex(monkeypatch, tmp_path, [{"type": "error"}], 1, "client log").stderr == "client log"


def test_absurd_counter_is_not_a_count(monkeypatch, tmp_path):
    usage = {"input_tokens": 10**16, "cached_input_tokens": 1.5, "output_tokens": 2}
    result = codex(monkeypatch, tmp_path, [{"type": "turn.completed", "usage": usage}])
    assert result.usage == Usage(None, None, 2)
