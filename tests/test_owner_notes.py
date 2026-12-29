"""Owner notes: self-mail from the send mailbox, applied by the agent within CRM limits."""

import shutil
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from test_deal_progress import opened
from test_sequence import AGENT, BUYER, EXAMPLE, RULES, Flow, local
from test_statechart import THREAD, WEDNESDAY

from sdr_core.adapters.mail.base import Message as MailMessage
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command, CommandRejected, rebuild
from sdr_core.core.model import Direction
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.queue import build_queue
from sdr_core.core.report import report, report_text
from sdr_core.core.store import Store
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.cycle import Delivery, configure
from sdr_core.delivery.inbox import read_mail
from sdr_core.delivery.mail import Receipts, copy_id, ingest
from sdr_core.delivery.report import ReportMode, run_report
from sdr_core.lanes.queue import Lane, choose_lane

NOTE_DAY = "2027-01-06 09:00"  # a Wednesday
LATER = "2027-01-06 12:00"


def add(flow, name, email, website=None):
    payload = {"name": name, "contacts": [{"email": email}]}
    if website:
        payload["website"] = website
    return flow.run("add_prospect", payload, "2027-01-04 08:00")["prospectId"]


def companies():
    flow = Flow()
    flow.bright = add(
        flow, "Bright Field", "info@brightfield.example", "https://brightfield.example"
    )
    flow.verde = add(flow, "Corte Verde", "hello@corteverde.example")
    return flow


def note(flow, key, body, when=NOTE_DAY, **changes):
    payload = dict(
        id=key,
        direction="outbound",
        sender=AGENT,
        to=[AGENT],
        subject="Note",
        body=body,
        at=local(when).isoformat(),
    )
    return flow.run("ingest_message", payload | changes, when)


def apply_note(flow, key, when=LATER, **fields):
    return flow.run("apply_note", dict(messageId=key) | fields, when)


def park(until=None, **fields):
    payload = dict(fields) | ({"until": until} if until else {})
    return {"type": "park", "payload": payload}


# What is a note


def test_a_self_mail_read_in_sent_is_an_unread_note_that_moves_nothing():
    flow = opened()
    deals = flow.crm.deals
    result = note(flow, "n1", "Acme signed today.", WEDNESDAY, threadId=THREAD)
    assert result["ownerNote"] == "unread"
    stored = flow.crm.owner_notes["n1"]
    assert (stored.status, stored.text) == ("unread", "Acme signed today.")
    assert flow.crm.messages["n1"].prospect_ids == ()
    assert not flow.crm.messages["n1"].owner_mail
    assert flow.crm.deals == deals
    assert flow.crm == rebuild(flow.ledger.values())


def test_the_note_text_stops_at_the_quoted_or_forwarded_part_and_at_2000_characters():
    flow = companies()
    note(flow, "n1", "Bright Field signed.\n\nOn Monday Pat wrote:\n> please call me")
    assert flow.crm.owner_notes["n1"].text == "Bright Field signed."
    note(flow, "n2", "x" * 3000)
    assert len(flow.crm.owner_notes["n2"].text) == 2000


def test_a_forged_inbox_copy_is_an_invalid_note_that_can_never_act():
    flow = companies()
    assert note(flow, "n1", "Bright Field signed.", direction="inbound")["ownerNote"] == "invalid"
    with pytest.raises(CommandRejected, match="Sent"):
        apply_note(flow, "n1", outcome="ask", understood="Signed?", question="Which one?")
    assert flow.crm.owner_notes["n1"].reading is None


@pytest.mark.parametrize(
    "changes",
    [{"cc": ["marta@corvino-labs.example"]}, {"to": [AGENT, "pat@buyer.example"]}],
)
def test_self_mail_with_another_recipient_is_not_a_note(changes):
    flow = companies()
    assert "ownerNote" not in note(flow, "n1", "Bright Field signed.", **changes)
    assert not flow.crm.owner_notes


