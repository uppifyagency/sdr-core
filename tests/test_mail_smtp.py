"""SmtpSender against a local SMTP server written on plain sockets, over STARTTLS and SSL."""

import base64
import email
import email.policy
import logging
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from email.message import EmailMessage

import pytest

from sdr_core.adapters.mail.base import (
    MailboxId,
    MailError,
    MessageId,
    PreparedMessage,
    Secret,
    ThreadRef,
    TlsCheckFailed,
    reply_subject,
)
from sdr_core.adapters.mail.smtp import SmtpConfig, SmtpSender

AGENT = MailboxId("agent@sender.example")
LEAD = "lead@buyer.example"
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
ENV = "SDR_TEST_SMTP_PASSWORD"
PASSWORD = "fake-smtp-password-XYZ"


class FakeSmtp:
    """One connection at a time. log records each command line and "TLS" when TLS starts."""

    def __init__(self, security: str, context: ssl.SSLContext, accept_auth: bool = True):
        self.security, self.context, self.accept_auth = security, context, accept_auth
        self.log: list[str] = []
        self.messages: list[bytes] = []
        self.reject_data = False
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.05)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.thread.join()
        self.listener.close()

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            conn.settimeout(5)
            try:
                with ExitStack() as session:
                    self._session(conn, session)
            except (OSError, ssl.SSLError):
                self.log.append("DROPPED")
            finally:
                conn.close()

    def _session(self, conn: socket.socket, session: ExitStack) -> None:
        tls = False
        if self.security == "ssl":
            conn = session.enter_context(self.context.wrap_socket(conn, server_side=True))
            tls = True
            self.log.append("TLS")
        reader = session.enter_context(conn.makefile("rb"))

        def reply(line: str) -> None:
            conn.sendall(line.encode() + b"\r\n")

        def auth_result(user: str, password: str) -> None:
            if self.accept_auth and password == PASSWORD:
                reply("235 2.7.0 Authentication successful")
            else:
                reply(f"535 5.7.8 rejected {user} {password}")  # a careless server echoes

        reply("220 smtp.sender.example ESMTP fake")
        while line := reader.readline():
            command = line.decode().rstrip("\r\n")
            self.log.append(command)
            verb, _, arg = command.partition(" ")
            verb = verb.upper()
            if verb == "EHLO":
                extensions = ["AUTH PLAIN LOGIN", "8BITMIME"]
                if self.security == "starttls" and not tls:
                    extensions.append("STARTTLS")
                for ext in ["smtp.sender.example", *extensions[:-1]]:
                    reply(f"250-{ext}")
                reply(f"250 {extensions[-1]}")
            elif verb == "STARTTLS":
                reply("220 2.0.0 Ready to start TLS")
                conn = session.enter_context(self.context.wrap_socket(conn, server_side=True))
                reader = session.enter_context(conn.makefile("rb"))
                tls = True
                self.log.append("TLS")
            elif verb == "AUTH" and arg.upper().startswith("PLAIN"):
                _, user, password = base64.b64decode(arg.split()[1]).decode().split("\0")
                auth_result(user, password)
            elif verb == "AUTH" and arg.upper().startswith("LOGIN"):
                user = base64.b64decode(arg.split()[1]).decode()
                reply("334 " + base64.b64encode(b"Password:").decode())
                password = base64.b64decode(reader.readline().strip()).decode()
                auth_result(user, password)
            elif verb in ("MAIL", "RCPT", "RSET", "NOOP"):
                reply("250 2.1.0 Ok")
            elif verb == "DATA":
                reply("354 End data with <CR><LF>.<CR><LF>")
                lines = []
                while (data_line := reader.readline()) != b".\r\n":
                    lines.append(data_line[1:] if data_line.startswith(b"..") else data_line)
                if self.reject_data:
                    reply("550 rejected")
                    continue
                self.messages.append(b"".join(lines))
                reply(f"250 2.0.0 Ok: queued as FAKE{len(self.messages)}")
            elif verb == "QUIT":
                reply("221 2.0.0 Bye")
                return
            else:
                reply("502 5.5.2 Command not recognized")


@pytest.fixture(params=["starttls", "ssl"])
def security(request) -> str:
    return request.param


