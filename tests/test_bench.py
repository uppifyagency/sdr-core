import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from sdr_core.cli import main
from sdr_core.privacy import scan


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_bench_m1(tmp_path, capsys):
    key = {str(i): "AB"[i % 2] for i in range(10)}
    votes = {**key, "0": "B", "1": "A"}
    args = ["bench", "m1", write(tmp_path / "key", key), write(tmp_path / "votes", votes)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "m1": "80.00%",
        "pairs": 10,
        "new_choices": 8,
        "wilson_95": ["49.02%", "94.33%"],
        "verdict": "inconclusive",
    }
    for bad in [{**votes, "0": "C"}, {**votes, "extra": "A"}, {"0": "A"}]:
        write(tmp_path / "votes", bad)
        assert main(args) == 2
    four = {str(i): "A" for i in range(4)}
    for path in args[2:]:
        write(Path(path), four)
    assert main(args) == 2
    output = capsys.readouterr()
    assert "at least 5" in output.err and not output.out


def test_run_comparison(tmp_path, capsys):
    def run(i, tokens, body):
        return write(
            tmp_path / str(i),
            {
                "a.example": {"subject": "room plans", "body": body, "tokens": tokens},
                "b.example": {"subject": "room plans", "body": "When?", "tokens": 100},
            },
        )

    base = [run(i, t, "Hi!!") for i, t in enumerate([500, 200, 300])]
    new = [run(i, t, "When?") for i, t in enumerate([40, 90, 100], 3)]

    def compare(files):
        assert main(["bench", "measure", "--base", *base, "--new", *files]) == 0
        return json.loads(capsys.readouterr().out)

    result = compare(new)
    assert result["m2"]["base"]["median"] == 1
    assert result["m2"]["new_vs_base"] == result["m3"]["new_vs_base"] == "lower"
    assert result["m3"]["base"] == {"min": 150, "max": 300, "median": 200}
    assert compare(new[:2])["m3"]["new_vs_base"] == "inconclusive"
    assert compare([*new[:2], run(5, 200, "When?")])["m3"]["new_vs_base"] == "inconclusive"


@pytest.mark.parametrize("tokens", [None, False, -1, 0, 1.5])
def test_bad_runs(tmp_path, tokens):
    draft = {"subject": "room plans", "body": "When?", "tokens": 100}
    base = write(tmp_path / "a", {"a.example": draft})
    new = write(tmp_path / "b", {"a.example": {**draft, "tokens": tokens}})
    args = ["bench", "measure", "--base", base, "--new", new]
    assert main(args) == 2
    write(Path(new), {"b.example": draft})
    assert main(args) == 2
    Path(new).write_text('{"a":1,"a":2}')
    assert main(args) == 2


def test_corpus():
    root = Path(__file__).resolve().parents[1]
    files = list((root / "bench/corpus").glob("*.json"))
    assert len(files) >= 5 and not scan(root, files)
    for path in files:
        site = json.loads(path.read_text(encoding="utf-8"))
        assert site["domain"] == path.stem + ".example"
        assert site["pages"]
        for page in site["pages"]:
            assert urlsplit(page["url"]).hostname == site["domain"] and page["text"].strip()