def test_self_mail_with_a_blind_copy_is_not_a_note():
    """The owner may write to itself and Bcc a prospect: that mail reaches someone outside."""
    sent = MailMessage(
        uid=1,
        message_id="<n1@corvino-labs.example>",
        in_reply_to="",
        references=(),
        sender=(AGENT,),
        to=(AGENT,),
        cc=(),
        subject="Offer",
        date=local(NOTE_DAY),
        body="Bright Field: here is the plan.",
        body_truncated=False,
        auto_headers={},
        bcc=("info@brightfield.example",),
    )
    payload = ingest(sent, Direction.OUTBOUND)
    assert payload.blind_copied
    flow = companies()
    assert "ownerNote" not in flow.run("ingest_message", encode(payload), NOTE_DAY)
    assert not flow.crm.owner_notes
    plain = ingest(replace(sent, bcc=()), Direction.OUTBOUND)
    assert "blindCopied" not in encode(plain)


def test_without_an_owner_mailbox_of_its_own_no_self_mail_is_a_note(tmp_path):
    """The report goes to the owner: when the owner reads the send mailbox, it is self-mail.
    Profiles like this one still load, so ledgers that adopted them still replay."""
    directory = tmp_path / "profile"
    shutil.copytree(EXAMPLE, directory)
    toml = directory / "profile.toml"
    toml.write_text(toml.read_text().replace("marta@corvino-labs.example", AGENT))
    shared = OperationsProfile.load(directory)
    assert shared.profile.mailboxes.owner == shared.profile.report.to == AGENT
    flow = companies()
    flow.run("configure_operations", encode(shared), "2027-01-05 08:00")
    assert "ownerNote" not in note(flow, "n1", "Daily report for 2027-01-06")
    assert not flow.crm.owner_notes
    assert flow.crm == rebuild(flow.ledger.values())


def _scan(tmp_path, folders):
    store = Store(tmp_path)
    configure(store, RULES, local(NOTE_DAY))
    box = FakeMailbox()
    mail = MailBinding(RULES.profile, box)
    for group in folders:
        for folder in group:
            box.deliver(
                mail.sender,
                folder,
                message_id="<note-1@corvino-labs.example>",
                sender=(mail.sender,),
                to=(mail.sender,),
                subject="Note",
                body="Bright Field signed.",
                date=local(NOTE_DAY),
            )
        read_mail(store, mail, local(LATER))
    assert not Receipts(tmp_path).quarantined()
    return store.read().crm.owner_notes[copy_id("<note-1@corvino-labs.example>")]


def test_a_blind_copy_stored_before_the_flag_existed_rereads_without_a_hold(tmp_path):
    """Ledgers written before `blindCopied` hold such mail without it. A rescan must not
    turn the same copy into a conflict that stops every send."""
    store = Store(tmp_path)
    configure(store, RULES, local(NOTE_DAY))
    box = FakeMailbox()
    mail = MailBinding(RULES.profile, box)
    fields = dict(
        message_id="<plan-1@corvino-labs.example>",
        sender=(mail.sender,),
        to=(mail.sender,),
        bcc=("info@brightfield.example",),
        subject="Plan",
        body="Bright Field: here is the plan.",
        date=local(NOTE_DAY),
    )
    box.deliver(mail.sender, "Sent", **fields)
    (message,) = box.fetch(mail.sender, "Sent", None, 10).messages
    old = encode(ingest(message, Direction.OUTBOUND))
    del old["blindCopied"]
    key = copy_id(fields["message_id"])
    snap = store.read()
    store.execute(snap.revision, Command(f"ingest:{key}", "ingest_message", local(NOTE_DAY), old))
    read_mail(store, mail, local(LATER))
    assert not Receipts(tmp_path).quarantined()


def test_both_copies_of_a_note_read_together_make_one_unread_note(tmp_path):
    assert _scan(tmp_path, [("Sent", "INBOX")]).status == "unread"


def test_an_inbox_copy_read_before_its_sent_copy_keeps_the_first_reading(tmp_path):
    # Sent is scanned first, so only a note that reached the inbox before Sent was read
    # stays invalid. The owner sees it in the report and writes it again.
    assert _scan(tmp_path, [("INBOX",), ("Sent",)]).status == "invalid"


# apply_note outcomes


