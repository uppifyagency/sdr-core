"""Turn the candidates of one source request into CRM commands.

A lot becomes one `record_source_lot` command: its admitted companies and its block. The
command id comes from the request, so repeating a call after a lost answer replays the
ledger instead of writing twice.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from sdr_core.core.candidates import (
    Candidate,
    Decision,
    Screen,
    parse_verdicts,
    policy_for,
    screen,
)
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, CrmState, Outcome, RequestId, SourceKey
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.prospecting import RecordProspecting, pending_extra
from sdr_core.core.prospects import prospect_id_for
from sdr_core.core.store import Executed, RevisionConflict, Snapshot, Store

from .base import SourceRequest

ATTEMPTS = 3


@dataclass(frozen=True)
class Lot:
    """A finished request and everything its source returned."""

    request: SourceRequest
    candidates: tuple[Candidate, ...]
    partial: bool = False
    extra_id: RequestId | None = None

    @property
    def close_id(self) -> CommandId:
        if self.partial:
            return CommandId(f"partial:{self.request.id}")
        return CommandId(f"source:{self.request.id}")


def _screened(crm: CrmState, rules: OperationsProfile, lot: Lot) -> dict[SourceKey, Screen]:
    request = lot.request
    policy = policy_for(rules.profile, rules.registry, request.market, request.segment)
    return screen(lot.candidates, crm, policy)


def survivors(store: Store, rules: OperationsProfile, lot: Lot) -> tuple[Candidate, ...]:
    """The candidates a model or a person must judge. Nothing else of the lot leaves the CRM."""
    screened = _screened(store.read().crm, rules, lot)
    return tuple(c for c in lot.candidates if screened[c.key] is Screen.TO_JUDGE)


def settle(
    store: Store,
    rules: OperationsProfile,
    lot: Lot,
    verdicts: object,
    now: datetime,
    *,
    region_reason: str | None = None,
) -> Executed:
    """Admit the approved survivors and close the block in one command, or change nothing.

    The lot is screened again on the current CRM, so a suppression recorded after the review
    removes its candidate. The verdicts must cover every survivor: a partial or invalid file
    raises before any write, and so does a command the CRM refuses. When another writer
    commits first, the whole call starts over on the new revision. A request that is
    already closed returns its recorded result.
    """
    for _ in range(ATTEMPTS - 1):
        try:
            return _settle(store, rules, lot, verdicts, now, region_reason, store.read())
        except RevisionConflict:
            continue
    return _settle(store, rules, lot, verdicts, now, region_reason, store.read())


def _settle(
    store: Store,
    rules: OperationsProfile,
    lot: Lot,
    verdicts: object,
    now: datetime,
    region_reason: str | None,
    snapshot: Snapshot,
    opened_at: datetime | None = None,
) -> Executed:
    request = lot.request
    if snapshot.crm.operations != rules:
        raise ValueError("profile differs from the configured CRM")
    if closed := snapshot.ledger.get(lot.close_id):
        return Executed(snapshot.revision, closed.result, replayed=True)
    screened = _screened(snapshot.crm, rules, lot)
    to_judge = {key for key, reason in screened.items() if reason is Screen.TO_JUDGE}
    judged = parse_verdicts(verdicts, lot.candidates, to_judge)

    room = len(lot.candidates)
    if lot.extra_id:
        block = RecordProspecting(
            request.market, request.day, request.region, (), request.query, extra_id=lot.extra_id
        )
        _, room = pending_extra(snapshot.crm, block, now)
    outcomes: dict[SourceKey, Outcome] = {}
    admissions, admitted, notes = [], [], []
    for candidate in lot.candidates:
        key = candidate.key
        if key not in to_judge:
            outcomes[key] = Outcome(screened[key].value)
            continue
        verdict = judged[key]
        outcomes[key] = verdict.decision.outcome
        if verdict.decision is Decision.ADMIT:
            if len(admissions) >= room:
                outcomes[key] = Outcome.DAILY_LIMIT
                continue
            payload = {
                "name": candidate.name,
                "contacts": [{"email": verdict.email}],
                "website": candidate.website,
                "country": (candidate.country or "").strip().upper(),
                "segment": request.segment,
                "city": candidate.city,
                "sourceKey": key,
            }
            admissions.append(payload)
            admitted.append(prospect_id_for(verdict.email or ""))
            notes.append(f"{key} {verdict.source}: {' '.join(verdict.evidence.split())}")

    counts = Counter(outcomes.values())
    evidence = f"{request.query} in {request.region}, request {request.id}, {len(outcomes)} found"
    block = {
        "market": request.market,
        "day": request.day.isoformat(),
        "region": request.region,
        "prospectIds": sorted(admitted),
        "evidence": "\n".join([evidence, *notes]),
        "regionReason": region_reason,
        "requestId": request.id,
        "screening": {outcome.value: count for outcome, count in counts.items()},
        "contactChecks": [
            encode(c) for c in lot.candidates if outcomes[c.key] is Outcome.VERIFY_CONTACT
        ],
    }
    if lot.extra_id:
        block["extraId"] = lot.extra_id
    payload = {"admissions": admissions, "block": block}
    kind = "record_source_lot"
    if lot.partial:
        kind = "recover_source_lot"
        payload["openedAt"] = (opened_at or now).isoformat()
    elif opened_at and request.day < rules.profile.calendar.local_date(now):
        kind = "finish_source_lot"
        payload["openedAt"] = opened_at.isoformat()
    command = Command(lot.close_id, kind, now, payload)
    return store.execute(snapshot.revision, command)
