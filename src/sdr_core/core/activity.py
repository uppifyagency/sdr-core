"""One interpretation of classified mail, deal ownership and prospect eligibility."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sdr_core.core import (
    experiments,
    inbound,
    notes,
    owner,
    research,
    segments,
    send_policy,
    suppression,
    work,
)
from sdr_core.core.codec import JsonObject
from sdr_core.core.deals import Assignee, Deal, DealStage, Fact, QualificationField, Request
from sdr_core.core.model import (
    OPEN,
    AttemptOutcome,
    Category,
    Classification,
    CommandRejected,
    CrmState,
    Direction,
    EmailAddress,
    Message,
    MessageId,
    Outreach,
    ProspectId,
    Referral,
    Reply,
    SendingPolicy,
    SequenceStep,
    Stage,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.profile.schema import Mailboxes, OfferFollowUps, Profile

REVIEW = (Category.NEEDS_REVIEW, Category.NON_COMMERCIAL, Category.ADMIN)
NO = (Category.REFUSAL, Category.OPT_OUT)

Deferral = research.FirstContact | research.FollowUp | research.Hold
WAITING = {
    research.Hold.REQUALIFY: "record a complete dossier dated after the parking",
    research.Hold.FAILED_ATTEMPT: "an attempt to this prospect failed",
    research.Hold.AUTO_REPLY: "an automatic reply followed the first send",
    research.FollowUp.REVIEW: "the dossier is incomplete or carries an exclusion",
    research.FollowUp.TIMING: "the dossier says to wait",
    research.FollowUp.CONTACT: "the dossier lacks a level that follow-ups require",
}


class StepDeferred(CommandRejected):
    """The step waits for a review, not for a date. The queue counts these by reason."""

    def __init__(self, reason: Deferral, detail: str) -> None:
        super().__init__(f"deferred ({reason.value}): {detail}")
        self.reason = reason


def bound(crm: CrmState) -> OperationsProfile:
    rules = work.rules_of(crm)
    if crm.policy != SendingPolicy.from_profile(rules.profile):
        raise CommandRejected("inconsistent operations profile and sending policy")
    return rules


# The sender writes the mail date. Accept an error up to this long.
DATE_TOLERANCE = timedelta(days=1)


def index(crm: CrmState, rules: OperationsProfile) -> owner.OwnerIndex:
    humans = {
        key
        for key, c in crm.classifications.items()
        if c.category == Category.REPLY and key not in crm.reviewed
    }
    owners = owner.owner_index(
        crm,
        rules.profile.mailboxes,
        humans,
        mailbox_providers=frozenset(rules.profile.caps.shared_domains),
    )
    holds = dict(_holds(crm, rules))
    aside = _set_aside(crm, rules)
    aside_held: set[ProspectId] = set()
    for key, (mailbox, domain) in aside.items():
        pids = {
            prospect.id
            for prospect in crm.prospects.values()
            if any(_reaches(c.email, mailbox, domain) for c in prospect.contacts)
            or (domain and _related_host(owner._site_host(prospect), domain))
        }
        pids |= set(crm.messages[key].prospect_ids)
        aside_held |= pids
        if pids := pids | set(holds.get(key, ())):
            holds[key] = tuple(sorted(pids))
    unconfirmed = {
        o.prospect_id
        for o in crm.outbox.values()
        if isinstance(o.purpose, (Reply, Referral)) and o.status in OPEN
    }
    waiting = frozenset(unconfirmed.union(*holds.values()))
    released = dict(owners.replies)
    for pid, deal in crm.deals.items():
        if deal.handed_back_at:
            key = ("prospect", pid)
            released[key] = max(deal.handed_back_at, released.get(key, deal.handed_back_at))
        # The agent's move is newer than the owner's last mail only after a reply or a hand back.
        if (
            deal.next_action
            and deal.next_action.assignee == Assignee.AGENT
            and deal.stage != DealStage.NURTURE
        ):
            key = ("prospect", pid)
            released[key] = max(deal.at, released.get(key, deal.at))
        elif agent_follows_offer(deal, rules.profile):
            # The offer mail carries the deal's own instant, and a hold ends only after it.
            key, after = ("prospect", pid), deal.at + timedelta(microseconds=1)
            released[key] = max(after, released.get(key, after))
    return replace(
        owners,
        replies=released,
        holds=holds,
        waiting=waiting,
        set_aside=tuple(sorted(aside.values(), key=str)),
        set_aside_held=frozenset(aside_held),
    )


def agent_follows_offer(deal: Deal, profile: Profile) -> bool:
    """The agent follows up the owner's offer, then resumes after nurture. Owner mail up to the
    deal's last move is known: any later one hands the deal to the owner."""
    action = deal.next_action
    return bool(
        profile.deals.offer_follow_ups == OfferFollowUps.AGENT
        and deal.offered_at
        and action
        and (
            deal.stage == DealStage.NURTURE
            or (deal.stage == DealStage.OFFER and action.assignee == Assignee.PROSPECT)
        )
    )


