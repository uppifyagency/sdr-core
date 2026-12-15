from datetime import timedelta
from pathlib import Path

from .base import Diagnostics, RunResult


class FakeRuntime(Diagnostics):
    model: str | None = None

    def __init__(self, result: RunResult | None = None):
        self.calls: list[tuple[str, Path, timedelta, str | None]] = []
        self.result = result or RunResult(0)

    def run(
        self, prompt: str, workdir: Path, timeout: timedelta, effort: str | None = None
    ) -> RunResult:
        self.calls.append((prompt, workdir, timeout, effort))
        return self.result
