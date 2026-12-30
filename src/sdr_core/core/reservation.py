"""Whether anything touched a prospect between a reservation and now.

An outcome recorded late equals one recorded at once only if nothing else happened in between.
The ledger already holds the state at the reservation, so nothing extra is stored.
"""

import dataclasses

from sdr_core.core import owner
from sdr_core.core.commands import Ledger, LedgerEntry, rebuild
from sdr_core.core.inbound import BOUNCE_SENDER, SET_ASIDE, UNVERIFIED
from sdr_core.core.model import (
    Category,
    CrmState,
    Direction,
    EmailAddress,
    Message,
    MessageId,
    Outreach,
    OutreachStatus,
    Referral,
    Reply,
    ThreadId,
)
from sdr_core.core.suppression import _mailbox, prospects_of


def undisturbed(
    crm: CrmState,
    ledger: Ledger,
    outreach: Outreach,
    copy: MessageId,
    thread: ThreadId,
    confirmed: bool = False,
) -> bool:
    """`copy` is the stored Sent copy of the open attempt and `thread` its conversation.
    Any doubt answers no. A person who `confirmed` the send skips only what came after it."""
    sent = crm.messages.get(copy)
    if (
        outreach.prospect_id not in crm.prospects
        or sent is None
        or sent.direction is not Direction.OUTBOUND
        or sent.prospect_ids != (outreach.prospect_id,)
    ):
        return False
    # An interrupted scan may have stored the copy before another prospect claimed the address.
    if isinstance(outreach.purpose, Referral) and prospects_of(crm, outreach.to) != {
        outreach.prospect_id
    }:
        return False
    attempt = outreach.attempts[-1]
    reserved = min(
        (
            entry
            for entry in ledger.values()
            if entry.command.type == "reserve"
            and entry.command.payload.get("outreachId") == outreach.id
            and entry.command.payload.get("attemptId") == attempt.id
        ),
        key=lambda entry: entry.revision,
        default=None,
    )
    if reserved is None:
        return False
    if confirmed:
        return True
    # Copies of our own confirmed sends can reach the Sent folder late. They are not news.
    ours = {o.receipt.provider_id for o in crm.outbox.values() if o.receipt} | {copy}
    ours |= {k for k, m in crm.messages.items() if _not_an_answer(crm, m)}
    now = _surroundings(crm, outreach, ours, thread)
    for entry in ledger.values():
        # New mail is the common case. It answers without the cost of a replay.
        key = entry.command.payload.get("id")
        if (
            entry.revision > reserved.revision
            and entry.command.type == "ingest_message"
            and key not in ours
            and (key in now[0] or _answers(entry, copy))
        ):
            return False
    try:
        before = rebuild(e for e in ledger.values() if e.revision <= reserved.revision)
    except ValueError:
        return False  # a ledger this version cannot replay proves nothing
    opened = dataclasses.replace(
        outreach,
        status=OutreachStatus.SENDING,
        attempts=(
            *outreach.attempts[:-1],
            dataclasses.replace(attempt, outcome=None, outcome_at=None),
        ),
    )
    return (
        outreach.prospect_id in before.prospects
        and before.outbox.get(outreach.id) == opened
        and _surroundings(before, outreach, ours, thread) == now
    )


def _not_an_answer(crm: CrmState, message: Message) -> bool:
    """An automatic reply, or unrelated mail someone read in full and dismissed."""
    item = crm.classifications.get(message.id)
    return (
        message.direction is Direction.INBOUND
        and item is not None
        and (
            item.category is Category.AUTO_REPLY
            or (
                item.category in (Category.ADMIN, Category.NON_COMMERCIAL, Category.NEEDS_REVIEW)
                and message.id in crm.reviewed
                and item.evidence not in (SET_ASIDE, UNVERIFIED)
            )
        )
    )


def _answers(entry: LedgerEntry, copy: MessageId) -> bool:
    """Mail read before the Sent copy has no link to it in the CRM, only in its command."""
    payload = entry.command.payload
    references = payload.get("references")
    return payload.get("inReplyTo") == copy or (isinstance(references, list) and copy in references)


def _surroundings(crm: CrmState, outreach: Outreach, ours: set[str], thread: ThreadId):
    """Every record that can change what the outcome means for this prospect. Messages first."""
    pid = outreach.prospect_id
    prospect = crm.prospects[pid]
    contacts = {outreach.to, *(contact.email for contact in prospect.contacts)}
    mailboxes = {_mailbox(address) for address in contacts}
    shared = set(crm.policy.shared_domains) if crm.policy else set()
    names = {
        name
        for name in (owner._site_host(prospect), *(a.rsplit("@", 1)[1] for a in contacts))
        if name and shared.isdisjoint(owner._hosts("@" + name))
    }

    def near(address: EmailAddress) -> bool:
        """A contact, or anyone at the prospect's company."""
        domain = address.rsplit("@", 1)[1]
        return _mailbox(address) in mailboxes or any(
            name in owner._hosts(address) or domain in owner._hosts("@" + name) for name in names
        )

    def concerns(message: Message) -> bool:
        classification = crm.classifications.get(message.id)
        return (
            pid in message.prospect_ids
            or message.thread_id in {outreach.thread_id, thread} - {None}
            or any(map(near, (message.sender, *message.to, *message.cc)))
            # A bounce that names no recipient may be about this very send.
            or (
                not message.prospect_ids
                and classification is not None
                and classification.category is Category.NEEDS_REVIEW
                and BOUNCE_SENDER.search(message.sender) is not None
            )
        )

    return (
        {
            k: (message, crm.classifications.get(k), k in crm.reviewed)
            for k, message in crm.messages.items()
            if k not in ours and concerns(message)
        },
        prospect,
        crm.deals.get(pid),
        crm.parked.get(pid),
        {e.id: e.assignments[pid] for e in crm.experiments if pid in e.assignments},
        {k: m for k, m in crm.suppressions.items() if near(k)},
        {
            k: task
            for k, task in crm.erasure_tasks.items()
            if pid in task.prospect_ids or near(task.address)
        },
        {
            k: other
            for k, other in crm.outbox.items()
            if k != outreach.id and (other.prospect_id == pid or near(other.to))
        },
        # An accepted reply moves its deal by the profile's calendar.
        crm.operations if isinstance(outreach.purpose, Reply) else None,
    )
