"""Render before hashing. Recheck the stored message against current policy at reservation."""

import re
from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher

from sdr_core.core.model import CommandRejected, Outreach, Prospect, Referral, Reply, SequenceStep
from sdr_core.profile import Profile
from sdr_core.profile.parse import REQUIRED_FOOTERS


def _signature(profile: Profile) -> str:
    return "\n".join((profile.agent.name, profile.agent.title, profile.company.name))


def _footer(profile: Profile, prospect: Prospect) -> str:
    country = (prospect.country or "").strip().upper()
    if country.replace(".", "") in {
        "USA",
        "US",
        "UNITED STATES",
        "UNITED STATES OF AMERICA",
        "STATI UNITI",
        "STATI UNITI D'AMERICA",
    }:
        country = "US"
    footer = profile.legal_footer.get(country, "").strip()
    if country in REQUIRED_FOOTERS and (
        not profile.company.postal_address.strip() or profile.company.postal_address not in footer
    ):
        raise CommandRejected(f"missing postal address in legal footer for {country}")
    return footer


def render_body(profile: Profile, prospect: Prospect, body: str) -> str:
    """Sign once. The agent may supply plain copy or an already rendered draft."""
    signature = _signature(profile)
    footer = _footer(profile, prospect)
    body = body.replace("\r\n", "\n").rstrip()
    for part in (footer, signature, f"{profile.agent.name}\n{profile.company.name}"):
        if part:
            body = body.removesuffix("\n" + part).rstrip() if body != part else ""
    if not body or signature in body or (footer and footer in body):
        raise CommandRejected("expected a non-empty body with at most one signature and footer")
    return "\n\n".join(filter(None, (body, signature, footer)))


def _copy(profile: Profile, body: str) -> str:
    return body.partition("\n\n" + _signature(profile))[0]


# ISO currency codes work for every profile. Recognize local notation for common currencies.
_CURRENCY = {"EUR": ("€", "euros?"), "USD": (r"\$", "dollars?"), "GBP": ("£", "pounds?")}
_NUMBER = r"(?:\d{1,3}(?:[., '\u2019]\d{3})+|\d+)(?:[.,]\d{1,2})?"


def _prices(text: str, currency: str) -> list[Decimal]:
    prices = []
    for code, (symbol, word) in {currency: (currency, currency), **_CURRENCY}.items():
        unit = rf"(?:{symbol}|(?<![a-z])(?:{code}|{word})(?![a-z]))"
        pattern = rf"{unit}\s*({_NUMBER})|({_NUMBER})\s*{unit}"
        for before, after in re.findall(pattern, text, re.I):
            if code != currency:
                raise CommandRejected("price must use profile currency")
            number = re.sub(r"[., '\u2019](?=\d{3}(?!\d))", "", before or after)
            prices.append(Decimal(number.replace(",", ".")))
    return prices


_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_MARKERS = {
    "en": "hi hello here thanks for you your have can book please to the and with this our is",
    "it": "ciao buongiorno ecco grazie per lei sua prenotare prenoti può il con una della qui è",
    "de": "hallo danke guten hier der die und buchen sie mit sich eine können",
    "fr": "bonjour merci voici vous et pour une nous avec réserver le votre",
    "es": "hola gracias aquí usted para reservar los las nuestro puede su llamada",
    "pt": "olá obrigado obrigada você uma os as nosso agendar reunião",
}


def _language(body: str) -> str | None:
    words = Counter(re.findall(r"[^\W\d_]+", _URL.sub("", body).casefold()))
    scores = sorted(
        ((sum(words[w] for w in markers.split()), lang) for lang, markers in _MARKERS.items()),
        reverse=True,
    )
    return scores[0][1] if scores[0][0] > scores[1][0] else None


def check_characters(text: str) -> None:
    """A broken encoding turns accents into question marks: "citt?", "perch? non"."""
    plain = re.sub(r"\S*[/=]\S*", " ", text)
    broken = re.search(r"[^\W\d_]\?(?:,|[^\W\d_])", plain) or any(
        found[1].islower() for found in re.finditer(r"\?[ \t]+([^\W\d_])", plain)
    )
    if broken or "\ufffd" in text:
        raise CommandRejected("accents are lost, or a question mark stands inside a sentence")


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def check_content(
    profile: Profile, prospect: Prospect, outreach: Outreach, previous: tuple[Outreach, ...]
) -> None:
    """Check the final bytes, ignoring the standard signature and footer in copy comparisons."""
    body = _copy(profile, outreach.body)
    if outreach.body != render_body(profile, prospect, body):
        raise CommandRejected("signature or legal footer does not match the profile")
    text = " ".join((outreach.subject, body))
    normalized = " " + " ".join(_words(text)) + " "
    if any(
        " " + " ".join(_words(p)) + " " in normalized for p in profile.content.forbidden_phrases
    ):
        raise CommandRejected("forbidden phrase in subject or body")
    prices = _prices(" ".join(text.split()), profile.pricing.currency)
    if any(price < profile.pricing.floor for price in prices):
        raise CommandRejected("price below profile floor")
    step = outreach.purpose
    if (
        isinstance(step, SequenceStep)
        and prices
        and (step.number != 1 or not profile.pricing.allow_first_step)
    ):
        raise CommandRejected("price not allowed on this step")
    if isinstance(step, Referral) and (not step.citation.strip() or step.citation not in body):
        raise CommandRejected("quote the referral attribution exactly in the unsigned body")
    if isinstance(step, Referral) and prices:
        raise CommandRejected("no price on a referral")
    booking = profile.call.url.removeprefix("https://").rstrip("/").casefold()
    if booking in text.casefold() and (
        not isinstance(step, Reply) or _language(body) not in profile.call.languages
    ):
        raise CommandRejected("call link requires a reply in a supported language")
    if len(_URL.findall(text)) > profile.content.max_links:
        raise CommandRejected("too many links")
    if isinstance(step, Reply):
        return
    subject = outreach.subject
    if (isinstance(step, Referral) or step.number == 1 or step.first_recipient) and (
        not 2 <= len(subject.split()) <= 9 or subject.isupper() or "!" in subject
    ):
        raise CommandRejected("use a 2-9 word subject without shouting or exclamation marks")
    recent = sorted(
        (
            o
            for o in previous
            if isinstance(o.purpose, (SequenceStep, Referral)) and o.id != outreach.id
        ),
        key=lambda o: (o.created_at, o.id),
    )[-200:]
    words = _words(body)
    for other in recent:
        # The same prospect gets the same text again only when its first address was wrong.
        if other.to != outreach.to and other.prospect_id != outreach.prospect_id:
            prior = _words(_copy(profile, other.body))
            ratio = SequenceMatcher(None, words, prior, autojunk=False).ratio()
            if ratio * 100 >= profile.content.similarity_percent:
                raise CommandRejected("body too similar to a recent step for another recipient")
