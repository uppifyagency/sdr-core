import dataclasses
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest
from samples import research

from sdr_core.core.codec import DecodeError, decode, encode
from sdr_core.core.model import (
    Attempt,
    AttemptId,
    AttemptOutcome,
    Category,
    Classification,
    Contact,
    CrmState,
    Direction,
    Dossier,
    EmailAddress,
    ErasureTask,
    ErasureTaskId,
    FollowUpPause,
    Message,
    MessageId,
    Outreach,
    OutreachId,
    OutreachStatus,
    Prospect,
    ProspectId,
    Receipt,
    Reply,
    SegmentId,
    SendingPolicy,
    SequenceStep,
    Stage,
    Suppression,
    SuppressionReason,
    ThreadId,
)

AT = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)

CONTACT = Contact(EmailAddress("buyer@acme.example"), name="Ada", role="CTO")
PROSPECT = Prospect(
    id=ProspectId("P-1"),
    name="Acme",
    contacts=(CONTACT, Contact(EmailAddress("ops@acme.example"))),
    created_at=AT,
    stage=Stage.CONTACTED,
    website="https://acme.example",
    country="IT",
    segment=SegmentId("saas"),
)
MESSAGE = Message(
    id=MessageId("M-1"),
    direction=Direction.INBOUND,
    sender=EmailAddress("buyer@acme.example"),
    to=(EmailAddress("agent@seller.test"),),
    subject="Re: hello",
    at=AT.astimezone(timezone(timedelta(hours=1))),
    cc=(EmailAddress("ops@acme.example"),),
    thread_id=ThreadId("T-1"),
    prospect_ids=(ProspectId("P-1"),),
)
DOSSIER = Dossier(research(), {"need": "uncovered", "access": "decision_maker"}, AT)
ATTEMPT = Attempt(AttemptId("A-1"), AT, AttemptOutcome.SENT, AT)
RECEIPT = Receipt(MessageId("G-1"), AT, ThreadId("T-1"))
PAUSE = FollowUpPause(AT, "holiday season")
POLICY = SendingPolicy(
    timezone="Europe/Rome",
    workdays=(0, 1, 2, 3, 4),
    national_holidays=("IT",),
    closures=("12-24", "2027-08-16"),
    window_start="09:00",
    window_end="19:00",
    step_days=(0, 4, 11),
    daily_ramp=(15, 25),
    ramp_restart_idle_workdays=5,
    per_domain_daily=2,
    mailbox_freshness_minutes=60,
    burst_limit=4,
    burst_window_minutes=10,
    shared_domains=("webmail.example",),
)


def outreach(purpose):
    return Outreach(
        id=OutreachId("O-1"),
        prospect_id=ProspectId("P-1"),
        to=EmailAddress("buyer@acme.example"),
        subject="Hello",
        body="Body",
        purpose=purpose,
        content_hash="abc",
        created_at=AT,
        status=OutreachStatus.SENT,
        attempts=(ATTEMPT,),
        thread_id=ThreadId("T-1"),
        receipt=RECEIPT,
    )


CLASSIFICATION = Classification(
    MESSAGE.id,
    Category.OPT_OUT,
    "erasure request in the current text",
    (MESSAGE.sender,),
    erasure_request="delete my data",
)
SUPPRESSION = Suppression(
    MESSAGE.sender, SuppressionReason.OPT_OUT, "M-1", AT, message_id=MESSAGE.id
)
ERASURE_TASK = ErasureTask(
    ErasureTaskId("E-1"),
    MESSAGE.sender,
    (PROSPECT.id,),
    "delete my data",
    AT,
    message_id=MESSAGE.id,
    closed_at=AT,
    outcome="Erased from every system.",
)
STATE = CrmState(
    prospects={PROSPECT.id: PROSPECT},
    messages={MESSAGE.id: MESSAGE},
    outbox={OutreachId("O-1"): outreach(Reply(MessageId("M-1")))},
    classifications={MESSAGE.id: CLASSIFICATION},
    suppressions={SUPPRESSION.address: SUPPRESSION},
    erasure_tasks={ERASURE_TASK.id: ERASURE_TASK},
)


def roundtrip(value):
    return decode(type(value), json.loads(json.dumps(encode(value))))


@pytest.mark.parametrize(
    "value",
    [
        CONTACT,
        PROSPECT,
        MESSAGE,
        ATTEMPT,
        CLASSIFICATION,
        SUPPRESSION,
        ERASURE_TASK,
        SequenceStep(2),
        Reply(MessageId("M-1")),
        outreach(SequenceStep(1)),
        outreach(Reply(MessageId("M-1"))),
        RECEIPT,
        PAUSE,
        POLICY,
        STATE,
        dataclasses.replace(STATE, policy=POLICY, mailbox_synced_at=AT, follow_up_pause=PAUSE),
        CrmState(),
        DOSSIER,
        dataclasses.replace(PROSPECT, dossier=DOSSIER),
    ],
    ids=lambda value: type(value).__name__,
)
def test_every_model_type_roundtrips(value):
    assert roundtrip(value) == value


def test_encoding_uses_camel_case_keys_and_plain_values():
    encoded = encode(PROSPECT)
    assert encoded["createdAt"] == "2026-12-12T10:00:00+00:00"
    assert encoded["stage"] == "contacted"
    assert type(encoded["id"]) is str


def test_tagged_union_carries_its_kind():
    encoded = encode(outreach(Reply(MessageId("M-1"))))
    assert encoded["purpose"] == {"kind": "reply", "messageId": "M-1"}
    encoded["purpose"] = {"kind": "step", "number": 3}
    assert decode(Outreach, encoded).purpose == SequenceStep(3)
    encoded["purpose"] = {"kind": "other", "number": 3}
    with pytest.raises(DecodeError, match=r"\$\.purpose\.kind"):
        decode(Outreach, encoded)


def test_timezone_naive_datetime_is_rejected():
    data = encode(ATTEMPT) | {"reservedAt": "2026-12-12T10:00:00"}
    with pytest.raises(DecodeError, match=r"\$\.reservedAt: timestamp must carry a timezone"):
        decode(Attempt, data)


def test_unknown_key_is_rejected_with_its_path():
    data = encode(STATE)
    data["prospects"]["P-1"]["contacts"][0]["phone"] = "1"
    with pytest.raises(DecodeError, match=r"\$\.prospects\.P-1\.contacts\[0\]\.phone: unknown key"):
        decode(CrmState, data)


def test_invalid_value_names_its_path():
    data = encode(STATE)
    data["prospects"]["P-1"]["contacts"][0]["email"] = "not-an-email"
    with pytest.raises(DecodeError, match=r"\$\.prospects\.P-1\.contacts\[0\]\.email"):
        decode(CrmState, data)


def test_bool_is_not_accepted_as_int():
    with pytest.raises(DecodeError, match="expected an integer"):
        decode(SequenceStep, {"number": True})


def test_missing_key_without_default_is_rejected():
    with pytest.raises(DecodeError, match=r"\$\.number: missing key"):
        decode(SequenceStep, {})


def test_invariants_run_after_decoding():
    with pytest.raises(DecodeError, match="at least 1"):
        decode(SequenceStep, {"number": 0})


def test_unsupported_annotation_is_a_type_error():
    @dataclass(frozen=True)
    class Odd:
        values: list[int]

    with pytest.raises(TypeError, match="unsupported annotation"):
        decode(Odd, {"values": [1]})
