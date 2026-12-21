"""Balance first contacts by segment and stop an experiment at its first adverse signal."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sdr_core.core.codec import JsonObject
from sdr_core.core.deals import DealStage
from sdr_core.core.experiment_decisions import MIN_SENDS, decision
from sdr_core.core.experiment_types import Assignment, DeclareExperiment, Experiment
from sdr_core.core.model import (
    CommandRejected,
    CrmState,
    Direction,
    Message,
    MessageId,
    Outreach,
    OutreachStatus,
    Prospect,
    SequenceStep,
    Stage,
)
from sdr_core.profile import Profile
from sdr_core.profile.calendar import utc

TARGET = 100


def vocabulary(crm: CrmState, profile: Profile) -> dict[str, dict[str, str]]:
    labels = {key: dict(values) for key, values in profile.labels.items()}
    for experiment in crm.experiments:
        if experiment.dimension in labels:
            for variant in experiment.variants:
                labels[experiment.dimension].setdefault(variant.label, variant.rule)
    return labels


def admit_experiment(
    crm: CrmState, profile: Profile, spec: DeclareExperiment, eligible: tuple[str, ...]
) -> DeclareExperiment:
    """Snapshot the caller's A/B dossier decisions. Never accept assignments from a client."""
    if spec.dimension not in profile.labels:
        raise CommandRejected("unknown experiment dimension")
    if any(item.id == spec.id for item in crm.experiments):
        raise CommandRejected("experiment id already used")
    return replace(spec, eligible=tuple(sorted(eligible)))


def _assign(experiment: Experiment, prospects: Iterable[Prospect]) -> Experiment:
    assignments = dict(experiment.assignments)
    load = Counter(assignments.values())
    for prospect in prospects:
        if (
            prospect.id in assignments
            or prospect.stage != Stage.TO_CONTACT
            or not (prospect.dossier and prospect.segment)
        ):
            continue
        options = [Assignment(prospect.segment, variant.label) for variant in experiment.variants]
        choice = min(options, key=load.__getitem__)
        assignments[prospect.id] = choice
        load[choice] += 1
    return replace(experiment, assignments=assignments)


def declare(crm: CrmState, spec: DeclareExperiment, now: datetime) -> tuple[CrmState, JsonObject]:
    previous = []
    closed = []
    for item in crm.experiments:
        if item.id == spec.id:
            raise CommandRejected("experiment id already used")
        if item.dimension == spec.dimension and item.closed_at is None:
            closed.append(item.id)
            item = replace(item, closed_at=now)
        previous.append(item)
    new = Experiment(spec.id, spec.dimension, spec.variants, now)
    new = _assign(new, (crm.prospects[key] for key in spec.eligible))
    return replace(crm, experiments=(*previous, new)), {
        "experimentId": new.id,
        "assigned": len(new.assignments),
        "closed": closed,
    }


def assign(crm: CrmState, prospect: Prospect, now: datetime | None = None) -> CrmState:
    """After admitting a newly researched A/B dossier, keep any prior allocation."""
    running = {item.id for item in active(crm, now)}
    return replace(
        crm,
        experiments=tuple(
            _assign(item, (prospect,)) if item.id in running else item for item in crm.experiments
        ),
    )


def arms_of(running: Iterable[Experiment], prospect: Prospect) -> dict[str, dict[str, str]]:
    """The assigned arm per dimension. Refuse a label that its experiment does not define."""
    arms = {}
    for item in running:
        assignment = item.assignments.get(prospect.id)
        if assignment:
            variant = next((v for v in item.variants if v.label == assignment.label), None)
            if variant is None:
                raise CommandRejected(f"unknown variant assigned in {item.id}")
            arms[item.dimension] = {
                "experiment": item.id,
                "label": variant.label,
                "rule": variant.rule,
            }
    return arms


