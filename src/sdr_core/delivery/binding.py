"""Bind a trusted profile to local adapter settings. Never persist these settings."""

from collections.abc import Iterable
from dataclasses import replace

from sdr_core.adapters.mail.base import (
    Batch,
    Cursor,
    MailboxId,
    MailSender,
    MailSource,
    PreparedMessage,
    Secret,
    SendReceipt,
)
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.mail.gmail_api import GmailApiSender, GmailConfig
from sdr_core.adapters.mail.imap_readonly import ImapConfig, ImapReadOnlySource
from sdr_core.adapters.mail.smtp import SmtpConfig, SmtpSender
from sdr_core.profile import Profile


class MailBinding:
    """One sender and one reader per monitored mailbox. Owner is a destination only."""

    def __init__(
        self,
        profile: Profile,
        outbound: GmailConfig | SmtpConfig | FakeMailbox,
        inbound: Iterable[ImapConfig] = (),
    ) -> None:
        boxes = profile.mailboxes
        self.sender = MailboxId(boxes.send)
        self.monitored = (self.sender, *(MailboxId(address) for address in boxes.read_only))
        self._sources: dict[MailboxId, MailSource] = {}
        self._transport: MailSender
        for reader in inbound:
            if reader.username in self._sources or reader.username not in self.monitored:
                raise ValueError("unexpected or duplicate IMAP mailbox")
            if not isinstance(reader.password, Secret):
                raise ValueError("IMAP requires an external secret reference")
            self._sources[reader.username] = ImapReadOnlySource(reader)
        if isinstance(outbound, FakeMailbox):
            if self._sources:
                raise ValueError("fake mail cannot use IMAP")
            for mailbox in self.monitored:
                outbound.ensure_folder(mailbox, "INBOX")
            outbound.ensure_folder(self.sender, "Sent")
            self._sources = dict.fromkeys(self.monitored, outbound)
            self._transport = outbound
        elif isinstance(outbound, GmailConfig):
            if outbound.user not in ("me", self.sender) or not isinstance(
                outbound.credentials, Secret
            ):
                raise ValueError("expected profile sender and an external Gmail credential")
            self._transport = GmailApiSender(replace(outbound, user=self.sender))
        elif isinstance(outbound, SmtpConfig):
            if outbound.username != self.sender or not isinstance(outbound.password, Secret):
                raise ValueError("expected profile sender and an external SMTP credential")
            self._transport = SmtpSender(outbound)
        else:
            raise ValueError("unknown mail adapter")
        if set(self.monitored) != self._sources.keys():
            raise ValueError("missing IMAP mailbox")

    def send(self, msg: PreparedMessage) -> SendReceipt:
        if msg.sender != self.sender:
            raise ValueError("sender outside profile")
        return self._transport.send(msg)

    def receipt(self, message_id: str) -> SendReceipt | None:
        # Plain IMAP has no authoritative provider thread or acceptance time.
        if isinstance(self._transport, FakeMailbox):
            return self._transport.receipt(message_id)
        return None

    def fetch(self, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int) -> Batch:
        if mailbox not in self._sources:
            raise ValueError("mailbox outside profile")
        return self._sources[mailbox].fetch(mailbox, folder, cursor, limit)
