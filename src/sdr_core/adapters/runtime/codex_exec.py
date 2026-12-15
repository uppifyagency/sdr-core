import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .base import Diagnostics, RunResult, Usage, count, invoke


def _parse(result: RunResult) -> RunResult:
    """Final answer, terminal error and token counts from the documented JSONL events.

    The events name neither the model nor the reasoning effort that served the call.
    """
    answer, failure, usage, done = "", None, None, False
    terminal = None
    # Split on the JSONL delimiter only. An answer may hold other Unicode line breaks.
    for line in result.stdout.split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                answer = item["text"]
        elif kind == "turn.completed":
            done = True
            counts = event.get("usage")
            if isinstance(counts, dict):
                usage = Usage(
                    count(counts.get("input_tokens")),
                    count(counts.get("cached_input_tokens")),
                    count(counts.get("output_tokens")),
                )
        elif kind == "turn.failed" and isinstance(event.get("error"), dict):
            terminal = event["error"].get("message")
        elif kind == "error" and isinstance(event.get("message"), str):
            failure = event["message"]
    if isinstance(terminal, str) and terminal.strip():
        failure = terminal
    if not result.returncode and done:
        return RunResult(0, answer, result.stderr, usage)
    # With --json the terminal error is an event. Standard error only carries client logs.
    if isinstance(failure, str) and failure.strip():
        stderr = "ERROR: " + " ".join(failure.split())
    else:
        stderr = result.stderr or "Invalid runtime JSON"
    return RunResult(result.returncode or 1, "", stderr, usage)


class CodexExec(Diagnostics):
    def __init__(self, model: str):
        if not model.strip() or model.startswith("-"):
            raise ValueError("An explicit model is required")
        self.model = model

    def run(
        self, prompt: str, workdir: Path, timeout: timedelta, effort: str | None = None
    ) -> RunResult:
        argv = [
            "codex",
            "exec",
            "--model",
            self.model,
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
        ]
        if effort:
            argv.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        argv.append("-")
        # CODEX_HOME alone still discovers skills under HOME/.agents.
        with TemporaryDirectory() as home:
            config = Path(home) / ".codex"
            config.mkdir()
            env = {"HOME": home, "USERPROFILE": home, "CODEX_HOME": str(config)}
            key = os.getenv("CODEX_API_KEY") or os.getenv("OPENAI_API_KEY")
            if key:
                env["CODEX_API_KEY"] = key
            return _parse(invoke(argv, prompt, workdir, timeout, env))
