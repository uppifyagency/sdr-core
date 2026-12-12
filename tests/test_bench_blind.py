import json
import re
import secrets

import pytest

from sdr_core.bench.blind import prepare
from sdr_core.bench.model import Draft


@pytest.mark.parametrize("size", [5, 10])
def test_ballot_has_matched_balanced_pairs_and_no_metadata(tmp_path, size):
    base = {
        f"d{i}.example": Draft(f"Pears {i}", "<script>bad()</script>", 1234567890123456)
        for i in range(size)
    }
    new = {domain: Draft(f"Plums {i}", "A & B", 9876543210987654) for i, domain in enumerate(base)}
    out = tmp_path / "session"
    prepare(base, new, out)
    page = (out / "review.html").read_text(encoding="utf-8")
    key = json.loads((out / "key.json").read_text(encoding="utf-8"))
    assert not re.search(
        r"base|new|key\.json|1234567890123456|9876543210987654|<script>bad", page, re.I
    )
    assert page.count("&lt;script&gt;bad()&lt;/script&gt;") == page.count("A &amp; B") == size
    assert len(key) == size
    assert abs(list(key.values()).count("A") - size / 2) <= 0.5
    pairs = re.findall(r"<fieldset>(.*?)</fieldset>", page, re.S)
    assert len(pairs) == size
    for block in pairs:
        domain = re.search(r"</small>(.*?)</legend>", block)[1]
        cards = re.findall(r'name="(.*?)" value="(.)".*?<h2>(.*?)</h2>', block)
        (pair, _, a), (other, _, b) = cards
        assert pair == other and [card[1] for card in cards] == ["A", "B"]
        assert {a, b} == {base[domain].subject, new[domain].subject}
        assert {"A": a, "B": b}[key[pair]] == new[domain].subject
    with pytest.raises(FileExistsError):
        prepare(base, new, out)
    prepare(base, new, tmp_path / "second")
    assert key.keys().isdisjoint(json.loads((tmp_path / "second/key.json").read_text()))


def test_swapping_sources_and_assignment_leaves_html_byte_identical(tmp_path, monkeypatch):
    left = {"a.example": Draft("Pears", "A basket")}
    right = {"a.example": Draft("Plums", "A bowl")}
    monkeypatch.setattr(secrets, "token_hex", lambda _: "fixed")
    for side, first, second in [("A", left, right), ("B", right, left)]:
        monkeypatch.setattr(secrets.SystemRandom, "choice", lambda self, options, s=side: s)
        prepare(first, second, tmp_path / side)
        assert json.loads((tmp_path / side / "key.json").read_text()) == {"fixed": side}
    assert (tmp_path / "A/review.html").read_bytes() == (tmp_path / "B/review.html").read_bytes()
