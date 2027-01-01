"""Command handlers for parking, deal transitions and profile-dependent admission."""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from sdr_core.core import experiments, inbound, prospecting, research
from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.deals import DealStage, Fact, QualificationField, Request, RequestType
from sdr_core.core.experiment_types import DeclareExperiment
from sdr_core.core.model import (
    OPEN,
    Category,
    CommandRejected,
    CrmState,
    Direction,
    ExtraAttempt,
    MessageId,
    Parked,
    ProspectId,
    Reply,
    Stage,
)
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospects import AddProspect, add_prospect, admit_prospect


def rules_of(crm: CrmState) -> OperationsProfile:
    if crm.operations is None:
        raise CommandRejected("operations profile required")
    return crm.operations


def reviewed_after(crm: CrmState, pid: ProspectId, event: datetime) -> bool:
    """A complete dossier recorded after the event is the review that lifts a hold."""
    dossier = crm.prospects[pid].dossier
    return bool(dossier and dossier.research.notes and dossier.at > event)


def requalify_pending(crm: CrmState, pid: ProspectId) -> bool:
    parked = crm.parked.get(pid)
    return bool(parked and parked.requalify and not reviewed_after(crm, pid, parked.at))


@dataclass(frozen=True)
class Park:
    prospect_id: ProspectId
    reason: str
    until: date | None = None
    requalify: bool = False
    # Another prospect is the same company: this one waits as long as a park can.
    duplicate_of: ProspectId | None = field(default=None, metadata={"omit_empty": True})


def worked(crm: CrmState, pid: ProspectId) -> bool:
    return (
        crm.prospects[pid].stage is not Stage.TO_CONTACT
        or pid in crm.deals
        or any(o.prospect_id == pid for o in crm.outbox.values())
        or any(pid in m.prospect_ids for m in crm.messages.values())
    )


def _check_duplicate(crm: CrmState, entry: Park) -> None:
    original = entry.duplicate_of
    if original == entry.prospect_id:
        raise CommandRejected("a prospect cannot be the duplicate of itself")
    if original not in crm.prospects:
        raise CommandRejected(f"unknown original prospect {original}")
    if (parked := crm.parked.get(original)) and parked.duplicate_of:
        raise CommandRejected(f"{original} is itself a declared duplicate")
    if worked(crm, entry.prospect_id):
        raise CommandRejected("only a prospect never worked can be parked as a duplicate")


@dataclass(frozen=True)
class ParkBatch:
    parks: tuple[Park, ...]


def park_batch(crm: CrmState, payload: ParkBatch, at: datetime) -> tuple[CrmState, JsonObject]:
    day = rules_of(crm).profile.calendar.local_date(at)
    if not 1 <= len(payload.parks) <= 2000:
        raise CommandRejected("park between 1 and 2000 prospects")
    additions = {}
    for entry in payload.parks:
        pid = entry.prospect_id
        if pid not in crm.prospects or pid in additions:
            raise CommandRejected(f"unknown or duplicate prospect {pid}")
        if not 1 <= len(entry.reason.strip()) <= 500:
            raise CommandRejected("parking requires a reason of 1 to 500 characters")
        if entry.duplicate_of is not None:
            _check_duplicate(crm, entry)
        longest = day + timedelta(days=365)
        until = entry.until or (longest if entry.duplicate_of else day + timedelta(days=30))
        if not day <= until <= longest:
            raise CommandRejected("park until today or within the next 365 days")
        # A later plain park cannot waive a requalification that is still owed.
        requalify = entry.requalify or requalify_pending(crm, pid)
        additions[pid] = Parked(entry.reason.strip(), until, at, requalify, entry.duplicate_of)
    return replace(crm, parked={**crm.parked, **additions}), {"parked": len(additions)}


def park(crm: CrmState, payload: Park, at: datetime) -> tuple[CrmState, JsonObject]:
    updated, _ = park_batch(crm, ParkBatch((payload,)), at)
    parked = updated.parked[payload.prospect_id]
    result: JsonObject = {
        "prospectId": payload.prospect_id,
        "parkedUntil": parked.until.isoformat(),
    }
    return updated, result | ({"requalify": True} if parked.requalify else {})


