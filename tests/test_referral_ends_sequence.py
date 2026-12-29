"""A referral accepted for a colleague ends the follow-ups to the first address."""

import pytest
from samples import research
from test_qualification import rules
from test_recipient_referrals import automatic, refer
from test_sequence import BUYER, CHOICES, local
from test_sequence_integration import DUE, START, ingest, started

from sdr_core.core.codec import encode
from sdr_core.core.model import CommandRejected, EmailAddress
from sdr_core.core.queue import build_queue
from sdr_core.core.sequence import SequenceStatus, sequence_of

AUTO_HOLD = rules(lambda d: d["follow_up"].update(hold_after=["failed_attempt", "auto_reply"]))
LATER = "2027-02-05 11:00"


def queue(flow, when=DUE):
    return build_queue(flow.crm, flow.crm.operations, local(when)).as_json()


def accepted(flow, key="intro", when=DUE):
    flow.reserve(key, when)
    receipt = dict(providerId=f"G-{key}", acceptedAt=local(when).isoformat())
    flow.outcome(key, "sent", when, receipt)


def status(flow):
    return sequence_of(flow.crm, EmailAddress(BUYER)).status


def ended(flow, when=DUE):
    """Nothing to send or study for the first address: the referral is the outcome."""
    flow.sync(when)
    data = queue(flow, when)
    assert status(flow) == SequenceStatus.REFERRED
    assert data["followUps"] == [] and data["toResearch"] == []
    assert data["deferred"]["followUp"]["counts"] == {}
    assert data["stopped"]["followUp"] == {"referred": 1}
    with pytest.raises(CommandRejected, match="referred"):
        flow.prepare("second", flow.buyer, BUYER, 2, when)


def referred(flow):
    flow.sync(DUE)
    refer(flow)
    return flow


def test_a_referral_from_an_automatic_reply_ends_the_first_sequence():
    flow = started()
    automatic(flow, when="2027-02-05 09:00")
    accepted(referred(flow))
    ended(flow)


def test_a_referral_from_a_non_commercial_notice_ends_it_too():
    flow = started()
    ingest(flow, "source", subject="Newsletter", body="Contact design@acme.example", inReplyTo=None)
    accepted(referred(flow))
    ended(flow)
    flow.run("resolve_non_commercial", dict(messageId="source", evidence="A signature"), DUE)
    ended(flow)


def test_a_dossier_that_lifts_the_hold_does_not_reopen_it():
    flow = started()
    flow.run("configure_operations", encode(AUTO_HOLD), START)
    automatic(flow, when="2027-02-05 09:00")
    accepted(referred(flow))
    payload = dict(prospectId=flow.buyer, research=encode(research()), choices=CHOICES)
    flow.run("record_dossier", payload, LATER)
    ended(flow, LATER)


def test_a_referral_sent_after_the_hold_was_lifted_ends_it():
    flow = started()
    flow.run("configure_operations", encode(AUTO_HOLD), START)
    automatic(flow, when="2027-02-05 09:00")
    flow.sync(DUE)
    payload = dict(prospectId=flow.buyer, research=encode(research()), choices=CHOICES)
    flow.run("record_dossier", payload, "2027-02-05 09:30")
    assert [row["prospectId"] for row in queue(flow)["followUps"]] == [flow.buyer]
    refer(flow)
    accepted(flow)
    ended(flow)


@pytest.mark.parametrize("outcome", [None, "unknown", "failed"])
def test_a_referral_not_accepted_ends_nothing(outcome):
    flow = started()
    automatic(flow, when="2027-02-05 09:00")
    referred(flow)
    if outcome:
        flow.reserve("intro", DUE)
        flow.outcome("intro", outcome, DUE)
    assert status(flow) == SequenceStatus.ACTIVE
    if outcome is None:
        assert [row["prospectId"] for row in queue(flow)["followUps"]] == [flow.buyer]


def test_mail_before_the_first_send_ends_nothing():
    flow = started()
    automatic(flow, when="2027-02-01 09:00")
    accepted(referred(flow))
    assert status(flow) == SequenceStatus.ACTIVE
