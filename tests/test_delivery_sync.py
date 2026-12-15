from dataclasses import replace

import pytest
from test_delivery_cycle import ready, setup

from sdr_core.adapters.mail.base import Cursor, MailError
from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, CommandRejected
from sdr_core.core.send_policy import SendRejected
from sdr_core.core.sequence import Reserve
from sdr_core.core.store import Store
from sdr_core.delivery import demo, inbox
from sdr_core.delivery.mail import Hold, Receipts

BUYER = "sam@harbor-view.example"


def deliver(service, box, name, **fields):
    box.deliver(
        service.mail.sender,
        "INBOX",
        **{
            "message_id": f"<{name}@harbor-view.example>",
            "sender": (BUYER,),
            "to": (service.mail.sender,),
            "date": demo.NOW,
            "body": f"Note {name}",
        }
        | fields,
    )


def inbox_of(service, box):
    return box._folders[(service.mail.sender, "INBOX")]


def fetches(service, monkeypatch):
    """Record the cursor of every INBOX page the scan asks the sender's mailbox for."""
    seen = []
    original = service.mail.fetch

    def fetch(mailbox, folder, cursor, limit):
        if (mailbox, folder) == (service.mail.sender, "INBOX"):
            seen.append(cursor)
        return original(mailbox, folder, cursor, limit)

    monkeypatch.setattr(service.mail, "fetch", fetch)
    return seen


def direct_reserve(service, attempt="direct"):
    """Reserve through the store alone, the way an HTTP caller would."""
    snap = service.store.read()
    request = Reserve("first", attempt, snap.crm.outbox["first"].content_hash)
    return service.store.execute(
        snap.revision, Command(attempt, "reserve", demo.NOW, encode(request))
    )