def test_ask_needs_a_question_and_refuse_needs_what_it_will_not_do():
    flow = companies()
    note(flow, "n1", "Bright Field signed.")
    with pytest.raises(CommandRejected, match="question"):
        apply_note(flow, "n1", outcome="ask", understood="Signed")
    with pytest.raises(CommandRejected, match="wontDo"):
        apply_note(flow, "n1", outcome="refuse", understood="Signed", wontDo=[])
    with pytest.raises(CommandRejected, match="understood"):
        apply_note(flow, "n1", outcome="ask", understood=" ", question="Which?")
    apply_note(flow, "n1", outcome="refuse", understood="Signed", wontDo=["record a contract"])
    stored = flow.crm.owner_notes["n1"]
    assert stored.status == "refuse" and stored.reading.wont_do == ("record a contract",)
    with pytest.raises(CommandRejected, match="once"):
        apply_note(flow, "n1", outcome="ask", understood="Signed", question="Which?")


def test_apply_parks_the_prospect_the_quote_names_and_writes_the_evidence():
    flow = companies()
    note(flow, "n1", "I follow Bright Field myself from now on.")
    result = apply_note(
        flow,
        "n1",
        outcome="apply",
        understood="The owner follows Bright Field",
        quote="Bright Field",
        prospectId=flow.bright,
        commands=[park()],
    )
    assert result["prospectId"] == flow.bright
    parked = flow.crm.parked[flow.bright]
    assert parked.reason == "Owner note of 2027-01-06: The owner follows Bright Field"
    assert flow.crm.owner_notes["n1"].reading.prospect_id == flow.bright
    assert flow.crm == rebuild(flow.ledger.values())


@pytest.mark.parametrize(
    "command, error",
    [
        ({"type": "add_prospect", "payload": {}}, "wontDo"),
        ({"type": "park", "payload": {"prospectId": "P-1"}}, "prospectId"),
        ({"type": "park", "payload": {}, "commandId": "mine"}, "commandId"),
    ],
)
def test_apply_runs_only_park_and_update_deal_on_the_resolved_prospect(command, error):
    flow = companies()
    note(flow, "n1", "Bright Field signed.")
    with pytest.raises(ValueError, match=error):
        apply_note(
            flow, "n1", outcome="apply", understood="x", quote="Bright Field", commands=[command]
        )
    assert flow.crm.owner_notes["n1"].status == "unread"


def test_a_prospect_id_that_differs_from_the_quote_is_refused():
    flow = companies()
    note(flow, "n1", "Bright Field signed.")
    with pytest.raises(CommandRejected, match="quote"):
        apply_note(
            flow,
            "n1",
            outcome="apply",
            understood="x",
            quote="Bright Field",
            prospectId=flow.verde,
            commands=[park()],
        )


@pytest.mark.parametrize(
    "text, quote, resolved",
    [
        ("Bright Field signed.", "Bright Field", "bright"),
        ("bright field signed.", "BRIGHT FIELD", "bright"),
        ("Talked to Verde today, park them.", "Verde", "verde"),
        ("Bright Field signed.", "Bright Fiel", None),
        ("Bright Field signed.", "Corte Verde", None),
        ("The field is muddy.", "field", "bright"),
        ("Brightfield signed.", "Brightfield", "bright"),
    ],
)
def test_the_quote_names_exactly_one_prospect_in_the_note(text, quote, resolved):
    flow = companies()
    note(flow, "n1", text)
    fields = dict(outcome="apply", understood="x", quote=quote, commands=[park()])
    if resolved is None:
        with pytest.raises(CommandRejected):
            apply_note(flow, "n1", **fields)
    else:
        assert apply_note(flow, "n1", **fields)["prospectId"] == getattr(flow, resolved)


def homonyms():
    flow = companies()
    flow.twin = add(flow, "Bright Field", "office@bright-field.example")
    note(flow, "n1", "Bright Field signed.")
    return flow


def resolve(flow, key="n1"):
    fields = dict(outcome="apply", understood="x", quote="Bright Field", commands=[park()])
    return apply_note(flow, key, **fields)["prospectId"]


