from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from samples import AT, research

from sdr_core.core import experiments as exp
from sdr_core.core.codec import decode, encode
from sdr_core.core.experiment_types import DeclareExperiment, Variant
from sdr_core.core.model import (
    CommandRejected,
    Contact,
    CrmState,
    Dossier,
    EmailAddress,
    Outreach,
    OutreachId,
    Prospect,
    ProspectId,
    SegmentId,
    SequenceStep,
    Stage,
)
from sdr_core.profile import load_profile

PROFILE = load_profile(Path(__file__).resolve().parents[1] / "profiles/corvino-labs")
FACT = Variant("fact", "Open with a precise detail.")
ASK = Variant("ask", "Ask about the new dining room.")
SPEC = DeclareExperiment("trial", "opening", (FACT, ASK))
LABELS = {"opening": "fact", "subject": "detail", "closing": "permission"}


def prospect(index, segment="restaurants"):
    return Prospect(
        ProspectId(f"p{index}"),
        f"Test {index}",
        (Contact(EmailAddress(f"room{index}@places.example")),),
        AT,
        segment=SegmentId(segment),
        dossier=Dossier(research(), {}, AT),
    )


def draft(p):
    return Outreach(
        OutreachId(f"o-{p.id}"),
        p.id,
        p.contacts[0].email,
        "Room",
        "Example",
        SequenceStep(1),
        "hash",
        AT,
        labels=LABELS,
    )


def start(*prospects):
    crm = CrmState(prospects={p.id: p for p in prospects})
    admitted = exp.admit_experiment(crm, PROFILE, SPEC, tuple(crm.prospects))
    return exp.declare(crm, admitted, AT)[0]


def test_balanced_persistent_and_only_eligible():
    first = prospect(1)
    second = prospect(2)
    third = prospect(3, "offices")
    crm = start(
        first,
        second,
        third,
        replace(prospect(4), stage=Stage.CONTACTED),
        replace(prospect(5), dossier=None),
    )
    assert decode(CrmState, encode(crm)) == crm
    original = crm.experiments[0].assignments
    assert {key: a.label for key, a in original.items()} == {
        "p1": "fact",
        "p2": "ask",
        "p3": "fact",
    }
    assert exp.assign(crm, second) == crm
    new = exp.assign(crm, prospect(6, "offices"))
    assert new.experiments[0].assignments["p6"].label == "ask"
    assert "p6" not in original
    assert exp.arms_of(exp.active(new), second)["opening"] == {
        "experiment": "trial",
        "label": "ask",
        "rule": ASK.rule,
    }


def test_validation_replacement_and_history():
    crm = start(prospect(1))
    with pytest.raises(CommandRejected, match="already used"):
        exp.declare(crm, SPEC, AT)
    with pytest.raises(CommandRejected, match="dimension"):
        exp.admit_experiment(crm, PROFILE, replace(SPEC, dimension="country"), ())
    for variants in (
        (FACT,),
        (FACT, ASK, FACT, ASK),
        (FACT, FACT),
        (FACT, replace(ASK, rule=FACT.rule.upper())),
    ):
        with pytest.raises(ValueError):
            replace(SPEC, variants=variants)
    other = replace(SPEC, id="subject", dimension="subject", eligible=("untrusted",))
    other = exp.admit_experiment(crm, PROFILE, other, ())
    assert not other.eligible
    crm, _ = exp.declare(crm, other, AT)
    new = replace(SPEC, id="next", variants=(FACT, replace(ASK, label="question")))
    crm, result = exp.declare(crm, new, AT)
    assert result["closed"] == ["trial"]
    assert [item.id for item in exp.active(crm)] == ["subject", "next"]
    assert exp.vocabulary(crm, PROFILE)["opening"]["ask"] == ASK.rule
    assert "ask" not in PROFILE.labels["opening"]


