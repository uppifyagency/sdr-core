from datetime import UTC, datetime
from pathlib import Path

import pytest

from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.core.commands import rebuild
from sdr_core.core.model import EmailAddress, SuppressionReason
from sdr_core.core.store import Store
from sdr_core.core.suppression import is_suppressed
from sdr_core.delivery.binding import MailBinding
from sdr_core.delivery.inbox import read_mail
from sdr_core.profile import load_profile

NOW = datetime(2026, 9, 8, 8, tzinfo=UTC)
PROFILE = load_profile(Path("profiles/corvino-labs"))


def test_read_only_inbox_stops_outreach_and_replays(tmp_path):
    store = Store(tmp_path)
    fake = FakeMailbox()
    mail = MailBinding(PROFILE, fake)
    assert read_mail(store, mail, NOW) == 0
    recipient = PROFILE.mailboxes.read_only[0]
    fake.deliver(
        recipient,
        "INBOX",
        message_id="<stop@buyer.test>",
        sender=("pat@buyer.test",),
        to=(recipient,),
        body="Unsubscribe",
        date=NOW,
    )
    assert read_mail(store, mail, NOW) == 1
    assert read_mail(store, mail, NOW) == 0
    snapshot = store.read()
    assert snapshot.crm == rebuild(snapshot.ledger.values())
    assert (
        is_suppressed(snapshot.crm, EmailAddress("pat+web@buyer.test")) == SuppressionReason.OPT_OUT
    )
    fake.deliver(recipient, "INBOX", body="Stop")
    with pytest.raises(ValueError, match="incomplete"):
        read_mail(store, mail, NOW)
    assert store.read() == snapshot