class Transition(StrEnum):
    QUALIFY = "qualify"
    CANCEL_CALL = "cancel_call"
    HANDOFF = "handoff"
    HAND_BACK = "hand_back"
    BOOK_CALL = "book_call"
    OFFER_SENT = "offer_sent"
    NURTURE = "nurture"
    WON = "won"
    LOST = "lost"


@dataclass(frozen=True)
class UpdateDeal:
    prospect_id: ProspectId
    transition: Transition
    action: str = ""
    reason: str = ""
    evidence: str = ""
    resume_on: date | None = None
    qualification: dict[QualificationField, Fact] = field(
        default_factory=dict, metadata={"omit_empty": True}
    )
    request: Request | None = field(default=None, metadata={"omit_empty": True})


def _latest_reply(crm: CrmState, pid: ProspectId) -> MessageId | None:
    """The prospect may have written to the owner only, after the message the deal knows."""
    boxes = rules_of(crm).profile.mailboxes
    replies = [
        m
        for m in crm.messages.values()
        if m.prospect_ids == (pid,)
        and m.direction is Direction.INBOUND
        and m.sender not in {boxes.owner, boxes.send, *boxes.read_only}
        and crm.classifications[m.id].category is Category.REPLY
        and m.id not in crm.reviewed
    ]
    latest = max(replies, key=lambda m: (m.at, m.id), default=None)
    return latest.id if latest else None


def update_deal(
    crm: CrmState, payload: UpdateDeal, at: datetime, *, legacy: bool = False
) -> tuple[CrmState, JsonObject]:
    calendar = rules_of(crm).profile.calendar
    pid = payload.prospect_id
    if pid not in crm.deals:
        raise CommandRejected("deal not found")
    deal = crm.deals[pid]
    # An answer to the message the deal owes is reserved: once sent, it will not move the deal.
    answering = any(
        o.purpose == Reply(deal.reply_to) and o.status in OPEN for o in crm.outbox.values()
    )
    if payload.qualification or payload.request or payload.transition == Transition.QUALIFY:
        deal = deal.qualify(at, payload.qualification, payload.request)
    match payload.transition:
        case Transition.QUALIFY:
            new = deal
        case Transition.CANCEL_CALL:
            new = deal.cancel_call(at, calendar)
        case Transition.HANDOFF:
            if deal.request and deal.request.type == RequestType.OFFER and not deal.opportunity:
                raise CommandRejected("qualify the offer request before handoff")
            new = deal.handoff(at, calendar, payload.action)
            if legacy:
                new = replace(new, pending_handoff=None)
        case Transition.HAND_BACK:
            new = deal.hand_back(at, calendar, _latest_reply(crm, pid))
        case Transition.BOOK_CALL:
            new = deal.book_call(at, calendar, answering)
        case Transition.OFFER_SENT:
            if legacy:
                deal._check_open(at)
                new = (
                    deal._move(DealStage.OFFER, at, deal.next_action)
                    if deal._owed and not answering
                    else deal._wait(DealStage.OFFER, at, calendar)
                )
            else:
                by = rules_of(crm).profile.deals.offer_follow_ups
                new = deal.offer_sent(at, calendar, answering, by)
        case Transition.NURTURE:
            new = deal.nurture(at, calendar, payload.reason, payload.resume_on)
        case Transition.WON | Transition.LOST:
            new = deal.close(
                at, DealStage(payload.transition), reason=payload.reason, evidence=payload.evidence
            )
    return replace(crm, deals={**crm.deals, pid: new}), {
        "prospectId": pid,
        "deal": encode(new),
        "missing": encode(new.missing),
        "stage": new.stage.value,
    }


def eligible(crm: CrmState, rules: OperationsProfile, at: datetime) -> tuple[ProspectId, ...]:
    return tuple(
        sorted(
            p.id
            for p in crm.prospects.values()
            if not research.first_step_refusal(rules.dossier, rules.registry, p, at)
        )
    )


