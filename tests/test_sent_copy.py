"""An accepted send whose outcome was lost closes from its Sent copy, and only then."""

import itertools
from dataclasses import dataclass, field, replace
from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime

import pytest
from test_delivery_binding import READERS, REF, SMTP
from test_sequence import BUYER, EXAMPLE, FAREWELL, RULES, Flow, local

from sdr_core.adapters.mail.base import (
    Batch,
    Cursor,
    MailError,
    PreparedMessage,
    SendReceipt,
    to_mime,
)
from sdr_core.adapters.mail.gmail_api import GmailApiSender, GmailConfig
from sdr_core.adapters.mail.imap_readonly import ImapReadOnlySource, parse_message
from sdr_core.adapters.mail.smtp import SmtpSender
from sdr_core.core.commands import Command, rebuild
from sdr_core.core.model import OPEN, CommandId, CommandRejected
from sdr_core.core.queue import build_queue
from sdr_core.core.sequence import Reserve
from sdr_core.core.store import Store
from sdr_core.delivery import cycle
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.cycle import Delivery
from sdr_core.delivery.mail import Receipts, copy_id

AGENT = RULES.profile.mailboxes.send
START = local("2027-02-01 10:00") + timedelta(milliseconds=400)
ADAPTERS = {"smtp": SMTP, "gmail": GmailConfig(REF)}


@dataclass
class Provider:
    """Accepts mail, files it in Sent in wire format, and can then lose the answer."""

    kind: str
    lost: bool = True
    renames: bool = False
    files: bool = True
    folders: dict = field(default_factory=dict)
    sent: list = field(default_factory=list)
    clock: object = None

    def put(self, mailbox, folder, raw, thread=None):
        rows = self.folders.setdefault((mailbox, folder), [])
        message = parse_message(len(rows) + 1, raw, len(raw), 20000)
        rows.append(replace(message, thread_id=thread) if thread else message)

    def send(self, msg: PreparedMessage) -> SendReceipt:
        now = self.clock()
        self.sent.append(msg)
        number = len(self.sent)
        thread = msg.thread.thread_id if msg.thread else msg.message_id
        if self.kind == "gmail":
            thread = msg.thread.thread_id if msg.thread else f"18c{number:013x}"
        stored = msg
        if self.renames:
            stored = replace(msg, message_id=f"<renamed-{number}@mail.example>")
        if self.files:
            self.put(
                AGENT,
                "Sent",
                to_mime(stored, now).as_bytes(),
                thread if self.kind == "gmail" else None,
            )
        if self.lost:
            raise MailError("the connection dropped after acceptance")
        return SendReceipt(f"P-{number}", thread, stored.message_id, now)

    def fetch(self, mailbox, folder, cursor, limit):
        after = cursor.after_uid if cursor else 0
        rows = [m for m in self.folders.get((mailbox, folder), []) if m.uid > after]
        page = tuple(rows[:limit])
        last = page[-1].uid if page else after
        return Batch(mailbox, folder, page, Cursor(1, last), len(rows) > limit)