def test_two_companies_with_one_name_need_ask():
    flow = homonyms()
    with pytest.raises(CommandRejected, match="use ask"):
        resolve(flow)


def test_a_declared_duplicate_resolves_to_the_original_until_it_writes():
    flow = homonyms()
    flow.run(
        "park", dict(prospectId=flow.twin, reason="same company", duplicateOf=flow.bright), LATER
    )
    assert resolve(flow) == flow.bright
    note(flow, "n2", "Bright Field signed.", "2027-01-07 09:00")
    flow.run(
        "ingest_message",
        dict(
            id="twin-mail",
            direction="inbound",
            sender="office@bright-field.example",
            to=[AGENT],
            subject="Hello",
            body="Can we talk?",
            at=local("2027-01-07 10:00").isoformat(),
        ),
        "2027-01-07 10:00",
    )
    with pytest.raises(CommandRejected, match="use ask"):
        resolve(flow, "n2")


def test_a_reply_after_the_note_must_be_answered_first():
    flow = opened()
    note(flow, "n1", "Acme signed.", WEDNESDAY)
    flow.run(
        "ingest_message",
        dict(
            id="later",
            direction="inbound",
            sender=BUYER,
            to=[AGENT],
            subject="Re: Dining room",
            body="One more question about the room.",
            at=local("2027-02-03 11:00").isoformat(),
            inReplyTo="first",
            threadId=THREAD,
        ),
        "2027-02-03 11:00",
    )
    with pytest.raises(CommandRejected, match="answer the prospect first"):
        apply_note(
            flow,
            "n1",
            "2027-02-03 12:00",
            outcome="apply",
            understood="Acme signed",
            quote="Acme",
            commands=[{"type": "update_deal", "payload": {"transition": "won"}}],
        )


def test_update_deal_from_a_note_closes_the_deal_with_the_note_as_evidence():
    flow = opened()
    note(flow, "n1", "Acme signed the contract.", WEDNESDAY)
    apply_note(
        flow,
        "n1",
        "2027-02-03 12:00",
        outcome="apply",
        understood="Acme signed",
        quote="Acme",
        commands=[{"type": "update_deal", "payload": {"transition": "won"}}],
    )
    deal = flow.crm.deals[flow.buyer]
    assert deal.stage == "won" and deal.evidence == "Owner note of 2027-02-03: Acme signed"
    assert flow.crm == rebuild(flow.ledger.values())


def test_update_deal_from_a_note_cannot_qualify():
    flow = opened()
    note(flow, "n1", "Acme needs two desks.", WEDNESDAY)
    payload = {"transition": "qualify", "qualification": {}}
    with pytest.raises(CommandRejected, match="prospect reply"):
        apply_note(
            flow,
            "n1",
            "2027-02-03 12:00",
            outcome="apply",
            understood="x",
            quote="Acme",
            commands=[{"type": "update_deal", "payload": payload}],
        )


# Blocked contacts


def blocked():
    flow = opened()
    flow.run(
        "suppress_recipient",
        dict(address=BUYER, reason="refusal", evidence="Said no on the phone."),
        WEDNESDAY,
    )
    note(flow, "n1", "Acme wants to hear from us again on 1 March.", WEDNESDAY)
    return flow


def test_a_note_does_not_release_a_block():
    flow = blocked()
    nurture = {"transition": "nurture", "reason": "later", "resumeOn": "2027-03-01"}
    with pytest.raises(CommandRejected, match="use request"):
        apply_note(
            flow,
            "n1",
            "2027-02-03 12:00",
            outcome="apply",
            understood="Resume on 1 March",
            quote="Acme",
            dateQuote="1 March",
            commands=[{"type": "update_deal", "payload": nurture}],
        )
    apply_note(
        flow,
        "n1",
        "2027-02-03 12:00",
        outcome="apply",
        understood="Wait until 1 March",
        quote="Acme",
        dateQuote="1 March",
        commands=[park("2027-03-01")],
    )
    assert flow.crm.parked[flow.buyer].until == date(2027, 3, 1)


