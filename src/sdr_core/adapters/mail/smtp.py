"""Send over SMTP, always encrypted: implicit TLS or STARTTLS, with a verified certificate.

The password goes to the server only after TLS is up. The receipt's provider_id is the
server's final reply to DATA, the only proof of acceptance SMTP gives.
"""

from __future__ import annotations

import base64
import email.policy
import smtplib
import ssl
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .base import MailError, PreparedMessage, Secret, SendReceipt, TlsCheckFailed, redact, to_mime


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    security: Literal["starttls", "ssl"]
    username: str
    password: Secret
    cafile: Path | None = None  # extra trust anchor, for tests against a local server
    timeout: float = 30

    def __post_init__(self) -> None:
        if self.security not in ("starttls", "ssl"):
            raise ValueError("SMTP requires starttls or ssl")


def _now() -> datetime:
    return datetime.now(UTC)


class SmtpSender:
    def __init__(self, config: SmtpConfig, clock: Callable[[], datetime] = _now) -> None:
        self._config = config
        self._clock = clock
        self._receipts: dict[str, SendReceipt] = {}

    def send(self, msg: PreparedMessage) -> SendReceipt:
        if msg.message_id in self._receipts:  # a retry of a message this sender already sent
            return self._receipts[msg.message_id]
        config = self._config
        password = config.password.read()
        now = self._clock()
        data = to_mime(msg, now).as_bytes(policy=email.policy.SMTP)
        secrets = (
            password,
            base64.b64encode(password.encode()).decode(),
            base64.b64encode(f"\0{config.username}\0{password}".encode()).decode(),
        )
        context = ssl.create_default_context(cafile=config.cafile)
        try:
            if config.security == "ssl":
                smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                    config.host, config.port, timeout=config.timeout, context=context
                )
            else:
                smtp = smtplib.SMTP(config.host, config.port, timeout=config.timeout)
            with closing(smtp):
                if config.security == "starttls":
                    smtp.starttls(context=context)  # raises when the server does not offer it
                smtp.login(config.username, password)
                options = (
                    ["BODY=8BITMIME"] if not data.isascii() and smtp.has_extn("8bitmime") else []
                )
                code, reply = smtp.mail(msg.sender, options)
                if code != 250:
                    raise smtplib.SMTPSenderRefused(code, reply, msg.sender)
                code, reply = smtp.rcpt(msg.to)
                if code not in (250, 251):
                    raise smtplib.SMTPRecipientsRefused({msg.to: (code, reply)})
                code, reply = smtp.data(data)
                if code != 250:
                    raise smtplib.SMTPDataError(code, reply)
                # The server already accepted DATA. A failed QUIT cannot undo it.
                with suppress(OSError):
                    smtp.quit()
        except ssl.SSLCertVerificationError as error:
            raise TlsCheckFailed(
                f"TLS certificate of {config.host}:{config.port} failed verification: "
                f"{error.verify_message}; no credential was sent"
            ) from None
        except (smtplib.SMTPException, OSError) as error:
            raise MailError(
                f"SMTP send via {config.host}:{config.port} failed: "
                f"{redact(_describe(error), *secrets)}"
            ) from None
        receipt = SendReceipt(
            provider_id=redact(f"{code} {reply.decode('utf-8', 'replace')}", *secrets),
            thread_id=msg.thread.thread_id if msg.thread else msg.message_id,
            message_id=msg.message_id,
            accepted_at=now,
        )
        self._receipts[msg.message_id] = receipt
        return receipt


def _describe(error: Exception) -> str:
    if isinstance(error, smtplib.SMTPResponseException):
        reply = error.smtp_error
        text = reply.decode("utf-8", "replace") if isinstance(reply, bytes) else str(reply)
        return f"{type(error).__name__} {error.smtp_code} {text}"
    return f"{type(error).__name__} {error}"
