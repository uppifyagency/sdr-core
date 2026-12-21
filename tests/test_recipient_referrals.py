from datetime import timedelta

import pytest
from test_delivery_cycle import ready, setup
from test_sequence import BUYER, RULES, local
from test_sequence_integration import DUE, ingest, started

from sdr_core.core.codec import decode, encode
from sdr_core.core.commands import Command, CommandRejected, rebuild
from sdr_core.core.model import CrmState
from sdr_core.core.queue import build_queue
from sdr_core.core.sequence import sequences
from sdr_core.delivery import demo
from sdr_core.delivery.mail import copy_id, prepared

OTHER = "design@acme.example"
LAST = "2027-02-12 10:00"
CITATION = "Your colleague suggested I contact you."


def queue(flow, when=DUE):
    return build_queue(flow.crm, RULES, local(when)).as_json()


def automatic(flow, **changes):
    values = dict(
        body=f"Please contact {OTHER} or staff@acme.example.",
        headers={"Auto-Submitted": "auto-replied"},
        threadId="T-first",
    )
    ingest(flow, "source", **(values | changes))


def refer(flow, address=OTHER, **changes):
    return flow.run(
        "prepare_referral",
        dict(
            outreachId="intro",
            prospectId=flow.buyer,
            messageId="source",
            to=address,
            subject="Dining room",
            body=CITATION,
            citation=CITATION,
        )
        | changes,
        DUE,
    )


def test_one_referral_per_message_including_uncertain_delivery():
    flow = started()
    automatic(flow)
    flow.sync(DUE)
    assert queue(flow)["replies"][0]["referralAddresses"] == [OTHER, "staff@acme.example"]
    refer(flow)
    refer(flow, "staff@acme.example", outreachId="alternative")
    flow.reserve("intro", DUE)
    with pytest.raises(CommandRejected):
        flow.reserve("alternative", DUE)
    flow.outcome("intro", "unknown", DUE)
    assert not queue(flow)["replies"]
    with pytest.raises(CommandRejected):
        flow.reserve("alternative", DUE)
    flow.outcome(
        "intro", "sent", DUE, dict(providerId="accepted", acceptedAt=local(DUE).isoformat())
    )
    with pytest.raises(CommandRejected):
        flow.reserve("alternative", DUE)
    assert rebuild(flow.ledger.values()) == decode(CrmState, encode(flow.crm)) == flow.crm


@pytest.mark.parametrize(
    "address",
    [
        BUYER,
        "support@acme.example",
        "sales@acme.example.invalid",
        "sales@outside.example",
        "buyer+ops@acme.example",
    ],
)
def test_explicit_address_is_insufficient(address):
    flow = started()
    automatic(flow, body=f"Contact {address}")
    with pytest.raises(CommandRejected):
        refer(flow, address)


def test_citation_and_current_text():
    flow = started()
    automatic(flow, body=f"See below\n> Please email {OTHER}", cc=["team@acme.example"])
    with pytest.raises(CommandRejected):
        refer(flow)
    with pytest.raises(CommandRejected):
        refer(flow, "team@acme.example", citation="not present")
    refer(flow, "team@acme.example")


@pytest.mark.parametrize("body", ["Unsubscribe", "Not interested.", "Please call us."])
def test_newer_inbound_blocks_reservation(body):
    flow = started()
    automatic(flow)
    refer(flow)
    later = "2027-02-05 10:02"
    ingest(flow, "later", body=body, when=later, threadId="T-first")
    flow.sync(later)
    with pytest.raises(CommandRejected):
        flow.reserve("intro", later)


def test_automatic_referral_obeys_window():
    flow = started()
    automatic(flow)
    refer(flow)
    late = "2027-02-05 23:00"
    flow.sync(late)
    assert queue(flow, late)["replies"][0]["preparedId"] is None
    with pytest.raises(CommandRejected, match="window"):
        flow.reserve("intro", late)


def register(flow, email=OTHER, source="https://acme.example/team"):
    flow.run(
        "set_second_contact",
        dict(prospectId=flow.buyer, contact=dict(email=email, source=source)),
        DUE,
    )


@pytest.mark.parametrize(
    "email,source",
    [
        (BUYER, "https://acme.example"),
        (OTHER, "https://acme.example.bad.test"),
        ("press@acme.example", "https://acme.example"),
    ],
)
def test_public_source_and_contact(email, source):
    with pytest.raises(CommandRejected):
        register(started(), email, source)


