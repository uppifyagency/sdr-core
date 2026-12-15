"""Turn the candidates of one source request into CRM commands.

Each admission is an `add_prospect` command and the closure is a `record_prospecting`
command. Both carry ids derived from the request, so repeating a call after a lost commit
replays the ledger instead of writing twice.
"""

import hashlib
from collections import Counter
from dataclasses import dataclass, replace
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
from sdr_core.core.commands import Command, Ledger, apply
from sdr_core.core.model import CommandId, CrmState, Outcome, ProspectId, SourceKey
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import Executed, RevisionConflict, Store

from .base import SourceRequest

ATTEMPTS = 3


@dataclass(frozen=True)
class Lot:
    """A finished request and everything its source returned."""

    request: SourceRequest
    candidates: tuple[Candidate, ...]

    def admit_id(self, key: SourceKey) -> CommandId:
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        return CommandId(f"source:{self.request.id}:add:{digest}")

    @property
    def close_id(self) -> CommandId:
        return CommandId(f"source:{self.request.id}:close")


def _screened(
    crm: CrmState, ledger: Ledger, rules: OperationsProfile, lot: Lot
) -> dict[SourceKey, Screen]:
    """Screen against the CRM without the prospects this lot already added: a repeated call
    must classify the lot as the first call did."""
    mine = {c.key for c in lot.candidates if lot.admit_id(c.key) in ledger}
    others = {i: p for i, p in crm.prospects.items() if p.source_key not in mine}
    request = lot.request
    policy = policy_for(rules.profile, rules.registry, request.market, request.segment)
    return screen(lot.candidates, replace(crm, prospects=others), policy)


def survivors(store: Store, rules: OperationsProfile, lot: Lot) -> tuple[Candidate, ...]:
    """The candidates a model or a person must judge. Nothing else of the lot leaves the CRM."""
    snapshot = store.read()
    screened = _screened(snapshot.crm, snapshot.ledger, rules, lot)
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
    """Admit the approved survivors and close the block, or change nothing.

    The lot is screened again on the current CRM, so a suppression recorded after the review
    removes its candidate. The verdicts must cover every survivor and every command is tried
    in memory first: a partial or invalid file raises before the first write. When another
    writer commits in between, the whole call starts over on the new revision.
    """
    for _ in range(ATTEMPTS - 1):
        try:
            return _settle(store, rules, lot, verdicts, now, region_reason)
        except RevisionConflict:
            continue
    return _settle(store, rules, lot, verdicts, now, region_reason)


def _settle(
    store: Store,
    rules: OperationsProfile,
    lot: Lot,
    verdicts: object,
    now: datetime,
    region_reason: str | None,
) -> Executed:
    snapshot = store.read()
    crm, ledger, request = snapshot.crm, snapshot.ledger, lot.request
    if crm.operations != rules:
        raise ValueError("profile differs from the configured CRM")
    if closed := ledger.get(lot.close_id):
        return Executed(snapshot.revision, closed.result, replayed=True)
    screened = _screened(crm, ledger, rules, lot)
    done = {c.key for c in lot.candidates if lot.admit_id(c.key) in ledger}
    to_judge = {key for key, reason in screened.items() if reason is Screen.TO_JUDGE} - done
    judged = parse_verdicts(verdicts, lot.candidates, to_judge)

    outcomes: dict[SourceKey, Outcome] = {}
    admitted: list[ProspectId] = []
    notes: list[str] = []
    pending: list[Command] = []
    for candidate in lot.candidates:
        key = candidate.key
        if key in done:
            outcomes[key] = Outcome.ADMITTED
            admitted.append(ProspectId(ledger[lot.admit_id(key)].result["prospectId"]))
        elif key not in to_judge:
            outcomes[key] = Outcome(screened[key].value)
        else:
            verdict = judged[key]
            outcomes[key] = verdict.decision.outcome
            if verdict.decision is Decision.ADMIT:
                payload = {
                    "name": candidate.name,
                    "contacts": [{"email": verdict.email}],
                    "website": candidate.website,
                    "country": (candidate.country or "").strip().upper(),
                    "segment": request.segment,
                    "city": candidate.city,
                    "sourceKey": key,
                }
                pending.append(Command(lot.admit_id(key), "add_prospect", now, payload))
                notes.append(f"{key} {verdict.source}: {verdict.evidence.strip()}")

    # Try every command in memory. A refusal here leaves the store untouched.
    revision = snapshot.revision
    for command in pending:
        applied = apply(crm, ledger, command, revision + 1)
        crm, ledger, revision = applied.crm, applied.ledger, revision + 1
        admitted.append(ProspectId(applied.result["prospectId"]))
    counts = Counter(outcomes.values())
    evidence = f"{request.query} in {request.region}, request {request.id}, {len(outcomes)} found"
    close = Command(
        lot.close_id,
        "record_prospecting",
        now,
        {
            "market": request.market,
            "day": request.day.isoformat(),
            "region": request.region,
            "prospectIds": sorted(admitted),
            "evidence": "\n".join([evidence, *notes]),
            "regionReason": region_reason,
            "requestId": request.id,
            "screening": {outcome.value: counts[outcome] for outcome in Outcome if counts[outcome]},
            "contactChecks": [
                encode(c) for c in lot.candidates if outcomes[c.key] is Outcome.VERIFY_CONTACT
            ],
        },
    )
    apply(crm, ledger, close, revision + 1)

    revision = snapshot.revision
    for command in (*pending, close):
        executed = store.execute(revision, command)
        revision = executed.revision
    return executed
