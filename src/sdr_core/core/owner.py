"""Owner activity for one queue snapshot. No message bodies or subjects are retained."""

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import ip_address
from types import MappingProxyType
from urllib.parse import urlsplit

from sdr_core.core.model import CrmState, Direction, EmailAddress, MessageId, Prospect, ProspectId
from sdr_core.profile.calendar import utc
from sdr_core.profile.schema import Mailboxes

# Both identifiers are str subclasses; tag the namespace to avoid collisions.
_Key = tuple[str, str]


@dataclass(frozen=True)
class OwnerIndex:
    contacts: Mapping[_Key, datetime]
    replies: Mapping[_Key, datetime]
    # Filled by activity.index: the prospects each open message holds, and everyone held.
    holds: Mapping[MessageId, tuple[ProspectId, ...]] = field(default_factory=dict)
    waiting: frozenset[ProspectId] = frozenset()
    # Senders of open messages set aside by the reader: their mailbox, and their mail domain
    # unless it is a shared provider. Nothing goes to either until a person closes them.
    set_aside: tuple[tuple[str, str | None], ...] = ()
    # The prospects those messages hold, by contact or website. No answer goes to them either.
    set_aside_held: frozenset[ProspectId] = frozenset()


def _hosts(address: str):
    labels = address.rsplit("@", 1)[1].split(".")
    for start in range(len(labels) - 1):
        yield ".".join(labels[start:])


def _site_host(prospect: Prospect) -> str | None:
    site = (prospect.website or "").strip()
    try:
        url = urlsplit(site if "://" in site else "//" + site)
        host = (url.hostname or "").removeprefix("www.").rstrip(".")
    except ValueError:
        return None
    if "." not in host or url.username or url.scheme not in ("", "http", "https"):
        return None
    try:
        ip_address(host)
    except ValueError:
        return host
    return None


def _company_host(
    prospect: Prospect, shared_hosts: frozenset[str], mailbox_providers: frozenset[str]
) -> str | None:
    """Use only a company website, never a shared platform or an inferred email domain."""
    host = _site_host(prospect)
    if not host or any(h in shared_hosts or h in mailbox_providers for h in _hosts("@" + host)):
        return None
    if any(host in _hosts(c.email) for c in prospect.contacts) or all(
        c.email.rsplit("@", 1)[1] in mailbox_providers for c in prospect.contacts
    ):
        return host
    return None


def owner_index(
    crm: CrmState,
    mailboxes: Mailboxes,
    human_replies: Collection[MessageId],
    *,
    shared_hosts: frozenset[str] = frozenset(),
    mailbox_providers: frozenset[str] = frozenset(),
) -> OwnerIndex:
    """Classify once per snapshot. Only include IDs of human commercial inbound messages.

    Supply lowercase shared platform hosts and generic mailbox domains from the caller.
    An owner-only exchange renews the hold. A prospect must write to an agent mailbox
    to release it. Thread membership alone never proves who the sender represents.
    """
    owner = EmailAddress(mailboxes.owner)
    agents = {EmailAddress(a) for a in (mailboxes.send, *mailboxes.read_only)} - {owner}
    internal = agents | {owner}
    by_address = defaultdict(set)
    by_host = defaultdict(set)
    for prospect in crm.prospects.values():
        for contact in prospect.contacts:
            by_address[contact.email].add(prospect.id)
        host = _company_host(prospect, shared_hosts, mailbox_providers)
        if host and not any(host in _hosts(a) for a in internal):
            by_host[host].add(prospect.id)

    contacts: dict[_Key, datetime] = {}
    replies: dict[_Key, datetime] = {}
    humans = set(human_replies)
    for msg in crm.messages.values():
        recipients = set(msg.to).union(msg.cc)
        if msg.sender == owner or msg.owner_mail:
            parties = recipients - internal
            if not parties:
                continue
            target = contacts
        elif (
            msg.direction == Direction.INBOUND
            and msg.id in humans
            and msg.sender not in internal
            and recipients & internal
        ):
            parties = {msg.sender}
            target = replies if recipients & agents else contacts
        else:
            continue

        linked = set(msg.prospect_ids).intersection(crm.prospects) if target is contacts else set()
        keys: set[_Key] = set()
        for address in parties:
            matches = set(by_address.get(address, ()))
            for host in _hosts(address):
                matches.update(by_host.get(host, ()))
            if matches:
                keys.add(("address", address))
            linked.update(matches)
        keys.update(("prospect", pid) for pid in linked)

        if msg.at is None or msg.at.utcoffset() is None:
            if target is replies:
                continue
            instant = datetime.max.replace(tzinfo=UTC)
        else:
            instant = utc(msg.at)
        for key in keys:
            target[key] = max(target.get(key, instant), instant)
    return OwnerIndex(MappingProxyType(contacts), MappingProxyType(replies))


def owner_holds(index: OwnerIndex, prospect_id: ProspectId, to: EmailAddress) -> bool:
    """Suppress this queue candidate until a strictly newer prospect reply."""
    keys = (("prospect", prospect_id), ("address", to))
    last = max((index.contacts[k] for k in keys if k in index.contacts), default=None)
    return last is not None and not any(index.replies[k] > last for k in keys if k in index.replies)