def third():
    flow = started()
    register(flow)
    flow.send("second", flow.buyer, BUYER, 2, DUE)
    flow.sync(LAST)
    return flow


def test_switch_preserves_sequence_and_uses_new_envelope():
    flow = third()
    row = queue(flow, LAST)["followUps"][0]
    assert (row["email"], row["firstRecipient"], row["threadId"]) == (OTHER, BUYER, "T-first")
    with pytest.raises(CommandRejected):
        flow.prepare("third", flow.buyer, BUYER, 3, LAST)
    with pytest.raises(CommandRejected):
        flow.prepare("third", flow.buyer, OTHER, 3, LAST)
    flow.prepare("third", flow.buyer, OTHER, 3, LAST, subject="New idea")
    assert queue(flow, LAST)["followUps"][0]["preparedId"] == "third"
    flow.reserve("third", LAST)
    assert prepared(RULES.profile.mailboxes.send, flow.crm.outbox["third"], None).thread is None
    flow.outcome("third", "sent", LAST, dict(providerId="new", acceptedAt=local(LAST).isoformat()))
    views = sequences(flow.crm)
    assert list(views) == [BUYER] and views[BUYER].status == "completed"
    assert rebuild(flow.ledger.values()) == flow.crm


def test_no_fallback_after_company_stop():
    flow = third()
    flow.prepare("third", flow.buyer, OTHER, 3, LAST, subject="New idea")
    ingest(flow, "stop", sender="else@acme.example", body="Unsubscribe", when=LAST)
    assert not queue(flow, LAST)["followUps"]
    with pytest.raises(CommandRejected):
        flow.reserve("third", LAST)


def test_delivery_uses_fresh_thread_and_replays(tmp_path):
    ready(tmp_path)
    service, box = setup(tmp_path)
    service.dispatch("first")
    later = demo.NOW + timedelta(days=1)
    service.clock = lambda: later
    box._clock = service.clock
    target = "team@" + box.sent[0].to.split("@")[1]
    incoming = box.deliver(
        service.mail.sender,
        "INBOX",
        message_id="<intro@glass-bay.example>",
        sender=(box.sent[0].to,),
        to=(service.mail.sender,),
        date=later,
        in_reply_to=box.sent[0].message_id,
        body=f"Please email {target}",
        subject="Dining room",
    )
    service.sync()
    snap = service.store.read()
    service.store.execute(
        snap.revision,
        Command(
            "intro",
            "prepare_referral",
            later,
            dict(
                outreachId="forward",
                prospectId=snap.crm.outbox["first"].prospect_id,
                messageId=copy_id(incoming.message_id),
                to=target,
                subject="Room design",
                body=CITATION,
                citation=CITATION,
            ),
        ),
    )
    assert service.cycle(demo.offline()).status == "completed"
    assert box.sent[1].to == target and box.sent[1].thread is None
    snap = service.store.read()
    assert rebuild(snap.ledger.values()) == snap.crm


def test_unknown_switch_never_falls_back_to_first():
    flow = third()
    flow.prepare("third", flow.buyer, OTHER, 3, LAST, subject="New idea")
    flow.reserve("third", LAST)
    flow.outcome("third", "unknown", LAST)
    assert not queue(flow, LAST)["followUps"]
    with pytest.raises(CommandRejected):
        flow.prepare("fallback", flow.buyer, BUYER, 3, LAST)


def test_switch_requires_proof_and_dispatches_to_the_actual_address(tmp_path):
    from sdr_core.delivery.evidence import follow_evidence

    ready(tmp_path)
    service, box = setup(tmp_path)
    service.dispatch("first")
    first = box.sent[0]
    target = "team@glass-bay.example"

    def run(kind, **payload):
        snap = service.store.read()
        pid = snap.crm.outbox["first"].prospect_id
        service.store.execute(
            snap.revision,
            Command(
                kind + str(snap.revision), kind, service.clock(), dict(prospectId=pid, **payload)
            ),
        )

    run("set_second_contact", contact=dict(email=target, source="https://glass-bay.example/team"))
    for days in (4, 11):
        service.clock = lambda days=days: demo.NOW + timedelta(days=days)
        box._clock = service.clock
        service.sync()
        if days == 4:
            run("prepare_step", outreachId="two", to=first.to, step=2, body="Can I send a sketch?")
            service.dispatch("two")
    snap = service.store.read()
    row = build_queue(snap.crm, RULES, service.clock()).as_json()["followUps"][0]
    assert row["email"] == target
    assert follow_evidence(snap, row)["firstSend"]["body"] == first.body
    assert not follow_evidence(snap, row | {"firstRecipient": target})
    run(
        "prepare_step",
        outreachId="three",
        to=target,
        step=3,
        subject="Dining room",
        body="This is my last note.",
        farewell="This is my last note.",
    )
    service.dispatch("three")
    assert box.sent[-1].to == target and box.sent[-1].thread is None
    snap = service.store.read()
    assert rebuild(snap.ledger.values()) == snap.crm


