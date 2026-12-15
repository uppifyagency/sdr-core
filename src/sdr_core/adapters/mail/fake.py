"""An in-memory mail provider for tests: a MailSender and a MailSource over the same folders.

A sent message lands in the "Sent" folder of its sender's mailbox; deliver() puts inbound
messages in any folder. fetch() follows the IMAP adapter's cursor rules, and
reset_uid_validity() renumbers a folder the way a server does when its UIDVALIDITY changes.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from .base import (
    Batch,
    Cursor,
    MailboxId,
    MailError,
    Message,
    PreparedMessage,
    SendReceipt,
    UidValidityChanged,
)

SENT = "Sent"


@dataclass
class _Folder:
    uid_validity: int = 1
    messages: list[Message] = field(default_factory=list)

    def append(self, message: Message) -> Message:
        message = replace(message, uid=self.messages[-1].uid + 1 if self.messages else 1)
        self.messages.append(message)
        return message


def _now() -> datetime:
    return datetime.now(UTC)


class FakeMailbox:
    def __init__(self, clock: Callable[[], datetime] = _now) -> None:
        self._clock = clock
        # Like a server that recreated its folders: a cursor saved against another mailbox
        # instance must fail instead of skipping messages.
        self._uid_validity = secrets.randbelow(2**31 - 1) + 1
        self._folders: dict[tuple[MailboxId, str], _Folder] = {}
        self._receipts: dict[str, SendReceipt] = {}
        self._sent: list[PreparedMessage] = []

    @property
    def sent(self) -> tuple[PreparedMessage, ...]:
        """Every message sent, once each, in order."""
        return tuple(self._sent)

    def send(self, msg: PreparedMessage) -> SendReceipt:
        """Sending the same message_id again returns the first receipt and sends nothing."""
        if msg.message_id in self._receipts:
            return self._receipts[msg.message_id]
        if msg.thread:
            thread_id = msg.thread.thread_id
        else:
            # A fresh process has no counter history. Derive the thread from its unique root.
            thread_id = "fake-thread-" + hashlib.sha256(msg.message_id.encode()).hexdigest()
        now = self._clock()
        self._sent.append(msg)
        receipt = SendReceipt(f"fake-{len(self._sent)}", thread_id, msg.message_id, now)
        self._receipts[msg.message_id] = receipt
        self.deliver(
            msg.sender,
            SENT,
            message_id=msg.message_id,
            in_reply_to=msg.thread.in_reply_to if msg.thread else "",
            references=msg.thread.references if msg.thread else (),
            sender=(msg.sender.lower(),),
            to=(msg.to.lower(),),
            subject=msg.subject,
            date=now,
            body=msg.body,
        )
        return receipt

    def receipt(self, message_id: str) -> SendReceipt | None:
        """Only send() records acceptance. A manually populated Sent folder is not proof."""
        return self._receipts.get(message_id)

    def deliver(
        self,
        mailbox: MailboxId,
        folder: str,
        *,
        message_id: str = "",
        in_reply_to: str = "",
        references: tuple[str, ...] = (),
        sender: tuple[str, ...] = (),
        to: tuple[str, ...] = (),
        cc: tuple[str, ...] = (),
        bcc: tuple[str, ...] = (),
        subject: str = "",
        date: datetime | None = None,
        body: str = "",
        auto_headers: Mapping[str, str] | None = None,
    ) -> Message:
        """Put a message in a folder, creating the folder. Returns it with its new UID."""
        message = Message(
            uid=0,
            message_id=message_id,
            in_reply_to=in_reply_to,
            references=references,
            sender=sender,
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            date=date,
            body=body,
            body_truncated=False,
            auto_headers=dict(auto_headers or {}),
        )
        self.ensure_folder(mailbox, folder)
        return self._folders[(mailbox, folder)].append(message)

    def ensure_folder(self, mailbox: MailboxId, folder: str) -> None:
        """Create an empty folder for a rehearsal without inventing a message."""
        self._folders.setdefault((mailbox, folder), _Folder(self._uid_validity))

    def reset_uid_validity(self, mailbox: MailboxId, folder: str) -> None:
        """A new UIDVALIDITY with the messages renumbered: old cursors no longer apply."""
        old = self._folder(mailbox, folder)
        new = _Folder(old.uid_validity + 1)
        for message in old.messages:
            new.append(message)
        self._folders[(mailbox, folder)] = new

    def fetch(self, mailbox: MailboxId, folder: str, cursor: Cursor | None, limit: int) -> Batch:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        state = self._folder(mailbox, folder)
        if cursor is not None and cursor.uid_validity != state.uid_validity:
            raise UidValidityChanged(
                f"{folder} in {mailbox} has UIDVALIDITY {state.uid_validity}, "
                f"the cursor has {cursor.uid_validity}"
            )
        after = cursor.after_uid if cursor else 0
        unread = [message for message in state.messages if message.uid > after]
        page = tuple(unread[:limit])
        return Batch(
            mailbox=mailbox,
            folder=folder,
            messages=page,
            next_cursor=Cursor(state.uid_validity, page[-1].uid if page else after),
            has_more=len(unread) > limit,
        )

    def _folder(self, mailbox: MailboxId, folder: str) -> _Folder:
        try:
            return self._folders[(mailbox, folder)]
        except KeyError:
            raise MailError(f"no folder {folder} in {mailbox}") from None