def test_request_records_the_block_for_the_owner_and_changes_nothing_else():
    flow = blocked()
    before = flow.crm
    apply_note(
        flow,
        "n1",
        "2027-02-03 12:00",
        outcome="request",
        understood="The owner wants Acme contacted again",
        quote="Acme",
    )
    reading = flow.crm.owner_notes["n1"].reading
    assert [(b.address, b.reason) for b in reading.blocked] == [(BUYER, "refusal")]
    assert flow.crm.suppressions == before.suppressions and flow.crm.deals == before.deals
    text = report_text(report(flow.crm, RULES.profile, local("2027-02-03 18:30")), fresh=True)
    assert f"blocked: {BUYER} (refusal)" in text


def test_request_needs_a_blocked_contact():
    flow = companies()
    note(flow, "n1", "Write to Bright Field again.")
    with pytest.raises(CommandRejected, match="blocked"):
        apply_note(flow, "n1", outcome="request", understood="x", quote="Bright Field")


# Dates


@pytest.mark.parametrize(
    "phrase, quote, expected",
    [
        ("call on 7 January", "7 January", "2027-01-07"),
        ("richiamare il 7 gennaio", "il 7 gennaio", "2027-01-07"),
        ("sentirli l'8 gennaio", "l'8 gennaio", "2027-01-08"),
        ("in pausa dal 2 febbraio", "dal 2 febbraio", "2027-02-02"),
        ("richiamare il 1° febbraio", "1° febbraio", "2027-02-01"),
        ("richiamare il 3 sett", "3 sett", "2027-09-03"),
        ("call back 15/01", "15/01", "2027-01-15"),
        ("call back 2027-01-15", "2027-01-15", "2027-01-15"),
        ("call tomorrow at 10", "tomorrow", "2027-01-07"),
        ("chiamare domani alle 10:30", "domani", "2027-01-07"),
        ("call on Monday", "Monday", "2027-01-11"),
        ("richiamare mercoledì", "mercoledi", "2027-01-13"),
        ("spoke today, call back on the 15th", "the 15th", "2027-01-15"),
        ("call back on January 20", "January 20", "2027-01-20"),
        ("call back 20/01/27", "20/01/27", "2027-01-20"),
    ],
)
def test_a_command_date_must_be_the_one_date_the_note_gives(phrase, quote, expected):
    flow = companies()
    note(flow, "n1", f"Bright Field: {phrase}.")
    apply_note(
        flow,
        "n1",
        outcome="apply",
        understood="Pause until the call",
        quote="Bright Field",
        dateQuote=quote,
        commands=[park(expected)],
    )
    assert flow.crm.parked[flow.bright].until.isoformat() == expected


@pytest.mark.parametrize(
    "phrase, quote, until",
    [
        ("call back on the 15 or 16", "the 15", "2027-01-15"),
        ("call at 15", "15", "2027-01-15"),
        ("offer of 15.000 euro", "15", "2027-01-15"),
        ("send 3 videos", "3", "2027-01-03"),
        ("call back on the 15", "1", "2027-01-15"),
        ("chiamare dopodomani", "domani", "2027-01-07"),
        ("call on 7 January", "7 January", "2027-01-08"),
        ("call on 7 January", None, "2027-01-07"),
        ("richiamare il 7 gennaio o l'8 gennaio", "il 7 gennaio", "2027-01-07"),
        ("discount of 10% on the 12", "10", "2027-01-10"),
    ],
)
def test_a_date_the_note_does_not_give_once_is_refused(phrase, quote, until):
    flow = companies()
    note(flow, "n1", f"Bright Field: {phrase}.")
    fields = dict(outcome="apply", understood="x", quote="Bright Field", commands=[park(until)])
    if quote:
        fields["dateQuote"] = quote
    with pytest.raises(CommandRejected):
        apply_note(flow, "n1", **fields)
    assert flow.crm.owner_notes["n1"].status == "unread"


# Duplicates