def _set_aside(crm: CrmState, rules: OperationsProfile) -> dict[MessageId, tuple[str, str | None]]:
    """Open messages the reader set aside, with the mailbox and company domain they hold."""
    shared = frozenset(rules.profile.caps.shared_domains)
    found = {}
    for msg in crm.messages.values():
        item = crm.classifications.get(msg.id)
        if not item or item.evidence != inbound.SET_ASIDE or msg.id in crm.reviewed:
            continue
        domain = msg.sender.rpartition("@")[2].lower()
        company = None if not shared.isdisjoint(owner._hosts(msg.sender)) else domain
        found[msg.id] = (suppression._mailbox(msg.sender), company)
    return found


def _related_host(host: str | None, domain: str) -> bool:
    return bool(host) and (
        host == domain or host.endswith("." + domain) or domain.endswith("." + host)
    )


def _reaches(address: str, mailbox: str, domain: str | None) -> bool:
    return suppression._mailbox(address) == mailbox or (
        domain is not None and _related_host(address.rpartition("@")[2].lower(), domain)
    )


def closed_referral(crm: CrmState, msg: Message) -> bool:
    """A commercial close retires earlier suggestions on that sequence only."""
    item = crm.classifications.get(msg.id)
    return bool(
        item
        and item.referred
        and item.category in (Category.AUTO_REPLY, Category.NON_COMMERCIAL)
        and any(
            msg.prospect_ids == (closure.prospect_id,)
            and msg.at <= closure.at
            and (
                msg.thread_id == closure.thread_id
                or suppression._mailbox(msg.sender) == suppression._mailbox(address)
            )
            for address, closure in crm.sequence_closures.items()
        )
    )


def _holds(crm: CrmState, rules: OperationsProfile) -> Mapping[MessageId, tuple[ProspectId, ...]]:
    """The prospects that each open message holds. A hold never reaches anyone else.

    A linked message holds its prospects. An unlinked one that may be a reply holds the
    prospects it may come from: those with the sender's address, and those already
    contacted at the sender's company.

    A refusal already stops the writer's own sequence. It holds the prospect while a colleague
    has another sequence, because only a person can tell if the writer speaks for the company.
    """
    holds: dict[MessageId, tuple[ProspectId, ...]] = {}
    unlinked = []
    sent = defaultdict(set)
    for o in crm.outbox.values():
        if o.receipt and isinstance(o.purpose, SequenceStep):
            sent[o.prospect_id].add((suppression._mailbox(o.to), o.thread_id))
    for msg in crm.messages.values():
        item = crm.classifications.get(msg.id)
        if not item or msg.direction != Direction.INBOUND or msg.id in crm.reviewed:
            continue
        if item.category not in (*REVIEW, *NO, Category.REPLY) or closed_referral(crm, msg):
            continue
        if not msg.prospect_ids:
            if item.category in (*NO, Category.REPLY, Category.NEEDS_REVIEW):
                unlinked.append(msg)
            continue
        # After a reply, the next action of its deal says who moves.
        pids = tuple(p for p in msg.prospect_ids if item.category in REVIEW or p not in crm.deals)
        if item.category in NO:
            writer = suppression._mailbox(msg.sender)
            pids = tuple(
                p
                for p in pids
                if any(
                    to != writer and (not thread or thread != msg.thread_id)
                    for to, thread in sent[p]
                )
            )
        if pids:
            holds[msg.id] = pids
    if not unlinked:
        return holds
    shared = frozenset(rules.profile.caps.shared_domains)
    by_mailbox = defaultdict(set)
    for prospect in crm.prospects.values():
        for contact in prospect.contacts:
            by_mailbox[suppression._mailbox(contact.email)].add(prospect.id)
    confirmed, possible = _companies(crm, shared)
    for msg in unlinked:
        hosts = list(owner._hosts(msg.sender))
        pids = set(by_mailbox.get(suppression._mailbox(msg.sender), ()))
        if hosts and shared.isdisjoint(hosts):
            for host in hosts:
                pids.update(pid for _, pid in _contacted_before(msg, confirmed.get(host, ())))
            for key in [*(("at", host) for host in hosts), ("under", hosts[0])]:
                # A second prospect on one name suggests an unlisted shared platform. One
                # contacted after the scan proves nothing, so it never releases a hold.
                found = _contacted_before(msg, possible.get(key, ()))
                if sum(at < (msg.received_at or msg.at) for at, _ in found) < 2:
                    pids.update(pid for _, pid in found[:1])
        if pids:
            holds[msg.id] = tuple(sorted(pids))
    return holds