class World:
    """One prospect with a ready first step, real adapters and a simulated wire."""

    def __init__(self, directory, monkeypatch, kind, lost=True, body=None):
        directory.mkdir(exist_ok=True)
        self.now = START
        self.ids = itertools.count(1)
        self.provider = Provider(kind, lost, clock=lambda: self.now)
        for sender in (SmtpSender, GmailApiSender):
            monkeypatch.setattr(sender, "send", lambda _, msg: self.provider.send(msg))
        monkeypatch.setattr(
            ImapReadOnlySource, "fetch", lambda _, *args: self.provider.fetch(*args)
        )
        # Equal attempts get equal IDs, so two worlds can be compared.
        monkeypatch.setattr(cycle, "Reserve", lambda key, _, text: Reserve(key, f"A-{key}", text))
        flow = Flow()
        self.pid = flow.prospect(BUYER)
        self.other = flow.prospect("desk@elsewhere.example")
        text = {"body": body} if body else {}
        flow.prepare("first", self.pid, BUYER, 1, "2027-02-01 10:00", **text)
        self.store = Store(directory)
        for revision, entry in enumerate(flow.ledger.values()):
            self.store.execute(revision, entry.command)
        (directory / "active").touch()
        self.kind, self.directory = kind, directory
        self.restart()

    def restart(self):
        mail = MailBinding(RULES.profile, ADAPTERS[self.kind], READERS)
        self.service = Delivery(self.store, EXAMPLE, mail, lambda: self.now)

    @property
    def crm(self):
        return self.store.read().crm

    def wait(self, **delta):
        self.now += timedelta(**delta)

    def run(self, kind, **payload):
        command = Command(CommandId(f"test-{next(self.ids)}"), kind, self.now, payload)
        return self.store.execute(self.store.read().revision, command)

    def dispatch(self, key="first"):
        if not self.provider.lost:
            return self.service.dispatch(key)
        with pytest.raises(MailError):
            self.service.dispatch(key)
        assert self.row(key).status == "sending"

    def scan(self):
        self.service.sync()
        for row in self.crm.outbox.values():
            if row.status in OPEN:
                self.service.reconcile(row.id)

    def status(self, key="first"):
        self.wait(minutes=5)
        self.scan()
        return self.row(key).status

    def row(self, key="first"):
        return self.crm.outbox[key]

    def mail(self, sender=BUYER, body="Can you tell us more?", folder="INBOX", **kw):
        """Put one message in a folder. It is not ingested until a scan."""
        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = kw.get("to", AGENT)
        if "cc" in kw:
            msg["Cc"] = kw["cc"]
        msg["Subject"] = kw.get("subject", "Re: Dining room")
        msg["Date"] = format_datetime(kw.get("date", self.now))
        msg["Message-ID"] = kw.get("id", f"<in-{next(self.ids)}@mail.example>")
        if "answers" in kw:
            msg["In-Reply-To"] = msg["References"] = kw["answers"]
        msg.set_content(body)
        self.provider.put(AGENT, folder, msg.as_bytes(), kw.get("thread"))
        return msg["Message-ID"]

    @property
    def sent(self):
        return self.provider.folders[(AGENT, "Sent")]

    def alter(self, **changes):
        self.sent[-1] = replace(self.sent[-1], **changes)


@pytest.fixture(params=ADAPTERS)
def world(request, tmp_path, monkeypatch):
    return World(tmp_path / "w", monkeypatch, request.param)


def facts(crm):
    """The CRM without the times that a late close cannot reproduce: when the outcome was
    written, when mail was read, and the fractions of a second a Date header leaves out."""
    outbox = {
        key: replace(
            row,
            receipt=row.receipt
            and replace(row.receipt, accepted_at=row.receipt.accepted_at.replace(microsecond=0)),
            attempts=tuple(replace(a, outcome_at=None) for a in row.attempts),
        )
        for key, row in crm.outbox.items()
    }
    messages = {key: replace(msg, received_at=None) for key, msg in crm.messages.items()}
    return replace(crm, outbox=outbox, messages=messages, mailbox_synced_at=None)


# --- closing ---


def test_accepted_send_closes_from_its_sent_copy(world):
    world.dispatch()
    assert world.status() == "sent"
    assert world.status() == "sent"
    assert len(world.provider.sent) == 1


def test_unknown_attempt_from_an_earlier_version_closes(world):
    world.dispatch()
    world.service.reconcile("first")
    assert world.row().status == "unknown"
    assert world.status() == "sent"


