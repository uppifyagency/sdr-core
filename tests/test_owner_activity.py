from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest

from sdr_core.core.model import (
    Contact,
    CrmState,
    Direction,
    EmailAddress,
    Message,
    MessageId,
    Prospect,
    ProspectId,
)
from sdr_core.core.owner import owner_holds, owner_index
from sdr_core.profile.schema import Mailboxes

NOW = datetime(2030, 3, 5, tzinfo=UTC)
OWNER = EmailAddress("owner@studio.test")
AGENT = EmailAddress("agent@studio.test")
INBOX = EmailAddress("inbox@studio.test")
MAIL = Mailboxes(AGENT, (INBOX,), OWNER)
BUYER = EmailAddress("buyer@forge.test")
OTHER = EmailAddress("other@forge.test")
STRANGER = EmailAddress("visitor@unrelated.test")
P = Prospect(
    ProspectId("forge"), "Forge", (Contact(BUYER),), NOW, website="https://www.forge.test/"
)
Q = Prospect(ProspectId("other"), "Other", (Contact(OTHER),), NOW)
SENT = Message(MessageId("sent"), Direction.OUTBOUND, OWNER, (BUYER,), "", NOW)
REPLY = Message(
    MessageId("reply"), Direction.INBOUND, BUYER, (AGENT,), "", NOW + timedelta(hours=1)
)


def queue(*messages, humans=(REPLY.id,), prospects=(P, Q)):
    crm = CrmState({p.id: p for p in prospects}, {m.id: m for m in messages})
    index = owner_index(crm, MAIL, humans)
    return [c.email for p in prospects for c in p.contacts if not owner_holds(index, p.id, c.email)]


def test_queue_resumes_only_for_later_human_reply():
    assert queue() == [BUYER, OTHER]
    assert queue(SENT) == [OTHER]
    assert queue(SENT, REPLY, humans=()) == [OTHER]
    assert queue(SENT, REPLY) == [BUYER, OTHER]
    assert queue(SENT, replace(REPLY, to=(OWNER,), cc=(INBOX,))) == [BUYER, OTHER]


@pytest.mark.parametrize(
    "reply",
    [
        replace(REPLY, at=NOW),
        replace(REPLY, at=NOW - timedelta(seconds=1)),
        replace(REPLY, at=REPLY.at.replace(tzinfo=None)),
        replace(REPLY, sender=STRANGER, prospect_ids=(P.id,)),
        replace(REPLY, to=(OWNER,)),
        replace(REPLY, to=(STRANGER,)),
        replace(REPLY, sender=AGENT),
        replace(REPLY, direction=Direction.OUTBOUND),
    ],
)
def test_ineligible_release(reply):
    assert queue(SENT, reply) == [OTHER]


def test_owner_only_exchange_renews_hold_in_any_arrival_order():
    private = replace(REPLY, id=MessageId("private"), to=(OWNER,), at=NOW + timedelta(hours=2))
    for messages in permutations((SENT, REPLY, private)):
        assert queue(*messages, humans=(REPLY.id, private.id)) == [OTHER]


def test_owner_on_cc_and_another_contact_at_company():
    sent = replace(SENT, direction=Direction.INBOUND, to=(), cc=(OTHER,))
    assert queue(sent) == []
    assert queue(sent, REPLY) == [BUYER]
    assert queue(replace(sent, cc=(EmailAddress("new@sub.forge.test"),))) == [OTHER]
    assert queue(replace(sent, cc=(EmailAddress("new@notforge.test"),))) == [BUYER, OTHER]


def test_unrelated_mail_is_not_indexed_and_provider_is_not_a_company():
    unrelated = replace(SENT, to=(STRANGER,))
    assert owner_index(CrmState({P.id: P}, {SENT.id: unrelated}), MAIL, ()).contacts == {}
    assert queue(SENT, prospects=(replace(P, website=None), Q)) == [OTHER]
    assert queue(replace(SENT, to=(OTHER,)), prospects=(replace(P, website=None), Q)) == [BUYER]


def test_owner_timestamp_without_timezone_fails_closed():
    assert queue(replace(SENT, at=NOW.replace(tzinfo=None)), REPLY) == [OTHER]


def test_new_owner_contact_pauses_all_contacts_again():
    company = replace(P, contacts=(Contact(BUYER), Contact(OTHER)), website=None)
    follow_up = replace(SENT, id=MessageId("again"), to=(OTHER,), at=NOW + timedelta(hours=2))
    assert queue(SENT, REPLY, prospects=(company,)) == [BUYER, OTHER]
    for messages in permutations((SENT, REPLY, follow_up)):
        assert queue(*messages, prospects=(company,)) == []


def test_address_and_prospect_identifiers_are_separate():
    unrelated = replace(Q, id=ProspectId(BUYER))
    assert queue(SENT, prospects=(P, unrelated)) == [OTHER]


def test_generic_mailbox_can_use_company_site_but_never_a_shared_platform():
    prospect = replace(P, contacts=(Contact(EmailAddress("shop@box.test")),))
    crm = CrmState({P.id: prospect}, {SENT.id: SENT})
    providers = frozenset({"box.test"})
    index = owner_index(crm, MAIL, (), mailbox_providers=providers)
    assert owner_holds(index, P.id, prospect.contacts[0].email)
    shared = owner_index(
        crm, MAIL, (), mailbox_providers=providers, shared_hosts=frozenset({"forge.test"})
    )
    assert not owner_holds(shared, P.id, prospect.contacts[0].email)


def test_internal_owner_note_does_not_count_as_contact_with_the_prospect():
    note = replace(SENT, to=(AGENT,), prospect_ids=(P.id,))
    assert queue(note) == [BUYER, OTHER]
    assert queue(replace(note, cc=(STRANGER,))) == [OTHER]