def _contacted_before(msg: Message, rows):
    """Rows of first contact time and prospect that this message may answer, in order."""
    # `received_at` is when a scan found the message, so old mail can carry a late one.
    latest = max(msg.at, msg.received_at or msg.at)
    return [(at, pid) for at, pid in rows if at < latest and at - DATE_TOLERANCE < msg.at]


def _companies(crm: CrmState, shared: frozenset[str]):
    """Prospects with their first contact time, by website and mail domain.

    A website is confirmed when a contact has a mailbox on it. Every other name may belong
    to a platform, so only its two earliest prospects matter. `under` lists the names below
    a domain.
    """
    contacted: dict[ProspectId, datetime] = {}
    for item in crm.outbox.values():
        if item.receipt:
            at = item.receipt.accepted_at
            contacted[item.prospect_id] = min(at, contacted.get(item.prospect_id, at))
    confirmed, possible = defaultdict(list), defaultdict(dict)
    for pid, at in sorted(contacted.items(), key=lambda row: (row[1], row[0])):
        prospect = crm.prospects[pid]
        site = owner._site_host(prospect)
        own = any(site in owner._hosts(c.email) for c in prospect.contacts)
        for name in {site, *(c.email.rsplit("@", 1)[1] for c in prospect.contacts)} - {None}:
            hosts = list(owner._hosts("@" + name))
            if not shared.isdisjoint(hosts):
                continue
            keys = [("under", parent) for parent in hosts[1:]]
            if own and name == site:
                confirmed[name].append((at, pid))
            else:
                keys.append(("at", name))
            for key in keys:
                if len(possible[key]) < 2:
                    possible[key][pid] = at
    return confirmed, {key: [(at, p) for p, at in rows.items()] for key, rows in possible.items()}


_OFFER = re.compile(
    r"\b(?:attached (?:is |please find )?|here(?: is|'s) |sending (?:you )?)"
    r"(?:the |our |my |your |a |an )?(?:quote|proposal|offer|estimate)\b"
    r"|\b(?:quote|proposal|offer|estimate) (?:is )?attached\b"
    r"|(?:[$€£]|\b(?:USD|EUR|GBP)\b)\s*\d|\d\s*(?:[$€£]|(?:USD|EUR|GBP)\b)",
    re.I,
)


def _owner_copy(crm: CrmState, msg: Message) -> CrmState:
    """Resolve a sent copy only when no matching attempt can still claim it."""
    recipients = set(msg.to + msg.cc)
    claimed = any(o.receipt and o.receipt.provider_id == msg.id for o in crm.outbox.values())
    pending = not claimed and any(
        o.status in OPEN
        and (o.to in recipients or (msg.thread_id and o.thread_id == msg.thread_id))
        for o in crm.outbox.values()
    )
    msg = replace(
        msg,
        pending_owner_check=pending,
        owner_mail=not (claimed or pending),
        contains_offer=msg.contains_offer and not claimed,
    )
    state = replace(crm, messages={**crm.messages, msg.id: msg})
    return _event(state, msg) if msg.owner_mail else state


