"""Read one mailbox over IMAP without ever changing it.

Every fetch opens its own TLS connection, checks who issued the server certificate before any
credential leaves the machine, opens the folder with EXAMINE and reads with BODY.PEEK, so no
flag changes. ReadOnlyIMAP4 refuses every command outside a short read-only allowlist at the
point commands leave the client.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import ssl
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from sdr_core.adapters.mail.base import (
    Batch,
    Cursor,
    MailboxId,
    MailError,
    Message,
    Secret,
    TlsCheckFailed,
    UidValidityChanged,
    redact,
)

log = logging.getLogger(__name__)

MAX_LIMIT = 500
# Antivirus products that re-sign TLS traffic to scan mail. Their name in the issuer means the
# connection is inspected on this machine.
INTERCEPTORS = ("Avast", "AVG", "Kaspersky", "ESET", "Bitdefender")
AUTO_HEADERS = ("Auto-Submitted", "X-Autoreply", "Precedence")

SIMPLE_COMMANDS = frozenset({"CAPABILITY", "LOGIN", "EXAMINE", "NOOP", "LOGOUT"})
UID_COMMANDS = frozenset({"SEARCH", "FETCH"})
FETCH_ITEM = r"(?:UID|FLAGS|RFC822\.SIZE|BODY\.PEEK\[[^\]]*\](?:<\d+\.\d+>)?)"
FETCH_ITEMS = re.compile(rf"\({FETCH_ITEM}(?: {FETCH_ITEM})*\)")
FETCH_HEADER = re.compile(rb"\(.*\bUID (\d+)\b.*\bRFC822\.SIZE (\d+)\b", re.S)
FETCH_HEADER_SIZE_FIRST = re.compile(rb"\(.*\bRFC822\.SIZE (\d+)\b.*\bUID (\d+)\b", re.S)


@dataclass(frozen=True, kw_only=True)
class ImapConfig:
    host: str
    port: int = 993
    username: MailboxId
    password: Secret
    cafile: Path | None = None
    expected_issuers: tuple[str, ...] = ()  # empty: standard verification only
    max_body_chars: int = 20000
    max_raw_bytes: int = 262144
    timeout: float = 30


def remedy(host: str) -> str:
    return (
        "Do not turn off the antivirus and never disable certificate verification. In the "
        f"antivirus mail protection settings, exclude only the host {host} from scanning (or "
        "turn off scanning of secure connections for that host only), then try again."
    )


def _named(text: str, names: tuple[str, ...]) -> str | None:
    return next((n for n in names if re.search(rf"\b{re.escape(n)}\b", text, re.I)), None)


def _issuer(cert: dict) -> str:
    return ", ".join(f"{key}={value}" for group in cert.get("issuer", ()) for key, value in group)


class ReadOnlyIMAP4(imaplib.IMAP4_SSL):
    """IMAP4_SSL that checks the certificate issuer right after the handshake and refuses
    every command that could change the mailbox."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        ssl_context: ssl.SSLContext,
        timeout: float,
        expected_issuers: tuple[str, ...] = (),
    ) -> None:
        self.expected_issuers = expected_issuers
        try:
            super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)
        except ssl.SSLCertVerificationError as error:
            raise TlsCheckFailed(
                f"the certificate of {host} failed verification ({error.verify_message}). "
                "The most likely cause is an antivirus that inspects mail. " + remedy(host)
            ) from None

    def open(self, host: str = "", port: int = 993, timeout: float | None = None) -> None:
        super().open(host, port, timeout)
        try:
            self._check_issuer(host)
        except TlsCheckFailed:
            self.file.close()
            self.sock.close()
            raise

    def _check_issuer(self, host: str) -> None:
        issuer = _issuer(self.sock.getpeercert() or {})
        interceptor = _named(issuer, INTERCEPTORS)
        if interceptor:
            raise TlsCheckFailed(
                f"{interceptor} inspects the secure connection to {host} "
                f"(issuer: {issuer}). " + remedy(host)
            )
        if self.expected_issuers and not _named(issuer, self.expected_issuers):
            raise TlsCheckFailed(
                f"the certificate of {host} comes from an unexpected issuer ({issuer}); "
                f"expected one of {', '.join(self.expected_issuers)}. A program on this "
                "machine or network may be inspecting the connection. " + remedy(host)
            )

    def _command(self, name: str, *args: object) -> str:
        allowed = name in SIMPLE_COMMANDS or (
            name == "UID"
            and args
            and str(args[0]).upper() in UID_COMMANDS
            and (str(args[0]).upper() != "FETCH" or FETCH_ITEMS.fullmatch(str(args[-1]).upper()))
        )
        if not allowed:
            verb = " ".join([name, *(str(a) for a in args[:1] if name == "UID")])
            raise MailError(f"refused IMAP command {verb}: this client only reads")
        return super()._command(name, *args)


