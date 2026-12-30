"""Owner-visible data stays out of the metrics export."""

import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sdr_core.core.deals import Deal, DealStage
from sdr_core.core.inbound import IngestMessage, ingest_message
from sdr_core.core.model import (
    Attempt,
    AttemptId,
    AttemptOutcome,
    Category,
    Contact,
    CrmState,
    Direction,
    EmailAddress,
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
    ThreadId,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.report import anonymous_metrics, report, report_due, report_text
from sdr_core.profile import load_profile

PROFILE = load_profile(Path(__file__).parents[1] / "profiles" / "corvino-labs")
NOW = datetime(2026, 6, 15, 16, 30, tzinfo=UTC)  # Monday 18:30 local
PID = ProspectId("private-company")
TO = EmailAddress("private-buyer@inbox.test")
REPLY = MessageId("private-inbound")
THREAD = ThreadId("private-thread")


def test_report_window_obeys_local_calendar_and_recorded_day():
    crm = CrmState()
    assert not report_due(crm, PROFILE, NOW - timedelta(seconds=1))
    assert report_due(crm, PROFILE, NOW)
    assert report_due(crm, PROFILE, NOW + timedelta(minutes=29, seconds=59))
    assert not report_due(crm, PROFILE, NOW + timedelta(minutes=30))
    assert not report_due(crm, PROFILE, NOW - timedelta(days=1))
    assert not report_due(crm, PROFILE, NOW.replace(month=12, day=24, hour=17))
    assert not report_due(replace(crm, report_days=(NOW.date(),)), PROFILE, NOW)
    later = replace(PROFILE, report=replace(PROFILE.report, at=PROFILE.calendar.window.end))
    assert not report_due(crm, later, NOW)
    assert report_due(crm, later, NOW + timedelta(minutes=30))


def _accepted(key, purpose, at):
    return Outreach(
        OutreachId(key),
        PID,
        TO,
        "Private subject",
        "Private content",
        purpose,
        "private-hash",
        at - timedelta(days=1),
        status=OutreachStatus.SENT,
        attempts=(Attempt(AttemptId(key), at, AttemptOutcome.SENT, at),),
        thread_id=THREAD,
        receipt=Receipt(MessageId(key), at, THREAD),
    )


def _conversation():
    lead = Prospect(
        PID,
        "Private Prospect",
        (Contact(TO),),
        NOW - timedelta(days=2),
        segment=SegmentId("private-segment"),
    )
    first = _accepted("private-first", SequenceStep(1), NOW - timedelta(hours=2))
    answer = _accepted("private-answer", Reply(REPLY), NOW - timedelta(minutes=35))
    crm = CrmState(
        prospects={PID: lead},
        outbox={first.id: first, answer.id: answer},
        policy=SendingPolicy.from_profile(PROFILE),
        mailbox_synced_at=NOW,
    )
    at = NOW - timedelta(hours=1)
    reply = IngestMessage(
        REPLY,
        Direction.INBOUND,
        TO,
        (EmailAddress(PROFILE.mailboxes.send),),
        "Re: Private subject",
        at,
        thread_id=THREAD,
        in_reply_to="private-first",
        body="Please book a call on Friday.",
    )
    crm, _ = ingest_message(crm, reply, at)
    deal = Deal.inbound(REPLY, at, PROFILE.calendar).sent(
        answer.receipt.accepted_at, PROFILE.calendar
    )
    deal = deal.book_call(NOW, PROFILE.calendar)
    return replace(crm, deals={PID: deal})


def test_owner_report_counts_accepted_not_prepared_and_repeats_open_actions():
    crm = _conversation()
    data = report(crm, PROFILE, NOW)
    json.dumps(data)
    assert data["reportDue"] and data["to"] == PROFILE.report.to
    assert data["used"] == 1
    assert data["stepsSent"] == {"1": 1, "2": 0, "3": 0}
    assert data["ownerPending"][0]["company"] == "Private Prospect"
    assert data["dailyActivity"] == {
        "contactedBySegment": {"private-segment": 1},
        "emailReplies": 1,
        "positiveReplies": 1,
    }
    assert data["byMessageDate"]["humanReplies"] == 1
    assert data["commercialProgress"] == {
        "private-segment": {
            "records": 1,
            "contacted": 1,
            "conversations": 1,
            "deals": 1,
            "contactedWithDeal": 1,
            "won": 0,
            "lost": 0,
        }
    }
    later = report(crm, PROFILE, NOW + timedelta(days=9))
    assert later["ownerPending"] == data["ownerPending"]
    assert later["deals"]["overdue"] == {"owner": 1}
    assert not later["inboundKnown"]
    assert later["dailyActivity"]["positiveReplies"] is None
    assert later["byMessageDate"] is None and later["total"]["humanReplies"] == 1


def test_segment_progress_counts_each_prospect_once_without_addresses():
    crm = _conversation()
    again = _accepted("private-second", SequenceStep(2), NOW - timedelta(minutes=10))
    lead = crm.prospects[PID]
    lost_id, idle_id, other_id = (ProspectId(f"private-{key}") for key in ("lost", "idle", "other"))
    people = {
        lost_id: replace(lead, id=lost_id),
        idle_id: replace(lead, id=idle_id),
        other_id: replace(lead, id=other_id, segment=None),
    }
    silent = replace(lead, id=ProspectId("private-silent"))
    people[silent.id] = silent
    unsent = MessageId("private-unsent")
    crm = replace(
        crm,
        messages={
            **crm.messages,
            unsent: replace(crm.messages[REPLY], id=unsent, prospect_ids=(silent.id,)),
        },
        classifications={
            **crm.classifications,
            unsent: replace(crm.classifications[REPLY], message_id=unsent),
        },
    )
    lost = Deal.inbound(REPLY, NOW, PROFILE.calendar).close(
        NOW, DealStage.LOST, reason="budget", evidence="note"
    )
    crm = replace(
        crm,
        prospects={**crm.prospects, **people},
        outbox={again.id: again, **crm.outbox},
        deals={**crm.deals, lost_id: lost},
    )
    progress = report(crm, PROFILE, NOW)["commercialProgress"]
    assert progress == {
        "private-segment": {
            "records": 4,
            "contacted": 1,
            "conversations": 1,
            "deals": 2,
            "contactedWithDeal": 1,
            "won": 0,
            "lost": 1,
        },
        "unclassified": dict.fromkeys(
            ("contacted", "conversations", "deals", "contactedWithDeal", "won", "lost"), 0
        )
        | {"records": 1},
    }
    assert "@" not in json.dumps(progress) and "inbox.test" not in json.dumps(progress)


def test_metrics_counts_distinct_prospects_and_excludes_all_private_text():
    crm = _conversation()
    other = _accepted("private-second", SequenceStep(2), NOW - timedelta(minutes=10))
    crm = replace(crm, outbox={other.id: other, **crm.outbox})
    data = anonymous_metrics(crm, NOW)
    assert data["firstContacts"] == data["positiveProspects"] == 1
    assert data["positivePer100"] == 100
    assert data["bySegment"] == {"S001": {"firstContacts": 1, "positiveProspects": 1}}
    assert data["acceptedByStep"] == {"1": 1, "2": 1, "reply": 1}
    assert data["responseMinutes"] == {
        "count": 1,
        "pending": 0,
        "min": 25,
        "max": 25,
        "median": 25,
    }
    output = json.dumps(data).lower()
    assert all(value not in output for value in ("private", "inbox.test", "@", "friday"))
    assert anonymous_metrics(CrmState(), NOW)["positivePer100"] is None


def _reply_at(crm, key, at):
    message = IngestMessage(
        MessageId(key),
        Direction.INBOUND,
        TO,
        (EmailAddress(PROFILE.mailboxes.send),),
        "Re: Private subject",
        at,
        thread_id=THREAD,
        in_reply_to="private-first",
        body="Could we also see the price list?",
    )
    return ingest_message(crm, message, at)[0]


def test_response_minutes_count_working_time_and_open_replies_accrue(tmp_path):
    # Friday 18:50 local, answered Monday 09:20: 10 + 20 working minutes, not 3750 on the clock.
    friday = datetime(2026, 6, 12, 16, 50, tzinfo=UTC)
    monday = datetime(2026, 6, 15, 7, 20, tzinfo=UTC)
    first = _accepted("private-first", SequenceStep(1), friday - timedelta(days=1))
    answer = _accepted("private-answer", Reply(REPLY), monday)
    crm = CrmState(
        outbox={first.id: first, answer.id: answer}, policy=SendingPolicy.from_profile(PROFILE)
    )
    crm = _reply_at(crm, "private-inbound", friday)
    assert Category.REPLY in {c.category for c in crm.classifications.values()}
    measured = anonymous_metrics(crm, monday)["responseMinutes"]
    assert measured == {"count": 1, "pending": 0, "median": 30, "min": 30, "max": 30}

    crm = _reply_at(crm, "private-open", monday + timedelta(minutes=40))
    observed = monday + timedelta(minutes=55)
    assert anonymous_metrics(crm, observed)["responseMinutes"] == {
        "count": 2,
        "pending": 1,
        "median": 22.5,
        "min": 15,
        "max": 30,
    }
    directory = tmp_path / "profile"
    shutil.copytree(Path(__file__).parents[1] / "profiles" / "corvino-labs", directory)
    profile = directory / "profile.toml"
    profile.write_text(
        profile.read_text(encoding="utf-8").replace(
            "[report]", "[report]\nreply_target_minutes = 15"
        ),
        encoding="utf-8",
    )
    configured = replace(crm, operations=OperationsProfile.load(directory))
    result = anonymous_metrics(configured, observed)["responseMinutes"]
    assert (result["target"], result["overTarget"]) == (15, 1)
    after = anonymous_metrics(configured, observed + timedelta(seconds=1))["responseMinutes"]
    assert after["overTarget"] == 2 and after["min"] == 15
    later = anonymous_metrics(crm, observed + timedelta(days=1))["responseMinutes"]
    assert (later["pending"], later["max"]) == (1, 15 + 600)
    again = _reply_at(crm, "private-again", observed - timedelta(minutes=5))
    twice = anonymous_metrics(again, observed)["responseMinutes"]
    assert (twice["count"], twice["pending"], twice["min"]) == (2, 1, 5)
    reviewed = replace(crm, reviewed=(MessageId("private-open"),))
    assert anonymous_metrics(reviewed, observed)["responseMinutes"]["count"] == 1
    without_rules = replace(crm, policy=None)
    assert anonymous_metrics(without_rules, observed)["responseMinutes"]["count"] == 0


def test_report_and_anonymous_cli_read_only(tmp_path, capsys):
    from sdr_core.cli import main

    args = ["--data-dir", str(tmp_path)]
    assert main(["metrics", *args]) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == "sdr-metrics/1"
    assert main(["report", *args, "--profile", "profiles/corvino-labs"]) == 0
    assert json.loads(capsys.readouterr().out)["to"] == PROFILE.report.to
    assert not list(tmp_path.iterdir())


def test_report_counts_every_uncertain_send_still_open():
    crm = _conversation()
    earlier = NOW - timedelta(days=3)
    step = replace(
        _accepted("private-second", SequenceStep(2), earlier),
        status=OutreachStatus.UNKNOWN,
        attempts=(Attempt(AttemptId("private-second"), earlier, AttemptOutcome.UNKNOWN, earlier),),
        receipt=None,
    )
    answer = replace(
        _accepted("private-late", Reply(REPLY), NOW),
        status=OutreachStatus.SENDING,
        attempts=(Attempt(AttemptId("private-late"), NOW),),
        receipt=None,
    )
    crm = replace(crm, outbox={**crm.outbox, step.id: step, answer.id: answer})
    data = report(crm, PROFILE, NOW)
    assert data["uncertainSends"] == 2
    assert "Uncertain sends, all days: 2" in report_text(data, fresh=True)