def settle_owner_copies(crm: CrmState) -> CrmState:
    pending = (m for m in crm.messages.values() if m.pending_owner_check)
    for msg in sorted(pending, key=lambda m: (m.at, m.id)):
        crm = _owner_copy(crm, msg)
    return crm


def _event(crm: CrmState, msg: Message) -> CrmState:
    rules = work.rules_of(crm)
    boxes = rules.profile.mailboxes
    agents = {boxes.send, *boxes.read_only} - {boxes.owner}
    recipients = set(msg.to + msg.cc)
    category = crm.classifications[msg.id].category
    deals = dict(crm.deals)
    calendar = rules.profile.calendar
    by = rules.profile.deals.offer_follow_ups
    for pid in msg.prospect_ids:
        previous = deals.get(pid)
        if msg.owner_mail:
            if not previous or not previous.next_action or msg.at < previous.at:
                continue
            if msg.id == previous.offer_message_id:
                continue
            if (
                previous.stage == DealStage.OFFER
                and previous.next_action.assignee == Assignee.OWNER
                and previous.next_action.nudge
            ):
                deals[pid] = previous.owner_follow_up(msg.at, calendar)
            elif msg.contains_offer and previous.stage != DealStage.OFFER:
                offer = previous.offer_sent(msg.at, calendar, answering=True, by=by)
                deals[pid] = replace(offer, offer_message_id=msg.id, handed_back_at=None)
            else:
                deals[pid] = Deal.owner_contact(msg.at, calendar, previous)
        elif msg.sender == boxes.owner and recipients - agents - {boxes.owner}:
            deals[pid] = Deal.owner_contact(msg.at, calendar, previous)
        elif msg.direction == Direction.INBOUND and msg.sender not in agents | {boxes.owner}:
            if category == Category.REPLY and recipients & agents:
                owed = previous and crm.messages.get(previous.reply_to)
                deals[pid] = Deal.inbound(
                    msg.id, msg.at, calendar, previous, msg.received_at, owed and owed.at
                )
            elif category == Category.REPLY and boxes.owner in recipients:
                deals[pid] = Deal.owner_contact(msg.at, calendar, previous)
            elif category in NO and previous:
                deals[pid] = previous.refused(msg.at, category, msg.id, msg.received_at)
    return replace(crm, deals=deals)


def configure_operations(crm: CrmState, rules: OperationsProfile, at: datetime):
    policy = SendingPolicy.from_profile(rules.profile)
    changed = crm.operations != rules or crm.policy != policy
    state = replace(crm, operations=rules, policy=policy)
    if changed:
        state = suppression.stop_ready(state, lambda _: True)
        if not crm.operations or crm.operations.profile.mailboxes != rules.profile.mailboxes:
            state = replace(state, mailbox_synced_at=None)
        by = rules.profile.deals.offer_follow_ups
        if crm.operations and crm.operations.profile.deals.offer_follow_ups != by:
            moved = {pid: deal.offer_follow_ups_by(by) for pid, deal in state.deals.items()}
            state = replace(state, deals=moved)
        for msg in sorted(crm.messages.values(), key=lambda m: (m.at, m.id)):
            if msg.id in crm.classifications and msg.id not in crm.reviewed:
                state = _event(state, msg)
        if state.experiments:
            for pid in work.eligible(state, rules, at):
                state = experiments.assign(state, state.prospects[pid], at)
    return state, {"version": rules.version, "digest": rules.digest}


