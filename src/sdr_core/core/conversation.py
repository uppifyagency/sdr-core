"""Read-only text of one customer message and of our last send to the person who wrote it."""

from sdr_core.core.codec import JsonObject, encode
from sdr_core.core.model import Direction
from sdr_core.core.store import Snapshot
from sdr_core.core.suppression import _mailbox


def read_message(snap: Snapshot, key: str) -> JsonObject:
    """Errors name IDs only: message text never enters them. Owner mail is readable too:
    an offer follow-up starts from the owner's offer, even from its Sent copy."""
    msg = snap.crm.messages.get(key)
    if not msg or (msg.direction != Direction.INBOUND and not msg.owner_mail):
        raise ValueError("no inbound message or owner mail has this ID")
    texts = _mail_texts(snap)
    return encode(
        dict(
            message=dict(
                id=msg.id,
                email=msg.sender,
                to=msg.to,
                cc=msg.cc,
                subject=msg.subject,
                at=msg.at,
                threadId=msg.thread_id,
                body=_required(f"message {msg.id}", texts.get(msg.id)),
            ),
            lastSent=_last_sent(snap, texts, msg.sender),
        )
    )


def _last_sent(snap: Snapshot, texts: dict[str, object], person: str) -> JsonObject | None:
    """The latest accepted send to this mailbox, on any thread. Never one to a colleague."""
    sends = []
    copies = set()
    for item in snap.crm.outbox.values():
        if receipt := item.receipt:
            copies.add(receipt.provider_id)
            # A resumed historical send has no text of its own, only its mailbox copy.
            body = item.body or texts.get(receipt.provider_id)
            sends.append((receipt.accepted_at, (item.to,), item, receipt.thread_id, body))
    # Sent mail that the outbox does not know, such as one a person wrote from the mailbox.
    for msg in snap.crm.messages.values():
        if msg.direction == Direction.OUTBOUND and msg.id not in copies:
            sends.append((msg.at, msg.to, msg, msg.thread_id, texts.get(msg.id)))
    sends = [send for send in sends if _mailbox(person) in map(_mailbox, send[1])]
    if not sends:
        return None
    at, to, item, thread_id, body = max(sends, key=lambda send: (send[0], send[2].id))
    return dict(
        id=item.id,
        to=to,
        subject=item.subject,
        at=at,
        threadId=thread_id,
        body=_required(f"last send {item.id}", body),
    )


def _mail_texts(snap: Snapshot) -> dict[str, object]:
    """Only the ledger keeps mail text. As in rebuild, the first accepted ingest wins."""
    texts: dict[str, object] = {}
    for entry in sorted(snap.ledger.values(), key=lambda entry: entry.revision):
        if entry.command.type == "ingest_message":
            payload = entry.command.payload
            texts.setdefault(payload["id"], payload.get("body"))
    return texts


def _required(name: str, body: object) -> str:
    if not isinstance(body, str) or not body.strip():
        raise ValueError(f"the CRM has no text for {name}: open it in the mailbox")
    return body
