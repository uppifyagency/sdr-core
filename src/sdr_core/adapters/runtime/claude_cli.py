import json
import os
from datetime import timedelta
from pathlib import Path

from .base import Diagnostics, RunResult, invoke


class ClaudeCLI(Diagnostics):
    def __init__(self, model: str):
        if not model.strip() or model.startswith("-"):
            raise ValueError("An explicit model is required")
        self.model = model

    def run(
        self, prompt: str, workdir: Path, timeout: timedelta, effort: str | None = None
    ) -> RunResult:
        argv = [
            "claude",
            "-p",
            "--model",
            self.model,
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--tools",
            "",
            "--output-format",
            "json",
        ]
        if effort:
            argv.extend(["--effort", effort])
        # Preserve provider authentication while disabling user settings, tools and MCP.
        env = {
            k: os.environ[k]
            for k in ("HOME", "USERPROFILE", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
            if k in os.environ
        }
        result = invoke(argv, prompt, workdir, timeout, env)
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("is_error"):
            return RunResult(
                result.returncode or 1, result.stdout, str(payload.get("result") or result.stderr)
            )
        if not result.returncode and (
            not isinstance(payload, dict) or payload.get("is_error") is not False
        ):
            return RunResult(1, result.stdout, "Invalid runtime JSON")
        if not result.returncode:
            return RunResult(0, str(payload.get("result", "")), result.stderr)
        return result
