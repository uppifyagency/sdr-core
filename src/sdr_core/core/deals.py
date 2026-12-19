"""Pure deal transitions. Callers classify messages and enforce suppression and owner holds."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from sdr_core.core.identity import MessageId, ProspectId
from sdr_core.profile.calendar import BusinessCalendar, utc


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
    ) -> "Deal":
        """Only a strictly later human reply gives the agent the move. A won deal stays won:
        its customer now writes to the owner, and the queue shows the message."""
        day = calendar.local_date(at)
        if previous and (previous.stage == DealStage.WON or utc(at) <= utc(previous.at)):
            return previous
        stage = previous._active_stage if previous else DealStage.DISCOVERY
        action = NextAction(Assignee.AGENT, "Reply to prospect", day)
        back = previous.handed_back_at if previous else None
        return cls(stage, at, action, message_id, handed_back_at=back)

    @classmethod
    def owner_contact(
        cls, at: datetime, calendar: BusinessCalendar, previous: "Deal | None" = None
    ) -> "Deal":
        day = calendar.local_date(at)
        if previous and (not previous.next_action or utc(at) < utc(previous.at)):
            return previous
        stage = previous._active_stage if previous else DealStage.DISCOVERY
        action = NextAction(Assignee.OWNER, "Record the outcome", calendar.add_workdays(day, 5))
        return cls(stage, at, action, previous.reply_to if previous else None)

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

    def book_call(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        self._check_open(at)
        due_on = calendar.add_workdays(calendar.local_date(at), 5)
        action = NextAction(Assignee.OWNER, "Hold the call and record the outcome", due_on)
        return self._move(DealStage.CALL_BOOKED, at, action)

    def offer_sent(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        self._check_open(at)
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
            return self.book_call(at, calendar)
        if action.nudge == 2:
            return self.nurture(at, calendar, "silence", day + timedelta(days=90))
        if action.nudge == 1:
            # Both offsets start at the initial send. Never send twice on a late nudge day.
            target = calendar.add_workdays(action.waiting_since, 8)
            second = max(calendar.add_workdays(day, 1), target)
            return replace(self, at=at, next_action=replace(action, due=second, nudge=2))
        return self._wait(self._active_stage, at, calendar)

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
