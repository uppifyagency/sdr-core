"""The mail boundary: what the core reads from a mailbox and what it hands over to send.

Adapters parse and validate everything that crosses this boundary. The core trusts these types.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import NewType, Protocol

MailboxId = NewType("MailboxId", str)  # the mailbox address, lowercase
MessageId = NewType("MessageId", str)  # an RFC 5322 Message-ID with its angle brackets

MESSAGE_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")
# Reply prefixes of common clients: Re (Gmail, Apple), R and RIF (Outlook in Italian), AW
# (German), SV (Nordic). A subject that already has one is not prefixed again.
REPLY_PREFIX = re.compile(r"(re|r|rif|aw|sv)\s*:", re.IGNORECASE)


class MailError(Exception):
    """A mail operation failed. The message never contains a credential."""


class UidValidityChanged(MailError):
    """The folder's UIDVALIDITY differs from the cursor's: its UIDs no longer mean the same
    messages. The caller must decide how to resync; the adapter never rereads silently."""


class TlsCheckFailed(MailError):
    """The server's TLS certificate failed verification or came from an unexpected issuer.
    Raised before any credential is sent."""


@dataclass(frozen=True)
class Cursor:
    """Every message with UID <= after_uid in a folder with this UIDVALIDITY has been read."""

    uid_validity: int
    after_uid: int


@dataclass(frozen=True)
class Message:
    """One message read from a folder. Addresses are lowercase."""

    uid: int
    message_id: str  # as found, possibly empty
    in_reply_to: str
    references: tuple[str, ...]
    sender: tuple[str, ...]
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    date: datetime | None  # None when missing or without a timezone
    body: str  # text/plain parts, truncated to the adapter's limit
    body_truncated: bool  # also true for previews and unverifiable MIME text
    auto_headers: Mapping[str, str]  # Auto-Submitted, X-Autoreply, Precedence when present
    bcc: tuple[str, ...] = ()
    ambiguous_headers: bool = False
    incomplete_headers: bool = False
    extra_subjects: tuple[str, ...] = ()
    extra_message_ids: tuple[str, ...] = ()
    delivery_status: tuple[tuple[str, str], ...] = ()  # final recipient and DSN status
    thread_id: str | None = None  # the provider's own thread, when the folder states it
    # multipart/report of type delivery-status, even when its status is unreadable
    delivery_report: bool = False


@dataclass(frozen=True)
class Batch:
    """One page of a folder, oldest first. Pass next_cursor to the next fetch: fetching again
    with the same cursor returns the same messages."""

    mailbox: MailboxId
    folder: str
    messages: tuple[Message, ...]
    next_cursor: Cursor
    has_more: bool


class MailSource(Protocol):
    def fetch(
        self, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int
    ) -> Batch: ...


@dataclass(frozen=True)
class ThreadRef:
    """Where a message goes in an existing conversation.

    thread_id is the provider's thread (Gmail threadId; for SMTP the root Message-ID).
    in_reply_to is the Message-ID being answered; references lists the chain, root first,
    and ends with in_reply_to.
    """

    thread_id: str
    in_reply_to: MessageId
    references: tuple[MessageId, ...]

    @staticmethod
    def after(first: SendReceipt) -> ThreadRef:
        """Reuse the first receipt for every follow-up, including step three."""
        return ThreadRef(first.thread_id, first.message_id, (first.message_id,))


@dataclass(frozen=True)
class PreparedMessage:
    """A message the core has reserved and wants sent.

    message_id is chosen by the caller, derived from the reservation, so a retry of the same
    reservation carries the same Message-ID and can be recognised as the same message.
    """

    sender: MailboxId
    to: str
    subject: str
    body: str
    message_id: MessageId
    thread: ThreadRef | None = None

    def __post_init__(self) -> None:
        if not MESSAGE_ID.fullmatch(self.message_id):
            raise ValueError(f"message_id must look like <local@domain>, got {self.message_id!r}")
        for name in ("sender", "to", "subject"):
            if re.search(r"[\r\n]", getattr(self, name)):
                raise ValueError(f"{name} must be a single line")


@dataclass(frozen=True)
class SendReceipt:
    provider_id: str  # Gmail message id; for SMTP the server's final reply to DATA
    thread_id: str
    message_id: MessageId  # the Message-ID the sent message carries
    accepted_at: datetime


class MailSender(Protocol):
    def send(self, msg: PreparedMessage) -> SendReceipt: ...


def reply_subject(subject: str) -> str:
    subject = subject.strip()
    return subject if REPLY_PREFIX.match(subject) else "Re: " + subject


def to_mime(msg: PreparedMessage, now: datetime) -> EmailMessage:
    """The RFC 5322 message both code senders transmit, with the thread headers."""
    mime = EmailMessage()
    mime["From"] = msg.sender
    mime["To"] = msg.to
    mime["Subject"] = msg.subject
    mime["Date"] = format_datetime(now)
    mime["Message-ID"] = msg.message_id
    if msg.thread:
        mime["In-Reply-To"] = msg.thread.in_reply_to
        mime["References"] = " ".join(msg.thread.references)
    mime.set_content(msg.body)
    return mime


@dataclass(frozen=True)
class Secret:
    """Where a credential comes from: an environment variable or a file, never a literal in
    the profile. read() is the only way to get the value; repr never shows it."""

    env: str | None = None
    file: Path | None = None

    def __post_init__(self) -> None:
        if (self.env is None) == (self.file is None):
            raise ValueError("a secret comes from exactly one of env or file")

    def read(self) -> str:
        if self.env is not None:
            value = os.environ.get(self.env, "")
            where = f"environment variable {self.env}"
        else:
            assert self.file is not None
            try:
                value = self.file.read_text(encoding="utf-8")
            except OSError as error:
                raise MailError(f"cannot read secret file {self.file}: {error.strerror}") from None
            where = f"file {self.file}"
        value = value.strip()
        if not value:
            raise MailError(f"no secret in {where}")
        return value


def redact(text: str, *secrets: str) -> str:
    """text with every secret replaced, for error messages built from server replies."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
