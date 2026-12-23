"""Send policy: when a sequence step may be reserved. Pure checks over the CRM state."""

import dataclasses
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise

from sdr_core.core.codec import JsonObject
from sdr_core.core.model import (
    Attempt,
    AttemptOutcome,
    CommandRejected,
    CrmState,
    Outreach,
    Referral,
    SendingPolicy,
    SequenceStep,
)


class SendRejected(CommandRejected):
    def __init__(self, message: str, retry_at: datetime | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


def step_reservations(crm: CrmState, day: date | None = None) -> list[tuple[Outreach, Attempt]]:
    """Every attempt of a sequence step that holds a cap slot; a FAILED attempt releases it.

    `day` is a local date in the policy timezone.
    """
    reservations = [
        (outreach, attempt)
        for outreach in crm.outbox.values()
        if isinstance(outreach.purpose, (SequenceStep, Referral))
        for attempt in outreach.attempts
        if attempt.outcome != AttemptOutcome.FAILED
    ]
    if day is None:
        return reservations
    if crm.policy is None:
        raise CommandRejected("sending is not configured: run configure_sending first")
    calendar = crm.policy.calendar()
    return [(o, a) for o, a in reservations if calendar.local_date(a.reserved_at) == day]


def _ramp_week(crm: CrmState, policy: SendingPolicy, day: date) -> int:
    calendar = policy.calendar()
    days = sorted({calendar.local_date(a.reserved_at) for _, a in step_reservations(crm)} | {day})
    first = days[0]
    for before, after in pairwise(days):
        idle = sum(
            calendar.is_workday(before + timedelta(days=n)) for n in range(1, (after - before).days)
        )
        if after <= day and idle >= policy.ramp_restart_idle_workdays:
            first = after
    return max(0, (day - first).days // 7)


def daily_cap(crm: CrmState, policy: SendingPolicy, day: date) -> int:
    """The ramp climbs one value per week from the first sending day, and starts over after
    ramp_restart_idle_workdays workdays with no reservation."""
    ramp = policy.daily_ramp
    return ramp[min(_ramp_week(crm, policy, day), len(ramp) - 1)]


def burst_release(crm: CrmState, policy: SendingPolicy, at: datetime) -> datetime | None:
    """None when a step can be reserved at `at`, else the instant the burst limit frees a slot."""
    window = timedelta(minutes=policy.burst_window_minutes)
    recent = sorted(
        a.reserved_at for _, a in step_reservations(crm) if abs(a.reserved_at - at) < window
    )
    if len(recent) < policy.burst_limit:
        return None
    return recent[-policy.burst_limit] + window


def _window_open(policy: SendingPolicy, day: date) -> datetime:
    calendar = policy.calendar()
    return datetime.combine(day, calendar.window.start, tzinfo=calendar.tz)


def next_window_open(policy: SendingPolicy, at: datetime) -> datetime:
    calendar = policy.calendar()
    local = at.astimezone(calendar.tz)
    if calendar.is_workday(local.date()) and local.time() < calendar.window.start:
        return _window_open(policy, local.date())
    return _window_open(policy, calendar.add_workdays(local.date(), 1))


def check_limits(crm: CrmState, policy: SendingPolicy, outreach: Outreach, at: datetime) -> None:
    calendar = policy.calendar()
    tz = policy.timezone
    hours = f"{policy.window_start}-{policy.window_end}"
    day = calendar.local_date(at)
    if not calendar.is_workday(day):
        raise SendRejected(
            f"{day} is not a workday ({day:%A}) in {tz}: steps go out on workdays {hours}",
            next_window_open(policy, at),
        )
    if not calendar.in_send_window(at):
        raise SendRejected(f"outside the send window {hours} {tz}", next_window_open(policy, at))
    tomorrow = _window_open(policy, calendar.add_workdays(day, 1))
    used = step_reservations(crm, day)
    cap = daily_cap(crm, policy, day)
    if len(used) >= cap:
        week = _ramp_week(crm, policy, day) + 1
        raise SendRejected(
            f"daily cap reached ({len(used)}/{cap}, week {week} of the ramp)", tomorrow
        )
    domain = outreach.to.rsplit("@", 1)[1]
    same_domain = sum(o.to.rsplit("@", 1)[1] == domain for o, _ in used)
    if domain not in policy.shared_domains and same_domain >= policy.per_domain_daily:
        raise SendRejected(f"already {same_domain} steps today to domain {domain}", tomorrow)
    release = burst_release(crm, policy, at)
    if release is not None:
        retry = release if calendar.in_send_window(release) else next_window_open(policy, release)
        local = retry.astimezone(calendar.tz)
        raise SendRejected(
            f"burst limit: {policy.burst_limit} steps reserved within "
            f"{policy.burst_window_minutes} minutes; burst expires at {release.isoformat()}; "
            f"next step can be reserved from "
            f"{local.isoformat()} ({local:%H:%M} {tz})",
            retry,
        )


def check_mailbox_fresh(crm: CrmState, policy: SendingPolicy, at: datetime) -> None:
    synced = crm.mailbox_synced_at
    if (
        synced is None
        or synced > at
        or at - synced > timedelta(minutes=policy.mailbox_freshness_minutes)
    ):
        last = synced.isoformat() if synced else "never"
        raise SendRejected(
            f"mailbox not synced in the last {policy.mailbox_freshness_minutes} minutes "
            f"(last sync: {last}): sync it and retry"
        )


@dataclass(frozen=True)
class MailboxSync:
    synced_at: datetime


def configure_sending(
    crm: CrmState, payload: SendingPolicy, at: datetime
) -> tuple[CrmState, JsonObject]:
    if crm.operations:
        raise CommandRejected("cannot override a bound operations profile")
    return dataclasses.replace(crm, policy=payload), {"configured": True}


@dataclass(frozen=True)
class MailboxScan:
    pass


def begin_mailbox_sync(
    crm: CrmState, payload: MailboxScan, at: datetime
) -> tuple[CrmState, JsonObject]:
    """An open scan certifies nothing. Only its complete end restores freshness, so a scan
    that fails, quarantines a message or loses its process keeps reservations closed."""
    return dataclasses.replace(crm, mailbox_synced_at=None), {"mailboxSyncedAt": None}


def record_mailbox_sync(
    crm: CrmState, payload: MailboxSync, at: datetime
) -> tuple[CrmState, JsonObject]:
    if payload.synced_at > at:
        raise CommandRejected(
            f"sync time {payload.synced_at.isoformat()} is after the command time {at.isoformat()}"
        )
    synced = payload.synced_at
    if crm.mailbox_synced_at is not None:
        synced = max(synced, crm.mailbox_synced_at)
    return dataclasses.replace(crm, mailbox_synced_at=synced), {
        "mailboxSyncedAt": synced.isoformat()
    }


@dataclass(frozen=True)
class ReleaseMailHold:
    """A person read a held message in the mailbox. The scan goes on without it."""

    mailbox: str
    folder: str
    uid_validity: int
    uid: int
    reason: str


def release_mail_hold(
    crm: CrmState, payload: ReleaseMailHold, at: datetime
) -> tuple[CrmState, JsonObject]:
    """The ledger keeps who decided and why. The CRM learns nothing from the message."""
    if (
        not payload.reason.strip()
        or not payload.folder
        or payload.uid_validity <= 0
        or payload.uid <= 0
    ):
        raise CommandRejected("a held message is released only by its place, with a reason")
    return crm, {"released": True}