@pytest.fixture
def server(security, tls_cert) -> Iterator[FakeSmtp]:
    fake = FakeSmtp(security, tls_cert.server_context())
    yield fake
    fake.close()


def sender(server: FakeSmtp, monkeypatch, cafile) -> SmtpSender:
    monkeypatch.setenv(ENV, PASSWORD)
    config = SmtpConfig(
        host="127.0.0.1",
        port=server.port,
        security=server.security,  # type: ignore[arg-type]
        username="agent@sender.example",
        password=Secret(env=ENV),
        cafile=cafile,
        timeout=5,
    )
    return SmtpSender(config, clock=lambda: NOW)


def step(n: int, thread: ThreadRef | None = None) -> PreparedMessage:
    subject = "Offerta" if thread is None else reply_subject("Offerta")
    return PreparedMessage(
        AGENT, LEAD, subject, f"step {n}", MessageId(f"<step{n}@sender.example>"), thread
    )


def parsed(data: bytes) -> EmailMessage:
    return email.message_from_bytes(data, policy=email.policy.default)


def test_step_two_replies_in_the_thread_of_step_one(server, tls_cert, monkeypatch) -> None:
    mail = sender(server, monkeypatch, tls_cert.cert)
    r1 = mail.send(step(1))
    r2 = mail.send(step(2, ThreadRef.after(r1)))

    r3 = mail.send(step(3, ThreadRef.after(r1)))
    three = parsed(server.messages[2])
    assert three["In-Reply-To"] == three["References"] == r1.message_id
    assert r3.thread_id == r1.thread_id
    assert r1.thread_id == r1.message_id == "<step1@sender.example>"
    assert r2.thread_id == r1.thread_id
    assert r1.provider_id == "250 2.0.0 Ok: queued as FAKE1"
    two = parsed(server.messages[1])
    assert two["In-Reply-To"] == r1.message_id
    assert two["References"].split() == [r1.message_id]
    assert two["Subject"] == "Re: Offerta"
    assert two["Message-ID"] == r2.message_id == "<step2@sender.example>"


def test_auth_happens_only_after_tls(server, tls_cert, monkeypatch) -> None:
    sender(server, monkeypatch, tls_cert.cert).send(step(1))
    auth = next(i for i, line in enumerate(server.log) if line.upper().startswith("AUTH"))
    assert server.log.index("TLS") < auth


def test_an_untrusted_certificate_stops_before_any_credential(server, monkeypatch) -> None:
    with pytest.raises(TlsCheckFailed):
        sender(server, monkeypatch, cafile=None).send(step(1))
    assert not any(line.upper().startswith("AUTH") for line in server.log)


def test_sending_the_same_message_again_returns_the_first_receipt(
    server, tls_cert, monkeypatch
) -> None:
    mail = sender(server, monkeypatch, tls_cert.cert)
    assert mail.send(step(1)) == mail.send(step(1))
    assert len(server.messages) == 1


def test_the_password_never_leaks_when_auth_is_rejected(
    server, tls_cert, monkeypatch, caplog, capsys
) -> None:
    server.accept_auth = False
    with caplog.at_level(logging.DEBUG), pytest.raises(MailError) as raised:
        sender(server, monkeypatch, tls_cert.cert).send(step(1))
    assert any(line.startswith("AUTH") for line in server.log)  # the server saw it
    encoded = base64.b64encode(PASSWORD.encode()).decode()
    out, err = capsys.readouterr()
    for text in (str(raised.value), caplog.text, out, err):
        assert PASSWORD not in text
        assert encoded not in text
    assert "535" in str(raised.value) and "[redacted]" in str(raised.value)
    assert server.messages == []


def test_rejected_data_does_not_create_a_receipt(server, tls_cert, monkeypatch):
    mail = sender(server, monkeypatch, tls_cert.cert)
    server.reject_data = True
    with pytest.raises(MailError, match="550"):
        mail.send(step(1))
    server.reject_data = False
    assert mail.send(step(1)).provider_id.startswith("250 ")
    assert len(server.messages) == 1


def test_unknown_security_mode_is_rejected_before_login():
    with pytest.raises(ValueError, match="starttls"):
        SmtpConfig("smtp.example", 587, "typo", AGENT, Secret(env=ENV))
