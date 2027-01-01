"""Daily work derived from one immutable CRM snapshot and one local instant."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sdr_core.core import (
    activity,
    deals,
    evidence,
    experiments,
    inbound,
    notes,
    owner,
    prospecting,
    prospects,
    recipients,
    report,
    research,
    segments,
    send_policy,
    sequence,
    suppression,
    work,
)
from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.contact_policy import check_contact_policy
from sdr_core.core.model import (
    OPEN,
    Category,
    CommandRejected,
    CrmState,
    Direction,
    OutreachStatus,
    Referral,
    Reply,
    ReviewOutcome,
    SendingPolicy,
    SequenceStep,
    Stage,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.lanes.queue import ReplyState, Snapshot, choose_lane, summarize


@dataclass(frozen=True, kw_only=True)
class DailyQueue(Snapshot):
    details: JsonObject = field(repr=False)

    def as_json(self) -> JsonObject:
        return {**self.details, "hasWork": choose_lane(self) is not None}


def _conversations(crm, rules, owners, now, busy, prepared):
    day = rules.profile.calendar.local_date(now)
    replies = []
    pending = set()
    for msg in sorted(crm.messages.values(), key=lambda m: (m.at, m.id)):
        classification = crm.classifications.get(msg.id)
        if not classification or msg.direction != Direction.INBOUND or msg.id in crm.reviewed:
            continue
        if activity.closed_referral(crm, msg):
            continue
        category = classification.category
        refusal = category in activity.NO and msg.id in owners.holds
        pid = msg.prospect_ids[0] if len(msg.prospect_ids) == 1 else None
        candidates = []
        if pid and crm.operations:
            for address in classification.referred:
                try:
                    recipients.check_referral(crm, rules, owners, pid, msg.id, address, now)
                except CommandRejected:
                    continue
                candidates.append(address)
        if category not in (*activity.REVIEW, Category.REPLY) and not refusal and not candidates:
            continue
        deal = crm.deals.get(pid)
        # Mail that arrived after the deal was closed. A customer of a won deal writes to the
        # owner, who answers from their own mailbox. A lost deal reopens on a reply.
        late = deal and not deal.next_action and msg.at > deal.at
        customer = late and deal.stage == deals.DealStage.WON
        if customer and owners.contacts.get(("prospect", pid), deal.at) >= msg.at:
            continue
        if category == Category.REPLY and deal and deal.reply_to != msg.id and not customer:
            continue
        if deal and not deal.next_action and not late:
            state = ReplyState.CLOSED
        elif (
            not pid
            or customer
            or refusal
            or owner.owner_holds(owners, pid, msg.sender)
            or (deal and not late and deal.next_action.assignee == deals.Assignee.OWNER)
        ):
            state = ReplyState.OWNER
        elif category in activity.REVIEW or category == Category.AUTO_REPLY:
            state = ReplyState.AGENT
        elif not deal or not msg.thread_id:
            state = ReplyState.OWNER
        elif (
            (
                deal.stage == deals.DealStage.NURTURE
                or deal.next_action.assignee == deals.Assignee.PROSPECT
            )
            or msg.sender in busy
            or (pid in crm.parked and day < crm.parked[pid].until)
        ):
            continue
        else:
            state = ReplyState.AGENT
        draft = prepared.get((pid, msg.sender, Reply(msg.id)))
        if candidates:
            for (prospect, address, purpose), key in prepared.items():
                if (
                    prospect == pid
                    and address in candidates
                    and isinstance(purpose, Referral)
                    and purpose.message_id == msg.id
                ):
                    try:
                        send_policy.check_limits(crm, crm.policy, crm.outbox[key], now)
                        send_policy.check_mailbox_fresh(crm, crm.policy, now)
                    except CommandRejected:
                        continue
                    draft = key
                    break
        pending.update((pid, *owners.holds.get(msg.id, ())))
        replies.append(
            dict(
                id=msg.id,
                state=state,
                prospectId=pid,
                email=msg.sender,
                threadId=msg.thread_id,
                category=category,
                preparedId=draft if state == ReplyState.AGENT else None,
                **({"referralAddresses": candidates} if candidates else {}),
                deal=encode(deal),
                missing=deal.missing if deal else None,
                suppression=suppression.is_suppressed(crm, msg.sender),
                holds=owners.holds.get(msg.id, msg.prospect_ids),
            )
        )
    reminders, blocked = [], []
    for item in deals.due(crm.deals, day):
        if item.prospect_id in pending or item.kind == "owner":
            continue
        msg = crm.messages.get(item.reply_to)
        if msg and msg.sender in busy:
            continue
        deal = crm.deals[item.prospect_id]
        offer = item.stage == deals.DealStage.OFFER and item.kind == "nudge"
        try:
            if offer and not activity.agent_follows_offer(deal, rules.profile):
                raise CommandRejected("offer follow-ups belong to the owner", "owner")
            if not msg:
                raise CommandRejected("no received message to answer", "no_message")
            activity.check_reply(crm, rules, owners, item.prospect_id, msg.sender, msg.id, now)
        except CommandRejected as refused:
            if refused.code == "parked":
                continue  # a person chose the pause, and it has an end date
            # Nobody can send it, so a person must decide. Without a row it would vanish.
            blocked.append({**encode(item), "reason": refused.code, "detail": str(refused)})
            continue
        if not rules.profile.calendar.in_send_window(now):
            continue
        reminders.append(
            {
                **encode(item),
                "email": msg.sender,
                "threadId": msg.thread_id,
                "preparedId": prepared.get((item.prospect_id, msg.sender, Reply(msg.id))),
                **({"offerMessageId": deal.offer_message_id} if offer else {}),
            }
        )
    return replies, dict(reminders=reminders, blocked=blocked)


def _rotate(groups, registry, served, cap, limit, admit):
    rows = []
    served = served.copy()
    while len(rows) < limit:
        segment = segments.pick(registry, served, [k for k, v in groups.items() if v], cap)
        if not segment:
            break
        row = groups[segment].popleft()
        if admit(row):
            rows.append(row)
            served[segment] += 1
    return rows


SAMPLE = 8


def _deferred(groups, day):
    """Every count is complete. The examples are capped per reason and move on each day."""
    view = {}
    for kind, reasons in groups.items():
        sample = []
        for reason, ids in sorted(reasons.items()):
            start = day.toordinal() * SAMPLE % len(ids) if len(ids) > SAMPLE else 0
            sample.extend(
                dict(prospectId=ids[(start + i) % len(ids)], reason=reason)
                for i in range(min(SAMPLE, len(ids)))
            )
        counts = {reason: len(ids) for reason, ids in sorted(reasons.items())}
        view[kind] = dict(counts=counts, sample=sample)
    return view


def _follow_up_stop(crm, view, busy, day):
    """The rule that keeps a started sequence out of today's list before its prospect is judged."""
    if view.in_flight or view.to in busy:
        # The Sent copy of an uncertain send is not a message written outside the CRM.
        return "in_flight"
    if view.status != sequence.SequenceStatus.ACTIVE:
        return view.status.value
    if crm.follow_up_pause:
        return "paused"
    if not view.next_due or not view.thread_id:
        return "no_thread"
    if view.to not in {c.email for c in crm.prospects[view.prospect_id].contacts}:
        return "contact_removed"
    return "not_due" if view.next_due > day else None


