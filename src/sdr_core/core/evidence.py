"""Profile-defined observations and internal reviews. Only a dossier can qualify a lead."""

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from urllib.parse import unquote, urlsplit

from sdr_core.core import activity, inbound, research, sequence, suppression, work
from sdr_core.core.codec import encode
from sdr_core.core.model import (
    CommandRejected,
    CrmState,
    DecisionFact,
    Direction,
    Dossier,
    DossierReview,
    Prospect,
    ReviewDossier,
    Stage,
    is_public_url,
)


def identity(p: Prospect) -> str:
    fields = (p.id, p.name, p.website, p.country, p.city, p.segment, p.contacts, p.source_key)
    return hashlib.sha256(json.dumps(encode(fields), sort_keys=True).encode()).hexdigest()


def _words(text: str) -> str:
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )
    return " ".join(re.findall(r"[^\W_]+", plain))


def _targeted(p: Prospect, query: str) -> bool:
    name = _words(p.name)
    if name and f" {name} " in f" {_words(query)} ":
        return True
    try:
        domain = research._host(p.website or "")
    except ValueError:
        return False
    return bool(
        domain
        and re.search(
            r"(?<![\w.-])(?:www\.)?" + re.escape(domain) + r"(?![\w.-])", query.casefold()
        )
    )


def _validate(
    policy: research.EvidencePolicy,
    p: Prospect,
    facts: Mapping[str, DecisionFact],
    dossier: Dossier | None = None,
) -> None:
    if facts.keys() != policy.checks.keys():
        raise CommandRejected("expected decision checks: " + ", ".join(sorted(policy.checks)))
    queries, findings = set(), set()
    for key, fact in facts.items():
        if not 8 <= len(fact.query.strip()) <= 600 or not _targeted(p, fact.query):
            raise CommandRejected(f"{key}: expected a query targeting this company")
        if not 20 <= len(fact.finding.strip()) <= 2000 or not _words(fact.finding):
            raise CommandRejected(f"{key}: expected an individual finding")
        queries.add(_words(fact.query))
        findings.add(_words(fact.finding))
        url = fact.source
        if not is_public_url(url) or unquote(urlsplit(url).path).rstrip("/").casefold() in (
            "/search",
            "/results",
        ):
            raise CommandRejected(f"{key}: expected an original public source")
        if dossier:
            if url not in dossier.research.sources:
                raise CommandRejected(f"{key}: source missing from research")
            if not fact.confirmed and any(
                dossier.choices.get(axis) in levels for axis, levels in policy.checks[key].items()
            ):
                raise CommandRejected(f"{key}: confirmation required for the selected level")
    if len(queries) != len(facts) or len(findings) != len(facts):
        raise CommandRejected("queries and findings must be distinct")


def _signatures(name, facts):
    findings = tuple(sorted(_words(f.finding) for f in facts.values()))
    company = _words(name)
    return {findings, tuple(sorted(" ".join(s.replace(company, "").split()) for s in findings))}


def _individual(crm, p, facts):
    signatures = _signatures(p.name, facts)
    for other in crm.prospects.values():
        if other.id == p.id:
            continue
        if other.dossier and signatures & _signatures(other.name, other.dossier.evidence):
            raise CommandRejected("findings reused from another dossier")
        for entry in other.dossier_reviews:
            if signatures & _signatures(entry.review.name, entry.review.facts):
                raise CommandRejected("findings reused from another review")


def supported(policy: research.EvidencePolicy, p: Prospect) -> bool:
    d = p.dossier
    if not d or d.identity != identity(p):
        return False
    try:
        _validate(policy, p, d.evidence, d)
    except CommandRejected:
        return False
    return True


def check_replacement(crm: CrmState, p: Prospect, dossier: Dossier) -> None:
    rules = work.rules_of(crm)
    parked = crm.parked.get(p.id)
    if parked and rules.profile.calendar.local_date(dossier.at) < parked.until:
        raise CommandRejected("prospect is parked")
    if p.dossier and dossier.at <= p.dossier.at:
        raise CommandRejected("dossier must follow the previous dossier and reviews")
    _validate(rules.dossier.evidence, p, dossier.evidence, dossier)
    _individual(crm, p, dossier.evidence)


def reviewable(crm, rules, p, owners, at) -> bool:
    """Same stops for the queue and a direct command, except ordinary date parking."""
    d = p.dossier
    if (
        not rules.dossier.evidence
        or not d
        or not d.research.notes
        or d.at > at
        or p.stage != Stage.TO_CONTACT
        or len(p.contacts) != 1
        or p.id in crm.deals
        or rules.registry.closed_reason(p.segment)
        or p.country not in rules.registry.segments[p.segment].countries
        or work.requalify_pending(crm, p.id)
        or inbound.sequence_halt(crm, p.id)
    ):
        return False
    rating = research.score(rules.dossier, rules.registry, p, d)
    if rating.unchecked or rating.tier != research.Tier.C:
        return False
    to = p.contacts[0].email
    if any(o.to == to and (o.status in sequence.OPEN or o.receipt) for o in crm.outbox.values()):
        return False
    if any(
        m.direction == Direction.INBOUND
        and suppression._mailbox(m.sender) == suppression._mailbox(to)
        and (
            m.id not in crm.classifications
            or inbound.halts_sequence(crm, crm.classifications[m.id])
        )
        for m in crm.messages.values()
    ):
        return False
    try:
        activity.check_recipient(crm, owners, p.id, to)
        sequence._check_sequence(crm, p.id, to, 1, at)
    except CommandRejected:
        return False
    return True


def reviews_today(crm, calendar, day):
    return sum(
        calendar.local_date(entry.at) == day
        for p in crm.prospects.values()
        for entry in p.dossier_reviews
    )


def review_dossier(crm: CrmState, payload: ReviewDossier, at: datetime):
    rules = activity.bound(crm)
    p = crm.prospects.get(payload.prospect_id)
    if (
        not p
        or p.name != payload.name
        or not reviewable(crm, rules, p, activity.index(crm, rules), at)
    ):
        raise CommandRejected("identity mismatch or prospect ineligible for internal review")
    history = p.dossier_reviews
    if (
        payload.dossier_at != p.dossier.at
        or payload.previous_version != len(history)
        or (history and at < history[-1].at)
    ):
        raise CommandRejected("stale dossier or review version")
    calendar = rules.profile.calendar
    policy = rules.dossier.evidence
    if reviews_today(crm, calendar, calendar.local_date(at)) >= policy.reviews_per_day:
        raise CommandRejected("daily review limit reached")
    _validate(policy, p, payload.facts)
    _individual(crm, p, payload.facts)
    if not 10 <= len(payload.next_action.strip()) <= 4000 or _words(payload.next_action) in {
        _words(f.finding) for f in payload.facts.values()
    }:
        raise CommandRejected("expected a distinct next action")
    entries = (*history, DossierReview(at, payload))
    updated = replace(crm, prospects={**crm.prospects, p.id: replace(p, dossier_reviews=entries)})
    return updated, {
        "prospectId": p.id,
        "version": len(entries),
        "outcome": payload.outcome.value,
        "dossierAt": p.dossier.at.isoformat(),
    }
