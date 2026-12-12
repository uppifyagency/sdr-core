from dataclasses import replace
from pathlib import Path

import pytest

from sdr_core.adapters.mail.base import PreparedMessage, Secret
from sdr_core.adapters.mail.fake import FakeMailbox
from sdr_core.adapters.mail.gmail_api import GmailConfig
from sdr_core.adapters.mail.imap_readonly import ImapConfig
from sdr_core.adapters.mail.smtp import SmtpConfig
from sdr_core.delivery.binding import MailBinding
from sdr_core.profile import load_profile

PROFILE = load_profile(Path("profiles/corvino-labs"))
SEND = PROFILE.mailboxes.send
READ = PROFILE.mailboxes.read_only[0]
OWNER = PROFILE.mailboxes.owner
REF = Secret(env="EXAMPLE_PASSWORD")
READERS = [ImapConfig(host="imap.example", username=m, password=REF) for m in (SEND, READ)]
SMTP = SmtpConfig("smtp.example", 465, "ssl", SEND, REF)


def test_fake_enforces_same_mailbox_scope():
    fake = FakeMailbox()
    mail = MailBinding(PROFILE, fake)
    msg = PreparedMessage(SEND, "buyer@example.test", "Hi", "Hello", "<a@example.test>")
    for sender in (READ, OWNER):
        with pytest.raises(ValueError, match="sender"):
            mail.send(replace(msg, sender=sender))
    fake.deliver(OWNER, "INBOX")
    with pytest.raises(ValueError, match="outside"):
        mail.fetch(OWNER, "INBOX", None, 1)
    assert not fake.sent
    assert mail.send(msg).message_id == msg.message_id
    assert mail.fetch(SEND, "Sent", None, 1).messages[0].body == msg.body
    reply = fake.deliver(READ, "INBOX", body="Stop")
    assert mail.fetch(READ, "INBOX", None, 1).messages == (reply,)


def test_offline_binding_does_not_resolve_credentials(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("credential resolved while binding")

    monkeypatch.setattr(Secret, "read", forbidden)
    gmail = GmailConfig(Secret(file=tmp_path / "absent"))
    for adapter in (SMTP, gmail):
        mail = MailBinding(PROFILE, adapter, READERS)
        assert mail.monitored == (SEND, READ)
        assert "EXAMPLE_PASSWORD" not in repr(mail)


@pytest.mark.parametrize(
    ("adapter", "readers"),
    [
        (replace(SMTP, username=READ), READERS),
        (GmailConfig(REF, user=OWNER), READERS),
        (replace(SMTP, password="literal"), READERS),
        (GmailConfig("literal"), READERS),
        (SMTP, [replace(READERS[0], password="literal"), READERS[1]]),
        (SMTP, READERS[:1]),
        (SMTP, [*READERS, READERS[0]]),
        (SMTP, [*READERS, replace(READERS[0], username=OWNER)]),
        (FakeMailbox(), READERS),
    ],
)
def test_misconfigured_mail_fails_closed(adapter, readers):
    with pytest.raises(ValueError):
        MailBinding(PROFILE, adapter, readers)


def test_gmail_binds_explicit_user(monkeypatch):
    constructed = []
    monkeypatch.setattr("sdr_core.delivery.binding.GmailApiSender", constructed.append)
    MailBinding(PROFILE, GmailConfig(REF), READERS)
    assert constructed == [GmailConfig(REF, user=SEND)]
