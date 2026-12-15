import pytest
from test_delivery_cycle import ready, setup

from sdr_core.adapters.mail.base import MailError
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.send_policy import SendRejected
from sdr_core.core.sequence import Reserve
from sdr_core.delivery import demo


def direct_reserve(service, attempt="direct"):
    """Reserve through the store alone, the way an HTTP caller would."""
    snap = service.store.read()
    request = Reserve("first", attempt, snap.crm.outbox["first"].content_hash)
    return service.store.execute(
        snap.revision, Command(attempt, "reserve", demo.NOW, encode(request))
    )


def test_interrupted_scan_blocks_a_direct_reserve_inside_the_freshness_window(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    service.sync()
    assert service.store.read().crm.mailbox_synced_at == demo.NOW

    def offline(*args):
        raise MailError("connection lost")

    service.mail.fetch = offline
    with pytest.raises(MailError):
        service.sync()
    with pytest.raises(SendRejected, match="not synced"):
        direct_reserve(service)
    assert service.store.read().crm.outbox["first"].status == "ready"
