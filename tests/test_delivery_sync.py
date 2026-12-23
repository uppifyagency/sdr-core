import json
import shutil
from dataclasses import replace
from datetime import timedelta

import pytest
from test_delivery_cycle import ready, setup
from test_sequence import EXAMPLE, RULES

from sdr_core.adapters.mail.base import Cursor, MailboxId, MailError
from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.cli import main
from sdr_core.core import activity
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, CommandRejected
from sdr_core.core.inbound import SET_ASIDE, UNVERIFIED, IngestMessage
from sdr_core.core.model import EmailAddress
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.report import report, report_text
from sdr_core.core.send_policy import SendRejected
from sdr_core.core.sequence import Reserve
from sdr_core.core.store import Store
from sdr_core.delivery import demo, inbox
from sdr_core.delivery.mail import Hold, Receipts, copy_id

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


def at(service, box, uid):
    return Cursor(inbox_of(service, box).uid_validity, uid)


def held(tmp_path):
    return [(folder, uid, reason) for _, folder, _, uid, reason in Receipts(tmp_path).quarantined()]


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
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]
    assert service.store.read().crm.mailbox_synced_at is None
    with pytest.raises(SendRejected, match="not synced"):
        direct_reserve(service)
    with pytest.raises(CommandRejected, match="quarantine"):
        service.dispatch("first")
    assert not box.sent

    # Still unreadable: the retry keeps it, and a later arrival is ingested all the same.
    deliver(service, box, "four")
    assert service.sync() == 1
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]
    assert service.store.read().crm.mailbox_synced_at is None

    folder = inbox_of(service, box)
    folder.messages[1] = replace(folder.messages[1], date=demo.NOW)
    assert service.sync() == 1
    assert held(tmp_path) == []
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
    assert held(tmp_path) == [("INBOX", 2, Hold.REJECTED)]


def test_second_run_reads_only_past_the_cursor_and_adds_nothing(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    monkeypatch.setattr(inbox, "PAGE", 2)
    for name in ("one", "two", "three"):
        deliver(service, box, name)
    seen = fetches(service, monkeypatch)
    assert service.sync() == 3
    assert seen == [None, at(service, box, 2)]
    messages = service.store.read().crm.messages
    del seen[:]
    assert service.sync() == 0
    assert seen == [at(service, box, 3)]
    assert service.store.read().crm.messages == messages
    deliver(service, box, "four")
    assert service.sync() == 1
    assert seen == [at(service, box, 3)] * 2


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
    assert Receipts(tmp_path).cursor(service.mail.sender, "INBOX") == at(service, box, 2)
    assert service.store.read().crm.mailbox_synced_at is None
    monkeypatch.setattr(Store, "execute", original)
    seen = fetches(service, monkeypatch)
    assert service.sync() == 1
    assert seen == [at(service, box, 2)]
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
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]
    assert Receipts(tmp_path).cursor(service.mail.sender, "INBOX") == at(service, box, 3)
    assert len(service.store.read().crm.messages) == 2