def ingest_message(
    crm: CrmState,
    payload: inbound.IngestMessage,
    at: datetime,
    recorded: Classification | None = None,
    *,
    track_owner: bool = True,
    track_notes: bool = True,
):
    """`track_owner` and `track_notes` are off when a ledger written before them replays."""
    note = track_notes and payload.id not in crm.messages and notes.is_note(crm, payload)
    state, result = inbound.ingest_message(crm, payload, at, recorded, unlinked=note)
    if note:
        state = notes.record(state, payload)
        result["ownerNote"] = state.owner_notes[payload.id].status
        return state, result
    if state.operations and payload.id not in crm.messages:
        msg = state.messages[payload.id]
        boxes = state.operations.profile.mailboxes
        if track_owner and (
            msg.sender == boxes.owner
            or (msg.direction == Direction.OUTBOUND and msg.sender == boxes.send)
        ):
            writers = _writers(state, boxes)
            linked = msg.prospect_ids
            if not linked and msg.direction == Direction.OUTBOUND:
                # Inbound mail links only by its sender: linking it here would hold the prospect.
                linked = tuple(set().union(*(writers[a] for a in msg.to)))
            pid = linked[0] if len(linked) == 1 else None
            prospect = state.prospects.get(pid)
            if (
                pid in state.deals
                and prospect
                and any(
                    pid in writers[a] or any(c.email == a for c in prospect.contacts)
                    for a in msg.to
                )
            ):
                written = inbound.evidence_text(payload.body)
                msg = replace(msg, prospect_ids=(pid,), contains_offer=bool(_OFFER.search(written)))
                state = _owner_copy(state, msg)
                result["prospectIds"] = [pid]
                result["ownerMail"] = state.messages[msg.id].owner_mail
                return state, result
        state = _event(state, msg)
    return state, result


def _writers(crm: CrmState, boxes: Mailboxes) -> defaultdict[EmailAddress, set[ProspectId]]:
    """The addresses that wrote a human reply about each prospect. Ours never count, even
    when old data linked them: a copy to our own mailbox reaches nobody outside."""
    ours = {boxes.send, boxes.owner, *boxes.read_only}
    found = defaultdict(set)
    for msg in crm.messages.values():
        item = crm.classifications.get(msg.id)
        if (
            msg.direction == Direction.INBOUND
            and item
            and item.category == Category.REPLY
            and msg.id not in crm.reviewed
            and msg.sender not in ours
        ):
            found[msg.sender].update(msg.prospect_ids)
    return found


@dataclass(frozen=True)
class ResolveNonCommercial:
    message_id: MessageId
    evidence: str
    # Also dismisses a linked reply: nobody wrote it, so the sequence goes on.
    automatic: bool = False


def resolve_non_commercial(crm: CrmState, payload: ResolveNonCommercial, at: datetime):
    key = payload.message_id
    item = crm.classifications.get(key)
    # A human reply needs an answer, unless nothing links it to a prospect or the deal is won.
    closed = (
        item
        and item.category == Category.REPLY
        and all(
            pid in crm.deals and crm.deals[pid].stage == DealStage.WON
            for pid in crm.messages[key].prospect_ids
        )
    )
    automatic = payload.automatic and item and item.category == Category.REPLY
    refusal = item and item.category in NO and crm.operations
    if (
        not item
        or not (
            item.category in REVIEW
            or (item.category == Category.AUTO_REPLY and item.referred)
            or closed
            or automatic
            or (refusal and key in index(crm, crm.operations).holds)
        )
        or not payload.evidence.strip()
        or key in crm.reviewed
        or item.evidence == inbound.SET_ASIDE
    ):
        raise CommandRejected("only an unresolved review with evidence may be dismissed")
    if any(
        isinstance(o.purpose, (Reply, Referral))
        and o.purpose.message_id == key
        and o.status in OPEN
        for o in crm.outbox.values()
    ):
        raise CommandRejected("an answer to this message is in flight: reconcile it first")
    crm = replace(crm, reviewed=(*crm.reviewed, key))
    if automatic:
        for deal in crm.deals.values():
            if any(
                proof and proof.message_id == key
                for proof in (*deal.qualification.values(), deal.request)
            ):
                raise CommandRejected("message is cited as qualification evidence")
        for pid in crm.messages[key].prospect_ids:
            crm = _without_reply(crm, pid, crm.messages[key], at)
    return crm, {"reviewed": key}


