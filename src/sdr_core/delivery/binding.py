"""Bind a trusted profile to local adapter settings. Never persist these settings."""

from collections.abc import Iterable
from dataclasses import replace

from sdr_core.adapters.mail.base import (
    MESSAGE_ID,
    Batch,
    Cursor,
    MailboxId,
    MailSender,
    MailSource,
    Message,
    MessageId,
    PreparedMessage,
    Secret,
    SendReceipt,
)
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.mail.gmail_api import GmailApiSender, GmailConfig
from sdr_core.adapters.mail.imap_readonly import ImapConfig, ImapReadOnlySource
from sdr_core.adapters.mail.smtp import SmtpConfig, SmtpSender
from sdr_core.core.model import EmailAddress
from sdr_core.core.suppression import _mailbox
from sdr_core.profile import Profile


class MailBinding:
    """One sender and one reader per monitored mailbox. Owner is a destination only."""

    def __init__(
        self,
        profile: Profile,
        outbound: GmailConfig | SmtpConfig | FakeMailbox,
        inbound: Iterable[ImapConfig] = (),
        *,
        authoritative_sent: bool = False,
    ) -> None:
        if authoritative_sent and not isinstance(outbound, GmailConfig):
            raise ValueError("authoritative Sent recovery requires Gmail")
        self.authoritative_sent = authoritative_sent
        boxes = profile.mailboxes
        self.sender = MailboxId(boxes.send)
        self.monitored = (self.sender, *(MailboxId(address) for address in boxes.read_only))
        # Our own addresses, without +tags: mail from them names no one outside to hold.
        self.ours = frozenset(
            _mailbox(EmailAddress(a)) for a in (boxes.owner, boxes.send, *boxes.read_only)
        )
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

    def recovered(self, msg: PreparedMessage, copy: Message) -> SendReceipt | None:
        """The receipt send() would have returned for this Sent copy of msg. None when the
        transport cannot tell the copy's conversation. The caller compares the contents."""
        thread: str | None
        if isinstance(self._transport, GmailApiSender):
            thread = copy.thread_id  # Gmail may store another Message-ID
        elif copy.message_id != msg.message_id:
            return None
        elif isinstance(self._transport, FakeMailbox):
            receipt = self._transport.receipt(msg.message_id)
            thread = receipt.thread_id if receipt else None
        else:
            thread = msg.thread.thread_id if msg.thread else msg.message_id
        if not thread or not copy.date or not MESSAGE_ID.fullmatch(copy.message_id):
            return None
        # Our own clock wrote the date of the copy, as it writes the time of a receipt.
        return SendReceipt(copy.message_id, thread, MessageId(copy.message_id), copy.date)

    def fetch(self, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int) -> Batch:
        if mailbox not in self._sources:
            raise ValueError("mailbox outside profile")
        return self._sources[mailbox].fetch(mailbox, folder, cursor, limit)