def test_restored_crm_rereads_mail_even_when_the_scan_itself_moves_the_revision(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    service.sync()
    backup = (tmp_path / "state.json").read_bytes()
    deliver(service, box, "stop", sender=("pat@glass-bay.example",), body="Unsubscribe")
    assert service.sync() == 1
    with pytest.raises(CommandRejected):
        service.dispatch("first")
    for n in range(3):
        box.deliver(
            service.mail.sender,
            "Sent",
            message_id=f"<manual{n}@harbor-view.example>",
            sender=(service.mail.sender,),
            to=(BUYER,),
            date=demo.NOW,
            body="By hand",
        )
    (tmp_path / "state.json").write_bytes(backup)
    # The Sent copies raise the revision past the old INBOX cursor before INBOX is read.
    assert service.sync() == 4
    assert copy_id("<stop@harbor-view.example>") in service.store.read().crm.messages
    with pytest.raises(CommandRejected):
        service.dispatch("first")
    assert not box.sent


def test_new_mailbox_instance_on_the_same_directory_is_read_from_the_start(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "one")
    assert service.sync() == 1
    service, box = setup(tmp_path)
    deliver(service, box, "two")
    assert service.sync() == 1
    assert len(service.store.read().crm.messages) == 2


def test_holds_of_a_folder_that_is_no_longer_scanned_do_not_block_freshness(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    gone = MailboxId("old-desk@harbor-view.example")
    Receipts(tmp_path).advance(gone, "INBOX", Cursor(1, 1), {}, [(1, Hold.INCOMPLETE)])
    assert service.sync() == 0
    assert held(tmp_path) == []
    assert Receipts(tmp_path).cursor(gone, "INBOX") is None
    assert service.store.read().crm.mailbox_synced_at == demo.NOW


def test_reply_with_an_unusable_message_id_is_saved_and_not_quarantined(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    assert service.dispatch("first") == "sent"
    deliver(
        service,
        box,
        "odd",
        message_id="<no-at-sign>",
        sender=(box.sent[0].to,),
        in_reply_to=box.sent[0].message_id,
    )
    # The reply and the Sent copy of the step it answers.
    assert service.sync() == 2
    assert copy_id("<no-at-sign>") in service.store.read().crm.messages
    assert held(tmp_path) == []
    assert service.store.read().crm.mailbox_synced_at == demo.NOW
    assert service.sync() == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda b: replace(
            b, has_more=True, messages=(), next_cursor=replace(b.next_cursor, after_uid=0)
        ),
        lambda b: replace(b, next_cursor=replace(b.next_cursor, after_uid=1)),
        lambda b: replace(b, next_cursor=replace(b.next_cursor, after_uid=9)),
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
    assert Receipts(tmp_path).cursor(service.mail.sender, "INBOX") is None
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
        return replace(batch, next_cursor=Cursor(0, batch.next_cursor.after_uid))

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


@pytest.mark.parametrize("body", [" ", "Our n\ufffdw hall"])
def test_a_complete_message_without_readable_text_waits_for_a_person(tmp_path, body):
    """An empty or damaged text never gets better, so a hold would stop every send for good."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "empty", body=body)
    assert service.sync() == 1
    crm = service.store.read().crm
    (item,) = crm.classifications.values()
    assert item.category == "needs_review" and not crm.suppressions
    assert not held(tmp_path) and crm.mailbox_synced_at == demo.NOW


def test_unverified_text_waits_for_a_person_and_does_not_stop_the_scan(tmp_path):
    """A cut or unverifiable text reads the same every time. Held, it would stop every send."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "preview", sender=("pat@glass-bay.example",), body="Unsubscribe")
    deliver(service, box, "other")
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], body_truncated=True)
    assert service.sync() == 2
    crm = service.store.read().crm
    assert not held(tmp_path) and crm.mailbox_synced_at == demo.NOW
    key = copy_id("<preview@harbor-view.example>")
    item = crm.classifications[key]
    assert item.category == "needs_review" and item.evidence == UNVERIFIED
    # A piece of text proves no stop: nothing is suppressed, and nothing of it is kept.
    stored = service.store.read().ledger[f"ingest:{key}"].command.payload
    assert not crm.suppressions and stored["body"] == "" and stored["bodyUnverified"]
    # The review stops this prospect's draft only.
    assert service.store.read().crm.outbox["first"].status == "stopped"
    with pytest.raises(CommandRejected, match="ready draft"):
        service.dispatch("first")
    assert not box.sent

    # A whole rescan that now reads the full text keeps the first reading.
    Receipts(tmp_path).restart(service.mail.sender, "INBOX")
    messages[0] = replace(messages[0], body_truncated=False)
    assert service.sync() == 0
    assert not held(tmp_path)
    assert service.store.read().crm.classifications[key].evidence == UNVERIFIED


@pytest.mark.parametrize("cut_first", [True, False])
def test_a_conflicting_copy_of_an_unverified_message_stays_held(tmp_path, cut_first):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "same", sender=("pat@glass-bay.example",))
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], body_truncated=cut_first)
    assert service.sync() == 1
    # Another message under the same Message-ID, from someone else, whole or cut.
    Receipts(tmp_path).restart(service.mail.sender, "INBOX")
    messages[0] = replace(
        messages[0], sender=(BUYER,), body="Unsubscribe me", body_truncated=not cut_first
    )
    assert service.sync() == 0
    assert held(tmp_path) == [("INBOX", 1, Hold.REJECTED)]
    crm = service.store.read().crm
    assert not crm.suppressions and crm.mailbox_synced_at is None


