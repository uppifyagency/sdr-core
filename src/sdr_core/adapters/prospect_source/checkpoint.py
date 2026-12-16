"""Private, resumable judgments for finished source requests. No provider operations."""

import json
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from sdr_core.core.candidates import Candidate, Screen, parse_verdicts
from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.model import CommandRejected
from sdr_core.core.prospecting import RecordProspecting, admit_prospecting
from sdr_core.core.store import Snapshot, Store

from .base import SourceRequest, SourceState, SourceStatus
from .intake import Lot, _screened, _settle


@dataclass(frozen=True)
class Checkpoint:
    lot: Lot
    opened_at: datetime
    profile_digest: str
    verdicts: JsonObject
    region_reason: str | None = None

    def path(self, store: Store) -> Path:
        return store.directory / "source-reviews" / f"{self.lot.request.id}.json"

    def save(self, store: Store) -> None:
        path = self.path(store)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(encode(self)), encoding="utf-8")
        temporary.replace(path)

    def remaining(self, snap: Snapshot) -> tuple[Candidate, ...]:
        screened = _screened(snap.crm, snap.crm.operations, self.lot)
        return tuple(
            c
            for c in self.lot.candidates
            if screened[c.key] == Screen.TO_JUDGE and c.key not in self.verdicts
        )


def _read(path: Path) -> Checkpoint:
    return decode(Checkpoint, json.loads(path.read_text(encoding="utf-8")))


def stage(
    store: Store,
    request: SourceRequest,
    state: SourceState,
    now: datetime,
    *,
    region_reason: str | None = None,
) -> None:
    """Host supplies the DONE reply for this request while its market slot is due."""
    if state.status != SourceStatus.DONE:
        raise CommandRejected("only finished searches can enter review")
    _stage(store, Lot(request, state.candidates), now, region_reason)


def stage_partial(
    store: Store,
    request: SourceRequest,
    candidates: tuple[Candidate, ...],
    now: datetime,
    *,
    region_reason: str | None = None,
) -> None:
    """The host checked individual results but cannot attest complete coverage."""
    if not candidates or len({c.key for c in candidates}) != len(candidates):
        raise CommandRejected("expected distinct partial results")
    if any(
        c.contact_status == "blocked" or (c.emails and c.contact_status != "found")
        for c in candidates
    ):
        raise CommandRejected("blocked or unverified partial result")
    _stage(store, Lot(request, candidates, partial=True), now, region_reason)


def _stage(store: Store, lot: Lot, now: datetime, region_reason: str | None) -> None:
    request = lot.request
    snap = store.read()
    rules = snap.crm.operations
    if lot.close_id in snap.ledger:
        if lot.partial:
            raise CommandRejected("partial review already settled, use a new attempt")
        return
    if not rules:
        raise CommandRejected("configure operations before review")
    item = Checkpoint(lot, now, rules.digest, {}, region_reason)
    with store.guard(snap.revision):
        path = item.path(store)
        if path.exists():
            previous = _read(path)
            if previous.lot != lot or previous.profile_digest != rules.digest:
                raise CommandRejected("source review changed")
            return
        block = RecordProspecting(
            request.market, request.day, request.region, (), request.query, region_reason
        )
        errors = admit_prospecting(rules.profile, snap.crm.prospecting, block, now)
        if errors:
            raise CommandRejected("; ".join(errors))
        item.remaining(snap)
        item.save(store)


def pending(store: Store, snap: Snapshot, now: datetime) -> list[Checkpoint]:
    rules = snap.crm.operations
    day = rules.profile.calendar.local_date(now)
    done = {(b.day, b.market) for b in snap.crm.prospecting}
    result = []
    for path in sorted((store.directory / "source-reviews").glob("*.json")):
        try:
            item = _read(path)
        except (OSError, ValueError, RecursionError):
            # Leave unreadable reviews for the operator. They cannot stop mail processing.
            continue
        request = item.lot.request
        if (
            item.path(store) == path
            and item.profile_digest == rules.digest
            and item.opened_at <= now
            and request.day <= day
            and (request.day, request.market) not in done
            and item.lot.close_id not in snap.ledger
        ):
            result.append(item)
    return result


def accept(store: Store, snap: Snapshot, item: Checkpoint, verdicts: JsonObject, now: datetime):
    """The cycle lock serializes reviewers. Never retry a stale authorization."""
    if item.profile_digest != snap.crm.operations.digest or item.opened_at > now:
        raise CommandRejected("stale source review")
    remaining = item.remaining(snap)
    due = {c.key for c in remaining}
    if not verdicts.keys() <= due or len(verdicts) > 4 or (due and not verdicts):
        raise CommandRejected("unexpected source verdicts")
    parsed = parse_verdicts(verdicts, remaining, verdicts.keys())
    for key, verdict in parsed.items():
        if verdict.decision != "admit" and set(verdicts[key]) != {"decision"}:
            raise CommandRejected("unexpected fields for a non-admission")
    updated = replace(item, verdicts=item.verdicts | verdicts)
    path = item.path(store)
    with store.guard(snap.revision):
        if _read(path) != item:
            raise CommandRejected("source review changed")
        updated.save(store)
    if due == verdicts.keys():
        _settle(
            store,
            snap.crm.operations,
            item.lot,
            updated.verdicts,
            now,
            item.region_reason,
            snap,
            item.opened_at,
        )
        path.unlink(missing_ok=True)