def test_a_duplicate_is_parked_for_the_longest_time_and_only_when_never_worked():
    flow = homonyms()
    with pytest.raises(CommandRejected, match="itself"):
        flow.run("park", dict(prospectId=flow.twin, reason="dup", duplicateOf=flow.twin), LATER)
    with pytest.raises(CommandRejected, match="unknown"):
        flow.run("park", dict(prospectId=flow.twin, reason="dup", duplicateOf="P-NONE"), LATER)
    result = flow.run(
        "park", dict(prospectId=flow.twin, reason="dup", duplicateOf=flow.bright), LATER
    )
    assert result["parkedUntil"] == "2028-01-06"
    assert flow.crm.parked[flow.twin].duplicate_of == flow.bright
    with pytest.raises(CommandRejected, match="duplicate"):
        flow.run("park", dict(prospectId=flow.verde, reason="dup", duplicateOf=flow.twin), LATER)
    worked = opened()
    other = add(worked, "Acme Two", "two@acme-two.example")
    with pytest.raises(CommandRejected, match="worked"):
        worked.run(
            "park", dict(prospectId=worked.buyer, reason="dup", duplicateOf=other), WEDNESDAY
        )
    assert flow.crm == rebuild(flow.ledger.values())


# confirm_notes and the report


def processed(flow, *keys):
    for key in keys:
        note(flow, key, "Bright Field signed.")
        apply_note(flow, key, outcome="ask", understood="Signed", question="Which contract?")


def test_confirm_notes_is_all_or_nothing():
    flow = companies()
    processed(flow, "n1", "n2")
    note(flow, "n3", "Corte Verde signed.")
    for keys in ([], ["n1", "n1"], ["n1", "n3"], ["n1", "unknown"]):
        with pytest.raises(CommandRejected):
            flow.run("confirm_notes", dict(messageIds=keys, receipt="r1"), LATER)
    assert not any(n.confirmed for n in flow.crm.owner_notes.values())
    flow.run("confirm_notes", dict(messageIds=["n1", "n2"], receipt="r1"), LATER)
    assert flow.crm.owner_notes["n1"].confirmed == "r1"
    with pytest.raises(CommandRejected, match="confirmed"):
        flow.run("confirm_notes", dict(messageIds=["n2"], receipt="r2"), LATER)
    assert flow.crm == rebuild(flow.ledger.values())


def test_only_the_host_confirms_notes_and_the_model_applies_them():
    with pytest.raises(CommandRejected, match="trusted"):
        Command.parse_untrusted(
            dict(commandId="c", type="confirm_notes", at=local(LATER).isoformat(), payload={})
        )
    command = dict(commandId="c", type="apply_note", at=local(LATER).isoformat(), payload={})
    assert Command.parse_untrusted(command).type == "apply_note"


def test_an_invalid_note_is_listed_for_confirmation():
    flow = companies()
    note(flow, "n1", "Bright Field signed.", direction="inbound")
    flow.run("confirm_notes", dict(messageIds=["n1"], receipt="r1"), LATER)
    assert flow.crm.owner_notes["n1"].confirmed == "r1"


REPORT_NOW = datetime(2026, 6, 15, 16, 30, tzinfo=UTC)  # 18:30 in Rome, the report slot


def execute(store, kind, payload, at=REPORT_NOW):
    command = Command.parse(
        {
            "commandId": f"{kind}:{len(store.read().ledger)}",
            "type": kind,
            "at": at.isoformat(),
            "payload": payload,
        }
    )
    return store.execute(store.read().revision, command).result


def store_note(store, key, body, at):
    execute(
        store,
        "ingest_message",
        dict(
            id=key,
            direction="outbound",
            sender=AGENT,
            to=[AGENT],
            subject="Note",
            body=body,
            at=at.isoformat(),
        ),
        at,
    )


@pytest.fixture
def host(tmp_path):
    store = Store(tmp_path)
    configure(store, RULES, REPORT_NOW)
    (tmp_path / "active").touch()
    execute(
        store,
        "add_prospect",
        {"name": "Bright Field", "contacts": [{"email": "info@brightfield.example"}]},
    )
    box = FakeMailbox(lambda: REPORT_NOW)
    return Delivery(
        store,
        EXAMPLE,
        MailBinding(RULES.profile, box),
        lambda: REPORT_NOW,
        report_mode=ReportMode.LOCAL,
    )