def quote_folder(folder: str) -> str:
    if not folder or re.search(r"[\r\n\x00]", folder):
        raise ValueError("folder name must be non-empty and single-line")
    if not folder.isascii():
        raise ValueError(
            "folder names outside ASCII are not supported (modified UTF-7 is not implemented)"
        )
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ImapReadOnlySource:
    """A MailSource for the one mailbox in config."""

    def __init__(self, config: ImapConfig) -> None:
        self.config = config

    def fetch(self, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int) -> Batch:
        if mailbox != self.config.username:
            raise ValueError(f"this source reads {self.config.username}, not {mailbox}")
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}, got {limit}")
        quoted = quote_folder(folder)
        config = self.config
        context = ssl.create_default_context(cafile=config.cafile)
        password = ""
        try:
            conn = ReadOnlyIMAP4(
                config.host,
                config.port,
                ssl_context=context,
                timeout=config.timeout,
                expected_issuers=config.expected_issuers,
            )
            try:
                password = config.password.read()
                conn.login(config.username, password)
                log.debug("logged in to %s, examining %s", config.host, folder)
                return self._read(conn, mailbox, folder, quoted, cursor, limit)
            finally:
                try:
                    conn.logout()
                except (imaplib.IMAP4.error, OSError):
                    conn.shutdown()
        except MailError:
            raise
        except (imaplib.IMAP4.error, OSError) as error:
            text = redact(str(error), *_spellings(password))
            raise MailError(f"IMAP {config.host}: {text}") from None

    def _read(
        self,
        conn: ReadOnlyIMAP4,
        mailbox: MailboxId,
        folder: str,
        quoted: str,
        cursor: Cursor | None,
        limit: int,
    ) -> Batch:
        _ok(conn.select(quoted, readonly=True), "EXAMINE " + folder)
        _, data = conn.response("UIDVALIDITY")
        raw = data[-1] if data and isinstance(data[-1], bytes) else b""
        if not raw.isdigit():
            raise MailError(f"{folder}: the server sent no numeric UIDVALIDITY")
        validity = int(raw)
        if cursor is not None and cursor.uid_validity != validity:
            raise UidValidityChanged(
                f"{folder}: UIDVALIDITY is {validity}, the cursor has {cursor.uid_validity}"
            )
        after = cursor.after_uid if cursor else 0
        found = _ok(conn.uid("SEARCH", "UID", f"{after + 1}:*"), "UID SEARCH")
        tokens = b" ".join(d for d in found if isinstance(d, bytes)).split()
        if not all(t.isdigit() for t in tokens):
            raise MailError(f"{folder}: UID SEARCH returned something other than UIDs")
        # For n:* a server returns the highest UID even when it is below n.
        uids = sorted({int(t) for t in tokens if int(t) > after})
        selected = uids[:limit]
        messages = tuple(self._fetch_one(conn, uid) for uid in selected)
        log.debug(
            "%s %s: read %d of %d new messages", self.config.host, folder, len(messages), len(uids)
        )
        return Batch(
            mailbox=mailbox,
            folder=folder,
            messages=messages,
            next_cursor=Cursor(validity, selected[-1] if selected else after),
            has_more=len(uids) > len(selected),
        )

    def _fetch_one(self, conn: ReadOnlyIMAP4, uid: int) -> Message:
        items = f"(UID RFC822.SIZE BODY.PEEK[]<0.{self.config.max_raw_bytes}>)"
        data = _ok(conn.uid("FETCH", str(uid), items), f"UID FETCH {uid}")
        for item in data:
            if not (isinstance(item, tuple) and len(item) == 2):
                continue
            header, raw = item
            match = FETCH_HEADER.search(header)
            if match:
                got, size = int(match.group(1)), int(match.group(2))
            elif match := FETCH_HEADER_SIZE_FIRST.search(header):
                size, got = int(match.group(1)), int(match.group(2))
            else:
                continue
            if got == uid:
                return parse_message(uid, raw, size, self.config.max_body_chars)
        raise MailError(f"UID FETCH {uid}: the server did not return that message")


