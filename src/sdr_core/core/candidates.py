"""Screen the candidates of an external prospect source, then check the verdicts on the rest.

`screen` is pure: it compares each candidate with the CRM and with the rest of its lot and
gives the first reason that applies. Only `Screen.TO_JUDGE` candidates reach a model or a
person. `parse_verdicts` accepts a verdict file only as a whole.
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from sdr_core.core.codec import DecodeError, decode
from sdr_core.core.model import (
    ContactStatus,
    CrmState,
    EmailAddress,
    Outcome,
    SegmentId,
    SourceKey,
    is_public_url,
)
from sdr_core.core.segments import Registry
from sdr_core.core.suppression import _mailbox, is_suppressed
from sdr_core.profile.schema import Profile


@dataclass(frozen=True)
class Candidate:
    """One company as the source reported it. Every field but the key is untrusted text."""

    key: SourceKey
    name: str | None = None
    website: str | None = None
    city: str | None = None
    country: str | None = None  # ISO 3166-1 alpha-2, any case
    emails: tuple[str, ...] = ()
    contact_status: ContactStatus = ContactStatus.NONE


class Screen(StrEnum):
    """Listed in the order `screen` tries them."""

    DUPLICATE = "duplicate"  # already in the CRM, or its address is known or suppressed
    EXCLUDED = "excluded"  # on the profile's excluded companies
    VERIFY_IDENTITY = "verify_identity"  # may be a company the CRM already holds
    VERIFY_DATA = "verify_data"  # site, name or city missing, or country outside the request
    VERIFY_CONTACT = "verify_contact"  # no usable published address
    CHAIN = "chain"  # shares a name, domain or address with another candidate of the lot
    TO_JUDGE = "to_judge"


@dataclass(frozen=True)
class ScreenPolicy:
    countries: frozenset[str]  # ISO codes the request may admit
    excluded_companies: tuple[str, ...] = ()
    shared_domains: frozenset[str] = frozenset()  # webmail and hosting: never an identity
    restricted_mail_domains: frozenset[str] = frozenset()


def policy_for(
    profile: Profile, registry: Registry, market: str, segment: SegmentId
) -> ScreenPolicy:
    """The rules for one request: the countries where the market and the open segment meet."""
    found = next((m for m in profile.markets if m.name == market), None)
    if found is None:
        raise ValueError(f"unknown market {market!r}")
    if reason := registry.closed_reason(segment):
        raise ValueError(reason)
    countries = frozenset(found.countries).intersection(registry.segments[segment].countries)
    if not countries:
        raise ValueError(f"segment {segment!r} has no country in market {market!r}")
    return ScreenPolicy(
        countries,
        profile.screening.excluded_companies,
        frozenset(profile.caps.shared_domains),
        frozenset(profile.screening.restricted_mail_domains),
    )


def normalize(text: str | None) -> str:
    """Letters and digits only, without case or accents: how names and cities are compared."""
    folded = unicodedata.normalize("NFKD", text or "").casefold()
    return "".join(character for character in folded if character.isalnum())


def mentions(company: str, text: str | None) -> bool:
    """Whether the words of `text` spell `company` as whole words, joined or not: "Golden Fork"
    is in "The Golden-Fork Bistro" and in `goldenfork.example`, "Eni" is not in "Benito"."""
    wanted = normalize(company)
    folded = unicodedata.normalize("NFKD", text or "").casefold()
    words = ["".join(c for c in word if c.isalnum()) for word in re.split(r"[\W_]+", folded)]
    words = [word for word in words if word]
    for start in range(len(words)):
        run = ""
        for word in words[start:]:
            run += word
            if run == wanted:
                return True
            if not wanted.startswith(run):
                break
    return False


HOST = re.compile(r"[a-z0-9.-]+\.[a-z]{2,63}")
LOCAL_SUFFIXES = (".local", ".internal", ".localhost")


def site_host(url: str | None) -> str | None:
    """The host of a public http(s) site without `www.`, or None when the URL is anything else."""
    try:
        parsed = urlsplit((url or "").strip())
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.port:
            return None
    except ValueError:
        return None
    if not HOST.fullmatch(host) or host.endswith(LOCAL_SUFFIXES):
        return None
    return host.removeprefix("www.")


def _within(host: str, domains: Collection[str]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _related(host: str, others: Collection[str]) -> bool:
    """Same host, or one is a subdomain of the other. Without a public suffix list
    `shop.x.example` matches `x.example` and two unrelated hosts under one suffix do not."""
    return any(host == other or other.endswith("." + host) for other in others) or _within(
        host, others
    )


def _address(text: str) -> EmailAddress | None:
    try:
        return EmailAddress(text)
    except ValueError:
        return None


def _mail_domain(address: str) -> str:
    return address.rpartition("@")[2].strip().lower()


@dataclass(frozen=True)
class _Known:
    """What the CRM already holds, in the form candidates are compared with."""

    keys: frozenset[SourceKey]
    mailboxes: frozenset[str]  # contact addresses without their +tag
    domains: frozenset[str]
    cities: Mapping[str, frozenset[str]]  # normalized name -> normalized cities

    @classmethod
    def of(cls, crm: CrmState, shared: Collection[str]) -> "_Known":
        emails = {contact.email for p in crm.prospects.values() for contact in p.contacts}
        hosts = set()
        for prospect in crm.prospects.values():
            site = (prospect.website or "").strip()
            hosts.add(site_host(site if "://" in site else "https://" + site))
        hosts.update(_mail_domain(address) for address in emails.union(crm.suppressions))
        cities: dict[str, set[str]] = defaultdict(set)
        for prospect in crm.prospects.values():
            cities[normalize(prospect.name)].add(normalize(prospect.city))
        return cls(
            frozenset(p.source_key for p in crm.prospects.values() if p.source_key),
            frozenset(_mailbox(address) for address in emails),
            frozenset(host for host in hosts if host and not _within(host, shared)),
            {name: frozenset(found) for name, found in cities.items()},
        )


def _reason(
    candidate: Candidate,
    crm: CrmState,
    known: _Known,
    policy: ScreenPolicy,
    identities: set[tuple[str, str]],
) -> Screen | None:
    name, city = normalize(candidate.name), normalize(candidate.city)
    host = site_host(candidate.website)
    parsed = [_address(text) for text in candidate.emails]
    addresses = {address for address in parsed if address is not None}
    domains = {_mail_domain(address) for address in addresses} | ({host} if host else set())
    domains = {domain for domain in domains if not _within(domain, policy.shared_domains)}
    if (
        candidate.key in known.keys
        or any(
            _mailbox(a) in known.mailboxes or is_suppressed(crm, a) is not None for a in addresses
        )
        or (name and city and city in known.cities.get(name, ()))
    ):
        return Screen.DUPLICATE
    texts = [candidate.name, host, *candidate.emails]
    if any(mentions(company, text) for company in policy.excluded_companies for text in texts):
        return Screen.EXCLUDED
    if name in known.cities or any(_related(domain, known.domains) for domain in domains):
        return Screen.VERIFY_IDENTITY
    country = (candidate.country or "").strip().upper()
    if not host or not name or not city or country not in policy.countries:
        return Screen.VERIFY_DATA
    if (
        candidate.contact_status is not ContactStatus.FOUND
        or not addresses
        or None in parsed
        or any(_within(_mail_domain(a), policy.restricted_mail_domains) for a in addresses)
    ):
        return Screen.VERIFY_CONTACT
    identities.add(("name", name))
    identities.update(("domain", domain) for domain in domains)
    identities.update(("email", address) for address in addresses)
    return None


def screen(
    candidates: Sequence[Candidate], crm: CrmState, policy: ScreenPolicy
) -> dict[SourceKey, Screen]:
    """Classify every candidate of one lot with the first reason that applies."""
    known = _Known.of(crm, policy.shared_domains)
    result: dict[SourceKey, Screen] = {}
    groups: dict[tuple[str, str], list[SourceKey]] = defaultdict(list)
    for candidate in candidates:
        if candidate.key in result:
            raise ValueError(f"source key {candidate.key} appears twice in the lot")
        identities: set[tuple[str, str]] = set()
        reason = _reason(candidate, crm, known, policy, identities)
        result[candidate.key] = reason or Screen.TO_JUDGE
        for identity in identities:
            groups[identity].append(candidate.key)
    for keys in groups.values():
        if len(keys) > 1:
            result.update(dict.fromkeys(keys, Screen.CHAIN))
    return result


class Decision(StrEnum):
    ADMIT = "admit"
    DISCARD = "discard"
    VERIFY = "verify"  # a person must look before this company is added

    @property
    def outcome(self) -> Outcome:
        return _DECIDED[self]


_DECIDED = {
    Decision.ADMIT: Outcome.ADMITTED,
    Decision.DISCARD: Outcome.DISCARDED,
    Decision.VERIFY: Outcome.VERIFY,
}


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    email: EmailAddress | None = None  # admit: one of the addresses the source listed
    source: str | None = None  # admit: the page on the company's site that shows it
    evidence: str = ""  # admit: why this company fits, in the judge's words


class VerdictsRejected(ValueError):
    pass


def parse_verdicts(
    data: object, candidates: Sequence[Candidate], required: Collection[SourceKey]
) -> dict[SourceKey, Verdict]:
    """All or nothing: one verdict per required candidate, none for an unknown key. An
    admission names a listed address, a page on the candidate's own site and its evidence."""
    by_key = {candidate.key: candidate for candidate in candidates}
    if not isinstance(data, dict):
        raise VerdictsRejected("verdicts must be a JSON object keyed by source key")
    if unknown := sorted(set(data).difference(by_key)):
        raise VerdictsRejected(f"verdict for unknown candidate {unknown[0]!r}")
    if missing := sorted(set(required).difference(data)):
        raise VerdictsRejected(f"no verdict for candidate {missing[0]}")
    verdicts = {}
    for key, raw in data.items():
        try:
            verdict = decode(Verdict, raw, f"$.{key}")
        except DecodeError as error:
            raise VerdictsRejected(str(error)) from None
        candidate = by_key[key]
        if key in required and verdict.decision is Decision.ADMIT:
            host, source = site_host(candidate.website), verdict.source or ""
            page = site_host(source) if is_public_url(source) else None
            listed = {_address(text) for text in candidate.emails}
            if verdict.email is None or verdict.email not in listed:
                raise VerdictsRejected(f"{key}: email is not one the source listed")
            if not host or not page or not _within(page, {host}):
                raise VerdictsRejected(f"{key}: source is not a page of the candidate's site")
            if not verdict.evidence.strip():
                raise VerdictsRejected(f"{key}: evidence must not be blank")
        verdicts[SourceKey(key)] = verdict
    return verdicts
