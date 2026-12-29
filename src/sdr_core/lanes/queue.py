"""One-way contract for the queue producer. The scheduler never reads CRM records."""

import hashlib
import json
from collections.abc import Set
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol, Self

from sdr_core.core.codec import JsonObject, decode
from sdr_core.core.model import MessageId, OutreachId, ProspectId


class Lane(StrEnum):
    """In priority order."""

    REPLIES = "replies"
    OUTREACH = "outreach"
    RESEARCH = "research"


class ReplyState(StrEnum):
    AGENT = "agent"
    OWNER = "owner"
    CLOSED = "closed"


@dataclass(frozen=True)
class PendingReply:
    id: MessageId
    state: ReplyState
    ready: bool = False


class QueueSummary(Protocol):
    """PR 9 supplies stable opaque IDs, one disposition per message, and due work only.

    Reminders must already be actionable. sendable_now incorporates window and caps.
    A reply on a closed deal is CLOSED, even if it was previously assigned to the agent.
    """

    @property
    def owner_notes(self) -> tuple[MessageId, ...]: ...

    @property
    def replies(self) -> tuple[PendingReply, ...]: ...

    @property
    def uncertain(self) -> tuple[OutreachId, ...]: ...

    @property
    def reminders(self) -> tuple[ProspectId, ...]: ...

    @property
    def report_due(self) -> bool: ...

    @property
    def sendable_now(self) -> int: ...

    @property
    def follow_ups(self) -> tuple[ProspectId, ...]: ...

    @property
    def new_contacts(self) -> tuple[ProspectId, ...]: ...

    @property
    def to_research(self) -> tuple[ProspectId, ...]: ...

    @property
    def source_reviews(self) -> tuple[str, ...]: ...

    @property
    def to_classify(self) -> tuple[ProspectId, ...]: ...

    @property
    def to_review(self) -> tuple[ProspectId, ...]: ...

    @property
    def prospecting_due(self) -> bool: ...

    @property
    def need_prospects(self) -> bool: ...


@dataclass(frozen=True)
class Snapshot:
    """Scheduler projection of a daily queue, also accepted as compact JSON."""

    replies: tuple[PendingReply, ...] = ()
    reminders: tuple[ProspectId, ...] = ()
    owner_notes: tuple[MessageId, ...] = ()
    report_due: bool = False
    sendable_now: int = 0
    follow_ups: tuple[ProspectId, ...] = ()
    new_contacts: tuple[ProspectId, ...] = ()
    to_research: tuple[ProspectId, ...] = ()
    prospecting_due: bool = False
    need_prospects: bool = False
    uncertain: tuple[OutreachId, ...] = ()
    to_review: tuple[ProspectId, ...] = ()
    to_classify: tuple[ProspectId, ...] = ()
    source_reviews: tuple[str, ...] = ()

    def for_lanes(self, *, automatic_report: bool) -> Self:
        """Exclude host-owned work from both selection and progress tracking."""
        return replace(self, report_due=False) if automatic_report and self.report_due else self

    def __post_init__(self) -> None:
        if self.sendable_now < 0:
            raise ValueError("negative sendableNow")
        if len({r.id for r in self.replies}) != len(self.replies):
            raise ValueError("duplicate reply")