def story(world, step):
    """Run the conversation up to the lost send of `step`, then one quiet scan."""

    def deliver(key, lost):
        world.provider.lost = lost
        world.dispatch(key)
        world.status(key)

    lossy = world.provider.lost
    deliver("first", lossy and step == "1")
    if step == "1":
        return "first"
    if step in ("2", "3"):
        for number, days in ((2, 4), (3, 7)):
            world.wait(days=days)
            key = f"step-{number}"
            world.run(
                "prepare_step",
                outreachId=key,
                prospectId=world.pid,
                to=BUYER,
                step=number,
                body=FAREWELL if number == 3 else "A short note about the room.",
                **({"farewell": FAREWELL} if number == 3 else {}),
            )
            deliver(key, lossy and step == str(number))
            if step == str(number):
                return key
    world.wait(days=1)
    question = world.mail(answers=world.sent[0].message_id)
    world.status()
    keys = ("answer", "nudge") if step == "nudge" else ("answer",)
    for key in keys:
        if key == "nudge":
            due = world.crm.deals[world.pid].next_action.due
            world.wait(days=(due - world.now.date()).days)
        world.run(
            "prepare_reply",
            outreachId=key,
            prospectId=world.pid,
            to=BUYER,
            messageId=copy_id(question),
            body=f"We can suggest a layout ({key}).",
        )
        deliver(key, lossy and step == key)
    return keys[-1]


@pytest.mark.parametrize("kind", ADAPTERS)
@pytest.mark.parametrize("step", ["1", "2", "3", "answer", "nudge"])
def test_late_close_gives_the_state_of_an_immediate_outcome(tmp_path, monkeypatch, kind, step):
    states = []
    for lost in (False, True):
        world = World(tmp_path / str(lost), monkeypatch, kind, lost)
        key = story(world, step)
        assert world.row(key).status == "sent", (lost, step)
        snapshot = world.store.read()
        assert rebuild(snapshot.ledger.values()) == snapshot.crm
        states.append(facts(snapshot.crm))
    assert states[0] == states[1]


@pytest.mark.parametrize(
    "body",
    [
        "Perché no? Così è più chiaro — 会議室.",
        "One very long line " + "of plain words " * 120,
        "Two lines.\n\nFrom here on it is the second.\n.\nEnd",
    ],
)
def test_wire_encoding_does_not_hide_the_copy(tmp_path, monkeypatch, body):
    for kind in ADAPTERS:
        world = World(tmp_path / kind, monkeypatch, kind, body=body)
        world.dispatch()
        assert world.status() == "sent"


def test_copy_under_another_message_id(world):
    world.provider.renames = True
    world.dispatch()
    # Only Gmail states a thread that does not depend on the Message-ID.
    assert world.status() == ("sent" if world.kind == "gmail" else "unknown")


def test_follow_up_after_a_late_close_stays_on_the_thread(world):
    world.dispatch()
    assert world.status() == "sent"
    world.wait(days=4)
    world.run(
        "prepare_step",
        outreachId="second",
        prospectId=world.pid,
        to=BUYER,
        step=2,
        body="A short note about the room.",
    )
    world.provider.lost = False
    assert world.dispatch("second") == "sent"
    root = world.sent[0].message_id
    assert world.provider.sent[1].thread.in_reply_to == root
    assert world.row("second").thread_id == world.row().thread_id


# --- an uncertain copy ---


@pytest.mark.parametrize(
    "changes",
    [
        {"to": ("someone@acme.example",)},
        {"to": (BUYER, "someone@acme.example")},
        {"cc": ("someone@acme.example",)},
        {"bcc": ("someone@acme.example",)},
        {"subject": "Another subject"},
        {"body": "Another text"},
        {"body_truncated": True},
        {"sender": ("someone@corvino.example",)},
        {"ambiguous_headers": True},
        {"in_reply_to": "<x@mail.example>"},
        {"references": ("<x@mail.example>",)},
        {"date": START - timedelta(seconds=1)},
        {"date": START + timedelta(days=1)},
        {"date": None},
        {"date": START.replace(tzinfo=None)},
        {"message_id": ""},
    ],
    ids=lambda changes: "-".join(changes),
)
def test_a_copy_that_differs_proves_nothing(world, changes):
    world.dispatch()
    world.alter(**changes)
    assert world.status() == "unknown"
    assert len(world.provider.sent) == 1


