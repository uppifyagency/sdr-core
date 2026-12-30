"""Private owner report and a separate, aggregate-only metrics export. Neither sends mail."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from statistics import median

from sdr_core.core import (
    activity,
    deals,
    experiments,
    notes,
    research,
    send_policy,
    sequence,
    suppression,
)
from sdr_core.core.codec import JsonObject
from sdr_core.core.inbound import SET_ASIDE
from sdr_core.core.model import (
    OPEN,
    Category,
    CrmState,
    Direction,
    Outreach,
    OutreachStatus,
    OwnerNote,
    ProspectId,
    Referral,
    Reply,
    SendingPolicy,
    SequenceStep,
)
from sdr_core.core.pipeline_metrics import pipeline_metrics
from sdr_core.profile import Profile
from sdr_core.profile.calendar import utc


def report_due(crm: CrmState, profile: Profile, now: datetime) -> bool:
    """One local half-hour slot per workday, withdrawn once recorded."""
    day = profile.calendar.local_date(now)
    start = datetime.combine(day, profile.report.at)
    local = now.astimezone(profile.calendar.tz).replace(tzinfo=None)
    return (
        profile.calendar.is_workday(day)
        and day not in crm.report_days
        and start <= local < start + timedelta(minutes=30)
    )


def _accepted(crm: CrmState) -> list[Outreach]:
    return [
        item
        for item in crm.outbox.values()
        if item.status == OutreachStatus.SENT and item.receipt is not None
    ]


PROGRESS = ("records", "contacted", "conversations", "deals", "contactedWithDeal", "won", "lost")


def _segment(crm: CrmState, pid: ProspectId) -> str:
    prospect = crm.prospects.get(pid)
    return (prospect and prospect.segment) or "unclassified"


def _counts(categories: Counter[Category]) -> dict[str, int]:
    return {
        "humanReplies": categories[Category.REPLY] + categories[Category.REFUSAL],
        "refusals": categories[Category.REFUSAL],
        "optOuts": categories[Category.OPT_OUT],
        "bounces": categories[Category.HARD_BOUNCE] + categories[Category.SOFT_BOUNCE],
        "toReview": categories[Category.NEEDS_REVIEW],
    }


def _inbound(crm: CrmState):
    for message in crm.messages.values():
        if message.direction == Direction.INBOUND:
            classification = crm.classifications.get(message.id)
            yield message, classification.category if classification else Category.NEEDS_REVIEW


def _blocked_follow_up(crm: CrmState, profile: Profile, deal: deals.Deal) -> bool:
    """The agent would follow up this offer, but never writes to a blocked recipient."""
    msg = crm.messages.get(deal.reply_to)
    return bool(
        activity.agent_follows_offer(deal, profile)
        and deal.next_action.nudge
        and msg
        and suppression.is_suppressed(crm, msg.sender)
    )


def owner_tasks(crm: CrmState, profile: Profile, now: datetime):
    """One outstanding task per deal, even after the prospect writes again."""
    calendar = profile.calendar
    day = calendar.local_date(now)
    actions, alerts = [], []
    for pid, deal in sorted(crm.deals.items()):
        task = deal.pending_handoff or deal.next_action
        if _blocked_follow_up(crm, profile, deal):
            action = f"Follow up on the offer ({task.nudge}) yourself: the recipient is blocked"
            task = replace(task, action=action)
        elif not task or task.assignee != deals.Assignee.OWNER:
            continue
        row = {
            "prospectId": pid,
            "company": crm.prospects[pid].name if pid in crm.prospects else None,
            "action": task.action,
            "due": task.due.isoformat(),
            "messageId": deal.offer_message_id if task.nudge else deal.reply_to,
        }
        actions.append(row)
        if day >= calendar.add_workdays(task.due, 1):
            alerts.append({**row, "alertId": f"{pid}:{task.due}:{task.nudge or 0}"})
    return actions, alerts


def _note(crm: CrmState, profile: Profile, note: OwnerNote) -> JsonObject:
    row: JsonObject = {
        "messageId": note.message_id,
        "date": profile.calendar.local_date(note.at).isoformat(),
        "status": note.status,
    }
    if note.invalid:
        return row | {"reason": note.invalid}
    reading = note.reading
    prospect = crm.prospects.get(reading.prospect_id) if reading.prospect_id else None
    return row | {
        "prospect": prospect.name if prospect else None,
        "understood": reading.understood,
        "question": reading.question,
        "wontDo": list(reading.wont_do),
        "blocked": [f"{b.address} ({b.reason})" for b in reading.blocked],
    }


def owner_notes(crm: CrmState, profile: Profile) -> JsonObject | None:
    """What the owner must learn: unread notes and every note read since the last report."""
    unread, listed = notes.unread(crm), notes.to_confirm(crm)
    if not unread and not listed:
        return None
    return {
        "unread": len(unread),
        "oldest": profile.calendar.local_date(unread[0].at).isoformat() if unread else None,
        "toConfirm": [_note(crm, profile, note) for note in listed],
    }


def report(crm: CrmState, profile: Profile, now: datetime) -> JsonObject:
    """Group receipts by provider acceptance and inbound by message time in the profile zone."""
    calendar = profile.calendar
    day = calendar.local_date(now)
    policy = crm.policy or SendingPolicy.from_profile(profile)
    reservations = [
        item
        for item, attempt in send_policy.step_reservations(crm)
        if calendar.local_date(attempt.reserved_at) == day
    ]
    all_accepted = _accepted(crm)
    accepted = [
        item for item in all_accepted if calendar.local_date(item.receipt.accepted_at) == day
    ]
    steps = [item for item in accepted if isinstance(item.purpose, SequenceStep)]
    sent = Counter(item.purpose.number for item in steps)
    referrals = sum(isinstance(item.purpose, Referral) for item in accepted)
    by_segment = Counter(_segment(crm, pid) for pid in {o.prospect_id for o in steps})
    synced = crm.mailbox_synced_at
    known = synced is not None and synced <= now and calendar.local_date(synced) == day
    inbound = list(_inbound(crm))
    today = [(m, c) for m, c in inbound if calendar.local_date(m.at) == day]
    categories = Counter(c for _, c in today)
    positive = experiments.positive_replies(crm)
    conversations = {
        m.prospect_ids[0]
        for m, category in inbound
        if category == Category.REPLY and len(m.prospect_ids) == 1
    }
    # One row per prospect, however many steps it received. No causal attribution.
    contacted = {o.prospect_id for o in all_accepted if isinstance(o.purpose, SequenceStep)}
    progress = {}
    for pid in sorted(crm.prospects):
        group = progress.setdefault(_segment(crm, pid), dict.fromkeys(PROGRESS, 0))
        stage = crm.deals[pid].stage if pid in crm.deals else None
        group["records"] += 1
        group["contacted"] += int(pid in contacted)
        group["conversations"] += int(pid in contacted and pid in conversations)
        group["deals"] += int(stage is not None)
        group["contactedWithDeal"] += int(stage is not None and pid in contacted)
        group["won"] += int(stage == deals.DealStage.WON)
        group["lost"] += int(stage == deals.DealStage.LOST)
    tiers = waiting = None
    if crm.operations:
        from sdr_core.core.queue import build_queue  # The queue reads owner_tasks from here.

        waiting = build_queue(crm, crm.operations, now).details["goodWithoutFirstContact"]
        tiers = Counter(
            research.score(crm.operations.dossier, crm.operations.registry, p, p.dossier).tier.value
            for p in crm.prospects.values()
            if p.dossier
        )
    held = {}
    if crm.operations:
        from sdr_core.core.queue import build_queue  # the queue imports this module

        counts = build_queue(crm, crm.operations, now).details["deferred"]["followUp"]["counts"]
        events = (research.Hold.FAILED_ATTEMPT, research.Hold.AUTO_REPLY)
        held = {reason: n for reason, n in counts.items() if reason in events}
    actions, alerts = owner_tasks(crm, profile, now)
    # Unread mail the reader set aside: it holds its sender until a person closes it.
    aside = sum(
        c.evidence == SET_ASIDE and key not in crm.reviewed
        for key, c in crm.classifications.items()
    )
    return {
        "date": day.isoformat(),
        "to": profile.report.to,
        "reportDue": report_due(crm, profile, now),
        "cap": send_policy.daily_cap(crm, policy, day),
        "used": len(reservations),
        "stepsSent": {
            str(n): sent[n] for n in sorted(set(range(1, len(policy.step_days) + 1)) | sent.keys())
        },
        "uncertainSends": sum(item.status in OPEN for item in crm.outbox.values()),
        **pipeline_metrics(crm, all_accepted, inbound, calendar, now),
        "commercialProgress": progress,
        "dossierTiers": dict(tiers) if tiers is not None else None,
        **({"goodWithoutFirstContact": waiting} if waiting is not None else {}),
        "dailyActivity": {
            "contactedBySegment": dict(by_segment),
            **({"referrals": referrals} if referrals else {}),
            "emailReplies": sum(isinstance(item.purpose, Reply) for item in accepted),
            "positiveReplies": sum(m.id in positive for m, _ in today) if known else None,
        },
        "inboundKnown": known,
        **({"setAside": aside} if aside else {}),
        **({"heldFollowUps": held} if held else {}),
        **({"ownerNotes": noted} if (noted := owner_notes(crm, profile)) else {}),
        "mailboxSyncedAt": synced.isoformat() if synced else None,
        "byMessageDate": _counts(categories) if known else None,
        "total": _counts(Counter(c for _, c in inbound)),
        "sequences": dict(Counter(v.status.value for v in sequence.sequences(crm).values())),
        "stages": dict(Counter(p.stage.value for p in crm.prospects.values())),
        "marketProspecting": {
            block.market: len(block.prospect_ids) for block in crm.prospecting if block.day == day
        },
        "deals": {
            "byStage": dict(Counter(d.stage.value for d in crm.deals.values())),
            "overdue": dict(Counter(r.kind for r in deals.due(crm.deals, day - timedelta(days=1)))),
        },
        "ownerPending": actions,
        "ownerAlerts": alerts,
        **experiments.results(crm, now),
    }


def anonymous_metrics(crm: CrmState, now: datetime) -> JsonObject:
    """Only totals, closed enum values and local segment aliases. No IDs or free text.

    Each prospect counts once at its first accepted step 1. Response time is measured to
    the next accepted outbound to that prospect after each classified customer reply, in
    working minutes of the adopted calendar. An open reply keeps accruing until `now`.
    """
    calendar = crm.policy.calendar() if crm.policy else None
    accepted = _accepted(crm)
    times: dict[ProspectId, list[datetime]] = defaultdict(list)
    first: dict[ProspectId, datetime] = {}
    sent = Counter()
    for item in accepted:
        pid = item.prospect_id
        at = item.receipt.accepted_at.astimezone(UTC)
        times[pid].append(at)
        if isinstance(item.purpose, SequenceStep):
            sent[str(item.purpose.number)] += 1
            if item.purpose.number == 1:
                first[pid] = min(first.get(pid, at), at)
        else:
            sent[item.purpose.KIND] += 1
    for history in times.values():
        history.sort()

    positive = experiments.positive_replies(crm)
    converted = set()
    durations = []
    pending = 0
    inbound = Counter()
    latest: dict[ProspectId, datetime] = {}
    for message, category in _inbound(crm):
        if category == Category.REPLY and len(message.prospect_ids) == 1:
            pid = message.prospect_ids[0]
            latest[pid] = max(latest.get(pid, message.at), message.at)
    for message, category in _inbound(crm):
        inbound[category.value] += 1
        if category != Category.REPLY or len(message.prospect_ids) != 1:
            continue
        pid = message.prospect_ids[0]
        at = utc(message.at)
        if message.id in positive and pid in first and first[pid] < at:
            converted.add(pid)
        history = times.get(pid, [])
        index = bisect_right(history, at)
        if calendar is None:
            continue
        deal = crm.deals.get(pid)
        if index < len(history):
            durations.append(calendar.working_minutes(at, history[index]))
        elif (
            message.id not in crm.reviewed
            and message.at == latest[pid]
            and at <= now
            and (deal is None or (deal.reply_to == message.id and deal.next_action is not None))
        ):
            pending += 1
            durations.append(calendar.working_minutes(at, now))

    minutes = [round(duration) for duration in durations]
    target = crm.operations.profile.report.reply_target_minutes if crm.operations else None
    target_metrics = {}
    if target is not None and calendar is not None:
        target_metrics = {
            "target": target,
            "overTarget": sum(duration > target for duration in durations),
        }

    segments = sorted({_segment(crm, pid) for pid in first})
    contacted = Counter(_segment(crm, pid) for pid in first)
    replied = Counter(_segment(crm, pid) for pid in converted)
    statuses = Counter(item.status for item in crm.outbox.values())
    return {
        "schema": "sdr-metrics/1",
        "firstContacts": len(first),
        "positiveProspects": len(converted),
        "positivePer100": round(100 * len(converted) / len(first), 2) if first else None,
        "bySegment": {
            f"S{n:03}": {"firstContacts": contacted[key], "positiveProspects": replied[key]}
            for n, key in enumerate(segments, start=1)
        },
        "accepted": len(accepted),
        "acceptedByStep": dict(sent),
        "ready": statuses[OutreachStatus.READY],
        "uncertain": statuses[OutreachStatus.SENDING] + statuses[OutreachStatus.UNKNOWN],
        "messages": len(crm.messages),
        "inboundByCategory": dict(inbound),
        "responseMinutes": {
            **target_metrics,
            "count": len(minutes),
            "pending": pending,
            "median": median(minutes) if minutes else None,
            "min": min(minutes, default=None),
            "max": max(minutes, default=None),
        },
        "suppressions": dict(Counter(s.reason.value for s in crm.suppressions.values())),
        "deals": dict(Counter(d.stage.value for d in crm.deals.values())),
    }


def _note_lines(noted: JsonObject) -> list[str]:
    lines = []
    if noted["unread"]:
        lines.append(f"Owner notes unread: {noted['unread']} (oldest {noted['oldest']})")
    if noted["toConfirm"]:
        lines.append("Owner notes read since the last report:")
    for row in noted["toConfirm"]:
        parts = [row["date"], row["status"]]
        if row["status"] == "invalid":
            parts.append(row["reason"])
        else:
            parts += [row["prospect"]] if row["prospect"] else []
            parts.append(row["understood"])
            parts += [f"question: {row['question']}"] if row["question"] else []
            parts += [f"will not do: {'; '.join(row['wontDo'])}"] if row["wontDo"] else []
            parts += [f"blocked: {', '.join(row['blocked'])}"] if row["blocked"] else []
        lines.append("- " + " | ".join(parts))
    return lines


def report_text(data: JsonObject, *, fresh: bool) -> str:
    """Render the owner's snapshot without consulting a clock, mailbox or model."""

    def counts(values):
        if values is None:
            return "unknown"
        return ", ".join(f"{key}: {value}" for key, value in sorted(values.items())) or "none"

    activity = data["dailyActivity"]
    positive = activity["positiveReplies"]
    status = "current" if fresh and data["inboundKnown"] else "incomplete"
    lines = [
        f"Daily report for {data['date']}",
        f"Mail: {status} (last sync: {data['mailboxSyncedAt'] or 'never'})",
        "",
        f"Daily capacity used: {data['used']} of {data['cap']}",
        f"Accepted by step: {counts(data['stepsSent'])}",
        f"Uncertain sends, all days: {data['uncertainSends']}",
        f"Contacted by segment: {counts(activity['contactedBySegment'])}",
        f"Replies sent: {activity['emailReplies']}",
        *([f"Referrals sent: {activity['referrals']}"] if activity.get("referrals") else []),
        f"Positive replies received: {positive if positive is not None else 'unknown'}",
        f"Received today: {counts(data['byMessageDate'])}",
        f"Prospecting by market: {counts(data['marketProspecting'])}",
        "",
        f"Deals by stage: {counts(data['deals']['byStage'])}",
        f"Overdue: {counts(data['deals']['overdue'])}",
        *([*_note_lines(data["ownerNotes"]), ""] if "ownerNotes" in data else []),
        "Pending owner actions:",
    ]
    waiting = data.get("goodWithoutFirstContact")
    if waiting is not None:
        reasons = ", ".join(f"{reason}: {n}" for reason, n in waiting.items())
        total = f"A or B without a first contact: {sum(waiting.values())}"
        lines.insert(
            lines.index("Pending owner actions:") - 3, total + (reasons and f" ({reasons})")
        )
    if data.get("setAside"):
        lines.insert(
            2,
            f"Mail set aside unread: {data['setAside']}. Read it in the mailbox and close "
            "each review in replies.",
        )
    if held := data.get("heldFollowUps"):
        lines.insert(2, f"Follow-ups held until a new dossier: {counts(held)}")
    if stalled := data.get("firstContactsStalled"):
        lines.insert(
            1,
            f"Alert: no first contacts for {stalled['workdays']} workdays "
            f"(last accepted on {stalled['lastContact']}).",
        )
    overdue = {row["prospectId"] for row in data.get("ownerAlerts", [])}
    for item in data["ownerPending"]:
        name = item["company"] or item["prospectId"]
        flag = "OVERDUE " if item["prospectId"] in overdue else ""
        lines.append(f"- {flag}{item['due']} | {name} | {item['action']}")
    if not data["ownerPending"]:
        lines.append("None")
    for segment, progress in sorted(data["commercialProgress"].items()):
        lines.append(f"{segment}: {counts(progress)}")
    if "funnel" in data:
        funnel = ", ".join(f"{key}: {value}" for key, value in data["funnel"].items())
        timing = data["replyTime"]
        current = data["deals"]["byStage"].get("qualified", 0)
        lines.extend(
            [
                "",
                f"All-time funnel: {funnel}",
                "The cumulative qualified count includes bookings, offers and wins.",
                f"Deals currently in the qualified stage: {current}",
                f"Replies over 28 days: {timing['answered']} answered, "
                f"{timing['unanswered']} unanswered",
            ]
        )
        if timing["answered"]:
            lines.append(
                f"Working hours to reply: median {timing['medianHours']}, "
                f"maximum {timing['maxHours']}"
            )
        for trial in data["experiments"]:
            if trial.get("decision"):
                lines.append(
                    f"Experiment {trial['id']} ({trial['closeReason']}): {trial['decision']}"
                )
    return "\n".join(lines) + "\n"