def declare_experiment(crm: CrmState, spec: DeclareExperiment, at: datetime):
    rules = rules_of(crm)
    spec = experiments.admit_experiment(crm, rules.profile, spec, eligible(crm, rules, at))
    return experiments.declare(crm, spec, at)


def targeted_search(
    crm: CrmState, rules: OperationsProfile, pid: ProspectId, at: datetime
) -> tuple[str, ...]:
    """The required axes to search alone, when nothing else keeps the prospect from step 1.

    The queue offers the search and `record_dossier` ends it with the same test, so a search
    that found nothing always pauses and never comes back the same day.
    """
    prospect = crm.prospects[pid]
    parked = crm.parked.get(pid)
    if (
        prospect.stage != Stage.TO_CONTACT
        or pid in crm.deals
        or (parked and rules.profile.calendar.local_date(at) < parked.until)
        or requalify_pending(crm, pid)
    ):
        return ()
    search = research.first_contact(rules.dossier, rules.registry, prospect, at).search
    if not search or inbound.sequence_halt(crm, pid):
        return ()
    if any(o.prospect_id == pid and o.status in OPEN for o in crm.outbox.values()):
        return ()
    return search


def record_dossier(crm: CrmState, payload: research.RecordDossier, at: datetime):
    rules = crm.operations
    if rules:
        today = rules.profile.calendar.local_date(at)
        if errors := research.admit_dossier(rules.dossier, payload, today):
            raise CommandRejected("; ".join(errors))
    updated, result = research.record_dossier(crm, payload, at)
    prospect = updated.prospects[payload.prospect_id]
    if rules and not research.first_step_refusal(rules.dossier, rules.registry, prospect, at):
        updated = experiments.assign(updated, prospect, at)
    if payload.park_reason:
        if prospect.stage != Stage.TO_CONTACT or any(
            o.prospect_id == prospect.id and o.status in OPEN for o in crm.outbox.values()
        ):
            # A saved dossier lifts the hold of a started sequence: it cannot also say to wait.
            raise CommandRejected("parkReason: only before the first contact")
        # The pause ends when the occasion window opens, so the company is studied before it.
        until = None
        if rules and (opens := research.window_opens(rules.dossier, prospect.dossier)):
            until = min(opens, rules.profile.calendar.local_date(at) + timedelta(days=30))
        paused, _ = park(updated, Park(prospect.id, payload.park_reason, until), at)
        kept = crm.parked.get(prospect.id)
        if not kept or kept.until < paused.parked[prospect.id].until:
            updated = paused  # A longer pause that someone chose stays as it is.
        result |= {"parkedUntil": updated.parked[prospect.id].until.isoformat()}
    elif (
        rules
        and targeted_search(crm, rules, prospect.id, at)
        and (missing := targeted_search(updated, rules, prospect.id, at))
    ):
        reason = f"searched again, still missing: {', '.join(missing)}"
        updated, pause = park(updated, Park(prospect.id, reason), at)
        result |= {"parkedUntil": pause["parkedUntil"]}
    return updated, result


def admit_extra(crm: CrmState, attempt: ExtraAttempt, at: datetime):
    from sdr_core.core.queue import build_queue

    rules = rules_of(crm)
    policy = rules.profile.extra_search
    if (
        not policy
        or not timedelta() <= at - attempt.observed_at <= timedelta(seconds=60)
        or not (
            policy.min_remaining <= min(attempt.short_remaining, attempt.long_remaining)
            and max(attempt.short_remaining, attempt.long_remaining) <= 100
            and at < attempt.short_reset <= attempt.observed_at + timedelta(hours=5)
            and at < attempt.long_reset <= attempt.observed_at + timedelta(days=7)
        )
    ):
        raise CommandRejected("insufficient extra search quota")
    slot = build_queue(crm, rules, at).details.get("extraSearch")
    if (
        not slot
        or (attempt.market, attempt.region, attempt.segment)
        != (slot["market"], slot["nextRegion"], slot["segment"])
        or any(b.extra and b.extra.id == attempt.id for b in crm.prospecting)
    ):
        raise CommandRejected("extra search no longer available")