def test_an_unverified_bounce_stays_held_and_blocks_the_send(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    status = (("pat@glass-bay.example", "5.1.1"),)
    deliver(service, box, "dsn", sender=("mailer-daemon@mx.example",))
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], delivery_status=status, body_truncated=True)
    assert service.sync() == 0
    assert held(tmp_path) == [("INBOX", 1, Hold.INCOMPLETE)]
    with pytest.raises(CommandRejected, match="quarantine"):
        service.dispatch("first")
    assert not box.sent
    # The whole report, read again, stops the bounced address.
    messages[0] = replace(messages[0], body_truncated=False)
    assert service.sync() == 1 and not held(tmp_path)
    crm = service.store.read().crm
    assert "pat@glass-bay.example" in crm.suppressions


def test_an_unverified_message_carries_no_body():
    with pytest.raises(ValueError, match="no body"):
        IngestMessage(
            id=copy_id("<x@harbor-view.example>"),
            direction="inbound",
            sender=BUYER,
            to=(),
            subject="Hi",
            at=demo.NOW,
            body="Stop",
            body_unverified=True,
        )


def test_interrupted_retry_rotates_after_new_pages_and_across_restarts(tmp_path, monkeypatch):
    ready(tmp_path)
    service, box = setup(tmp_path)
    for name in ("broken", "recoverable"):
        deliver(service, box, name, date=None)
    assert service.sync() == 0
    messages = inbox_of(service, box).messages
    messages[1] = replace(messages[1], date=demo.NOW)
    deliver(service, box, "new", body="Unsubscribe")
    original = service.mail.fetch

    def fetch(mailbox, folder, cursor, limit):
        if folder == "INBOX" and cursor == at(service, box, 0) and limit == 1:
            raise MailError("interrupted retry")
        return original(mailbox, folder, cursor, limit)

    monkeypatch.setattr(service.mail, "fetch", fetch)
    for expected in (1, 2):
        with pytest.raises(MailError):
            service.sync()
        crm = service.store.read().crm
        assert crm.suppressions and len(crm.messages) == expected
        assert crm.mailbox_synced_at is None
    assert held(tmp_path) == [("INBOX", 1, Hold.INCOMPLETE)]


@pytest.mark.parametrize("change", ["recipient", "status", "missing"])
def test_delivery_report_replay_preserves_evidence_and_holds_conflicts(tmp_path, change):
    from sdr_core.adapters.mail.imap_readonly import parse_message

    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "placeholder")
    messages = inbox_of(service, box).messages
    raw = (
        "From: notices@example.test\r\n"
        "Message-ID: <notice@example.test>\r\n"
        "Date: Tue, 1 Dec 2026 10:00:00 +0100\r\n"
        "Content-Type: multipart/report; report-type=delivery-status; boundary=x\r\n\r\n"
        "--x\r\nContent-Type: text/plain\r\n\r\nDelivery notice\r\n"
        "--x\r\nContent-Type: message/delivery-status\r\n\r\n"
        "Reporting-MTA: dns; example.test\r\n\r\n"
        f"Final-Recipient: rfc822; {BUYER}\r\nStatus: 5.1.1\r\n\r\n"
        "Final-Recipient: rfc822; later@example.test\r\nStatus: 4.2.0\r\n"
        "--x\r\nContent-Type: message/rfc822\r\n\r\nSubject: old\r\n\r\nUnsubscribe\r\n--x--\r\n"
    ).encode()
    report = parse_message(1, raw, len(raw), 1000)
    assert report.body == "Delivery notice"
    assert report.delivery_status == ((BUYER, "5.1.1"), ("later@example.test", "4.2.0"))
    messages[:] = [report, replace(report, uid=2)]
    assert service.sync() == 1
    crm = service.store.read().crm
    key = copy_id(report.message_id)
    assert crm.classifications[key].category == "hard_bounce"
    assert crm.classifications[key].subjects == (BUYER,)
    assert crm.suppressions and not held(tmp_path)
    evidence = {
        "recipient": (("other@example.test", "5.1.1"),),
        "status": ((BUYER, "4.2.0"),),
        "missing": (),
    }[change]
    messages.append(replace(report, uid=3, delivery_status=evidence))
    assert service.sync() == 0
    after = service.store.read().crm
    assert after.classifications == crm.classifications and after.suppressions == crm.suppressions
    assert held(tmp_path) == [("INBOX", 3, Hold.REJECTED)]
    assert after.mailbox_synced_at is None