def _without_reply(crm: CrmState, pid: ProspectId, auto: Message, at: datetime) -> CrmState:
    """Undo what an automatic message did to its deal, unless someone has moved it since."""
    deal = crm.deals.get(pid)
    if deal and (
        deal.reply_to != auto.id
        or not deal.next_action
        or deal.next_action.assignee != Assignee.AGENT
        or deal.stage == DealStage.NURTURE
    ):
        return crm
    moved = deal and deal.at != auto.at
    rules = work.rules_of(crm)
    linked = [m for m in crm.messages.values() if pid in m.prospect_ids]
    replies = [
        m
        for m in linked
        if m.id in crm.classifications
        and crm.classifications[m.id].category == Category.REPLY
        and m.id not in crm.reviewed
    ]
    if moved or replies or any(m.sender == rules.profile.mailboxes.owner for m in linked):
        if not deal:
            return crm
        # There was a conversation before. Its previous state is gone, so a person decides.
        latest = max(replies, key=lambda m: (m.at, m.id), default=None)
        action = "Decide the next step: the last message was automatic"
        deal = replace(deal, reply_to=latest.id if latest else None)
        deal = deal.handoff(max(at, deal.at), rules.profile.calendar, action)
        return replace(crm, deals={**crm.deals, pid: deal})
    deals = {key: value for key, value in crm.deals.items() if key != pid}
    prospect = crm.prospects[pid]
    if prospect.stage == Stage.REPLIED:
        contacted = any(o.prospect_id == pid and o.receipt for o in crm.outbox.values())
        prospect = replace(prospect, stage=Stage.CONTACTED if contacted else Stage.TO_CONTACT)
    return replace(crm, deals=deals, prospects={**crm.prospects, pid: prospect})


@dataclass(frozen=True)
class ConfirmReply:
    message_id: MessageId
    evidence: str
    prospect_id: ProspectId | None = None  # required when the message has no single link
    qualification: dict[QualificationField, Fact] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    request: Request | None = field(default=None, metadata={"omit_empty": True})


def confirm_reply(
    crm: CrmState, payload: ConfirmReply, at: datetime
) -> tuple[CrmState, JsonObject]:
    """Someone read a message that the rules could not place: this prospect wrote it."""
    boxes = work.rules_of(crm).profile.mailboxes
    key = payload.message_id
    msg = crm.messages.get(key)
    item = crm.classifications.get(key)
    if (
        not msg
        or not item
        or not (
            item.category in REVIEW or (item.category == Category.REPLY and not msg.prospect_ids)
        )
        or inbound.BOUNCE_SENDER.search(msg.sender)
        or msg.sender in {boxes.owner, boxes.send, *boxes.read_only}
        or not payload.evidence.strip()
        or key in crm.reviewed
        or item.evidence == inbound.SET_ASIDE
    ):
        raise CommandRejected("only an unresolved message with evidence may be confirmed")
    pid = payload.prospect_id or (msg.prospect_ids[0] if len(msg.prospect_ids) == 1 else None)
    if pid not in crm.prospects or (msg.prospect_ids and pid not in msg.prospect_ids):
        raise CommandRejected("name the prospect that wrote the message")
    deal = crm.deals.get(pid)
    if deal and deal.stage != DealStage.WON and msg.at <= deal.at:
        raise CommandRejected("the conversation has moved on: dismiss this message")
    msg = replace(msg, prospect_ids=(pid,))
    state = _event(inbound.confirm(crm, msg, payload.evidence.strip()), msg)
    result = {"messageId": key, "prospectId": pid}
    if payload.qualification or payload.request:
        state, progress = work.update_deal(
            state,
            work.UpdateDeal(
                pid,
                work.Transition.QUALIFY,
                qualification=payload.qualification,
                request=payload.request,
            ),
            at,
        )
        result.update(progress)
    return state, result


