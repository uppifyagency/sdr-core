"""Authenticated website form submissions."""

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

from sdr_core.core import suppression
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, CommandIdReused, CommandRejected, CrmState, EmailAddress
from sdr_core.core.store import Executed, RevisionConflict, Store

# A form of 3000 characters, when its JSON writes each one as an escape of up to 12 bytes.
MAX_BLOCK = 60_000


@dataclass(frozen=True)
class SiteConfig:
    secret: bytes = field(repr=False)
    pages: frozenset[str]
    forms: frozenset[str]
    languages: frozenset[str]

    def __post_init__(self) -> None:
        if not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise ValueError("use at least 32 bytes of signing key material")
        for options in (self.pages, self.forms, self.languages):
            if (
                not isinstance(options, frozenset)
                or not options
                or not all(
                    isinstance(s, str) and s and s.isprintable() and not re.search(r"\s", s)
                    for s in options
                )
            ):
                raise ValueError("invalid site allowlist")
        for page in self.pages:
            url = urlsplit(page)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or any(c in page for c in " ?#\\")
            ):
                raise ValueError("invalid site page")


@dataclass(frozen=True)
class Submission:
    id: UUID
    page: str
    form: str
    language: str
    name: str
    email: EmailAddress
    request: str


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _plain(value: str) -> str:
    """Pasted text brings tabs, special spaces, invisible joiners and Windows line ends."""
    value = re.sub(r"\r\n?", "\n", value)
    return re.sub(r"[^\S\n]", " ", re.sub("[\u200b-\u200d\ufeff]", "", value))


def _parse(config: SiteConfig, data: bytes) -> Submission:
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict) or obj.keys() != {
        "version",
        "id",
        "page",
        "form",
        "language",
        "consent",
        "name",
        "email",
        "request",
    }:
        raise ValueError
    version = obj.pop("version")
    if type(version) is not int or version != 1 or obj.pop("consent") is not True:
        raise ValueError
    if not all(isinstance(value, str) for value in obj.values()):
        raise ValueError
    identifier = UUID(obj["id"])
    if identifier.version != 4 or str(identifier) != obj["id"]:
        raise ValueError
    if (
        obj["page"] not in config.pages
        or obj["form"] not in config.forms
        or obj["language"] not in config.languages
    ):
        raise ValueError
    obj |= {key: _plain(obj[key]) for key in ("name", "request")}
    for key, limit in (("name", 150), ("email", 254), ("request", 3000)):
        value = obj[key]
        if not value.strip() or len(value) > limit or not value.replace("\n", " ").isprintable():
            raise ValueError
    email = EmailAddress(obj["email"])
    local, domain = email.split("@")
    if (
        len(obj["name"].strip()) < 2
        or "\n" in obj["name"]
        or obj["email"] != obj["email"].strip()
        or len(local) > 64
        or not re.fullmatch(r"[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*", local)
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in domain.split(".")
        )
    ):
        raise ValueError
    return Submission(
        identifier,
        obj["page"],
        obj["form"],
        obj["language"],
        obj["name"].strip(),
        email,
        obj["request"].strip(),
    )


def decode(config: SiteConfig, block: str, signature: str) -> Submission:
    """Authenticate the exact single-line base64 block before interpreting its contents."""
    try:
        if not isinstance(block, str) or not 0 < len(block) <= MAX_BLOCK:
            raise ValueError
        if not isinstance(signature, str) or not re.fullmatch("[a-f0-9]{64}", signature):
            raise ValueError
        raw = block.encode("ascii")
        mac = hmac.digest(config.secret, raw, "sha256")
        if not hmac.compare_digest(mac, bytes.fromhex(signature)):
            raise ValueError
        data = base64.b64decode(raw, validate=True)
        if base64.b64encode(data) != raw:
            raise ValueError
        return _parse(config, data)
    except (ValueError, RecursionError):
        raise ValueError("invalid site submission") from None


def intake(
    store: Store,
    config: SiteConfig,
    block: str,
    signature: str,
    *,
    is_suppressed: Callable[[CrmState, EmailAddress], object | None],
) -> Executed:
    """Only None from the suppression lookup permits intake. Retry conflicts from here."""
    submission = decode(config, block, signature)
    snapshot = store.read()
    if (
        suppression.is_suppressed(snapshot.crm, submission.email) is not None
        or is_suppressed(snapshot.crm, submission.email) is not None
    ):
        raise CommandRejected("site contact is suppressed")

    # Bind even the fields that add_prospect cannot store to this request ID.
    prefix = f"site:{submission.id}:"
    command_id = CommandId(prefix + hashlib.sha256(block.encode("ascii")).hexdigest())
    if any(key.startswith(prefix) and key != command_id for key in snapshot.ledger):
        raise CommandIdReused("site request ID reused with different content")
    command = Command(
        command_id,
        "add_prospect",
        datetime.now(UTC),
        {
            "name": submission.name,
            "contacts": [{"email": submission.email, "name": submission.name}],
        },
    )
    result = store.execute(snapshot.revision, command)
    # Store replays precede revision checks. The form must still check suppression
    # against the revision at which the replay was served.
    if result.replayed and result.revision != snapshot.revision:
        raise RevisionConflict(snapshot.revision, result.revision)
    return result