def record_prospecting(crm: CrmState, payload: prospecting.RecordProspecting, at: datetime):
    if payload.extra_id:
        raise CommandRejected("extra needs a source lot")
    if crm.operations:
        errors = prospecting.admit_prospecting(crm.operations.profile, crm.prospecting, payload, at)
        if errors:
            raise CommandRejected("; ".join(errors))
    return prospecting.record_prospecting(crm, payload, at)


@dataclass(frozen=True)
class RecordSourceLot:
    """Everything one source request adds to the CRM: its admitted companies and its block."""

    admissions: tuple[AddProspect, ...]
    block: prospecting.RecordProspecting


@dataclass(frozen=True)
class FinishSourceLot(RecordSourceLot):
    opened_at: datetime


@dataclass(frozen=True)
class RecoverSourceLot(FinishSourceLot):
    """Reviewed results without proof of market coverage."""


def admit_source_lot(crm: CrmState, payload: RecordSourceLot, at: datetime) -> None:
    if payload.block.extra_id:
        from sdr_core.core.queue import build_queue

        if not build_queue(crm, rules_of(crm), at).need_prospects:
            raise CommandRejected("no extra prospects needed")
    for admission in payload.admissions:
        admit_prospect(crm, admission, at)


def record_source_lot(crm: CrmState, payload: RecordSourceLot, at: datetime):
    """One command for the whole lot: a refused admission or block leaves nothing behind."""
    if payload.block.request_id is None:
        raise CommandRejected("a source lot names its request")
    extra = None
    if payload.block.extra_id:
        if isinstance(payload, FinishSourceLot):
            raise CommandRejected("extra search cannot carry over")
        extra, _ = prospecting.pending_extra(crm, payload.block, at)
        if any(a.segment != extra.segment for a in payload.admissions):
            raise CommandRejected("extra segment changed")
    added = []
    for admission in payload.admissions:
        if admission.source_key is None:
            raise CommandRejected("every admission of a source lot carries its source key")
        crm, result = add_prospect(crm, admission, at)
        added.append(result["prospectId"])
    if sorted(added) != sorted(payload.block.prospect_ids):
        raise CommandRejected("the block must list exactly the prospects the lot admits")
    if extra:
        return prospecting.record_prospecting(crm, payload.block, at, extra=extra)
    if isinstance(payload, RecoverSourceLot):
        rules = rules_of(crm)
        if payload.opened_at > at:
            raise CommandRejected("future source review")
        errors = prospecting.admit_prospecting(
            rules.profile,
            [b for b in crm.prospecting if b.at <= payload.opened_at],
            payload.block,
            payload.opened_at,
        )
        if errors:
            raise CommandRejected("; ".join(errors))
        return prospecting.record_prospecting(crm, payload.block, at, partial=True)
    if isinstance(payload, FinishSourceLot):
        rules = rules_of(crm)
        if payload.block.day >= rules.profile.calendar.local_date(at):
            raise CommandRejected("expected an earlier source day")
        # A later market slot may already have changed the suggested region.
        prior = [b for b in crm.prospecting if b.at <= payload.opened_at]
        errors = prospecting.admit_prospecting(
            rules.profile, prior, payload.block, payload.opened_at
        )
        if errors:
            raise CommandRejected("; ".join(errors))
        return prospecting.record_prospecting(crm, payload.block, at)
    return record_prospecting(crm, payload.block, at)


@dataclass(frozen=True)
class RecordReport:
    receipt: MessageId


def record_report(crm: CrmState, payload: RecordReport, at: datetime):
    day = rules_of(crm).profile.calendar.local_date(at)
    if day in crm.report_days:
        raise CommandRejected("report already recorded for this local day")
    return replace(crm, report_days=(*crm.report_days, day)), {
        "day": day.isoformat(),
        "receipt": payload.receipt,
    }
