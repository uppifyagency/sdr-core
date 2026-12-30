"""A refusal in an automatic reply blocks nobody, but nothing goes out before it is read."""

import pytest
from drive import Crm
from test_qualification import AUTO, AUTO_RULES, begun, queue, rules, study
from test_sequence import BUYER, Flow
from test_sequence_integration import DUE, ingest, started
from test_statechart import QUESTION, THREAD, TUESDAY, accept, answer

from sdr_core.core.activity import StepDeferred
from sdr_core.core.model import CommandRejected
from sdr_core.core.suppression import is_suppressed

AWAY = "I am out of the office until Monday."
REFUSED = AWAY + "\n\nWe are not interested in this offer, thank you."
NO_EMPTY_HOLD = rules(lambda dossier: dossier["follow_up"].update(hold_after=[]))
NUDGE_DAY = "2027-02-10 10:00"

SIGNS = [
    pytest.param(dict(headers=AUTO), id="header"),
    pytest.param(dict(subject="Automatic reply: Dining room"), id="subject"),
    pytest.param(dict(body="This is an automated reply. " + REFUSED), id="body"),
    pytest.param(
        dict(subject="Fuori ufficio", body="Sono fuori ufficio. Non siamo interessati, grazie."),
        id="italian",
    ),
]


@pytest.mark.parametrize("sign", SIGNS)
def test_a_refusal_in_an_automatic_reply_halts_the_sequence_without_blocking(sign):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER, thread="t1")
    result = crm.ingest("m1", **({"body": REFUSED, "threadId": "t1"} | sign))
    assert result["category"] == "needs_review"
    assert "refusal" in crm.state.classifications["m1"].evidence
    assert crm.status("O1").value == "stopped"
    assert is_suppressed(crm.state, BUYER) is None


@pytest.mark.parametrize(
    "body",
    [
        "Please remove me from your mailing list.",
        "Non scriveteci più.",
        "Ne nous contactez plus.",
        "Stop",
    ],
)
def test_an_opt_out_in_an_automatic_reply_still_blocks(body):
    crm = Crm()
    crm.prospect(BUYER)
    assert crm.ingest("m1", AWAY + "\n\n" + body, headers=AUTO)["category"] == "opt_out"
    assert is_suppressed(crm.state, BUYER) == "opt_out"


@pytest.mark.parametrize(
    "body",
    [
        AWAY,
        AWAY + " This mailbox is not monitored, please do not reply to this email.",
        AWAY + "\n\nTo unsubscribe from our newsletter, click here.",
        "Sono fuori ufficio fino a lunedì. Non rispondere a questa email.",
        "Je suis absent jusqu'à lundi. Merci de ne pas répondre à ce message.",
        "Estoy fuera de la oficina hasta el lunes. Por favor, no responda a este correo.",
        AWAY + " For urgent matters write to desk@acme.example.",
    ],
)
def test_a_mailbox_notice_stays_a_silent_automatic_reply(body):
    crm = Crm()
    prospect = crm.prospect(BUYER)
    crm.outreach("O1", prospect, BUYER, thread="t1")
    assert crm.ingest("m1", body, threadId="t1", headers=AUTO)["category"] == "auto_reply"
    assert crm.status("O1").value == "ready"


@pytest.mark.parametrize(
    ("subject", "headers", "body", "category"),
    [
        ("Re: Automatic reply: Dining room", {}, "Not interested, thanks.", "refusal"),
        ("RE: Out of office", {}, "Thanks, we can talk on Monday.", "reply"),
        ("AW: Abwesenheitsnotiz", {}, "Thanks, we can talk on Monday.", "reply"),
        ("Re: Automatic reply: Dining room", AUTO, AWAY, "auto_reply"),
        ("Automatic reply: Re: Dining room", {}, AWAY, "auto_reply"),
    ],
)
def test_someone_who_answers_an_automatic_reply_is_a_person(subject, headers, body, category):
    crm = Crm()
    crm.prospect(BUYER)
    result = crm.ingest("m1", body, subject=subject, headers=headers)
    assert result["category"] == category