def test_unlinked_review_and_late_suppression_block_referrals():
    for reason in ("review", "suppression"):
        flow = started()
        automatic(flow)
        refer(flow)
        if reason == "review":
            ingest(
                flow, "possible", sender="sales@acme.example", inReplyTo=None, body="Can we talk?"
            )
        else:
            flow.run(
                "suppress_recipient",
                dict(address="design+tag@acme.example", reason="opt_out", evidence="Stop"),
                DUE,
            )
        flow.sync(DUE)
        assert not any(row.get("referralAddresses") for row in queue(flow)["replies"])
        with pytest.raises(CommandRejected):
            flow.reserve("intro", DUE)


def test_referral_receipt_counts_once_without_contact_details():
    import json

    from sdr_core.core.report import anonymous_metrics, report

    flow = started()
    automatic(flow)
    refer(flow)
    flow.sync(DUE)
    flow.reserve("intro", DUE)
    flow.outcome("intro", "sent", DUE, dict(providerId="new", acceptedAt=local(DUE).isoformat()))
    data = report(flow.crm, RULES.profile, local(DUE))
    assert data["dailyActivity"]["referrals"] == 1
    assert data["dailyActivity"]["emailReplies"] == 0
    metrics = anonymous_metrics(flow.crm, local(DUE))
    assert metrics["acceptedByStep"]["referral"] == 1
    assert OTHER not in json.dumps(metrics) and CITATION not in json.dumps(metrics)
    ingest(flow, "answer", sender=OTHER, threadId="new")
    assert flow.crm.messages["answer"].prospect_ids == (flow.buyer,)


def test_a_failed_attempt_releases_the_referral():
    flow = started()
    automatic(flow)
    refer(flow)
    flow.sync(DUE)
    flow.reserve("intro", DUE)
    flow.outcome("intro", "failed", DUE)
    refer(flow, "staff@acme.example", outreachId="another")
    flow.reserve("another", DUE)


def test_noncommercial_notice_needs_an_explicit_operator_draft():
    flow = started()
    ingest(flow, "source", subject="Newsletter", body=f"Contact {OTHER}", inReplyTo=None)
    flow.sync(DUE)
    row = queue(flow)["replies"][0]
    assert row["category"] == "non_commercial" and row["preparedId"] is None
    assert row["referralAddresses"] == [OTHER]
    refer(flow)
    assert queue(flow)["replies"][0]["preparedId"] == "intro"
    flow.run("resolve_non_commercial", dict(messageId="source", evidence="Only a signature"), DUE)
    with pytest.raises(CommandRejected):
        flow.reserve("intro", DUE)


@pytest.mark.parametrize(
    "changes",
    [
        dict(body=f"Not interested. Contact {OTHER}"),
        dict(body=f"Unsubscribe. Contact {OTHER}"),
        dict(isDeliveryReport=True),
        dict(sender="other@unknown.example", threadId=None, inReplyTo=None),
    ],
)
def test_automatic_header_does_not_override_a_stop_or_missing_link(changes):
    flow = started()
    automatic(flow, **changes)
    with pytest.raises(CommandRejected):
        refer(flow)


def test_primary_skip_stops_alternate_and_keeps_the_draft():
    flow = third()
    flow.prepare("third", flow.buyer, OTHER, 3, LAST, subject="New idea")
    flow.run(
        "skip_follow_up", dict(prospectId=flow.buyer, email=BUYER, reason="Review tomorrow"), LAST
    )
    assert not queue(flow, LAST)["followUps"]
    with pytest.raises(CommandRejected, match="skipped"):
        flow.reserve("third", LAST)
    with pytest.raises(CommandRejected, match="skipped"):
        flow.prepare("later", flow.buyer, OTHER, 3, LAST, subject="New idea")
    monday = "2027-02-15 10:00"
    flow.sync(monday)
    assert queue(flow, monday)["followUps"][0]["preparedId"] == "third"
    assert rebuild(flow.ledger.values()) == flow.crm