def test_gmail_copy_without_a_thread_proves_nothing(tmp_path, monkeypatch):
    world = World(tmp_path / "w", monkeypatch, "gmail")
    world.dispatch()
    world.alter(thread_id=None)
    assert world.status() == "unknown"


def test_gmail_follow_up_filed_on_another_thread_proves_nothing(tmp_path, monkeypatch):
    world = World(tmp_path / "w", monkeypatch, "gmail", lost=False)
    story(world, "1")
    world.wait(days=4)
    world.run(
        "prepare_step",
        outreachId="second",
        prospectId=world.pid,
        to=BUYER,
        step=2,
        body="A short note about the room.",
    )
    world.provider.lost = True
    world.dispatch("second")
    world.alter(thread_id="18cffffffffffff")
    assert world.status("second") == "unknown"


def test_no_copy_or_two_copies_prove_nothing(world):
    world.provider.files = False
    world.dispatch()
    assert world.status() == "unknown"
    row = world.row()
    for number in range(2):
        world.mail(
            AGENT,
            row.body,
            "Sent",
            to=BUYER,
            subject=row.subject,
            id=f"<{number}@x.test>",
            date=row.attempts[-1].reserved_at,
            thread="18c1",
        )
    assert world.status() == "unknown"


def test_anything_in_quarantine_keeps_the_attempt_open(world):
    world.dispatch()
    world.mail("stranger@faraway.example", id="")
    assert world.status() == "unknown"


# --- something else happened ---


def reply(world):
    world.mail(answers=world.sent[0].message_id)


def reply_outside_the_thread(world):
    world.mail(subject="A question")


def reply_dated_before_the_send(world):
    world.mail(subject="A question", date=START - timedelta(hours=1))


def colleague(world):
    world.mail("boss@acme.example", "Please stop writing to us.", subject="Stop")


def stranger_answers(world):
    world.mail("boss@personal.example", answers=world.sent[0].message_id)


def bounce(world):
    world.mail("mailer-daemon@mail.example", "Delivery failed.", subject="Undelivered Mail")


def our_own_mail(world):
    world.mail(AGENT, "I will call you today.", "Sent", to=BUYER, subject="Call")


def buyer_refused(world):
    world.run("suppress_recipient", address=BUYER, reason="refusal", evidence="By phone")


def colleague_asks(world):
    world.mail("boss@acme.example", "Who are you?", subject="Hello")


def colleague_in_copy(world):
    world.mail("friend@faraway.example", "See below.", cc="boss@acme.example", subject="Hello")


def parked(world):
    world.run("park", prospectId=world.pid, reason="Closed for works")


def experiment_declared(world):
    """An immediate outcome would leave this contacted prospect out of the experiment."""
    variants = [{"label": "a", "rule": "Open with A."}, {"label": "b", "rule": "Open with B."}]
    world.run("declare_experiment", id="exp", dimension="opening", variants=variants)
    assert world.pid in world.crm.experiments[0].assignments


def colleague_erased(world):
    world.run(
        "record_erasure_request", address="boss@acme.example", request="Erase", evidence="By phone"
    )


@pytest.mark.parametrize(
    "event",
    [
        reply,
        reply_outside_the_thread,
        reply_dated_before_the_send,
        colleague,
        stranger_answers,
        bounce,
        our_own_mail,
        colleague_asks,
        colleague_in_copy,
        buyer_refused,
        parked,
        experiment_declared,
        colleague_erased,
    ],
    ids=lambda event: event.__name__,
)
def test_anything_about_the_prospect_keeps_the_attempt_open(world, event):
    world.dispatch()
    world.wait(minutes=1)
    event(world)
    assert world.status() == "unknown"
    assert world.status() == "unknown"
    assert len(world.provider.sent) == 1