def refused_after_the_first_step(profile=None):
    flow = begun(profile)
    ingest(flow, "away", body=REFUSED, headers=AUTO, threadId=THREAD)
    flow.sync(DUE)
    return flow


def review_rows(data):
    return [(row["id"], row["category"]) for row in data["replies"]]


@pytest.mark.parametrize(
    "profile",
    [None, NO_EMPTY_HOLD, AUTO_RULES],
    ids=["example profile", "no hold", "automatic reply hold"],
)
def test_no_follow_up_goes_out_before_someone_reads_the_refusal(profile):
    flow = refused_after_the_first_step(profile)
    data = queue(flow)
    assert data["followUps"] == []
    assert review_rows(data) == [("away", "needs_review")]
    with pytest.raises((CommandRejected, StepDeferred)):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)
    # A new dossier is no reading of the mail.
    study(flow, flow.buyer, "2027-02-05 10:05")
    flow.sync("2027-02-05 10:05")
    assert queue(flow, "2027-02-05 10:05")["followUps"] == []


def test_once_read_as_a_mere_notice_the_sequence_goes_on():
    flow = refused_after_the_first_step()
    evidence = "Read in full: a footer, nobody wrote it."
    flow.run("resolve_non_commercial", dict(messageId="away", evidence=evidence), DUE)
    data = queue(flow)
    assert [row["step"] for row in data["followUps"]] == [2]
    assert data["replies"] == []


def test_an_open_deal_sends_no_reminder_over_the_refusal():
    flow = started()
    ingest(flow, "inquiry", body=QUESTION, threadId=THREAD, when=TUESDAY)
    flow.sync(DUE)
    answer(flow, "inquiry")
    accept(flow, "answer")
    assert queue(flow, NUDGE_DAY)["deals"]["reminders"]
    ingest(flow, "away", body=REFUSED, headers=AUTO, threadId=THREAD, when="2027-02-09 09:00")
    flow.sync(NUDGE_DAY)
    data = queue(flow, NUDGE_DAY)
    assert data["deals"]["reminders"] == []
    assert ("away", "needs_review") in review_rows(data)


def test_a_refusal_after_the_last_step_is_still_read():
    flow = started()
    flow.run("close_sequence", dict(prospectId=flow.buyer, email=BUYER, reason="Done."), DUE)
    ingest(flow, "away", body=REFUSED, headers=AUTO, threadId=THREAD)
    flow.sync(DUE)
    assert review_rows(queue(flow)) == [("away", "needs_review")]


def test_a_refusal_from_an_unknown_address_holds_the_first_contact():
    flow = Flow()
    sender = "owner@bistro.example"
    ingest(flow, "away", sender, REFUSED, headers=AUTO, inReplyTo=None, subject="Out of office")
    pid = flow.prospect(sender, "2027-02-05 09:00")
    flow.research(pid, "2027-02-05 09:30")
    flow.sync(DUE)
    data = queue(flow)
    assert data["newContacts"] == []
    assert review_rows(data) == [("away", "needs_review")]
    assert is_suppressed(flow.crm, sender) is None


def test_once_read_as_a_refusal_the_buyer_hears_nothing_more():
    flow = refused_after_the_first_step()
    evidence = "Read in full: the buyer refuses."
    block = dict(address=BUYER, reason="refusal", evidence=evidence)
    flow.run("suppress_recipient", block, DUE)
    flow.run("resolve_non_commercial", dict(messageId="away", evidence=evidence), DUE)
    data = queue(flow, "2027-02-12 10:00")
    assert data["followUps"] == [] and data["replies"] == []
    with pytest.raises(CommandRejected, match="suppressed"):
        flow.prepare("second", flow.buyer, BUYER, 2, DUE)
