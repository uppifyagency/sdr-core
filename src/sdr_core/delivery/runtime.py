"""Remote rehearsal only. Never run the model in the CRM or profile directory."""

import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from sdr_core.adapters.runtime.base import Diagnostics, RunResult, invoke

MODEL = "gpt-6.3-astra"
DISABLED = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "multi_agent",
    "view_image",
    "image_generation",
    "sleep_tool",
)


def _answer(result: RunResult) -> RunResult:
    if result.returncode:
        return result
    answers = []
    event = {}
    try:
        for line in result.stdout.splitlines():
            event = json.loads(line)
            if event["type"] in ("thread.started", "turn.started", "turn.completed"):
                continue
            if event["type"] != "item.completed" or event["item"]["type"] != "agent_message":
                raise ValueError
            answers.append(event["item"]["text"])
        if (
            event["type"] != "turn.completed"
            or len(answers) != 1
            or not isinstance(answers[0], str)
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return RunResult(1, stderr="Unexpected model event")
    return RunResult(0, answers[0])


class RehearsalRuntime(Diagnostics):
    model: str | None = MODEL

    def run(
        self, prompt: str, workdir: Path, timeout: timedelta, effort: str | None = None
    ) -> RunResult:
        argv = [
            "codex",
            "exec",
            "--model",
            MODEL,
            "--sandbox",
            "read-only",
            "--ignore-user-config",
            "--ephemeral",
            "--json",
            "-c",
            'web_search="disabled"',
        ]
        for feature in DISABLED:
            argv.extend(("--disable", feature))
        with TemporaryDirectory() as home:
            config = Path(home) / ".codex"
            config.mkdir()
            env = {"HOME": home, "USERPROFILE": home, "CODEX_HOME": str(config)}
            # Only the CLI gets its existing login. Never copy credentials into the workspace.
            login = Path(os.getenv("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
            if not login.is_file():
                return RunResult(1, stderr="Not logged in")
            (config / "auth.json").symlink_to(login.resolve())
            empty = Path(home) / "empty"
            empty.mkdir()
            subprocess.run(
                ["git", "init", "-q"],
                cwd=empty,
                check=True,
                env={**env, "PATH": os.environ["PATH"]},
            )
            return _answer(invoke([*argv, "-"], prompt, empty, timeout, env))
