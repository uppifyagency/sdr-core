import base64
import hashlib
import hmac
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from drive import Crm

from sdr_core.adapters.site_intake import SiteConfig, decode, intake
from sdr_core.core.commands import rebuild
from sdr_core.core.model import CommandIdReused, CommandRejected
from sdr_core.core.store import RevisionConflict, Store
from sdr_core.core.suppression import is_suppressed

PAGE = "https://studio.example/contact"
CONFIG = SiteConfig(b"x" * 32, frozenset({PAGE}), frozenset({"quote"}), frozenset({"en"}))
FORM = {
    "version": 1,
    "id": "09deca92-1827-40e3-b227-9a7cae780be3",
    "page": PAGE,
    "form": "quote",
    "language": "en",
    "consent": True,
    "name": "  Sky Pine  ",
    "email": "SKY@Studio.example",
    "request": "Can you estimate the cost?",
}


def sign(block):
    return hmac.new(CONFIG.secret, block.encode(), hashlib.sha256).hexdigest()


def signed(**changes):
    block = base64.b64encode(json.dumps(FORM | changes).encode()).decode()
    return block, sign(block)


def clear(state, address):
    return None


def test_persistent_replay_and_rebuild(tmp_path):
    store = Store(tmp_path)
    assert decode(CONFIG, *signed()).request == FORM["request"]
    first = intake(store, CONFIG, *signed(), is_suppressed=clear)
    assert not first.replayed
    before = store.read()
    again = intake(Store(tmp_path), CONFIG, *signed(), is_suppressed=clear)
    assert again.replayed and first.result == again.result
    assert store.read() == before and before.revision == 1
    assert rebuild(before.ledger.values()) == before.crm
    (prospect,) = before.crm.prospects.values()
    assert prospect.name == "Sky Pine"
    assert prospect.contacts[0].email == "sky@studio.example"
    assert not before.crm.outbox and not before.crm.messages
    assert FORM["request"] not in store.path.read_text(encoding="utf-8")


def test_conflicting_replay_and_existing_contact(tmp_path):
    store = Store(tmp_path)
    intake(store, CONFIG, *signed(), is_suppressed=clear)
    before = store.read()
    for changes in ({"request": "Changed"}, {"email": "other@studio.example"}):
        with pytest.raises(CommandIdReused):
            intake(store, CONFIG, *signed(**changes), is_suppressed=clear)
    with pytest.raises(CommandRejected):
        intake(
            store, CONFIG, *signed(id=str(uuid4()), email="sky@studio.example"), is_suppressed=clear
        )
    assert store.read() == before


@pytest.mark.parametrize("existing", [False, True])
def test_suppression_precedes_even_exact_replay(tmp_path, existing):
    store = Store(tmp_path)
    if existing:
        intake(store, CONFIG, *signed(), is_suppressed=clear)
    before = store.read()

    def lookup(state, address):
        assert state == before.crm and address == "sky@studio.example"
        return "opt_out"

    with pytest.raises(CommandRejected, match="suppressed"):
        intake(store, CONFIG, *signed(), is_suppressed=lookup)
    assert store.read() == before


def test_stale_check_cannot_authorize_a_write(tmp_path):
    store = Store(tmp_path)

    def concurrent_write(state, address):
        other = signed(id=str(uuid4()), email="second@studio.example")
        intake(store, CONFIG, *other, is_suppressed=clear)

    with pytest.raises(RevisionConflict):
        intake(store, CONFIG, *signed(), is_suppressed=concurrent_write)
    assert store.read().revision == 1


def test_bad_signature_or_tampered_content(tmp_path):
    store = Store(tmp_path)
    block, signature = signed()
    for bad in ("", "0" * 64, "é" * 64, None, signed(name="Another")[1]):
        with pytest.raises(ValueError, match="invalid site submission"):
            intake(store, CONFIG, block, bad, is_suppressed=clear)
    with pytest.raises(ValueError):
        decode(replace(CONFIG, secret=b"y" * 32), block, signature)
    assert not store.path.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"version": 2},
        {"consent": 1},
        {"consent": False},
        {"id": "invalid"},
        {"page": PAGE + "?x"},
        {"page": "https://other.example/contact"},
        {"form": "unknown"},
        {"language": []},
        {"secret": "extra"},
        {"name": " X "},
        {"name": "A\nB"},
        {"email": "no-address"},
        {"email": "a@b..test"},
        {"email": "a@b.test\r\n"},
        {"request": None},
        {"request": " "},
        {"request": "x" * 3001},
        {"request": "\ud800"},
    ],
)
def test_invalid_signed_fields(tmp_path, changes):
    store = Store(tmp_path)
    with pytest.raises(ValueError, match="invalid site submission"):
        intake(store, CONFIG, *signed(**changes), is_suppressed=clear)
    assert not store.path.exists()