@pytest.mark.parametrize("event", [reply, colleague, stranger_answers])
def test_mail_read_before_the_copy_appears_keeps_the_attempt_open(world, event):
    world.dispatch()
    event(world)
    filed = world.provider.folders.pop((AGENT, "Sent"))
    assert world.status() == "unknown"
    world.provider.folders[(AGENT, "Sent")] = filed
    assert world.status() == "unknown"


def test_stranger_on_the_thread_of_a_follow_up_keeps_it_open(world):
    story(world, "1")
    world.wait(days=4)
    world.run(
        "prepare_step",
        outreachId="second",
        prospectId=world.pid,
        to=BUYER,
        step=2,
        body="A short note about the room.",
    )
    world.dispatch("second")
    world.mail("boss@personal.example", answers=world.sent[0].message_id)
    assert world.status("second") == "unknown"


def test_manual_change_after_a_lost_answer_keeps_it_open(tmp_path, monkeypatch):
    world = World(tmp_path / "w", monkeypatch, "smtp", lost=False)
    story(world, "1")
    world.wait(days=1)
    question = copy_id(world.mail(answers=world.sent[0].message_id))
    world.status()
    world.run(
        "prepare_reply",
        outreachId="answer",
        prospectId=world.pid,
        to=BUYER,
        messageId=question,
        body="We can suggest a layout.",
    )
    world.provider.lost = True
    world.dispatch("answer")
    world.run("update_deal", prospectId=world.pid, transition="book_call")
    assert world.status("answer") == "unknown"


def test_unrelated_mail_does_not_matter(world):
    world.dispatch()
    world.mail("news@letters.example", "Our monthly news.", subject="News")
    world.mail("desk@elsewhere.example", "Can you call me?", subject="Hello")
    world.run("suppress_recipient", address="x@faraway.example", reason="refusal", evidence="Said")
    assert world.status() == "sent"


OWNER = RULES.profile.mailboxes.owner


def out_of_office(world):
    world.mail(body="I am out of the office until Monday.", subject="Out of office")


def automatic_answer_on_the_thread(world):
    world.mail(
        body="I am out of the office until Monday.",
        subject="Automatic reply: Dining room",
        answers=world.sent[0].message_id,
    )


def colleague_out_of_office(world):
    world.mail("boss@acme.example", "I am away this week.", subject="Out of office")


def report_to_the_owner(world):
    world.mail(AGENT, "Daily report.", "Sent", to=OWNER, subject="Daily report")


def alert_to_operations(world):
    world.mail(AGENT, "The agent stopped.", "Sent", to="ops@corvino-labs.example", subject="Stop")


@pytest.mark.parametrize(
    "event",
    [
        out_of_office,
        automatic_answer_on_the_thread,
        colleague_out_of_office,
        report_to_the_owner,
        alert_to_operations,
    ],
    ids=lambda event: event.__name__,
)
def test_mail_that_cannot_be_an_answer_does_not_keep_the_attempt_open(world, event):
    world.dispatch()
    world.wait(minutes=1)
    event(world)
    assert world.status() == "sent"
    assert len(world.provider.sent) == 1


@pytest.mark.parametrize("subject", ["Security alert", "Invoice 12", "We received your email"])
def test_reviewed_unrelated_mail_does_not_keep_the_attempt_open(world, subject):
    world.dispatch()
    world.wait(minutes=1)
    key = copy_id(world.mail("noreply@acme.example", "Nothing to do.", subject=subject))
    assert world.status() == "unknown"
    world.run("resolve_non_commercial", messageId=key, evidence="Read in full: a notice.")
    assert world.status() == "sent"


def automatic_reply_without_text(world):
    world.mail(body="", subject="Automatic reply: Dining room")


def report_with_the_buyer_in_copy(world):
    world.mail(AGENT, "Daily report.", "Sent", to=OWNER, cc=BUYER, subject="Daily report")


