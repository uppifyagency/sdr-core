"""Pure deal transitions. Callers classify messages and enforce suppression and owner holds."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from sdr_core.core.identity import MessageId, ProspectId
from sdr_core.profile.calendar import BusinessCalendar, utc
from sdr_core.profile.schema import OfferFollowUps

# After this many resumptions without an answer, the last nudge closes the deal as lost.
MAX_RESUMES = 2
SILENCE = "silence"
# Mail written before our move and first read this soon after it crossed our move.
CROSSED_WITHIN = timedelta(days=7)


class DealStage(StrEnum):
    DISCOVERY = "discovery"
    QUALIFIED = "qualified"
    CALL_BOOKED = "call_booked"
    OFFER = "offer"
    NURTURE = "nurture"
    WON = "won"
    LOST = "lost"


class QualificationField(StrEnum):
    NEED = "need"
    TIMING = "timing"
    DECISION_MAKER = "decisionMaker"
    BUDGET = "budget"
    RESOURCES = "resources"


class RequestType(StrEnum):
    OFFER = "offer"
    CALL = "call"


def _check_quote(quote: str) -> None:
    if not quote.strip() or len(quote) > 300:
        raise ValueError("quote requires 1 to 300 characters from the prospect")


@dataclass(frozen=True)
class Fact:
    value: str
    quote: str
    message_id: MessageId

    def __post_init__(self):
        if not self.value.strip():
            raise ValueError("missing qualification value")
        _check_quote(self.quote)


@dataclass(frozen=True)
class Request:
    type: RequestType
    quote: str
    message_id: MessageId

    def __post_init__(self):
        _check_quote(self.quote)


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
        if self.assignee == Assignee.PROSPECT or (
            self.assignee == Assignee.OWNER and self.nudge is not None
        ):
            if self.waiting_since is None or self.nudge not in (1, 2):
                raise ValueError("prospect wait requires a start date and nudge number")
        elif self.waiting_since is not None or self.nudge is not None:
            raise ValueError("invalid follow-up schedule")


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

    qualification: Mapping[QualificationField, Fact] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    historical_qualification: Mapping[str, str] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    request: Request | None = field(default=None, metadata={"omit_empty": True})
    qualified_at: datetime | None = field(default=None, metadata={"omit_empty": True})
    offered_at: datetime | None = field(default=None, metadata={"omit_empty": True})
    offer_message_id: MessageId | None = field(default=None, metadata={"omit_empty": True})
    pending_handoff: NextAction | None = field(default=None, metadata={"omit_empty": True})

    @property
    def opportunity(self) -> bool:
        return self.qualified_at is not None

    @property
    def missing(self) -> tuple[QualificationField, ...]:
        return tuple(key for key in QualificationField if key not in self.qualification)

    def qualify(
        self, at: datetime, facts: Mapping[QualificationField, Fact], request: Request | None
    ) -> "Deal":
        self._check_open(at)
        if not facts and not request:
            raise ValueError("qualification needs evidence")
        facts = {**self.qualification, **facts}
        request = request or self.request
        qualified = self.qualified_at
        if len(facts) >= (2 if request else 4):
            qualified = qualified or at
        stage = (
            DealStage.QUALIFIED if qualified and self.stage == DealStage.DISCOVERY else self.stage
        )
        return replace(
            self, stage=stage, qualification=facts, request=request, qualified_at=qualified
        )

    def cancel_call(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        self._check_open(at)
        if self.stage != DealStage.CALL_BOOKED:
            raise ValueError("no booked call")
        stage = DealStage.QUALIFIED if self.opportunity else DealStage.DISCOVERY
        action = (
            self.next_action
            if self._owed
            else NextAction(
                Assignee.OWNER,
                "Agree on the next step",
                calendar.add_workdays(calendar.local_date(at), 1),
            )
        )
        return self._move(stage, at, action)

    def __post_init__(self) -> None:
        if self.stage == DealStage.QUALIFIED and not self.opportunity:
            raise ValueError("qualified stage requires evidence")
        if self.opportunity and len(self.qualification) < (2 if self.request else 4):
            raise ValueError("insufficient qualification evidence")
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
            return DealStage.QUALIFIED if self.opportunity else DealStage.DISCOVERY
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
        if previous:
            return replace(previous._move(stage, at, action), reply_to=message_id)
        return cls(stage, at, action, message_id)

    def crossed(self, at: datetime, seen: datetime) -> bool:
        """Mail written at `at` and read at `seen` crossed our latest move."""
        waiting = self.silent or (
            self.next_action and (self.next_action.nudge or self.stage == DealStage.NURTURE)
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
        if previous:
            return replace(
                previous._move(stage, at, action), handed_back_at=None, pending_handoff=None
            )
        return cls(stage, at, action)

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
        return replace(
            self, stage=stage, at=at, next_action=action, reason=reason, evidence=None, resumes=0
        )

    def handoff(self, at: datetime, calendar: BusinessCalendar, action: str) -> "Deal":
        self._check_open(at)
        due_on = calendar.add_workdays(calendar.local_date(at), 1)
        task = NextAction(Assignee.OWNER, action, due_on)
        return replace(self._move(self._active_stage, at, task), pending_handoff=task)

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
            return replace(self, handed_back_at=at, pending_handoff=None)
        action = NextAction(Assignee.AGENT, "Reply to prospect", calendar.local_date(at))
        moved = self._move(self._active_stage, at, action)
        return replace(moved, reply_to=reply_to, handed_back_at=at, pending_handoff=None)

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
        return replace(self._move(DealStage.CALL_BOOKED, at, action), pending_handoff=None)

    def offer_sent(
        self,
        at: datetime,
        calendar: BusinessCalendar,
        answering: bool = False,
        by: OfferFollowUps = OfferFollowUps.OWNER,
    ) -> "Deal":
        """A reply the agent owes still goes first. The wait for an answer starts after it."""
        self._check_open(at)
        if self.stage == DealStage.OFFER:
            raise ValueError("offer already recorded")
        offered = replace(
            self, offered_at=self.offered_at or at, pending_handoff=None, offer_message_id=None
        )
        if self._owed and not answering:
            return offered._move(DealStage.OFFER, at, self.next_action)
        return offered._offer_wait(at, calendar, by)

    def _offer_wait(self, at: datetime, calendar: BusinessCalendar, by: OfferFollowUps) -> "Deal":
        """Both schedules are the same: three workdays, then eight from the offer."""
        if by == OfferFollowUps.AGENT:
            return self._wait(DealStage.OFFER, at, calendar)
        day = calendar.local_date(at)
        task = NextAction(
            Assignee.OWNER, "Follow up on the offer (1)", calendar.add_workdays(day, 3), day, 1
        )
        return self._move(DealStage.OFFER, at, task)

    def offer_follow_ups_by(self, by: OfferFollowUps) -> "Deal":
        """Hand a pending offer follow-up to whoever the profile now names, on the same dates."""
        action = self.next_action
        if self.stage != DealStage.OFFER or not action or not action.nudge:
            return self
        if by == OfferFollowUps.AGENT:
            follow_up = replace(action, assignee=Assignee.PROSPECT, action="Await reply")
        else:
            label = f"Follow up on the offer ({action.nudge})"
            follow_up = replace(action, assignee=Assignee.OWNER, action=label)
        return replace(self, next_action=follow_up)

    def owner_follow_up(self, at: datetime, calendar: BusinessCalendar) -> "Deal":
        self._check_open(at)
        task = self.next_action
        if self.stage != DealStage.OFFER or task.assignee != Assignee.OWNER or not task.nudge:
            raise ValueError("no owner follow-up pending")
        day = calendar.local_date(at)
        if day < task.due:
            return self
        if task.nudge == 2:
            return self.nurture(at, calendar, SILENCE, day + timedelta(days=90))
        due = max(calendar.add_workdays(day, 1), calendar.add_workdays(task.waiting_since, 8))
        return replace(
            self,
            at=at,
            next_action=replace(task, action="Follow up on the offer (2)", due=due, nudge=2),
        )

    def _wait(self, stage: DealStage, at: datetime, calendar: BusinessCalendar) -> "Deal":
        day = calendar.local_date(at)
        action = NextAction(Assignee.PROSPECT, "Await reply", calendar.add_workdays(day, 3), day, 1)
        return self._move(stage, at, action)

    def sent(
        self, at: datetime, calendar: BusinessCalendar, by: OfferFollowUps = OfferFollowUps.OWNER
    ) -> "Deal":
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
        if self.stage == DealStage.OFFER and self.offered_at:
            return self._offer_wait(at, calendar, by)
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
        return replace(
            self,
            stage=stage,
            at=at,
            next_action=None,
            reason=reason,
            evidence=evidence,
            handed_back_at=None,
            resumes=0,
            pending_handoff=None,
        )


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