def new_envelope(tmp_path, monkeypatch, route):
    from test_sent_copy import World, story

    world = World(tmp_path, monkeypatch, "gmail", lost=False)
    if route == "referral":
        story(world, "1")
        world.wait(days=1)
        message = world.mail(
            body=f"Please contact {OTHER}",
            subject="Out of office",
            answers=world.sent[0].message_id,
        )
        world.scan()
        world.run(
            "prepare_referral",
            outreachId="new",
            prospectId=world.pid,
            to=OTHER,
            messageId=copy_id(message),
            subject="Dining room",
            body=CITATION,
            citation=CITATION,
        )
    else:
        story(world, "2")
        world.wait(days=7)
        world.run(
            "set_second_contact",
            prospectId=world.pid,
            contact=dict(email=OTHER, source="https://acme.example/team"),
        )
        world.run(
            "prepare_step",
            outreachId="new",
            prospectId=world.pid,
            to=OTHER,
            step=3,
            subject="Room acoustics",
            body="My last note.",
            farewell="My last note.",
        )
    return world


@pytest.mark.parametrize("route", ["referral", "third"])
@pytest.mark.parametrize("proof", ["matching", "conflict", "absent"])
def test_authoritative_scan_checks_actual_recipient(tmp_path, monkeypatch, route, proof):
    from test_sent_copy import ADAPTERS, READERS
    from test_sent_recovery import other

    from sdr_core.delivery.binding import MailBinding

    world = new_envelope(tmp_path, monkeypatch, route)
    world.provider.lost = True
    world.provider.files = proof == "matching"
    world.dispatch("new")
    assert world.provider.sent[-1].to == OTHER and world.provider.sent[-1].thread is None
    world.service.mail = MailBinding(
        RULES.profile, ADAPTERS["gmail"], READERS, authoritative_sent=True
    )
    world.wait(hours=2)
    if proof == "conflict":
        other(world, bcc=("design+tag@acme.example",))
    elif proof == "absent":
        other(world)
    world.scan()
    expected = {"matching": "sent", "conflict": "unknown", "absent": "failed"}
    assert world.row("new").status == expected[proof]
    snap = world.store.read()
    assert rebuild(snap.ledger.values()) == snap.crm


@pytest.mark.parametrize("route", ["referral", "third"])
def test_dispatch_scans_for_new_company_stop(tmp_path, monkeypatch, route):
    world = new_envelope(tmp_path, monkeypatch, route)
    before = len(world.provider.sent)
    world.mail(sender="director@acme.example", body="Unsubscribe")
    with pytest.raises(CommandRejected):
        world.dispatch("new")
    assert len(world.provider.sent) == before and not world.row("new").attempts


@pytest.mark.parametrize("route", ["referral", "third"])
def test_dispatch_rechecks_outreach_window_after_reservation(tmp_path, monkeypatch, route):
    world = new_envelope(tmp_path, monkeypatch, route)
    before = len(world.provider.sent)
    execute = world.store.execute

    def close_window(revision, command):
        result = execute(revision, command)
        if command.type == "reserve":
            world.now = world.now.replace(hour=23)
        return result

    monkeypatch.setattr(world.store, "execute", close_window)
    with pytest.raises(CommandRejected, match="window"):
        world.dispatch("new")
    assert len(world.provider.sent) == before
    assert world.service.reconcile("new") == "unknown"


def close(flow, **changes):
    return flow.run(
        "close_sequence",
        dict(prospectId=flow.buyer, email=BUYER, reason="No further outreach planned") | changes,
        DUE,
    )


def test_close_retires_earlier_automatic_referrals_and_prepared_steps():
    flow = started()
    flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    automatic(flow, when="2027-02-05 09:59")
    flow.sync(DUE)
    refer(flow)
    assert queue(flow)["replies"][0]["preparedId"] == "intro"
    close(flow)
    assert not queue(flow)["replies"] and not queue(flow)["followUps"]
    for key in ("intro", "second"):
        with pytest.raises(CommandRejected, match="closed"):
            flow.reserve(key, DUE)
    with pytest.raises(CommandRejected, match="closed"):
        refer(flow, outreachId="again")
    assert rebuild(flow.ledger.values()) == decode(CrmState, encode(flow.crm)) == flow.crm