def test_arm_required_except_with_a_reason_and_rechecked_at_reserve():
    p = prospect(1)
    crm = start(p)
    raw = draft(p)
    for labels in (
        {},
        LABELS | {"segment": "fake"},
        LABELS | {"subject": "bad"},
        LABELS | {"opening": "ask"},
    ):
        with pytest.raises(CommandRejected):
            exp.label_first_step(crm, PROFILE, p, replace(raw, labels=labels))
    wrong = replace(raw, labels=LABELS | {"opening": "ask"})
    with pytest.raises(CommandRejected):
        exp.label_first_step(crm, PROFILE, p, replace(wrong, outside_experiment="  "))
    outside = exp.label_first_step(
        crm,
        PROFILE,
        p,
        replace(
            wrong,
            outside_experiment="Their site already answers the question.",
            arms={"trial": "ask"},
        ),
    )
    assert not outside.arms and outside.labels["opening"] == "ask"
    prepared = exp.label_first_step(crm, PROFILE, p, raw)
    assert prepared.labels == LABELS | {"segment": "restaurants"}
    assert prepared.arms == {"trial": "fact"}
    exp.check_first_step(crm, PROFILE, p, prepared)
    with pytest.raises(CommandRejected):
        exp.check_first_step(crm, PROFILE, p, replace(prepared, arms={}))
    updated, _ = exp.declare(crm, replace(SPEC, id="new", eligible=(p.id,)), AT)
    with pytest.raises(CommandRejected):
        exp.check_first_step(updated, PROFILE, p, prepared)


def test_guard_boundary_and_dilution():
    entry = draft(prospect(1))
    refused = exp._Observation(entry, AT, False, False, AT + timedelta(seconds=1))
    silent = exp._Observation(entry, AT, False, False, None)
    late = replace(silent, sent=AT + timedelta(days=1))
    assert exp._guard("fact", [refused] * 2) is None
    assert exp._guard("fact", [refused] * 3 + [silent] * 28) is None
    assert exp._guard("fact", [refused] * 3 + [silent] * 27 + [late] * 100) == {
        "at": refused.negative_at.isoformat(),
        "label": "fact",
        "negative": 3,
        "sent": 30,
    }
    assert exp._counts([silent] * 29)["hint"]
    assert not exp._counts([silent] * 30)["hint"]


def test_replies_by_sequence_exclude_old_automatic_and_outside_sends():
    from sdr_core.core.deals import Deal
    from sdr_core.core.model import (
        Category,
        Classification,
        Direction,
        Message,
        MessageId,
        OutreachStatus,
        Receipt,
        ThreadId,
    )

    prospects = [prospect(i) for i in range(7)]
    crm = start(*prospects)
    outbox = {}
    messages = {}
    classifications = {}
    deals = {}
    for i, p in enumerate(prospects):
        raw = draft(p)
        if i == 6:
            raw = replace(raw, outside_experiment="Particular context")
        else:
            arm = exp.arms_of(exp.active(crm), p)["opening"]["label"]
            raw = replace(raw, labels=LABELS | {"opening": arm})
        item = exp.label_first_step(crm, PROFILE, p, raw)
        thread = ThreadId(f"t{i}")
        receipt = Receipt(MessageId(f"receipt{i}"), AT, thread)
        outbox[item.id] = replace(item, status=OutreachStatus.SENT, receipt=receipt)
        at = AT + timedelta(hours=-1 if i == 1 else 1)
        category = (
            Category.REFUSAL,
            Category.REPLY,
            Category.OPT_OUT,
            Category.REPLY,
            Category.REFUSAL,
            Category.AUTO_REPLY,
            Category.REFUSAL,
        )[i]
        sender = EmailAddress("other@sample.test") if i == 3 else item.to
        mid = MessageId(f"r{i}")
        messages[mid] = Message(
            mid,
            Direction.INBOUND,
            sender,
            (PROFILE.mailboxes.send,),
            "Response",
            at,
            thread_id=thread if i == 3 else None,
        )
        classifications[mid] = Classification(mid, category, "Synthetic", (sender,))
        if i == 3:
            deals[p.id] = Deal.inbound(mid, at, PROFILE.calendar).book_call(at, PROFILE.calendar)
    changed = replace(
        crm, messages=messages, classifications=classifications, deals=deals, outbox=outbox
    )
    result = exp.results(changed)
    assert not exp.active(changed)
    trial = result["experiments"][0]
    assert trial["guard"]["label"] == "fact"
    assert trial["guard"]["negative"] == 3
    fact, ask = trial["variants"]
    assert fact["sent"] == 3
    assert ask["sent"] == 3
    assert ask["replies"] == ask["positive"] == 1
    assert ask["bySegment"]["restaurants"]["positiveRate"] == 0.333
    assert result["labels"]["opening"]["fact"]["sent"] == 4
    with pytest.raises(CommandRejected):
        exp.check_first_step(changed, PROFILE, prospects[0], outbox[OutreachId("o-p0")])
