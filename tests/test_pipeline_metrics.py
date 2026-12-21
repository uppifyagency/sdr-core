from dataclasses import replace
from datetime import timedelta

import pytest
from samples import AT
from test_experiments import draft, prospect, start
from test_report import NOW, PID, PROFILE, _accepted, _conversation

from sdr_core.core import experiments as exp
from sdr_core.core.deals import DealStage
from sdr_core.core.model import CommandRejected, MessageId, Reply, SequenceStep
from sdr_core.core.report import report, report_text


def test_owner_funnel_and_exact_reply_link():
    crm = _conversation()
    offer = replace(crm.deals[PID], stage=DealStage.OFFER)
    crm = replace(crm, deals={PID: offer})
    other = _accepted("other", Reply(MessageId("unrelated")), NOW)
    step = _accepted("second", SequenceStep(2), NOW)
    crm = replace(crm, outbox={**crm.outbox, other.id: other, step.id: step})
    data = report(crm, PROFILE, NOW)
    assert data["funnel"] == dict.fromkeys(
        ("contacted", "replied", "interested", "qualified", "offers"), 1
    ) | {"won": 0}
    assert data["replyTime"] == {
        "answered": 1,
        "unanswered": 0,
        "medianHours": 0.42,
        "maxHours": 0.42,
    }
    missing = replace(crm, outbox={k: v for k, v in crm.outbox.items() if k != "private-answer"})
    assert report(missing, PROFILE, NOW)["replyTime"]["unanswered"] == 1
    assert report(missing, PROFILE, NOW + timedelta(days=28))["replyTime"]["unanswered"] == 0
    assert "offers: 1" in report_text(data, fresh=True)


def test_alarm_skips_weekend_and_resets_only_on_first_contact():
    friday = _accepted("first", SequenceStep(1), NOW - timedelta(days=3))
    follow = _accepted("follow", SequenceStep(2), NOW)
    crm = replace(_conversation(), outbox={friday.id: friday, follow.id: follow})
    assert report(crm, PROFILE, NOW)["firstContactsStalled"] is None
    tuesday = NOW + timedelta(days=1)
    data = report(crm, PROFILE, tuesday)
    assert data["firstContactsStalled"] == {"workdays": 2, "lastContact": "2026-06-12"}
    assert report_text(data, fresh=False).splitlines()[1].startswith("Alert:")
    reset = _accepted("new", SequenceStep(1), tuesday)
    crm = replace(crm, outbox={**crm.outbox, reset.id: reset})
    assert report(crm, PROFILE, tuesday)["firstContactsStalled"] is None


def test_expiry_is_read_only_and_invalidates_old_draft():
    p = prospect(0)
    crm = start(p)
    end = AT + timedelta(weeks=4)
    prepared = exp.label_first_step(crm, PROFILE, p, draft(p), AT)
    assert exp.active(crm, end - timedelta(seconds=1))
    assert not exp.active(crm, end)
    assert exp.assign(crm, prospect(1), end) == crm
    with pytest.raises(CommandRejected, match="changed"):
        exp.check_first_step(crm, PROFILE, p, prepared, end)
    data = report(crm, PROFILE, end)
    assert data == report(crm, PROFILE, end)
    assert "No winner" in report_text(data, fresh=True)
    assert data["experiments"][0]["closeReason"] == "four weeks"
    assert crm.experiments[0].closed_at is None


def test_sample_cutoff_includes_last_acceptance_and_excludes_late_sends():
    crm = start()
    outbox = {}
    for i in range(201):
        item = _accepted(str(i), SequenceStep(1), AT + timedelta(minutes=i))
        outbox[item.id] = replace(
            item, labels={"segment": "test"}, arms={"trial": "fact" if i % 2 == 0 else "ask"}
        )
    crm = replace(crm, outbox=outbox)
    end = AT + timedelta(minutes=199)
    assert exp.active(crm, end - timedelta(seconds=1))
    assert not exp.active(crm, end)
    trial = exp.results(crm, end + timedelta(weeks=5))["experiments"][0]
    assert trial["closedAt"] == end.isoformat()
    assert [v["sent"] for v in trial["variants"]] == [100, 100]
    assert "inconclusive" in trial["decision"]


def test_decision_uses_only_replies_by_cutoff():
    item = start().experiments[0]
    end = AT + timedelta(weeks=4)
    rows = []
    for label, when in (("fact", AT), ("ask", end + timedelta(seconds=1))):
        entry = replace(draft(prospect(0)), labels={"segment": "test"}, arms={"trial": label})
        rows.extend([exp._Observation(entry, AT, True, False, None, when)] * 30)
    assert "Winner: fact" in exp._status(item, rows, end)["decision"]


def test_historical_milestones_survive_a_lost_deal():
    from types import SimpleNamespace

    from sdr_core.core.pipeline_metrics import pipeline_metrics

    first = _accepted("first", SequenceStep(1), NOW)
    for offered, expected in ((None, 0), (NOW, 1)):
        deal = SimpleNamespace(stage="lost", qualified_at=NOW, offered_at=offered)
        crm = replace(_conversation(), deals={PID: deal})
        funnel = pipeline_metrics(crm, [first], [], PROFILE.calendar, NOW)["funnel"]
        assert funnel["qualified"] == 1
        assert funnel["offers"] == expected
        assert funnel["won"] == 0


def test_response_distribution_uses_earliest_accepted_answer_per_message():
    from sdr_core.core.model import Category
    from sdr_core.core.pipeline_metrics import pipeline_metrics

    crm = _conversation()
    original = next(iter(crm.messages.values()))
    inbound = []
    accepted = []
    for i in (1, 2, 6):
        key = MessageId(f"question-{i}")
        at = NOW - timedelta(hours=8)
        inbound.append((replace(original, id=key, at=at), Category.REPLY))
        accepted.append(_accepted(f"later-{i}", Reply(key), NOW))
        accepted.append(_accepted(f"earlier-{i}", Reply(key), at + timedelta(hours=i)))
    timing = pipeline_metrics(crm, accepted, inbound, PROFILE.calendar, NOW)["replyTime"]
    assert timing == {"answered": 3, "unanswered": 0, "medianHours": 2, "maxHours": 6}
