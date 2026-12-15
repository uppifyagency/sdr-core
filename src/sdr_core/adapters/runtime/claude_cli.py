import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from .base import Diagnostics, RunResult, Usage, count, invoke


def _total(rows: list[dict], *keys: str) -> int | None:
    values = [count(row.get(key)) for row in rows for key in keys]
    return None if None in values else sum(values)


def _spent(payload: dict) -> tuple[Usage | None, str | None]:
    """Whole-call tokens. Claude reports cache reads and writes outside its input count."""
    models = payload.get("modelUsage")
    if isinstance(models, dict) and models and all(isinstance(m, dict) for m in models.values()):
        rows = list(models.values())
        keys = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")
        # With helper models in the breakdown, no single model served the call.
        model = next(iter(models)) if len(models) == 1 else None
    elif isinstance(payload.get("usage"), dict):
        rows = [payload["usage"]]
        keys = (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
        model = None
    else:
        return None, None
    return Usage(_total(rows, *keys[:3]), _total(rows, keys[2]), _total(rows, keys[3])), model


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
        usage, model = _spent(payload) if isinstance(payload, dict) else (None, None)
        if isinstance(payload, dict) and payload.get("is_error"):
            diagnostics = str(payload.get("result") or result.stderr)
            return RunResult(result.returncode or 1, result.stdout, diagnostics, usage, model)
        if not result.returncode and (
            not isinstance(payload, dict) or payload.get("is_error") is not False
        ):
            return RunResult(1, result.stdout, "Invalid runtime JSON", usage, model)
        if not result.returncode:
            return RunResult(0, str(payload.get("result", "")), result.stderr, usage, model)
        return replace(result, usage=usage, model=model)