def _history(crm, rules, owners, now):
    """Unimported first sends for internal review only. Never allocate a send slot."""
    day = rules.profile.calendar.local_date(now)
    recorded = {o.prospect_id for o in crm.outbox.values()}
    rows = []
    for msg in crm.messages.values():
        if (
            msg.direction != Direction.OUTBOUND
            or msg.sender != rules.profile.mailboxes.send
            or not msg.thread_id
            or len(msg.prospect_ids) != 1
            or len(msg.to) != 1
            or msg.cc
        ):
            continue
        pid = msg.prospect_ids[0]
        if pid in recorded or pid in owners.waiting or pid in crm.deals:
            continue
        if len(rules.profile.sequence.step_days) < 2:
            continue
        sent = rules.profile.calendar.local_date(msg.at)
        wait = timedelta(days=rules.profile.sequence.step_days[1])
        if sent > day - wait:
            continue
        try:
            activity.check_target(crm, rules, owners, pid, msg.to[0], now)
        except CommandRejected:
            continue
        if work.requalify_pending(crm, pid):
            continue
        rows.append(dict(prospectId=pid, messageId=msg.id, due=sent + wait))
    return sorted(rows, key=lambda row: (row["due"], row["messageId"]))


def _good_waiting(crm: CrmState, rules: OperationsProfile, now: datetime, waiting) -> dict:
    """Count by reason the fresh A or B dossiers that are not ready for a first contact.

    A deal is past the first contact. A prospect ready to write to waits only for its turn.
    """
    counts = Counter()
    for reason, pids in waiting:
        for pid in pids if reason != "deal" else ():
            p = crm.prospects[pid]
            if research.fresh(rules.dossier, p.dossier, now) and (
                research.score(rules.dossier, rules.registry, p, p.dossier).tier != research.Tier.C
            ):
                counts[reason] += 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def build_queue(
    crm: CrmState, profile: OperationsProfile, now: datetime, *, ghost_enabled: bool = True
) -> DailyQueue:
    rules = profile
    profile = rules.profile
    calendar = profile.calendar
    day = calendar.local_date(now)
    window = calendar.in_send_window(now)
    if crm.operations and activity.bound(crm) != rules:
        raise CommandRejected("queue profile differs from CRM")
    owners = activity.index(crm, rules)
    policy = crm.policy or SendingPolicy.from_profile(profile)
    cap = send_policy.daily_cap(crm, policy, day)
    reservations = send_policy.step_reservations(crm)
    today = [o for o, a in reservations if calendar.local_date(a.reserved_at) == day]
    remaining = max(0, cap - len(today))
    burst = timedelta(minutes=policy.burst_window_minutes)
    recent = sum(abs(a.reserved_at - now) < burst for _, a in reservations)
    try:
        send_policy.check_mailbox_fresh(crm, policy, now)
        fresh = True
    except send_policy.SendRejected:
        fresh = False
    slots = (
        max(0, min(remaining, policy.burst_limit - recent))
        if window and fresh and crm.operations
        else 0
    )
    in_flight = [o for o in crm.outbox.values() if o.status in OPEN]
    busy = {o.to for o in in_flight}
    held = owners.waiting | {o.prospect_id for o in in_flight}
    prepared = {}
    for draft in crm.outbox.values():
        if draft.status != OutreachStatus.READY:
            continue
        try:
            sequence.check_ready(crm, draft, now, owners)
        except CommandRejected:
            continue
        prepared[draft.prospect_id, draft.to, draft.purpose] = draft.id
    replies, moves = _conversations(crm, rules, owners, now, busy, prepared)
    # Deferrals leave before quotas, burst and domain limits, so they never take a slot.
    deferred = {"firstContact": defaultdict(list), "followUp": defaultdict(list)}

    def defer(kind, reason, pid):
        deferred[kind][reason.value].append(pid)

    # Every row that leaves without work or a deferral is counted under the rule that stopped it.
    stopped = {"firstContact": defaultdict(list), "followUp": defaultdict(list)}
    follows = []
    held_rows = {}
    for to, view in sequence.sequences(crm).items():
        pid = view.prospect_id
        if not view.sent and view.status == sequence.SequenceStatus.ACTIVE:
            continue  # No step went out: the prospect still counts as a first contact.
        if stop := _follow_up_stop(crm, view, busy, day):
            stopped["followUp"][stop].append(pid)
            continue
        try:
            activity.check_recipient(crm, owners, pid, to)
        except CommandRejected as refused:
            stopped["followUp"][refused.code].append(pid)
            continue
        if work.requalify_pending(crm, pid):
            defer("followUp", research.Hold.REQUALIFY, pid)
            continue
        try:
            activity.check_step(crm, rules, owners, pid, to, view.next_step, now)
            check_contact_policy(crm, pid, to, view.next_step, now)
            target = recipients.destination(crm, rules, owners, pid, to, view.next_step, now)
        except activity.StepDeferred as waiting:
            defer("followUp", waiting.reason, pid)
            p = crm.prospects[pid]
            if research.lifts_hold(rules.dossier, p.dossier, waiting.reason, now):
                row = dict(prospectId=pid, email=to, name=p.name, segment=p.segment)
                row |= dict(website=p.website, country=p.country, hold=waiting.reason)
                if waiting.reason == research.Hold.AUTO_REPLY:
                    row |= dict(messageId=activity.auto_reply(crm, pid, to))
                held_rows.setdefault(pid, (view.next_due, row))
            continue
        except CommandRejected as refused:
            if refused.code == "skipped":
                deferred["followUp"]["skipped"].append(pid)
            else:
                stopped["followUp"][refused.code].append(pid)
            continue
        follows.append(
            dict(
                prospectId=pid,
                email=target,
                **({"firstRecipient": to} if target != to else {}),
                step=view.next_step,
                due=view.next_due,
                threadId=view.thread_id,
                preparedId=prepared.get(
                    (pid, target, SequenceStep(view.next_step, to if target != to else None))
                ),
            )
        )
    follows.sort(key=lambda r: (r["due"], r["prospectId"], r["email"]))
    ready, research_rows = defaultdict(deque), defaultdict(deque)
    running = experiments.active(crm, now)
    classifications = []
    reviews = []
    searches = []
    policy_evidence = rules.dossier.evidence if crm.operations else None
    bounced = []
    undelivered = {
        address
        for item in crm.classifications.values()
        if item.category in (Category.HARD_BOUNCE, Category.SOFT_BOUNCE)
        for address in item.subjects
    }
    stale = set(research.to_research(rules.dossier, crm, now))
    for p in sorted(crm.prospects.values(), key=lambda p: (p.created_at, p.id)):
        pid, to = p.id, p.contacts[0].email
        if p.stage != Stage.TO_CONTACT:
            # Every address we wrote to bounced. Only a person can find the right one.
            parked = crm.parked.get(pid)
            dead = [c.email for c in p.contacts if c.email in undelivered]
            if dead and not (parked and day < parked.until):
                lost = prospects.unreached(crm, p)
                dead = [address for address in dead if address in lost]
                if dead:
                    row = dict(prospectId=pid, name=p.name, website=p.website, email=dead[0])
                    bounced.append(row)
            continue
        stop = None
        if pid in crm.deals:
            stop = "deal"
        elif pid in owners.waiting:
            stop = "waiting_for_reply"
        elif pid in held or to in busy:
            stop = "in_flight"
        elif p.segment is not None and rules.registry.closed_reason(p.segment):
            stop = "closed_segment"
        elif inbound.sequence_halt(crm, pid):
            stop = "stopped_by_mail"
        if stop:
            stopped["firstContact"][stop].append(pid)
            continue
        parked = crm.parked.get(pid)
        try:
            # A prospect awaiting requalification stays visible while its date still runs.
            activity.check_recipient(crm, owners, pid, to)
            sequence._check_sequence(crm, pid, to, 1, now)
            check_contact_policy(crm, pid, to, 1, now)
        except CommandRejected as refused:
            stopped["firstContact"][refused.code].append(pid)
            continue
        if work.requalify_pending(crm, pid):
            defer("firstContact", research.Hold.REQUALIFY, pid)
            continue
        paused = bool(parked and day < parked.until)
        if p.segment is None:
            if (
                not paused
                and p.source_key
                and any(
                    p.country in rules.registry.segments[k].countries
                    for k in rules.registry.open_ids()
                )
            ):
                classifications.append(
                    dict(
                        prospectId=pid,
                        name=p.name,
                        website=p.website,
                        city=p.city,
                        country=p.country,
                    )
                )
            else:
                stopped["firstContact"]["parked" if paused else "no_segment"].append(pid)
            continue
        full_review = False
        if p.dossier and (policy_evidence or p.current_review):
            last = p.current_review
            if last:
                if paused:
                    stopped["firstContact"]["parked"].append(pid)
                    continue
                outcome = last.review.outcome
                if (
                    outcome != ReviewOutcome.OPPORTUNITY
                    and now.astimezone(UTC) - last.at.astimezone(UTC) < rules.dossier.max_age
                ):
                    defer("firstContact", outcome, pid)
                    continue
                full_review = True
            elif not evidence.supported(policy_evidence, p):
                rating = research.score(rules.dossier, rules.registry, p, p.dossier)
                if (
                    rating.tier == research.Tier.C
                    and not rating.unchecked
                    and p.dossier.research.notes
                ):
                    if evidence.reviewable(crm, rules, p, owners, now):
                        reviews.append(
                            dict(
                                prospectId=pid,
                                name=p.name,
                                website=p.website,
                                dossierAt=p.dossier.at,
                                previousVersion=len(p.dossier_reviews),
                                parked=paused,
                            )
                        )
                    else:
                        stopped["firstContact"]["not_reviewable"].append(pid)
                    continue
                full_review = True
        if paused:
            stopped["firstContact"]["parked"].append(pid)
            continue
        row = dict(prospectId=pid, email=to, name=p.name, segment=p.segment)
        if full_review:
            research_rows[p.segment].append(
                dict(prospectId=pid, name=p.name, segment=p.segment, fullReview=True)
            )
            continue
        if pid in stale:
            research_rows[p.segment].append({**row, "website": p.website, "country": p.country})
            continue
        decision = research.first_contact(rules.dossier, rules.registry, p, now)
        resume = None
        if decision.outcome == research.FirstContact.MONITOR:
            resume = research.resume(rules.dossier, rules.registry, p, day)
        if resume == research.Resume.OCCASION_UNDATED and calendar.local_date(p.dossier.at) == day:
            defer("firstContact", resume, pid)  # studied today: the next study starts tomorrow
        elif resume:
            dated = {"occasionDate": p.dossier.occasion_date} if p.dossier.occasion_date else {}
            research_rows[p.segment].append(
                {**row, "website": p.website, "country": p.country, "resume": resume, **dated}
            )
        elif decision.refresh_contact:
            research_rows[p.segment].append({**row, "website": p.website, "country": p.country})
        elif decision.search and work.targeted_search(crm, rules, pid, now):
            points = research.score(rules.dossier, rules.registry, p, p.dossier).score
            found = dict(website=p.website, country=p.country, missing=decision.search)
            searches.append((-points, row | found))
        elif decision.reason:
            defer("firstContact", decision.outcome, pid)
        else:
            try:
                arms = experiments.arms_of(running, p)
            except CommandRejected:
                defer("firstContact", research.Hold.EXPERIMENT, pid)
                continue
            score = research.score(rules.dossier, rules.registry, p, p.dossier)
            facts = p.dossier.research
            ready[p.segment].append(
                dict(
                    **row,
                    score=score.score,
                    tier=score.tier,
                    notes=facts.notes,
                    persona=facts.persona,
                    language=facts.language,
                    arms=arms,
                    preparedId=prepared.get((pid, to, SequenceStep(1))),
                )
            )

    def priority(row):
        dossier = crm.prospects[row["prospectId"]].dossier
        preferred = rules.dossier.track_access and dossier.choices.get("access") == "decision_maker"
        return not preferred, -row["score"]

    for key, rows in ready.items():
        ready[key] = deque(sorted(rows, key=priority))

    def occasion_first(row):
        return "resume" not in row, "occasionDate" not in row, row.get("occasionDate", day)

    for key, rows in research_rows.items():
        research_rows[key] = deque(sorted(rows, key=occasion_first))
    counts = Counter({k: len(rows) for k, rows in ready.items()})
    served = Counter(
        o.labels.get("segment", crm.prospects[o.prospect_id].segment)
        for o in today
        if o.purpose == SequenceStep(1)
    )
    taken = Counter(o.to.rsplit("@", 1)[1] for o in today)

    def admit(row):
        domain = row["email"].rsplit("@", 1)[1]
        if domain not in policy.shared_domains and taken[domain] >= policy.per_domain_daily:
            return False
        taken[domain] += 1
        return True

    floor = cap // (len(policy.step_days) + 1)
    first_slots = max(slots - len(follows), min(slots, floor - sum(served.values())))
    new = _rotate(ready, rules.registry, served, cap, first_slots, admit)
    due = []
    for row in follows:
        if len(due) + len(new) >= slots:
            break
        if admit(row):
            due.append(row)
    new.extend(
        _rotate(
            ready,
            rules.registry,
            served + Counter(r["segment"] for r in new),
            cap,
            slots - len(due) - len(new),
            admit,
        )
    )
    studied = sum(
        bool(p.dossier and calendar.local_date(p.dossier.at) == day) for p in crm.prospects.values()
    )
    added = sum(calendar.local_date(p.created_at) == day for p in crm.prospects.values())
    study_limit = min(20, 60 - studied) if window else 0
    research_limit = study_limit if sum(counts.values()) < remaining + cap else 0

    def enabled(row):
        return ghost_enabled or not (crm.prospects[row["prospectId"]].source_key or "").startswith(
            "gm2-"
        )

    if not ghost_enabled:
        classifications = list(filter(enabled, classifications))
        reviews = list(filter(enabled, reviews))
        searches = [pair for pair in searches if enabled(pair[1])]
        held_rows = {pid: pair for pid, pair in held_rows.items() if enabled(pair[1])}
        research_rows = {k: deque(filter(enabled, rows)) for k, rows in research_rows.items()}

    # Held follow-ups take at most half, whatever their segment, so new accounts still advance.
    # They keep that half when enough accounts are ready: only a new dossier moves them on.
    held_first = sorted(held_rows.values(), key=lambda item: (item[0], item[1]["prospectId"]))
    todo = [row for _, row in held_first[: max(0, study_limit + 1) // 2]]
    studies = [row for rows in research_rows.values() for row in rows]
    waiting = [
        *deferred["firstContact"].items(),
        *stopped["firstContact"].items(),
        ("search", [row["prospectId"] for _, row in searches]),
        *(
            (r.value, [row["prospectId"] for row in studies if row.get("resume") == r])
            for r in research.Resume
        ),
        ("new_study", [row["prospectId"] for row in studies if "resume" not in row]),
    ]
    # One missing axis is a shorter study than a new company, and it opens a first contact.
    searches.sort(key=lambda item: item[0])
    if profile.extra_search:
        groups = [defaultdict(deque) for _ in range(3)]
        for row in [
            *(row for _, row in held_first),
            *(r for _, r in searches),
            *(r for rows in research_rows.values() for r in rows),
        ]:
            p = crm.prospects[row["prospectId"]]
            rank = 0
            if p.dossier:
                tier = research.score(rules.dossier, rules.registry, p, p.dossier).tier
                rank = 1 if tier in (research.Tier.A, research.Tier.B) else 2
            row["priority"] = ("new", "resume", "other")[rank]
            if research_limit > 0 or "hold" in row:
                groups[rank][p.segment].append(row)
        todo = []
        for group in groups:
            held_left = max(0, study_limit + 1) // 2

            def within_hold_limit(row):
                nonlocal held_left
                if "hold" not in row:
                    return True
                held_left -= 1
                return held_left >= 0

            todo = _rotate(
                group, rules.registry, counts, cap, max(0, study_limit), within_hold_limit
            )
            if todo:
                break
    else:
        todo += [row for _, row in searches[: max(0, research_limit - len(todo))]]
        new_rows = research_limit - len(todo)
        todo += _rotate(research_rows, rules.registry, counts, cap, new_rows, lambda _: True)
    review_slots = 0
    if policy_evidence and window:
        remaining_reviews = policy_evidence.reviews_per_day - evidence.reviews_today(
            crm, calendar, day
        )
        review_slots = max(0, min(5, remaining_reviews))
    markets = {m.name: m for m in profile.markets}
    blocks = [
        dict(
            market=b.market,
            scheduledAt=b.scheduled_at,
            nextRegion=prospecting.next_region(markets[b.market], crm.prospecting),
            segment=prospecting.suggest_segment(profile, rules.registry, b.market, counts, cap),
        )
        for b in prospecting.due_blocks(profile, crm.prospecting, now)
    ]
    tasks, alerts = report.owner_tasks(crm, profile, now)
    data = encode(
        dict(
            ownerPending=tasks,
            ownerAlerts=alerts,
            schema="sdr-queue/1",
            date=day,
            configured=bool(crm.operations),
            cap=cap,
            remaining=remaining,
            inWindow=window,
            mailboxFresh=fresh,
            sendableNow=slots,
            nextSendAt=send_policy.burst_release(crm, policy, now),
            reportDue=report.report_due(crm, profile, now),
            ownerNotes=[
                dict(id=note.message_id, at=note.at, text=note.text) for note in notes.unread(crm)
            ],
            notesToConfirm=len(notes.to_confirm(crm)),
            replies=replies,
            deals=moves,
            followUps=due,
            deferred=_deferred(deferred, day),
            stopped={
                kind: {reason: len(pids) for reason, pids in sorted(rows.items())}
                for kind, rows in stopped.items()
            },
            goodWithoutFirstContact=_good_waiting(crm, rules, now, waiting),
            historicalFollowUps=_history(crm, rules, owners, now),
            newContacts=new,
            followUpsPaused=bool(crm.follow_up_pause),
            toClassify=classifications[: max(0, research_limit)],
            toResearch=todo,
            toReview=reviews[:review_slots],
            reviewCount=len(reviews),
            prospectingDue=blocks,
            needProspects=window and added < 40 and sum(counts.values()) < 3 * cap,
            contactChecks=prospecting.pending_contact_checks(crm),
            bouncedContacts=bounced,
            segments=[
                dict(
                    id=k,
                    quota=float(rules.registry.segments[k].quota),
                    ready=counts[k],
                    firstContactsToday=served[k],
                )
                for k in rules.registry.open_ids()
            ],
            labels=experiments.vocabulary(crm, profile) if new else {},
            uncertain=[o.id for o in in_flight],
        )
    )
    if profile.extra_search and data["needProspects"]:
        data["extraSearch"] = encode(
            prospecting.extra_slot(
                profile, rules.registry, crm.prospecting, day, counts, cap, added
            )
        )
    return DailyQueue(details=data, **vars(summarize(data)))