def label_first_step(
    crm: CrmState,
    profile: Profile,
    prospect: Prospect,
    outreach: Outreach,
    now: datetime | None = None,
) -> Outreach:
    allowed = vocabulary(crm, profile)
    if outreach.labels.keys() != allowed.keys() or any(
        label not in allowed[name] for name, label in outreach.labels.items()
    ):
        raise CommandRejected("step 1 needs one valid label per dimension from queue")
    if not prospect.segment:
        raise CommandRejected("step 1 needs a segment")
    labels = {**outreach.labels, "segment": prospect.segment}
    if (
        crm.operations
        and crm.operations.dossier.track_access
        and prospect.dossier
        and (access := prospect.dossier.choices.get("access"))
    ):
        labels["access"] = access
    reason = outreach.outside_experiment
    if reason is not None:
        if not 1 <= len(reason.strip()) <= 500:
            raise CommandRejected("outsideExperiment needs a reason of 1 to 500 characters")
        return replace(outreach, labels=labels, arms={})
    arms = {}
    for item in active(crm, now):
        assignment = item.assignments.get(prospect.id)
        if not assignment or labels.get(item.dimension) != assignment.label:
            raise CommandRejected(f"step 1 must match the assigned arm of {item.id}")
        arms[item.id] = assignment.label
    return replace(outreach, labels=labels, arms=arms)


def check_first_step(
    crm: CrmState,
    profile: Profile,
    prospect: Prospect,
    outreach: Outreach,
    now: datetime | None = None,
) -> None:
    labels = {k: v for k, v in outreach.labels.items() if k in profile.labels}
    current = label_first_step(crm, profile, prospect, replace(outreach, labels=labels), now)
    if current != outreach:
        raise CommandRejected("experiment or segment changed since preparation")


@dataclass(frozen=True)
class _Observation:
    outreach: Outreach
    sent: datetime
    replied: bool
    positive: bool
    negative_at: datetime | None
    replied_at: datetime | None = None


def positive_replies(crm: CrmState) -> frozenset[MessageId]:
    """A reply alone opens discovery. Only a concrete deal milestone counts as positive."""
    return frozenset(
        deal.reply_to
        for deal in crm.deals.values()
        if deal.stage in (DealStage.CALL_BOOKED, DealStage.OFFER, DealStage.WON)
        and deal.reply_to in crm.classifications
        and crm.classifications[deal.reply_to].category == "reply"
    )


def _observations(crm: CrmState, now: datetime | None = None) -> list[_Observation]:
    if not crm.outbox:
        return []
    by_sender: dict[str, list[Message]] = defaultdict(list)
    by_thread: dict[str, list[Message]] = defaultdict(list)
    for message in crm.messages.values():
        if (
            message.direction == Direction.INBOUND
            and message.id in crm.classifications
            and (now is None or message.at <= now)
        ):
            by_sender[message.sender].append(message)
            if message.thread_id:
                by_thread[message.thread_id].append(message)
    positive = positive_replies(crm)
    rows = []
    for entry in crm.outbox.values():
        if not (
            entry.status == OutreachStatus.SENT
            and entry.purpose == SequenceStep(1)
            and entry.labels
            and entry.receipt
        ):
            continue
        sent = entry.receipt.accepted_at
        if now is not None and sent > now:
            continue
        matched = {
            m for m in by_sender[entry.to] + by_thread[entry.receipt.thread_id] if m.at >= sent
        }
        replies = {m.id for m in matched if crm.classifications[m.id].category == "reply"}
        negatives = (
            m.at for m in matched if crm.classifications[m.id].category in ("refusal", "opt_out")
        )
        rows.append(
            _Observation(
                entry,
                sent,
                bool(replies),
                bool(replies & positive),
                min(negatives, default=None),
                min((m.at for m in matched if m.id in replies), default=None),
            )
        )
    return rows