def check_recipient(
    crm: CrmState, owners: owner.OwnerIndex, pid: ProspectId, to: EmailAddress
) -> None:
    if reason := suppression.is_suppressed(crm, to):
        raise CommandRejected(f"{to} is suppressed ({reason})", "suppressed")
    if owner.owner_holds(owners, pid, to):
        raise CommandRejected("owner holds this conversation", "owner")
    if pid in owners.set_aside_held or any(
        _reaches(to, mailbox, domain) for mailbox, domain in owners.set_aside
    ):
        raise CommandRejected(
            "a message set aside by the mail reader holds this sender", "set_aside"
        )


def check_target(
    crm: CrmState,
    rules: OperationsProfile,
    owners: owner.OwnerIndex,
    pid: ProspectId,
    to: EmailAddress,
    at: datetime,
) -> None:
    check_recipient(crm, owners, pid, to)
    if pid in crm.parked and rules.profile.calendar.local_date(at) < crm.parked[pid].until:
        raise CommandRejected("prospect is parked", "parked")


def auto_reply(crm: CrmState, pid: ProspectId, to: EmailAddress) -> MessageId | None:
    """The latest unreviewed automatic reply linked to this prospect or from this address.

    Only mail since step 1 counts. The review must follow the scan that found the mail,
    whatever date the mail shows.
    """
    firsts = [
        o for o in crm.outbox.values() if o.to == to and o.purpose == SequenceStep(1) and o.receipt
    ]
    if not firsts:
        return None
    since = min(o.receipt.accepted_at for o in firsts)
    mailbox = suppression._mailbox(to)
    found = [
        msg
        for msg in crm.messages.values()
        if msg.direction == Direction.INBOUND
        and msg.at >= since
        and msg.id in crm.classifications
        and crm.classifications[msg.id].category == Category.AUTO_REPLY
        and (pid in msg.prospect_ids or suppression._mailbox(msg.sender) == mailbox)
        and not work.reviewed_after(crm, pid, msg.received_at or msg.at)
    ]
    return max(found, key=lambda msg: (msg.at, msg.id)).id if found else None


def follow_up_deferral(
    crm: CrmState, rules: OperationsProfile, pid: ProspectId, to: EmailAddress
) -> Deferral | None:
    """Why the next step after the first waits for a review. Replies never pass through here."""
    rule = rules.dossier.follow_up
    if rule is None:
        return None
    rows = [item for item in crm.outbox.values() if item.prospect_id == pid]
    # The same step later accepted for the same address replaces a failed attempt.
    accepted = defaultdict(list)
    for item in rows:
        if isinstance(item.purpose, SequenceStep):
            for attempt in item.attempts:
                if attempt.outcome == AttemptOutcome.SENT:
                    accepted[item.purpose, item.to].append(attempt.reserved_at)
    if research.Hold.FAILED_ATTEMPT in rule.hold_after and any(
        attempt.outcome == AttemptOutcome.FAILED
        and attempt.later_sent_id is None
        and not any(at > attempt.reserved_at for at in accepted[item.purpose, item.to])
        and not work.reviewed_after(crm, pid, attempt.outcome_at or attempt.reserved_at)
        for item in rows
        for attempt in item.attempts
    ):
        return research.Hold.FAILED_ATTEMPT
    if research.Hold.AUTO_REPLY in rule.hold_after and auto_reply(crm, pid, to):
        return research.Hold.AUTO_REPLY
    outcome = research.follow_up(rules.dossier, crm.prospects[pid])
    return None if outcome == research.FollowUp.CONTINUE else outcome


