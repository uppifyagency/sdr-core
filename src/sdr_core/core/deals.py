"""Pure deal transitions. Callers classify messages and enforce suppression and owner holds."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from sdr_core.core.identity import MessageId, ProspectId
from sdr_core.profile.calendar import BusinessCalendar, utc

# After this many resumptions without an answer, the last nudge closes the deal as lost.
MAX_RESUMES = 2
SILENCE = "silence"
# Mail written before our move and first read this soon after it crossed our move.
CROSSED_WITHIN = timedelta(days=7)


class DealStage(StrEnum):
    DISCOVERY = "discovery"
    CALL_BOOKED = "call_booked"
    OFFER = "offer"
    NURTURE = "nurture"
    WON = "won"
    LOST = "lost"


class Assignee(StrEnum):
    AGENT = "agent"
    OWNER = "owner"
    PROSPECT = "prospect"


@dataclass(frozen=True)
class NextAction:
    assignee: Assignee
    action: str
    due: date
    waiting_since: date | None = None
    nudge: int | None = None

    def __post_init__(self) -> None:
        if not self.action.strip():
            raise ValueError("next action must not be blank")
        if self.assignee == Assignee.PROSPECT:
            if self.waiting_since is None or self.nudge not in (1, 2):
                raise ValueError("prospect wait requires a start date and nudge number")
        elif self.waiting_since is not None or self.nudge is not None:
            raise ValueError("only a prospect wait can schedule nudges")


@dataclass(frozen=True)
class Deal:
    stage: DealStage
    at: datetime
    next_action: NextAction | None
    reply_to: MessageId | None = None
    reason: str | None = None
    evidence: str | None = None
    # The owner's mail before this moment no longer holds the conversation.
    handed_back_at: datetime | None = None
    # Resumptions sent since the prospect or the owner last wrote. Left out while 0, so the
    # digests of drafts prepared before this field still match.
    resumes: int = field(default=0, metadata={"omit_empty": True})

    def __post_init__(self) -> None:
        if self.at.utcoffset() is None:
            raise ValueError("deal timestamp must be timezone-aware")
        if (self.stage in (DealStage.WON, DealStage.LOST)) != (self.next_action is None):
            raise ValueError("exactly the open deals need a next action")
        if self.stage == DealStage.LOST and not (
            (self.reason or "").strip() and (self.evidence or "").strip()
        ):
            raise ValueError("loss requires a reason and evidence")
        if self.stage == DealStage.NURTURE and (
            self.next_action.assignee != Assignee.AGENT or not (self.reason or "").strip()
        ):
            raise ValueError("nurture requires an agent action and reason")

    @property
    def silent(self) -> bool:
        """Lost because nobody answered: a person who writes again reopens it."""
        return self.stage == DealStage.LOST and self.reason == SILENCE

    @property
    def _owed(self) -> bool:
        """The agent owes an answer to a received message."""
        action = self.next_action
        return bool(
            action
            and action.assignee == Assignee.AGENT
            and self.stage != DealStage.NURTURE
            and self.reply_to
        )

    @property
    def _active_stage(self) -> DealStage:
        if not self.next_action or self.stage == DealStage.NURTURE:
            return DealStage.DISCOVERY
        return self.stage

    @classmethod
    def inbound(
        cls,
        message_id: MessageId,
        at: datetime,
        calendar: BusinessCalendar,
        previous: "Deal | None" = None,
        seen: datetime | None = None,
        owed_at: datetime | None = None,
    ) -> "Deal":
        """Only a strictly later human reply gives the agent the move. A won deal stays won:
        its customer now writes to the owner, and the queue shows the message.

        `seen` is when the mailbox scan first found the message. Mail written just before our
        send or the owner's record, and read after it, crossed that move: whoever moved did
        not know it, so it counts from when it was read.

        `owed_at` is the date of the message the agent owes an answer to. A message written
        after it is the one to answer, even if the deal last moved later.
        """
        if previous and seen and previous.crossed(at, seen):
            at = seen
        day = calendar.local_date(at)
        if previous and previous.stage == DealStage.WON:
            return previous
        if previous and utc(at) <= utc(previous.at):
            if previous._owed and owed_at and utc(at) > utc(owed_at):
                return replace(previous, reply_to=message_id)
            return previous
        stage = previous._active_stage if previous else DealStage.DISCOVERY
        action = NextAction(Assignee.AGENT, "Reply to prospect", day)
        back = previous.handed_back_at if previous else None
        return cls(stage, at, action, message_id, handed_back_at=back)

    def crossed(self, at: datetime, seen: datetime) -> bool:
        """Mail written at `at` and read at `seen` crossed our latest move."""
        waiting = self.silent or (
            self.next_action
            and (self.next_action.assignee == Assignee.PROSPECT or self.stage == DealStage.NURTURE)
        )
        return bool(waiting) and utc(at) <= utc(self.at) < utc(seen) <= utc(at) + CROSSED_WITHIN

    @classmethod
    def owner_contact(
        cls, at: datetime, calendar: BusinessCalendar, previous: "Deal | None" = None
    ) -> "Deal":
        """The owner wrote: the move is theirs. A deal lost to silence opens again, a no stays."""
        day = calendar.local_date(at)
        reopens = previous and previous.silent and utc(at) > utc(previous.at)
        if previous and not reopens and (not previous.next_action or utc(at) < utc(previous.at)):
            return previous
        stage = previous._active_stage if previous else DealStage.DISCOVERY
        action = NextAction(Assignee.OWNER, "Record the outcome", calendar.add_workdays(day, 5))
        return cls(stage, at, action, previous.reply_to if previous else None)

    def refused(
        self, at: datetime, reason: str, evidence: str, seen: datetime | None = None
    ) -> "Deal":
        """A no from the prospect closes an open deal and replaces a loss to silence."""
        if utc(at) < utc(self.at):
            if seen is None or not self.crossed(at, seen):
                return self
            at = seen
        if self.silent:
            return replace(self, at=at, reason=reason, evidence=evidence)
        if not self.next_action:
            return self
        return self.close(at, DealStage.LOST, reason=reason, evidence=evidence)

    def _check_open(self, at: datetime) -> None:
        if not self.next_action:
            raise ValueError("deal is closed")
        if at.utcoffset() is None or utc(at) < utc(self.at):
            raise ValueError("invalid or stale deal update")

    def _move(
        self, stage: DealStage, at: datetime, action: NextAction, reason: str | None = None
    ) -> "Deal":
        return Deal(stage, at, action, self.reply_to, reason, handed_back_at=self.handed_back_at)

    def handoff(self, at: datetime, calendar: BusinessCalendar, action: str) -> "Deal":
        self._check_open(at)
        due_on = calendar.add_workdays(calendar.local_date(at), 1)
        return self._move(self._active_stage, at, NextAction(Assignee.OWNER, action, due_on))

    def hand_back(
        self, at: datetime, calendar: BusinessCalendar, latest: MessageId | None = None
    ) -> "Deal":
        """The owner returns the conversation: the agent answers its latest message.

        When the owner wrote outside the thread, the move never changed. Then only their hold ends.
        """
        self._check_open(at)
        reply_to = latest or self.reply_to
        if not reply_to:
            raise ValueError("only a conversation with a received message can be handed back")
        if self.next_action.assignee != Assignee.OWNER:
            return replace(self, handed_back_at=at)
        action = NextAction(Assignee.AGENT, "Reply to prospect", calendar.local_date(at))
        moved = self._move(self._active_stage, at, action)
        return replace(moved, reply_to=reply_to, handed_back_at=at)

    def book_call(
        self, at: datetime, calendar: BusinessCalendar, answering: bool = False
    ) -> "Deal":
        """A reply the agent owes still goes first. The call is the next move after it.

        `answering`: that reply is already on its way, so the call is the next move now.
        """
        self._check_open(at)
        if self._owed and not answering:
            return self._move(DealStage.CALL_BOOKED, at, self.next_action)
        return self._await_call(at, calendar)

    def _await_call(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        due_on = calendar.add_workdays(calendar.local_date(at), 5)
        action = NextAction(Assignee.OWNER, "Hold the call and record the outcome", due_on)
        return self._move(DealStage.CALL_BOOKED, at, action)

    def offer_sent(
        self, at: datetime, calendar: BusinessCalendar, answering: bool = False
    ) -> "Deal":
        """A reply the agent owes still goes first. The wait for an answer starts after it."""
        self._check_open(at)
        if self._owed and not answering:
            return self._move(DealStage.OFFER, at, self.next_action)
        return self._wait(DealStage.OFFER, at, calendar)

    def _wait(self, stage: DealStage, at: datetime, calendar: BusinessCalendar) -> "Deal":
        day = calendar.local_date(at)
        action = NextAction(Assignee.PROSPECT, "Await reply", calendar.add_workdays(day, 3), day, 1)
        return self._move(stage, at, action)

    def sent(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        """Apply an accepted agent reply, nudge or resumption."""
        self._check_open(at)
        day = calendar.local_date(at)
        action = self.next_action
        if action.assignee == Assignee.OWNER or day < action.due:
            raise ValueError("agent action is not due")
        if self.stage == DealStage.CALL_BOOKED:
            # Our answer before the call changes nothing: the call is still the next move.
            return self._await_call(at, calendar)
        if action.nudge == 2:
            if self.resumes >= MAX_RESUMES:
                evidence = f"no answer after {MAX_RESUMES} resumptions"
                return self.close(at, DealStage.LOST, reason=SILENCE, evidence=evidence)
            resting = self.nurture(at, calendar, SILENCE, day + timedelta(days=90))
            return replace(resting, resumes=self.resumes)
        if action.nudge == 1:
            # Both offsets start at the initial send. Never send twice on a late nudge day.
            target = calendar.add_workdays(action.waiting_since, 8)
            second = max(calendar.add_workdays(day, 1), target)
            return replace(self, at=at, next_action=replace(action, due=second, nudge=2))
        waiting = self._wait(self._active_stage, at, calendar)
        if self.stage == DealStage.NURTURE:
            return replace(waiting, resumes=self.resumes + 1)
        return waiting

    def nurture(
        self, at: datetime, calendar: BusinessCalendar, reason: str, resume_on: date | None = None
    ) -> "Deal":
        self._check_open(at)
        day = calendar.local_date(at)
        if reason == "supplier" and resume_on is None:
            resume_on = day + timedelta(days=182)
        if not resume_on or not day < resume_on <= day + timedelta(days=730):
            raise ValueError("resume date must be within the next 730 days")
        action = NextAction(Assignee.AGENT, "Resume contact", resume_on)
        return self._move(DealStage.NURTURE, at, action, reason)

    def close(
        self,
        at: datetime,
        stage: DealStage,
        *,
        reason: str | None = None,
        evidence: str | None = None,
    ) -> "Deal":
        self._check_open(at)
        return Deal(stage, at, None, self.reply_to, reason, evidence)


@dataclass(frozen=True)
class Reminder:
    prospect_id: ProspectId
    kind: str
    stage: DealStage
    action: str
    due: date
    nudge: int | None
    reply_to: MessageId | None


def due(deals: Mapping[ProspectId, Deal], day: date) -> tuple[Reminder, ...]:
    """Include internal owner tasks. Only the queue decides what is sendable."""
    reminders = []
    for prospect_id, deal in deals.items():
        action = deal.next_action
        if action is None or action.due > day:
            continue
        if deal.stage == DealStage.NURTURE:
            kind = "resume"
        elif action.assignee == Assignee.PROSPECT:
            kind = "nudge"
        else:
            kind = action.assignee.value
        reminders.append(
            Reminder(
                prospect_id,
                kind,
                deal.stage,
                action.action,
                action.due,
                action.nudge,
                deal.reply_to,
            )
        )
    return tuple(sorted(reminders, key=lambda item: (item.due, item.prospect_id)))
