"""Run the published examples with the installed CLI in the documentation job."""

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "bench/README.md"
PAGES = [ROOT / "README.md", BENCH, *sorted((ROOT / "docs").rglob("*.md"))]


def commands(page):
    text = page.read_text(encoding="utf-8")
    blocks = re.findall(r"^```(?:sh|bash|console|shell)\n(.*?)^```$", text, re.M | re.S)
    for block in blocks:
        for line in block.replace("\\\n", " ").splitlines():
            args = shlex.split(line.removeprefix("$ "), comments=True)
            if args:
                assert args[0] == "sdr", f"Expected an sdr command in {page}: {line}"
                yield args


def bench_inputs(directory):
    body = "Which desks move most often?"
    (directory / "body.txt").write_text(body, encoding="utf-8")
    for version in ("base", "new"):
        drafts = {
            f"shop{i}.example": {"subject": f"{version} desks", "body": body, "tokens": 50}
            for i in range(5)
        }
        for run in range(1, 4):
            path = directory / f"{version}{run}.json"
            path.write_text(json.dumps(drafts), encoding="utf-8")


def cli_pages():
    for page in PAGES:
        examples = list(commands(page))
        if page == BENCH or page.name in {"tutorial.md", "operations.md"}:
            assert examples, f"Missing CLI examples in {page}"
        if examples:
            yield pytest.param(page, examples, id=str(page.relative_to(ROOT)))


@pytest.mark.parametrize(("page", "examples"), list(cli_pages()))
def test_cli_examples(page, examples, tmp_path):
    if page == BENCH:
        bench_inputs(tmp_path)
    shutil.copytree(ROOT / "profiles/corvino-labs", tmp_path / "profiles/corvino-labs")
    for args in examples:
        if args[1:3] == ["bench", "m1"]:
            # Stand in for a reviewer downloading a ballot. No preference is measured.
            key = json.loads((tmp_path / "round/key.json").read_text(encoding="utf-8"))
            (tmp_path / "answers.json").write_text(json.dumps(dict.fromkeys(key, "A")))
        print(page.name, shlex.join(args))
        cwd = ROOT if args == ["sdr", "verify"] else tmp_path
        result = subprocess.run(
            args, cwd=cwd, check=True, stdout=subprocess.PIPE, text=True, timeout=30
        )
        if page.name == "tutorial.md" and args[1] == "queue":
            queue = json.loads(result.stdout)
            assert queue["cap"] == 15 and queue["sendableNow"] == 0
            assert not queue["configured"] and not queue["mailboxFresh"]


def test_adapter_examples(tmp_path):
    text = (ROOT / "docs/adapters.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```python\n(.*?)^```$", text, re.M | re.S)
    assert blocks
    for block in blocks:
        subprocess.run([sys.executable, "-c", block], cwd=tmp_path, check=True, timeout=30)