def test_closure_does_not_suppress_new_mail():
    flow = started()
    close(flow)
    automatic(flow, when="2027-02-05 10:01")
    later = "2027-02-05 10:02"
    flow.sync(later)
    assert queue(flow, later)["replies"][0]["referralAddresses"][0] == OTHER
    ingest(flow, "question", when=later, threadId="T-first")
    assert any(row["id"] == "question" for row in queue(flow, later)["replies"])


def test_close_requires_reason_correct_sequence_and_no_open_attempt():
    flow = started()
    automatic(flow)
    flow.sync(DUE)
    for changes in (dict(reason=" "), dict(email=OTHER), dict(prospectId="other")):
        with pytest.raises(CommandRejected):
            close(flow, **changes)
    refer(flow)
    flow.reserve("intro", DUE)
    with pytest.raises(CommandRejected):
        close(flow)


def test_read_and_dismiss_emergency_only_notice_with_evidence():
    from test_read_message import read

    flow = started()
    body = f"For emergencies only contact {OTHER}."
    automatic(flow, body=body)
    flow.sync(DUE)
    key = queue(flow)["replies"][0]["id"]
    assert read(flow, key)["message"]["body"] == body
    with pytest.raises(CommandRejected):
        flow.run("resolve_non_commercial", dict(messageId=key, evidence=" "), DUE)
    flow.run("resolve_non_commercial", dict(messageId=key, evidence=body), DUE)
    assert not queue(flow)["replies"]
    with pytest.raises(CommandRejected):
        refer(flow)
    assert rebuild(flow.ledger.values()) == flow.crm


@pytest.mark.parametrize("conflict", [False, True])
def test_exact_referral_copy_and_later_answer(tmp_path, monkeypatch, conflict):
    world = new_envelope(tmp_path, monkeypatch, "referral")
    world.provider.lost = True
    world.dispatch("new")
    if conflict:
        world.run(
            "add_prospect",
            name="Other",
            contacts=[dict(email=OTHER)],
            country="IT",
            segment="restaurants",
        )
    assert world.status("new") == ("unknown" if conflict else "sent")
    if not conflict:
        world.wait(hours=1)
        key = world.mail(sender=OTHER, answers=world.sent[-1].message_id)
        world.scan()
        assert world.crm.messages[copy_id(key)].prospect_ids == (world.pid,)
        assert world.crm.deals[world.pid].reply_to == copy_id(key)
    snap = world.store.read()
    assert rebuild(snap.ledger.values()) == snap.crm


def test_noncommercial_referral_does_not_hold_a_later_human_reply():
    flow = started()
    ingest(flow, "source", subject="Newsletter", body=f"Contact {OTHER}", inReplyTo=None)
    flow.sync(DUE)
    refer(flow)
    assert queue(flow)["replies"][0]["category"] == "non_commercial"
    close(flow)
    assert not queue(flow)["replies"]
    with pytest.raises(CommandRejected, match="closed"):
        flow.reserve("intro", DUE)
    later = "2027-02-05 10:03"
    ingest(flow, "human", when=later, threadId="T-first", body="May I see the details?")
    flow.sync(later)
    assert [(row["id"], row["state"]) for row in queue(flow, later)["replies"]] == [
        ("human", "agent")
    ]
    flow.run(
        "prepare_reply",
        dict(
            outreachId="response",
            prospectId=flow.buyer,
            messageId="human",
            to=BUYER,
            body="The survey takes one morning. Which room would you like to start with?",
        ),
        later,
    )
    flow.reserve("response", later)
    assert rebuild(flow.ledger.values()) == flow.crm


def test_referral_copy_rechecks_associations_after_interrupted_scan(tmp_path, monkeypatch):
    world = new_envelope(tmp_path, monkeypatch, "referral")
    world.provider.lost = True
    world.dispatch("new")
    with monkeypatch.context() as patch:
        patch.setattr("sdr_core.delivery.inbox.close_from_copy", lambda *args: None)
        world.service.sync()
    key = copy_id(world.sent[-1].message_id)
    assert world.crm.messages[key].prospect_ids == (world.pid,)
    world.run(
        "add_prospect",
        name="Other",
        contacts=[dict(email=OTHER)],
        country="IT",
        segment="restaurants",
    )
    assert world.status("new") == "unknown"