def our_mail_that_answers_the_copy(world):
    world.mail(AGENT, "Daily report.", "Sent", to=OWNER, answers=world.sent[0].message_id)


def owner_on_the_thread(world):
    world.mail(OWNER, "I will call them.", answers=world.sent[0].message_id)


@pytest.mark.parametrize(
    "event",
    [
        automatic_reply_without_text,
        report_with_the_buyer_in_copy,
        our_mail_that_answers_the_copy,
        owner_on_the_thread,
    ],
    ids=lambda event: event.__name__,
)
def test_what_may_be_an_answer_still_keeps_the_attempt_open(world, event):
    world.dispatch()
    world.wait(minutes=1)
    event(world)
    assert world.status() == "unknown"


def test_reply_after_the_close_waits_for_an_answer(world):
    world.dispatch()
    assert world.status() == "sent"
    key = copy_id(world.mail(answers=world.sent[0].message_id))
    world.status()
    message = world.crm.messages[key]
    assert message.prospect_ids == (world.pid,)
    assert message.thread_id == world.row().thread_id
    assert world.pid in world.crm.deals and key not in world.crm.reviewed


# --- crashes and races ---


def test_process_lost_before_the_outcome(world, monkeypatch):
    world.dispatch()
    execute = Store.execute

    def stop(store, revision, command):
        if command.type == "outcome":
            raise KeyboardInterrupt
        return execute(store, revision, command)

    monkeypatch.setattr(Store, "execute", stop)
    world.wait(minutes=5)
    with pytest.raises(KeyboardInterrupt):
        world.scan()
    monkeypatch.setattr(Store, "execute", execute)
    # The note alone proves nothing: what happens next still counts.
    assert Receipts(world.directory).get(world.row()) is None
    reply(world)
    world.restart()
    assert world.status() == "unknown"


def test_process_lost_after_the_outcome(world, monkeypatch):
    world.dispatch()
    settle = Receipts.settle

    def stop(journal, crm):
        if crm.outbox["first"].status == "sent":
            raise KeyboardInterrupt
        settle(journal, crm)

    monkeypatch.setattr(Receipts, "settle", stop)
    world.wait(minutes=5)
    with pytest.raises(KeyboardInterrupt):
        world.scan()
    monkeypatch.setattr(Receipts, "settle", settle)
    assert Receipts(world.directory).get(world.row()) is None
    world.restart()
    assert world.status() == "sent"
    assert Receipts(world.directory).get(world.row()).message_id == world.sent[0].message_id


def test_write_between_the_check_and_the_outcome_wins(world, monkeypatch):
    world.dispatch()
    observe = Receipts.observe

    def late(journal, row, receipt):
        observe(journal, row, receipt)
        world.run("suppress_recipient", address=BUYER, reason="opt_out", evidence="By phone")

    monkeypatch.setattr(Receipts, "observe", late)
    assert world.status() == "unknown"
    monkeypatch.setattr(Receipts, "observe", observe)
    assert world.status() == "unknown"


def test_receipt_saved_by_the_sender_wins(world):
    """The sender can journal its receipt while a scan is closing the same attempt."""
    world.dispatch()
    journal, row = Receipts(world.directory), world.row()
    receipt = SendReceipt("P-1", "T-1", world.sent[0].message_id, row.attempts[-1].reserved_at)
    journal.observe(row, replace(receipt, provider_id=receipt.message_id))
    journal.save(row, receipt)
    world.service.reconcile("first")
    journal.settle(world.crm)
    journal.save(row, receipt)  # still the same entry
    assert journal.get(row).thread_id == "T-1"


def replies(world):
    return {row["id"]: row for row in build_queue(world.crm, RULES, world.now).details["replies"]}