def _guard(label: str, rows: list[_Observation]) -> JsonObject | None:
    # Reconstruct the earliest crossing, so later sends cannot dilute a stopped arm.
    events = [(r.sent, False) for r in rows] + [
        (r.negative_at, True) for r in rows if r.negative_at is not None
    ]
    sent = negative = 0
    for at, is_negative in sorted(events):
        if not is_negative:
            sent += 1
            continue
        negative += 1
        if negative >= 3 and negative * 10 >= sent:
            return {"label": label, "sent": sent, "negative": negative, "at": at.isoformat()}
    return None


def _counts(rows: list[_Observation]) -> JsonObject:
    sent = len(rows)
    positive = sum(r.positive for r in rows)
    return {
        "sent": sent,
        "positive": positive,
        "replies": sum(r.replied for r in rows),
        "negative": sum(r.negative_at is not None for r in rows),
        "positiveRate": round(positive / sent, 3) if sent else None,
        "hint": sent < MIN_SENDS,
    }


def _view(rows: list[_Observation]) -> JsonObject:
    segments = defaultdict(list)
    for row in rows:
        segments[row.outreach.labels["segment"]].append(row)
    return _counts(rows) | {"bySegment": {k: _counts(v) for k, v in segments.items()}}


def _cutoff(item: Experiment, groups: dict[str, list[_Observation]], now: datetime | None):
    ends = []
    if item.closed_at is not None:
        ends.append((item.closed_at, "superseded", None))
    if now is not None and utc(now) - utc(item.started_at) >= timedelta(weeks=4):
        ends.append((utc(item.started_at) + timedelta(weeks=4), "four weeks", None))
    if all(len(group) >= TARGET for group in groups.values()):
        end = max(sorted(row.sent for row in group)[TARGET - 1] for group in groups.values())
        ends.append((end, "100 sends per arm", None))
    for label, group in groups.items():
        if guard := _guard(label, group):
            ends.insert(0, (datetime.fromisoformat(guard["at"]), "safety guard", guard))
    return min(ends, key=lambda event: event[0], default=(None, None, None))


def _groups(item: Experiment, rows: list[_Observation]):
    return {
        v.label: [r for r in rows if r.outreach.arms.get(item.id) == v.label] for v in item.variants
    }


def _status(item: Experiment, rows: list[_Observation], now: datetime | None) -> JsonObject:
    groups = _groups(item, rows)
    end, reason, guard = _cutoff(item, groups, now)
    variants = []
    for variant in item.variants:
        group = groups[variant.label]
        if end is not None:
            group = [
                replace(
                    r,
                    replied=r.replied_at is not None and r.replied_at <= end,
                    positive=r.positive and r.replied_at is not None and r.replied_at <= end,
                    negative_at=r.negative_at if r.negative_at and r.negative_at <= end else None,
                )
                for r in group
                if r.sent <= end
            ]
        variants.append({"label": variant.label, "rule": variant.rule, **_view(group)})
    return {
        "id": item.id,
        "dimension": item.dimension,
        "startedAt": item.started_at.isoformat(),
        "closedAt": end.isoformat() if end else None,
        "closeReason": reason,
        "decision": decision(variants, guard) if end else None,
        "active": end is None,
        "guard": guard,
        "variants": variants,
    }


def active(crm: CrmState, now: datetime | None = None) -> tuple[Experiment, ...]:
    current = [item for item in crm.experiments if item.closed_at is None]
    if not current:
        return ()
    rows = _observations(crm, now)
    return tuple(item for item in current if _cutoff(item, _groups(item, rows), now)[0] is None)


def results(crm: CrmState, now: datetime | None = None) -> JsonObject:
    rows = _observations(crm, now)
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        for dimension, label in row.outreach.labels.items():
            groups[dimension][label].append(row)
    return {
        "labels": {
            dimension: {label: _view(group) for label, group in labels.items()}
            for dimension, labels in groups.items()
        },
        "experiments": [_status(item, rows, now) for item in crm.experiments],
    }