def test_restore_to_just_before_retry_rereads_repaired_opt_out(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "stop", date=None, body="Unsubscribe")
    assert service.sync() == 0
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], date=demo.NOW)
    path = tmp_path / "state.json"
    backup = path.read_bytes()
    assert service.sync() == 1
    assert not held(tmp_path)
    path.write_bytes(backup)
    assert service.sync() == 1
    assert service.store.read().crm.suppressions


PAT = "pat@glass-bay.example"


def add_prospect(service, name, email, **fields):
    snap = service.store.read()
    payload = {"name": name, "contacts": [{"email": email}]} | fields
    result = service.store.execute(
        snap.revision,
        Command("add-" + name.lower().replace(" ", "-"), "add_prospect", demo.NOW, payload),
    )
    return result.result["prospectId"]


def later(service, minutes):
    service.clock = lambda: demo.NOW + timedelta(minutes=minutes)


def test_a_stop_in_a_message_set_aside_is_never_bypassed(tmp_path):
    """After an hour the scan goes on without the message, and nothing reaches its sender."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None, body="Stop emailing us.")
    assert service.sync() == 1
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]

    # Within the hour it waits in quarantine like before, and every send waits with it.
    later(service, 59)
    assert service.sync() == 0
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]
    with pytest.raises(CommandRejected, match="quarantine"):
        service.dispatch("first")

    # Past the hour, with the other message read again, it enters with its sender only.
    later(service, 61)
    assert service.sync() == 1
    snap = service.store.read()
    assert not held(tmp_path) and snap.crm.mailbox_synced_at == demo.NOW + timedelta(minutes=61)
    (key,) = [k for k, c in snap.crm.classifications.items() if c.evidence == SET_ASIDE]
    message = snap.crm.messages[key]
    assert (message.sender, message.subject, message.to, message.thread_id) == (PAT, "", (), None)
    assert snap.ledger[f"ingest:{key}"].command.payload["body"] == ""
    # Nothing confirms the stop, and nothing goes to the sender or the company either.
    assert not snap.crm.suppressions
    assert snap.crm.outbox["first"].status == "stopped"
    with pytest.raises(CommandRejected, match="ready draft"):
        service.dispatch("first")
    owners = activity.index(snap.crm, RULES)
    pid = snap.crm.outbox["first"].prospect_id
    assert pid in owners.waiting
    # A held prospect gets nothing, not even an answer at another address.
    for address in (PAT, "pat+news@glass-bay.example", "lee@glass-bay.example", BUYER):
        with pytest.raises(CommandRejected, match="set aside"):
            activity.check_recipient(snap.crm, owners, pid, EmailAddress(address))
    elsewhere = add_prospect(service, "Harbor View", BUYER)
    owners = activity.index(service.store.read().crm, RULES)
    activity.check_recipient(service.store.read().crm, owners, elsewhere, EmailAddress(BUYER))
    snap = service.store.read()
    assert not box.sent
    data = report(snap.crm, RULES.profile, service.clock())
    assert data["setAside"] == 1
    assert "Mail set aside unread: 1." in report_text(data, fresh=True)

    # Only a person closes it: the model can neither dismiss nor confirm it.
    for kind, payload in (
        ("resolve_non_commercial", {"messageId": key, "evidence": "Looks unrelated."}),
        ("confirm_reply", {"messageId": key, "evidence": "Looks like a reply."}),
    ):
        with pytest.raises(CommandRejected):
            service.store.execute(snap.revision, Command(kind, kind, demo.NOW, payload))
    forged = {"messageId": key, "evidence": "Read."}
    with pytest.raises(CommandRejected, match="administrator"):
        Command.parse_untrusted(
            {
                "commandId": "c",
                "type": "close_set_aside",
                "at": demo.NOW.isoformat(),
                "payload": forged,
            }
        )
    # Read in the mailbox, the stop is recorded first.
    payload = {"address": PAT, "reason": "opt_out", "evidence": "Read: stop."}
    service.store.execute(snap.revision, Command("stop", "suppress_recipient", demo.NOW, payload))
    with pytest.raises(CommandRejected):
        service.close_set_aside(key, " ")
    service.close_set_aside(key, "Read in the mailbox: a stop, recorded.")
    crm = service.store.read().crm
    owners = activity.index(crm, RULES)
    assert not owners.set_aside
    with pytest.raises(CommandRejected, match="suppressed"):
        activity.check_recipient(crm, owners, pid, EmailAddress(PAT))
    activity.check_recipient(crm, owners, pid, EmailAddress("lee@glass-bay.example"))
    assert "setAside" not in report(crm, RULES.profile, service.clock())


def test_a_message_set_aside_from_a_shared_provider_holds_only_its_mailbox(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    later(service, 61)
    service.sync()
    shared = tmp_path / "shared-profile"
    shutil.copytree(EXAMPLE, shared)
    toml = shared / "profile.toml"
    toml.write_text(
        toml.read_text().replace("[caps]\n", '[caps]\nshared_domains = ["glass-bay.example"]\n')
    )
    rules = OperationsProfile.load(shared)
    assert rules.profile.caps.shared_domains == ("glass-bay.example",)
    lee = add_prospect(service, "Lee", "lee@glass-bay.example")
    crm = service.store.read().crm
    owners = activity.index(crm, rules)
    pid = crm.outbox["first"].prospect_id
    with pytest.raises(CommandRejected, match="set aside"):
        activity.check_recipient(crm, owners, pid, EmailAddress(PAT))
    assert lee not in owners.waiting
    activity.check_recipient(crm, owners, lee, EmailAddress("lee@glass-bay.example"))


def test_without_proof_that_the_reader_works_an_incomplete_message_stays_held(tmp_path):
    """When every message comes back incomplete, the reader is at fault, not the message."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    later(service, 180)
    assert service.sync() == 0
    assert held(tmp_path) == [("INBOX", 1, Hold.INCOMPLETE)]
    assert service.store.read().crm.mailbox_synced_at is None