def follow_up_then_reply(world):
    """The second step leaves, its answer is lost, then the buyer writes on the thread."""
    world.provider.lost = False
    story(world, "1")
    world.wait(days=4)
    world.run(
        "prepare_step",
        outreachId="step-2",
        prospectId=world.pid,
        to=BUYER,
        step=2,
        body="A short note about the room.",
    )
    world.provider.lost = True
    world.dispatch("step-2")
    world.wait(minutes=2)
    question = copy_id(world.mail(answers=world.sent[0].message_id))
    assert world.status("step-2") == "unknown"
    return question


def test_a_reply_beside_an_uncertain_follow_up_reaches_a_person_and_then_the_agent(world):
    from sdr_core.delivery.alert import uncertain_sends

    question = follow_up_then_reply(world)
    assert question not in replies(world)
    assert uncertain_sends(world.crm, world.now) == []
    world.wait(hours=1)
    assert uncertain_sends(world.crm, world.now) == ["step-2"]
    assert world.service.close_from_copy("step-2") == "sent"
    closed = world.row("step-2")
    assert closed.receipt.accepted_at < world.crm.messages[question].at
    assert world.service.close_from_copy("step-2") == "sent"
    assert world.row("step-2") == closed
    assert uncertain_sends(world.crm, world.now) == []
    assert replies(world)[question]["state"] == "agent"
    world.run(
        "prepare_reply",
        outreachId="answer",
        prospectId=world.pid,
        to=BUYER,
        messageId=question,
        body="We can suggest a layout.",
    )
    world.provider.lost = False
    assert world.dispatch("answer") == "sent"
    assert len(world.provider.sent) == 3


def test_a_refusal_in_an_out_of_office_keeps_the_send_visible_until_closed(world):
    from sdr_core.delivery.alert import uncertain_sends

    world.dispatch()
    world.wait(minutes=1)
    body = "I am out of the office until Monday. We are not interested, thank you."
    refusal = copy_id(world.mail(body=body, subject="Out of office"))
    assert world.status() == "unknown"
    assert replies(world)[refusal]["category"] == "needs_review"
    world.wait(hours=1)
    assert uncertain_sends(world.crm, world.now) == ["first"]
    assert world.service.close_from_copy("first") == "sent"
    assert uncertain_sends(world.crm, world.now) == []
    assert refusal in replies(world)


def test_a_block_recorded_after_the_send_stays_after_closing_it(world):
    follow_up_then_reply(world)
    world.run("suppress_recipient", address=BUYER, reason="opt_out", evidence="By phone")
    blocks = world.crm.suppressions
    assert world.service.close_from_copy("step-2") == "sent"
    assert world.crm.suppressions == blocks


def no_copy(world):
    world.alter(message_id="<other@mail.example>", subject="Another subject")


def two_copies(world):
    copy = world.sent[-1]
    world.provider.folders[(AGENT, "Sent")].append(
        replace(copy, uid=copy.uid + 1, message_id="<twin@mail.example>")
    )


def different_copy(world):
    world.alter(body="Another text")


def never_filed(world):
    world.provider.folders.pop((AGENT, "Sent"))


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (no_copy, "no Sent copy matches"),
        (two_copies, "2 Sent copies match"),
        (different_copy, "differs"),
        (never_filed, "no Sent copy matches"),
    ],
    ids=lambda value: getattr(value, "__name__", ""),
)
def test_close_from_copy_needs_one_exact_copy(world, event, reason):
    world.dispatch()
    world.mail(answers=world.sent[0].message_id)
    event(world)
    assert world.status() == "unknown"
    with pytest.raises(CommandRejected, match=reason):
        world.service.close_from_copy("first")
    assert world.row().status == "unknown"
    assert len(world.provider.sent) == 1


def test_close_from_copy_closes_only_an_open_attempt(world):
    with pytest.raises(CommandRejected, match="no attempt"):
        world.service.close_from_copy("first")
    with pytest.raises(CommandRejected, match="unknown outreach"):
        world.service.close_from_copy("missing")
    assert world.row().status == "ready"