def check_step(
    crm: CrmState,
    rules: OperationsProfile,
    owners: owner.OwnerIndex,
    pid: ProspectId,
    to: EmailAddress,
    step: int,
    at: datetime,
) -> None:
    check_target(crm, rules, owners, pid, to, at)
    if pid in owners.waiting:
        raise CommandRejected(
            "prospect waits for our reply: handle it before any other step", "waiting_for_reply"
        )
    if pid in crm.deals:
        raise CommandRejected("deal already exists: use a reply", "deal")
    if work.requalify_pending(crm, pid):
        raise StepDeferred(research.Hold.REQUALIFY, WAITING[research.Hold.REQUALIFY])
    if step > 1:
        if reason := follow_up_deferral(crm, rules, pid, to):
            raise StepDeferred(reason, WAITING[reason])
    else:
        prospect = crm.prospects[pid]
        if prospect.stage != Stage.TO_CONTACT or inbound.sequence_halt(crm, pid):
            raise CommandRejected("prospect is not eligible for a first step")
        decision = research.first_contact(rules.dossier, rules.registry, prospect, at)
        if decision.reason:
            raise StepDeferred(decision.outcome, decision.reason)
        segment = rules.registry.segments[prospect.segment]
        if segment.status == segments.SegmentStatus.PILOT:
            day = rules.profile.calendar.local_date(at)
            cap = send_policy.daily_cap(crm, crm.policy, day)
            served = Counter(
                o.labels.get("segment", crm.prospects[o.prospect_id].segment)
                for o, _ in send_policy.step_reservations(crm, day)
                if o.purpose == SequenceStep(1)
            )
            if not segments.pick(rules.registry, served, [segment.id], cap):
                raise CommandRejected("pilot segment cap reached")


def check_reply(
    crm: CrmState,
    rules: OperationsProfile,
    owners: owner.OwnerIndex,
    pid: ProspectId,
    to: EmailAddress,
    key: MessageId,
    at: datetime,
) -> Message:
    check_target(crm, rules, owners, pid, to, at)
    msg = crm.messages.get(key)
    deal = crm.deals.get(pid)
    if (
        not msg
        or msg.sender != to
        or msg.prospect_ids != (pid,)
        or not msg.thread_id
        or msg.direction != Direction.INBOUND
        or crm.classifications[key].category != Category.REPLY
        or not deal
        or deal.reply_to != key
        or not deal.next_action
        or deal.next_action.assignee == Assignee.OWNER
        or at < deal.at
        or deal.next_action.due > rules.profile.calendar.local_date(at)
    ):
        raise CommandRejected("reply requires the current agent action and actual sender")
    for other in crm.messages.values():
        if (
            other.direction == Direction.INBOUND
            and other.id != key
            and other.at >= msg.at
            and (other.sender == to or other.thread_id == msg.thread_id)
            # What the owner wrote before the hand back or the offer needs no answer from us.
            and not (
                other.sender == rules.profile.mailboxes.owner
                and (
                    (deal.handed_back_at and other.at <= deal.handed_back_at)
                    or (agent_follows_offer(deal, rules.profile) and other.at <= deal.at)
                )
            )
            and (
                other.id not in crm.classifications
                or inbound.halts_sequence(crm, crm.classifications[other.id])
            )
        ):
            raise CommandRejected("review newer inbound before replying")
    return msg


def after_receipt(crm: CrmState, item: Outreach) -> CrmState:
    if not item.receipt or not isinstance(item.purpose, Reply):
        return crm
    deal = crm.deals.get(item.prospect_id)
    if (
        not deal
        or not deal.next_action
        or deal.reply_to != item.purpose.message_id
        or deal.at > item.attempts[-1].reserved_at
        or not crm.operations
        or deal.next_action.assignee == Assignee.OWNER
    ):
        return crm
    calendar = crm.operations.profile.calendar
    if calendar.local_date(item.receipt.accepted_at) < deal.next_action.due:
        return crm
    by = crm.operations.profile.deals.offer_follow_ups
    changed = deal.sent(item.receipt.accepted_at, calendar, by)
    return replace(crm, deals={**crm.deals, item.prospect_id: changed})


@dataclass(frozen=True)
class CloseSetAside:
    message_id: MessageId
    evidence: str


def close_set_aside(crm: CrmState, payload: CloseSetAside, at: datetime):
    """A person read a message set aside in the mailbox. Only the local host sends this:
    the review holds a whole company, so the model can neither dismiss nor confirm it."""
    key = payload.message_id
    item = crm.classifications.get(key)
    if (
        not item
        or item.evidence != inbound.SET_ASIDE
        or key in crm.reviewed
        or not payload.evidence.strip()
    ):
        raise CommandRejected("only an open message set aside may be closed, with evidence")
    return replace(crm, reviewed=(*crm.reviewed, key)), {"closed": key}