def test_interrupted_scan_blocks_a_direct_reserve_inside_the_freshness_window(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    service.sync()
    assert service.store.read().crm.mailbox_synced_at == demo.NOW

    def offline(*args):
        raise MailError("connection lost")

    service.mail.fetch = offline
    with pytest.raises(MailError):
        service.sync()
    with pytest.raises(SendRejected, match="not synced"):
        direct_reserve(service)
    assert service.store.read().crm.outbox["first"].status == "ready"


def test_unreadable_message_does_not_stop_later_ones_and_freshness_waits_for_it(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    deliver(service, box, "broken", date=None)
    deliver(service, box, "three")
    assert service.sync() == 2
    journal = Receipts(tmp_path)
    assert journal.quarantined() == ((service.mail.sender, "INBOX", 1, 2, Hold.INCOMPLETE),)
    assert service.store.read().crm.mailbox_synced_at is None
    with pytest.raises(SendRejected, match="not synced"):
        direct_reserve(service)
    with pytest.raises(CommandRejected, match="quarantine"):
        service.dispatch("first")
    assert not box.sent

    # Still unreadable: the retry keeps it, and a later arrival is ingested all the same.
    deliver(service, box, "four")
    assert service.sync() == 1
    assert len(journal.quarantined()) == 1
    assert service.store.read().crm.mailbox_synced_at is None

    folder = inbox_of(service, box)
    folder.messages[1] = replace(folder.messages[1], date=demo.NOW)
    assert service.sync() == 1
    assert journal.quarantined() == ()
    assert service.store.read().crm.mailbox_synced_at == demo.NOW
    assert len(service.store.read().crm.messages) == 4
    assert service.dispatch("first") == "sent"


def test_a_quarantined_message_that_left_the_folder_is_released(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "broken", message_id="")
    deliver(service, box, "two")
    assert service.sync() == 1
    assert service.store.read().crm.mailbox_synced_at is None
    del inbox_of(service, box).messages[0]
    assert service.sync() == 0
    assert Receipts(tmp_path).quarantined() == ()
    assert service.store.read().crm.mailbox_synced_at == demo.NOW


def test_message_the_crm_refuses_is_quarantined_as_rejected(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    deliver(service, box, "one", body="Same Message-ID, other text")
    deliver(service, box, "two")
    assert service.sync() == 2
    assert [held[3:] for held in Receipts(tmp_path).quarantined()] == [(2, Hold.REJECTED)]


def test_second_run_reads_only_past_the_cursor_and_adds_nothing(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    monkeypatch.setattr(inbox, "PAGE", 2)
    for name in ("one", "two", "three"):
        deliver(service, box, name)
    seen = fetches(service, monkeypatch)
    assert service.sync() == 3
    assert seen == [None, Cursor(1, 2)]
    messages = service.store.read().crm.messages
    del seen[:]
    assert service.sync() == 0
    assert seen == [Cursor(1, 3)]
    assert service.store.read().crm.messages == messages
    deliver(service, box, "four")
    assert service.sync() == 1
    assert seen == [Cursor(1, 3), Cursor(1, 3)]


def test_cursor_moves_only_after_its_page_is_in_the_ledger(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    monkeypatch.setattr(inbox, "PAGE", 2)
    for name in ("one", "two", "three", "four"):
        deliver(service, box, name)
    original = Store.execute

    def execute(self, revision, command):
        if command.command_id.startswith("ingest:") and len(self.read().crm.messages) == 3:
            raise OSError("disk full")
        return original(self, revision, command)

    monkeypatch.setattr(Store, "execute", execute)
    with pytest.raises(OSError):
        service.sync()
    journal = Receipts(tmp_path)
    revision = service.store.read().revision
    assert journal.cursor(service.mail.sender, "INBOX", revision) == Cursor(1, 2)
    assert service.store.read().crm.mailbox_synced_at is None
    monkeypatch.setattr(Store, "execute", original)
    seen = fetches(service, monkeypatch)
    assert service.sync() == 1
    assert seen == [Cursor(1, 2)]
    assert len(service.store.read().crm.messages) == 4


def test_new_uid_validity_rescans_the_folder_without_duplicates(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "broken", date=None)
    deliver(service, box, "two")
    assert service.sync() == 1
    box.reset_uid_validity(service.mail.sender, "INBOX")
    inbox_of(service, box).messages.reverse()
    for uid, message in enumerate(inbox_of(service, box).messages, start=1):
        inbox_of(service, box).messages[uid - 1] = replace(message, uid=uid)
    deliver(service, box, "three")
    seen = fetches(service, monkeypatch)
    assert service.sync() == 1
    assert seen[-1] is None
    journal = Receipts(tmp_path)
    assert journal.quarantined() == ((service.mail.sender, "INBOX", 2, 2, Hold.INCOMPLETE),)
    revision = service.store.read().revision
    assert journal.cursor(service.mail.sender, "INBOX", revision) == Cursor(2, 3)
    assert len(service.store.read().crm.messages) == 2


def test_restored_crm_rescans_instead_of_trusting_a_newer_cursor(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    before = (tmp_path / "state.json").read_bytes()
    deliver(service, box, "one")
    assert service.sync() == 1
    (tmp_path / "state.json").write_bytes(before)
    seen = fetches(service, monkeypatch)
    assert service.sync() == 1
    assert seen == [None]


@pytest.mark.parametrize(
    "change",
    [
        lambda b: replace(b, has_more=True, messages=(), next_cursor=Cursor(1, 0)),
        lambda b: replace(b, next_cursor=Cursor(1, 1)),
        lambda b: replace(b, next_cursor=Cursor(1, 9)),
        lambda b: replace(b, messages=b.messages[::-1]),
        lambda b: replace(b, messages=(b.messages[0], b.messages[0])),
        lambda b: replace(b, folder="Sent"),
    ],
)
def test_page_that_would_skip_or_repeat_messages_is_refused(tmp_path, monkeypatch, change):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    deliver(service, box, "two")
    original = service.mail.fetch

    def fetch(mailbox, folder, cursor, limit):
        batch = original(mailbox, folder, cursor, limit)
        return change(batch) if folder == "INBOX" else batch

    monkeypatch.setattr(service.mail, "fetch", fetch)
    with pytest.raises(ValueError):
        service.sync()
    assert Receipts(tmp_path).cursor(service.mail.sender, "INBOX", 99) is None
    assert service.store.read().crm.mailbox_synced_at is None


def test_cursor_from_another_uid_validity_is_refused(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    service.sync()
    deliver(service, box, "two")
    original = service.mail.fetch

    def fetch(mailbox, folder, cursor, limit):
        batch = original(mailbox, folder, cursor, limit)
        return replace(batch, next_cursor=Cursor(7, batch.next_cursor.after_uid))

    monkeypatch.setattr(service.mail, "fetch", fetch)
    with pytest.raises(ValueError, match="no progress"):
        service.sync()
    assert len(service.store.read().crm.messages) == 1


def test_only_one_sync_runs_at_a_time(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    with (tmp_path / "sync.lock").open("a+b") as other:
        assert _try_lock(other)
        with pytest.raises(CommandRejected, match="already running"):
            service.sync()
        assert not service.store.read().crm.messages
    assert service.sync() == 1