def _unique_keys(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def summarize(data: dict) -> Snapshot:
    """Derive lane decisions from the same rows the agent sees."""
    slots = data["prospectingDue"]
    if not isinstance(slots, list):
        raise ValueError("expected prospecting blocks")
    return decode(
        Snapshot,
        {
            "replies": [
                {"id": r["id"], "state": r["state"], "ready": bool(r.get("preparedId"))}
                for r in data["replies"]
            ],
            "reminders": [r["prospectId"] for r in data["deals"]["reminders"]],
            "ownerNotes": [r["id"] for r in data.get("ownerNotes", [])],
            "uncertain": data["uncertain"],
            "reportDue": data["reportDue"],
            "sendableNow": data["sendableNow"],
            "followUps": [r["prospectId"] for r in data["followUps"]],
            "newContacts": [r["prospectId"] for r in data["newContacts"]],
            "toResearch": [r["prospectId"] for r in data["toResearch"]],
            "toClassify": [r["prospectId"] for r in data.get("toClassify", [])],
            "toReview": [r["prospectId"] for r in data.get("toReview", [])],
            "prospectingDue": bool(slots),
            "needProspects": data["needProspects"],
        },
    )


_COMMON = ("date", "configured", "cap", "remaining", "inWindow", "mailboxFresh", "sendableNow")
_FIELDS = {
    # The owner's notes come before replies: one may change what a reply needs.
    Lane.REPLIES: ("ownerNotes", "notesToConfirm", "replies", "deals", "uncertain", "reportDue"),
    Lane.OUTREACH: (
        "followUps",
        "historicalFollowUps",
        "followUpsPaused",
        "newContacts",
        "labels",
        "nextSendAt",
    ),
    Lane.RESEARCH: (
        "toClassify",
        "toResearch",
        "toReview",
        "reviewCount",
        "prospectingDue",
        "needProspects",
        "segments",
        "deferred",
    ),
}


def lane_queue(data: JsonObject, lane: Lane) -> JsonObject:
    """Project the producer's rows without running admission or scheduling again."""
    try:
        view = {key: data[key] for key in _COMMON + _FIELDS[lane]}
        replies = data["replies"]
        reminders = data["deals"]["reminders"]
        if not isinstance(replies, list) or not isinstance(reminders, list):
            raise ValueError
        if lane != Lane.REPLIES:
            states = [ReplyState(row["state"]) for row in replies]
            view["repliesPending"] = ReplyState.AGENT in states or bool(reminders)
        return view
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"incomplete queue for lane {lane}") from None


def load_queue(path: Path) -> QueueSummary:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if isinstance(data, dict) and data.get("schema") == "sdr-queue/1":
            return summarize(data)
        return decode(Snapshot, data)
    except (ValueError, KeyError, TypeError):
        # Codec errors may contain input values. Keep them out of the scheduler log.
        raise ValueError("invalid queue snapshot") from None


def _agent_replies(queue: QueueSummary) -> list[MessageId]:
    return [r.id for r in queue.replies if r.state is ReplyState.AGENT]


def has_work(queue: QueueSummary, lane: Lane) -> bool:
    """The producer already leaves out every prospect that waits for our reply."""
    if lane is Lane.REPLIES:
        return bool(
            queue.owner_notes or _agent_replies(queue) or queue.reminders or queue.report_due
        )
    if lane is Lane.OUTREACH:
        return queue.sendable_now > 0 and bool(queue.follow_ups or queue.new_contacts)
    return bool(
        queue.source_reviews
        or queue.to_classify
        or queue.to_research
        or queue.to_review
        or queue.prospecting_due
        or queue.need_prospects
    )


def choose_lane(queue: QueueSummary, excluded: Set[Lane] = frozenset()) -> Lane | None:
    """The first lane with work, in priority order. Replies come first but stop no other lane."""
    return next((x for x in Lane if x not in excluded and has_work(queue, x)), None)


def fingerprint(queue: QueueSummary, lane: Lane, *, follow_ups_only: bool = False) -> str:
    """Detect progress by task identity, independent of ordering and changes in other lanes."""
    work: tuple[object, ...]
    if lane is Lane.REPLIES:
        work = (sorted(_agent_replies(queue)), sorted(queue.reminders), queue.report_due)
        if ready := sorted(r.id for r in queue.replies if r.ready and r.state == ReplyState.AGENT):
            work += (ready,)
        if queue.owner_notes:
            work += ("notes", sorted(queue.owner_notes))
    elif lane is Lane.OUTREACH:
        work = (sorted(queue.follow_ups), [] if follow_ups_only else sorted(queue.new_contacts))
    else:
        work = (sorted(queue.to_research), queue.prospecting_due, queue.need_prospects)
        if queue.to_review:
            work += (sorted(queue.to_review),)
        if queue.source_reviews:
            work += ("source", sorted(queue.source_reviews))
        if queue.to_classify:
            work += ("classify", sorted(queue.to_classify))
    return hashlib.sha256(json.dumps((lane, work)).encode()).hexdigest()