def _ok(result: tuple[str, list], what: str) -> list:
    status, data = result
    if status != "OK":
        raise MailError(f"{what} failed: {status}")
    return data


def _spellings(password: str) -> tuple[str, ...]:
    """The password as it may appear in an echoed reply: plain, IMAP-quoted, repr-escaped."""
    quoted = password.replace("\\", "\\\\").replace('"', '\\"')
    return password, quoted, repr(password)[1:-1], repr(quoted)[1:-1]


class _TextOfHtml(HTMLParser):
    BLOCKS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self.skipping += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextOfHtml()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _decoded(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True) or b""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except (LookupError, ValueError):
        # An unknown charset, or a codec that is not a text encoding.
        return payload.decode("utf-8", errors="replace")


def _header(message: EmailMessage, name: str) -> str:
    try:
        return str(message.get(name, "")).strip()
    except (TypeError, ValueError, IndexError):
        return ""


def _addresses(message: EmailMessage, name: str) -> tuple[str, ...]:
    try:
        values = [str(v) for v in message.get_all(name, [])]
    except (TypeError, ValueError, IndexError):
        return ()
    found = (addr.strip().lower() for _, addr in getaddresses(values))
    return tuple(dict.fromkeys(a for a in found if "@" in a))


def _date(message: EmailMessage) -> datetime | None:
    try:
        stamp = parsedate_to_datetime(_header(message, "Date"))
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    return stamp if stamp.tzinfo else None


def _extras(message: EmailMessage, name: str) -> tuple[str, ...]:
    try:
        return tuple(str(value).strip() for value in message.get_all(name, [])[1:])
    except (TypeError, ValueError, IndexError):
        return ()


def _ambiguous_headers(message: EmailMessage) -> bool:
    # _addresses normalizes and deduplicates for ingestion. Keep stricter proof separately.
    try:
        for name in ("From", "To", "Subject", "Message-ID"):
            values = message.get_all(name, [])
            if len(values) != 1 or values[0].defects:
                return True
            if name in ("From", "To") and len(values[0].addresses) != 1:
                return True
        return "Cc" in message or "Bcc" in message
    except (TypeError, ValueError, IndexError):
        return True


def parse_message(uid: int, raw: bytes, raw_size: int, max_body_chars: int) -> Message:
    message = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    plain: list[str] = []
    html: list[str] = []
    for part in message.walk():
        if part.is_multipart() or part.get_filename() or part.is_attachment():
            continue
        if part.get_content_type() == "text/plain":
            plain.append(_decoded(part))
        elif part.get_content_type() == "text/html":
            html.append(_decoded(part))
    body = "\n".join(plain) if plain else html_to_text("\n".join(html))
    auto = {name: _header(message, name) for name in AUTO_HEADERS}
    return Message(
        uid=uid,
        message_id=_header(message, "Message-ID"),
        in_reply_to=_header(message, "In-Reply-To"),
        references=tuple(_header(message, "References").split()),
        sender=_addresses(message, "From"),
        to=_addresses(message, "To"),
        cc=_addresses(message, "Cc"),
        bcc=_addresses(message, "Bcc"),
        ambiguous_headers=_ambiguous_headers(message),
        incomplete_headers=raw_size > len(raw) and not re.search(rb"\r?\n\r?\n", raw),
        extra_subjects=_extras(message, "Subject"),
        extra_message_ids=_extras(message, "Message-ID"),
        subject=_header(message, "Subject"),
        date=_date(message),
        body=body[:max_body_chars],
        body_truncated=len(body) > max_body_chars or raw_size > len(raw),
        auto_headers={name: value for name, value in auto.items() if value},
    )
