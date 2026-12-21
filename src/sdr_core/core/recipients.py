"""Eligibility shared by the queue, draft preparation and reservation."""

import re
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from sdr_core.core import activity, owner, research, suppression, work
from sdr_core.core.contact_policy import reserved_mailbox
from sdr_core.core.model import (
    OPEN,
    Category,
    CommandRejected,
    Direction,
    ProspectId,
    PublicContact,
    Referral,
    SuppressionReason,
    is_public_url,
)
from sdr_core.core.suppression import _mailbox


def _company(rules, prospect):
    excluded = {
        *rules.profile.caps.shared_domains,
        *rules.profile.screening.restricted_mail_domains,
    }
    site = owner._site_host(prospect)
    hosts = {site} if site else {c.email.split("@")[1] for c in prospect.contacts}
    return {h for h in hosts if excluded.isdisjoint(owner._hosts("@" + h))}


def _validate(rules, prospect, address):
    boxes = rules.profile.mailboxes
    if (
        not re.fullmatch(r"[a-z0-9_.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", address)
        or reserved_mailbox(address)
        or _mailbox(address).partition("@")[0]
        in {"postmaster", "privacy", "abuse", "security", "legal"}
        or _mailbox(address) in set(map(_mailbox, (boxes.send, boxes.owner, *boxes.read_only)))
        or _company(rules, prospect).isdisjoint(owner._hosts(address))
        or not set(rules.profile.screening.restricted_mail_domains).isdisjoint(
            owner._hosts(address)
        )
        or not set(rules.profile.caps.shared_domains).isdisjoint(owner._hosts(address))
    ):
        raise CommandRejected("expected a company mailbox available for proposals")


def _public(rules, prospect, contact):
    _validate(rules, prospect, contact.email)
    if any(_mailbox(c.email) == _mailbox(contact.email) for c in prospect.contacts):
        raise CommandRejected("second contact must be a different mailbox")
    if not is_public_url(contact.source):
        raise CommandRejected("expected a public source URL")
    url = urlsplit(contact.source)
    if (
        url.username is not None
        or not url.hostname
        or _company(rules, prospect).isdisjoint(owner._hosts("@" + url.hostname))
    ):
        raise CommandRejected("expected a public page on the company site")


@dataclass(frozen=True)
class SetSecondContact:
    prospect_id: ProspectId
    contact: PublicContact | None


def set_second_contact(crm, payload, at):
    prospect = crm.prospects.get(payload.prospect_id)
    if not prospect:
        raise CommandRejected("unknown prospect")
    if payload.contact:
        if suppression.is_suppressed(crm, payload.contact.email):
            raise CommandRejected("second contact is suppressed")
        _public(activity.bound(crm), prospect, payload.contact)
    updated = replace(prospect, second_contact=payload.contact)
    return replace(crm, prospects={**crm.prospects, prospect.id: updated}), {
        "prospectId": prospect.id
    }


def _company_stop(crm, rules, prospect):
    domains = _company(rules, prospect)
    for block in crm.suppressions.values():
        if block.reason in (SuppressionReason.REFUSAL, SuppressionReason.OPT_OUT) and (
            not domains.isdisjoint(owner._hosts(block.address))
            or prospect.id in suppression.prospects_of(crm, block.address)
            or (
                block.message_id in crm.messages
                and prospect.id in crm.messages[block.message_id].prospect_ids
            )
        ):
            raise CommandRejected("company declined contact", "suppressed")


def _unused(crm, address, current):
    mailbox = _mailbox(address)
    for msg in crm.messages.values():
        addresses = (msg.sender,) if msg.direction == Direction.INBOUND else msg.to + msg.cc
        if mailbox in map(_mailbox, addresses):
            raise CommandRejected("recipient has mail history")
    if any(
        o.id != current and _mailbox(o.to) == mailbox and (o.receipt or o.status in OPEN)
        for o in crm.outbox.values()
    ):
        raise CommandRejected("recipient already contacted or reserved")


def destination(crm, rules, owners, pid, first, step, at, current=None):
    prospect = crm.prospects[pid]
    second = prospect.second_contact
    if (
        step != 3
        or len(rules.profile.sequence.step_days) != 3
        or not second
        or not prospect.dossier
        or research.score(rules.dossier, rules.registry, prospect, prospect.dossier).tier
        != research.Tier.A
    ):
        return first
    _company_stop(crm, rules, prospect)
    if any(
        item.id != current and item.prospect_id == pid and item.status in OPEN
        for item in crm.outbox.values()
    ):
        raise CommandRejected("another attempt is unresolved", "in_flight")
    try:
        _public(rules, prospect, second)
        _unused(crm, second.email, current)
    except CommandRejected:
        return first
    if suppression.is_suppressed(crm, second.email):
        return first
    activity.check_target(crm, rules, owners, pid, second.email, at)
    return second.email


def check_referral(crm, rules, owners, pid, key, to, at, current=None):
    msg = crm.messages.get(key)
    if (
        not msg
        or msg.prospect_ids != (pid,)
        or msg.direction != Direction.INBOUND
        or key in crm.reviewed
        or key not in crm.classifications
        or to not in crm.classifications[key].referred
        or msg.at > at
        or pid not in crm.prospects
    ):
        raise CommandRejected("expected an explicit referral on a linked inbound message")
    prospect = crm.prospects[pid]
    if activity.closed_referral(crm, msg):
        raise CommandRejected("sequence closed after this referral")
    boxes = rules.profile.mailboxes
    if not set(msg.to + msg.cc).intersection({boxes.send, *boxes.read_only}) or _mailbox(
        msg.sender
    ) in set(map(_mailbox, (boxes.send, boxes.owner, *boxes.read_only))):
        raise CommandRejected("expected external inbound to the agent")
    _validate(rules, prospect, to)
    _company_stop(crm, rules, prospect)
    activity.check_target(crm, rules, owners, pid, to, at)
    activity.check_target(crm, rules, owners, pid, msg.sender, at)
    if any(
        other.direction == Direction.INBOUND
        and other.id != key
        and other.id not in crm.reviewed
        and not activity.closed_referral(crm, other)
        and pid in other.prospect_ids
        and other.at >= msg.at
        and (
            other.id not in crm.classifications
            or crm.classifications[other.id].category
            in (*activity.REVIEW, *activity.NO, Category.REPLY)
        )
        for other in crm.messages.values()
    ):
        raise CommandRejected("review newer mail before referring")
    if work.requalify_pending(crm, pid) or any(
        k != key and pid in held for k, held in owners.holds.items()
    ):
        raise CommandRejected("resolve pending reviews first")
    category = crm.classifications[key].category
    if category == Category.REPLY:
        activity.check_reply(crm, rules, owners, pid, msg.sender, key, at)
    elif category not in (Category.AUTO_REPLY, Category.NON_COMMERCIAL) or pid in crm.deals:
        raise CommandRejected("no actionable referral")
    for item in crm.outbox.values():
        if item.id == current:
            continue
        if item.status in OPEN and item.prospect_id == pid:
            raise CommandRejected("another attempt is unresolved")
        if (
            isinstance(item.purpose, Referral)
            and item.purpose.message_id == key
            and (item.receipt or item.status in OPEN)
        ):
            raise CommandRejected("referral already used")
    _unused(crm, to, current)
