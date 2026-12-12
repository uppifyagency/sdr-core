import json
from datetime import timedelta
from pathlib import Path

import pytest

from sdr_core.adapters.runtime.base import RunResult
from sdr_core.delivery import runtime


@pytest.mark.parametrize("kind", ["agent_message", "command_execution", "mcp_tool_call"])
def test_isolated_rehearsal(monkeypatch, tmp_path, kind):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("MAIL_PASSWORD", "unrelated")
    (tmp_path / "auth.json").write_text("fictional")

    def capture(argv, prompt, cwd, timeout, env):
        assert cwd != tmp_path and [p.name for p in cwd.iterdir()] == [".git"]
        assert Path(env["CODEX_HOME"]) != tmp_path
        assert "MAIL_PASSWORD" not in env
        assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
        assert "read-only" in argv and "--ignore-user-config" in argv
        assert {"shell_tool", "unified_exec", "apps", "plugins", "multi_agent"} <= set(argv)
        item = {"type": "item.completed", "item": {"type": kind, "text": "draft"}}
        return RunResult(0, json.dumps(item) + '\n{"type":"turn.completed"}')

    monkeypatch.setattr(runtime, "invoke", capture)
    result = runtime.RehearsalRuntime().run("fictional", tmp_path, timedelta(seconds=5))
    assert result.stdout == ("draft" if kind == "agent_message" else "")
    assert result.returncode == int(kind != "agent_message")
