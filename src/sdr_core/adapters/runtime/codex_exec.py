import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .base import Diagnostics, RunResult, invoke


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
            return invoke(argv, prompt, workdir, timeout, env)