def test_a_whole_reading_in_another_mailbox_proves_nothing(tmp_path):
    """Each mailbox has its own reader: a healthy one says nothing about the other."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    shared = MailboxId("info@corvino-labs.example")
    box.deliver(shared, "INBOX", message_id="<stop@glass-bay.example>", sender=(PAT,))
    box.deliver(shared, "INBOX", message_id="<two@glass-bay.example>", sender=(PAT,))
    deliver(service, box, "other")
    service.sync()
    later(service, 61)
    deliver(service, box, "later")
    service.sync()
    assert len(Receipts(tmp_path).quarantined()) == 2
    crm = service.store.read().crm
    assert crm.mailbox_synced_at is None
    assert not any(c.evidence == SET_ASIDE for c in crm.classifications.values())


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"sender": (PAT, BUYER)}, id="two-senders"),
        pytest.param({"sender": ()}, id="no-sender"),
        pytest.param({"sender": ("not an address",)}, id="unreadable-sender"),
        pytest.param({"sender": ("mailer-daemon@mx.example",)}, id="bounce-sender"),
        pytest.param({"subject": "Undeliverable: proposal"}, id="bounce-subject"),
        pytest.param({"delivery_status": ((PAT, "5.1.1"),)}, id="report"),
        pytest.param({"delivery_report": True}, id="unparsed-report"),
        pytest.param({"incomplete_headers": True}, id="cut-headers"),
        # Our own mail names only its recipients, who may hold a conversation with the owner.
        pytest.param({"sender": ("marta+notes@corvino-labs.example",)}, id="owner"),
    ],
)
def test_a_message_naming_nobody_to_hold_stays_held_until_a_person_releases_it(tmp_path, fields):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    names = ("delivery_status", "delivery_report", "incomplete_headers")
    report = {k: fields.pop(k) for k in names if k in fields}
    deliver(service, box, "odd", date=None, **fields)
    messages = inbox_of(service, box).messages
    messages[1] = replace(messages[1], **report)
    service.sync()
    later(service, 180)
    assert service.sync() == 0
    ((mailbox, folder, validity, uid, _),) = Receipts(tmp_path).quarantined()
    assert service.store.read().crm.mailbox_synced_at is None

    for wrong in ((uid + 1, "Read it."), (uid, " ")):
        with pytest.raises(CommandRejected):
            service.release_hold(mailbox, folder, validity, wrong[0], wrong[1])
    assert Receipts(tmp_path).quarantined()
    assert service.release_hold(mailbox, folder, validity, uid, "Read it: a printer notice.")
    (entry,) = [
        e for e in service.store.read().ledger.values() if e.command.type == "release_mail_hold"
    ]
    assert entry.command.payload["reason"] == "Read it: a printer notice."
    assert not held(tmp_path)
    service.sync()
    assert service.store.read().crm.mailbox_synced_at == demo.NOW + timedelta(minutes=180)


def test_a_sent_copy_that_stays_incomplete_is_never_set_aside(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    box.deliver(
        service.mail.sender,
        "Sent",
        message_id="<copy@corvino.example>",
        sender=(service.mail.sender,),
        to=(PAT,),
        date=None,
        body="Hello",
    )
    service.sync()
    later(service, 180)
    service.sync()
    assert held(tmp_path) == [("Sent", 1, Hold.INCOMPLETE)]


def test_the_cli_releases_one_held_message_only_with_its_place_and_a_reason(tmp_path, capsys):
    args = ["--data-dir", str(tmp_path), "--profile", str(EXAMPLE)]
    assert main(["configure", *args]) == 0
    sender = RULES.profile.mailboxes.send
    journal = Receipts(tmp_path)
    journal.advance(
        sender, "INBOX", Cursor(7, 3), Store(tmp_path).read().ledger, [(3, Hold.INCOMPLETE)]
    )
    place = ["--mailbox", sender, "--folder", "INBOX", "--uid-validity", "7"]
    capsys.readouterr()
    assert main(["release", *args, *place, "--uid", "2", "--reason", "Read it."]) == 2
    assert "CommandRejected" in capsys.readouterr().err
    assert main(["release", *args, *place, "--uid", "3", "--reason", "Read it."]) == 0
    assert json.loads(capsys.readouterr().out) == {"released": True}
    assert not journal.quarantined()


def test_a_copy_the_crm_refused_never_leaves_by_itself_even_when_it_reads_incomplete(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "same", sender=(PAT,))
    deliver(service, box, "other")
    service.sync()
    Receipts(tmp_path).restart(service.mail.sender, "INBOX")
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], body="Please stop writing to us.")
    service.sync()
    assert held(tmp_path) == [("INBOX", 1, Hold.REJECTED)]
    messages[0] = replace(messages[0], date=None)
    later(service, 180)
    service.sync()
    assert held(tmp_path) == [("INBOX", 1, Hold.REJECTED)]
    assert service.store.read().crm.mailbox_synced_at is None


def test_a_message_set_aside_and_found_again_from_the_start_leaves_again(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    later(service, 61)
    service.sync()
    assert not held(tmp_path)
    Receipts(tmp_path).restart(service.mail.sender, "INBOX")
    later(service, 70)
    service.sync()
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]
    later(service, 140)
    service.sync()
    assert not held(tmp_path)
    crm = service.store.read().crm
    assert crm.mailbox_synced_at == demo.NOW + timedelta(minutes=140)
    assert sum(c.evidence == SET_ASIDE for c in crm.classifications.values()) == 1


def test_a_message_id_on_the_wire_cannot_pass_for_a_message_set_aside(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    validity = inbox_of(service, box).uid_validity
    forged = f"set-aside {service.mail.sender} INBOX {validity} 2"
    deliver(service, box, "other", message_id=forged)
    deliver(service, box, "stop", sender=(PAT,), date=None, body="Stop emailing us.")
    service.sync()
    later(service, 61)
    service.sync()
    crm = service.store.read().crm
    (key,) = [k for k, c in crm.classifications.items() if c.evidence == SET_ASIDE]
    assert crm.messages[key].sender == PAT and copy_id(forged) != key
    with pytest.raises(CommandRejected, match="set aside"):
        owners = activity.index(crm, RULES)
        activity.check_recipient(crm, owners, crm.outbox["first"].prospect_id, EmailAddress(PAT))


def test_a_reader_that_now_cuts_the_text_proves_nothing(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    messages = inbox_of(service, box).messages
    messages[0] = replace(messages[0], body_truncated=True)
    later(service, 180)
    service.sync()
    assert held(tmp_path) == [("INBOX", 2, Hold.INCOMPLETE)]


def test_a_hold_released_again_at_the_same_place_keeps_the_first_reason(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    deliver(service, box, "odd", sender=(PAT, BUYER))
    service.sync()
    ((mailbox, folder, validity, uid, _),) = Receipts(tmp_path).quarantined()
    service.release_hold(mailbox, folder, validity, uid, "Read it: a printer notice.")
    Receipts(tmp_path).restart(mailbox, folder)
    service.sync()
    assert held(tmp_path) == [("INBOX", uid, Hold.INCOMPLETE)]
    validity = Receipts(tmp_path).quarantined()[0][2]
    assert service.release_hold(mailbox, folder, validity, uid, "Read again.")
    assert not held(tmp_path)


def test_a_prospect_held_by_its_website_gets_nothing_at_any_address(tmp_path):
    """A reply checks the recipient address. The hold of the prospect must stop it too."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    group = add_prospect(
        service, "Group", "desk@hq-group.example", website="https://glass-bay.example"
    )
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    later(service, 61)
    service.sync()
    crm = service.store.read().crm
    owners = activity.index(crm, RULES)
    assert group in owners.waiting and group in owners.set_aside_held
    with pytest.raises(CommandRejected, match="set aside"):
        activity.check_recipient(crm, owners, group, EmailAddress("desk@hq-group.example"))