def test_the_report_confirms_exactly_the_notes_it_listed(host):
    store = host.store
    store_note(store, "n1", "Bright Field signed.", REPORT_NOW.replace(hour=8))
    store_note(store, "n2", "Corte Verde wants a call.", REPORT_NOW.replace(hour=9))
    store_note(store, "n3", "Lumen called.", REPORT_NOW.replace(hour=10))
    execute(
        store,
        "apply_note",
        dict(messageId="n1", outcome="ask", understood="Signed what?", question="Which contract?"),
    )
    run_report(host)
    text = (store.directory / "reports" / "2026-06-15.txt").read_text()
    assert "Owner notes unread: 2 (oldest 2026-06-15)" in text
    assert "ask | Signed what? | question: Which contract?" in text
    # Processed after the text was written: it waits for the next report.
    execute(
        store,
        "apply_note",
        dict(messageId="n2", outcome="refuse", understood="A call", wontDo=["book it"]),
    )
    host.report_mode = ReportMode.SEND
    run_report(host)
    notes = store.read().crm.owner_notes
    assert notes["n1"].confirmed.startswith("mail-")
    assert notes["n2"].confirmed is None and notes["n3"].confirmed is None
    assert store.read().crm == rebuild(store.read().ledger.values())


def test_a_crash_after_the_report_is_recorded_still_confirms_its_notes(host, monkeypatch):
    store = host.store
    store_note(store, "n1", "Bright Field signed.", REPORT_NOW.replace(hour=8))
    execute(
        store,
        "apply_note",
        dict(messageId="n1", outcome="ask", understood="Signed?", question="Which?"),
    )
    host.report_mode = ReportMode.SEND
    real = store.execute

    def crash(revision, command):
        if command.type == "confirm_notes":
            raise RuntimeError("power cut")
        return real(revision, command)

    monkeypatch.setattr(store, "execute", crash)
    with pytest.raises(RuntimeError):
        run_report(host)
    monkeypatch.setattr(store, "execute", real)
    run_report(host)
    assert store.read().crm.owner_notes["n1"].confirmed


# Queue and lanes


def test_unread_notes_are_replies_lane_work_oldest_first():
    flow = companies()
    note(flow, "n2", "Corte Verde signed.", "2027-01-06 10:00")
    note(flow, "n1", "Bright Field signed.", "2027-01-06 09:00")
    apply_note(flow, "n2", outcome="ask", understood="Signed", question="Which?")
    queue = build_queue(flow.crm, RULES, local("2027-01-06 20:30"))
    details = queue.as_json()
    assert [row["id"] for row in details["ownerNotes"]] == ["n1"]
    assert details["ownerNotes"][0]["text"] == "Bright Field signed."
    assert details["notesToConfirm"] == 1
    assert queue.owner_notes == ("n1",)
    assert choose_lane(queue) is Lane.REPLIES and details["hasWork"]
    apply_note(flow, "n1", "2027-01-06 20:31", outcome="ask", understood="x", question="y")
    queue = build_queue(flow.crm, RULES, local("2027-01-06 20:32"))
    assert queue.owner_notes == () and choose_lane(queue) is not Lane.REPLIES


def test_the_replies_lane_shows_notes_before_replies():
    from sdr_core.lanes.queue import lane_queue

    flow = companies()
    note(flow, "n1", "Bright Field signed.")
    view = lane_queue(build_queue(flow.crm, RULES, local(LATER)).as_json(), Lane.REPLIES)
    keys = list(view)
    assert keys.index("ownerNotes") < keys.index("replies")


def test_notes_survive_a_rebuild_and_older_ingests_stay_as_they_were():
    flow = companies()
    note(flow, "n1", "Bright Field signed.")
    entries = list(flow.ledger.values())
    legacy = entries[-1]
    result = {k: v for k, v in legacy.result.items() if k != "ownerNote"}
    old = [
        *entries[:-1],
        type(legacy)(legacy.command, legacy.content_fingerprint, result, legacy.revision),
    ]
    assert "n1" not in rebuild(old).owner_notes
    assert rebuild(entries) == flow.crm


def test_note_state_is_omitted_when_empty():
    assert "ownerNotes" not in encode(Flow().crm)