def test_pasted_text_and_long_accented_requests_are_accepted():
    text = "First\r\nline\tand\u00a0space \u200bhere \U0001f469\u200d\U0001f4bb"
    sent = decode(CONFIG, *signed(request=text, name="Sky\u00a0Pine"))
    assert sent.request == "First\nline and space here \U0001f469\U0001f4bb"
    assert sent.name == "Sky Pine"
    for letter in ("\u00e8", "\U0001f600"):
        block, signature = signed(request=letter * 3000, name=letter * 150)
        assert len(block) > 20_000
        assert decode(CONFIG, block, signature).request == letter * 3000


def test_invalid_wire_format():
    duplicate = '{"version": 1,' + json.dumps(FORM)[1:]
    for raw in (b"{}", b"[]", b"{", b"\xff", duplicate.encode(), b"[" * 4000):
        block = base64.b64encode(raw).decode()
        with pytest.raises(ValueError):
            decode(CONFIG, block, sign(block))
    for block in ("!", "a" * 60001, signed()[0] + "\n", signed()[0] + "="):
        with pytest.raises(ValueError):
            decode(CONFIG, block, sign(block))


def test_six_site_languages_are_configuration(tmp_path):
    languages = ("it", "en", "de", "es", "nl", "fr")
    config = replace(CONFIG, languages=frozenset(languages))
    for index, language in enumerate(languages):
        block, signature = signed(
            id=f"09deca92-1827-40e3-b227-9a7cae780b{index:02d}",
            language=language,
            email=f"sky{index}@studio.example",
        )
        assert decode(config, block, signature).language == language
        intake(Store(tmp_path), config, block, signature, is_suppressed=clear)
    assert len(Store(tmp_path).read().crm.prospects) == 6
    with pytest.raises(ValueError, match="invalid site submission"):
        decode(config, *signed(language="pt"))


def test_external_config():
    assert CONFIG.secret.decode() not in repr(CONFIG)
    with pytest.raises(ValueError):
        replace(CONFIG, secret=b"")
    with pytest.raises(ValueError):
        replace(CONFIG, pages=frozenset({"http://studio.example"}))
    with pytest.raises(ValueError):
        replace(CONFIG, forms="quote")


@pytest.mark.parametrize("existing", [False, True])
def test_real_suppression_blocks_signed_submission_and_replay(tmp_path, existing):
    store = Store(tmp_path)
    if existing:
        intake(store, CONFIG, *signed(), is_suppressed=is_suppressed)
    crm = Crm()
    crm.ingest("erase", "Delete my data.", sender=FORM["email"])
    (entry,) = crm.ledger.values()
    store.execute(store.read().revision, entry.command)
    before = store.read()
    for fields in ({}, {"id": str(uuid4()), "email": "sky+web@studio.example"}):
        with pytest.raises(CommandRejected, match="suppressed"):
            intake(store, CONFIG, *signed(**fields), is_suppressed=is_suppressed)
        with pytest.raises(CommandRejected, match="suppressed"):
            intake(store, CONFIG, *signed(**fields), is_suppressed=clear)
        assert store.read() == before
    other = signed(id=str(uuid4()), email="team@studio.example")
    assert not intake(store, CONFIG, *other, is_suppressed=is_suppressed).replayed
    after = store.read()
    assert after.crm == rebuild(after.ledger.values())
    assert after.crm.erasure_tasks == before.crm.erasure_tasks


def test_opt_out_during_site_replay_invalidates_the_suppression_check(tmp_path):
    store = Store(tmp_path)
    intake(store, CONFIG, *signed(), is_suppressed=is_suppressed)
    crm = Crm()
    crm.ingest("stop", "Unsubscribe", sender=FORM["email"])
    (entry,) = crm.ledger.values()

    def concurrent_opt_out(state, address):
        reason = is_suppressed(state, address)
        Store(tmp_path).execute(1, entry.command)
        return reason

    with pytest.raises(RevisionConflict):
        intake(store, CONFIG, *signed(), is_suppressed=concurrent_opt_out)
    with pytest.raises(CommandRejected, match="suppressed"):
        intake(store, CONFIG, *signed(), is_suppressed=is_suppressed)
    snapshot = store.read()
    assert snapshot.revision == 2
    assert snapshot.crm == rebuild(snapshot.ledger.values())