def test_a_prospect_held_by_a_message_set_aside_cannot_be_edited_free(tmp_path):
    """Its contacts and website say who is held. Changing them would end the hold."""
    ready(tmp_path)
    service, box = setup(tmp_path)
    group = add_prospect(service, "Group", "desk@hq-group.example", website="glass-bay.example")
    deliver(service, box, "other")
    deliver(service, box, "stop", sender=(PAT,), date=None)
    service.sync()
    later(service, 61)
    service.sync()
    edit = {
        "prospectId": group,
        "name": "Group",
        "contacts": [{"email": "desk@hq-group.example"}],
        "website": "hq-group.example",
    }
    command = Command.parse_untrusted(
        {"commandId": "edit", "type": "edit_prospect", "at": demo.NOW.isoformat(), "payload": edit}
    )
    with pytest.raises(CommandRejected, match="set aside"):
        service.store.execute(service.store.read().revision, command)
    # The name alone may change.
    renamed = {**edit, "website": "glass-bay.example", "name": "Group Ltd"}
    service.store.execute(
        service.store.read().revision, Command("rename", "edit_prospect", demo.NOW, renamed)
    )


def test_a_hold_in_a_tagged_mailbox_can_be_released(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    mailbox = "sales+sdr@corvino.example"
    Receipts(tmp_path).advance(
        mailbox, "INBOX", Cursor(7, 3), service.store.read().ledger, [(3, Hold.INCOMPLETE)]
    )
    assert service.release_hold(mailbox, "INBOX", 7, 3, "Read it.")
    assert not Receipts(tmp_path).quarantined()
