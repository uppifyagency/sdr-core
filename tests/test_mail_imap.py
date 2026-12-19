import re
import socket
import ssl
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

from sdr_core.adapters.mail import imap_readonly
from sdr_core.adapters.mail.base import (
    Cursor,
    MailboxId,
    MailError,
    Secret,
    TlsCheckFailed,
    UidValidityChanged,
)
from sdr_core.adapters.mail.imap_readonly import (
    ImapConfig,
    ImapReadOnlySource,
    ReadOnlyIMAP4,
    parse_message,
    quote_folder,
)

PASSWORD = "sekret-imap-pw-123"
MAILBOX = MailboxId("sales@company.example")
WRITE_VERBS = {"STORE", "APPEND", "EXPUNGE", "COPY", "MOVE", "SELECT", "CLOSE"}

PLAIN = (
    b"From: Ada Lovelace <Ada@Client.Example>\r\n"
    b"To: sales@company.example\r\n"
    b"Cc: Bob <BOB@partner.test>, carol@partner.test\r\n"
    b"Subject: Pricing question\r\n"
    b"Date: Tue, 01 Dec 2026 10:00:00 +0100\r\n"
    b"Message-ID: <q1@client.example>\r\n"
    b"\r\n"
    b"How much is the yearly plan?\r\n"
)
REPLY = (
    b"From: carol@partner.test\r\n"
    b"To: sales@company.example\r\n"
    b"Subject: Re: Intro\r\n"
    b"Date: 2 Dec 2026 09:30:00\r\n"
    b"Message-ID: <r2@partner.test>\r\n"
    b"In-Reply-To: <out1@company.example>\r\n"
    b"References: <root@company.example>\r\n <out1@company.example>\r\n"
    b"Auto-Submitted: auto-replied\r\n"
    b"Precedence: bulk\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b1"\r\n'
    b"\r\n"
    b"--b1\r\n"
    b"Content-Type: text/plain; charset=iso-8859-1\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n"
    b"\r\n"
    b"Caf=E9 next week?\r\n"
    b"--b1\r\n"
    b'Content-Type: text/plain; name="notes.txt"\r\n'
    b'Content-Disposition: attachment; filename="notes.txt"\r\n'
    b"\r\n"
    b"attachment text that is not body\r\n"
    b"--b1--\r\n"
)
HTML_ONLY = (
    b"From: news@vendor.invalid\r\n"
    b"To: sales@company.example\r\n"
    b"Subject: Newsletter\r\n"
    b"Message-ID: <n3@vendor.invalid>\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n"
    b"\r\n"
    b"<html><head><style>p{color:red}</style></head><body><p>Hello <b>there</b></p>"
    b"<p>Second &amp; last</p><script>alert(1)</script></body></html>\r\n"
)
LONG = (
    b"From: dave@client.example\r\nTo: sales@company.example\r\nSubject: Long\r\n"
    b"Message-ID: <l4@client.example>\r\n\r\n" + b"x" * 300 + b"\r\n"
)


@dataclass
class FakeImap:
    """An IMAP4rev1 server over TLS that serves one folder and records every command."""

    context: ssl.SSLContext
    messages: dict[int, bytes]
    uid_validity: int = 77
    gmail_thread: int | None = None
    commands: list[str] = field(default_factory=list)  # whole command lines, tag removed

    def __post_init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.05)
        self.port = self.listener.getsockname()[1]
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def verbs(self) -> list[str]:
        out = []
        for line in self.commands:
            words = line.split()
            out.append(" ".join(words[:2]) if words[0] == "UID" else words[0])
        return out

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)
        self.listener.close()

    def _serve(self) -> None:
        while not self.stopped.is_set():
            try:
                raw, _ = self.listener.accept()
            except TimeoutError:
                continue
            raw.settimeout(2)
            try:
                with self.context.wrap_socket(raw, server_side=True) as conn:
                    self._session(conn)
            except (OSError, ssl.SSLError):
                pass
            finally:
                raw.close()

    def _session(self, conn: ssl.SSLSocket) -> None:
        reader = conn.makefile("rb")
        conn.sendall(b"* OK fake IMAP4rev1 ready\r\n")
        while line := reader.readline():
            tag, _, rest = line.decode().rstrip("\r\n").partition(" ")
            self.commands.append(rest)
            words = rest.split()
            verb = words[0].upper() if words else ""
            reply = self._answer(verb, words[1:], rest)
            conn.sendall(reply.replace(b"TAG", tag.encode()))
            if verb == "LOGOUT":
                return

    def _answer(self, verb: str, args: list[str], line: str) -> bytes:
        if verb == "CAPABILITY":
            gmail = b"" if self.gmail_thread is None else b" X-GM-EXT-1"
            return b"* CAPABILITY IMAP4rev1 AUTH=PLAIN" + gmail + b"\r\nTAG OK done\r\n"
        if verb == "NOOP":
            return b"TAG OK done\r\n"
        if verb == "LOGIN":
            if line.endswith(f'"{PASSWORD}"'):
                return b"TAG OK logged in\r\n"
            return f"TAG NO [AUTHENTICATIONFAILED] bad credentials: {line}\r\n".encode()
        if verb == "EXAMINE":
            top = max(self.messages, default=0)
            return (
                f"* FLAGS (\\Seen \\Answered)\r\n* {len(self.messages)} EXISTS\r\n"
                f"* 0 RECENT\r\n* OK [UIDVALIDITY {self.uid_validity}] ok\r\n"
                f"* OK [UIDNEXT {top + 1}] ok\r\nTAG OK [READ-ONLY] EXAMINE done\r\n"
            ).encode()
        if verb == "LOGOUT":
            return b"* BYE bye\r\nTAG OK done\r\n"
        if verb == "UID" and args[:1] == ["SEARCH"]:
            low = int(re.fullmatch(r"(\d+):\*", args[-1]).group(1))
            uids = sorted(u for u in self.messages if u >= low)
            if not uids and self.messages:
                uids = [max(self.messages)]  # what real servers do for n:* past the end
            return f"* SEARCH {' '.join(map(str, uids))}\r\nTAG OK done\r\n".encode()
        if verb == "UID" and args[:1] == ["FETCH"] and "BODY.PEEK[]" in line:
            uid = int(args[1])
            if uid not in self.messages:
                return b"TAG OK done\r\n"
            limit = int(re.search(r"<0\.(\d+)>", line).group(1))
            full = self.messages[uid]
            part = full[:limit]
            seq = sorted(self.messages).index(uid) + 1
            gmail = f"X-GM-THRID {self.gmail_thread} " if "X-GM-THRID" in line else ""
            head = (
                f"* {seq} FETCH ({gmail}UID {uid} RFC822.SIZE {len(full)} BODY[]<0> {{{len(part)}}}"
            )
            return head.encode() + b"\r\n" + part + b")\r\nTAG OK done\r\n"
        return b"TAG BAD unsupported\r\n"


@pytest.fixture
def server(tls_cert) -> Iterator[FakeImap]:
    fake = FakeImap(tls_cert.server_context(), {3: PLAIN, 7: REPLY, 8: HTML_ONLY, 12: LONG})
    yield fake
    fake.close()


@pytest.fixture
def password(monkeypatch) -> Secret:
    monkeypatch.setenv("TEST_IMAP_PASSWORD", PASSWORD)
    return Secret(env="TEST_IMAP_PASSWORD")


def source(port: int, password: Secret, **overrides) -> ImapReadOnlySource:
    settings = dict(
        host="127.0.0.1",
        port=port,
        username=MAILBOX,
        password=password,
        timeout=2,
        max_body_chars=200,
    )
    return ImapReadOnlySource(ImapConfig(**(settings | overrides)))


@pytest.fixture
def imap(server, password, tls_cert) -> ImapReadOnlySource:
    return source(server.port, password, cafile=tls_cert.cert)


def assert_read_only(server: FakeImap) -> None:
    verbs = server.verbs()
    writes = [v for v in verbs if set(v.split()) & WRITE_VERBS]
    assert not writes, f"the client sent write commands: {writes}"
    assert "EXAMINE" in verbs
    fetches = [c for c in server.commands if c.startswith("UID FETCH")]
    assert fetches
    assert all("BODY.PEEK[]" in c for c in fetches)


def test_full_fetch_reads_every_message_without_writing(imap, server):
    batch = imap.fetch(MAILBOX, "INBOX", None, 50)

    assert [m.uid for m in batch.messages] == [3, 7, 8, 12]
    assert batch.next_cursor == Cursor(77, 12)
    assert not batch.has_more
    assert (batch.mailbox, batch.folder) == (MAILBOX, "INBOX")
    assert_read_only(server)
    assert server.verbs()[-1] == "LOGOUT"

    plain, reply, html, long = batch.messages
    assert plain.sender == ("ada@client.example",)
    assert plain.cc == ("bob@partner.test", "carol@partner.test")
    assert plain.date == datetime(2026, 12, 1, 10, tzinfo=timezone(timedelta(hours=1)))
    assert plain.message_id == "<q1@client.example>"
    assert plain.body.strip() == "How much is the yearly plan?"
    assert not plain.body_truncated and plain.auto_headers == {}

    assert reply.date is None  # no timezone
    assert reply.in_reply_to == "<out1@company.example>"
    assert reply.references == ("<root@company.example>", "<out1@company.example>")
    assert reply.body.strip() == "Café next week?"
    assert reply.auto_headers == {"Auto-Submitted": "auto-replied", "Precedence": "bulk"}

    assert html.body == "Hello there\n\nSecond & last"

    assert long.body == "x" * 200 and long.body_truncated


def test_gmail_states_the_thread_of_each_message(imap, server):
    assert imap.fetch(MAILBOX, "Sent", None, limit=1).messages[0].thread_id is None
    assert not any("X-GM-THRID" in line for line in server.commands)
    server.gmail_thread = 0x18C0000000000ABC
    (message,) = imap.fetch(MAILBOX, "Sent", None, limit=1).messages
    assert (message.uid, message.thread_id) == (3, "18c0000000000abc")


def test_paging_reads_each_message_once_and_repeats_for_the_same_cursor(imap, server):
    seen, cursor, pages = [], None, 0
    while True:
        batch = imap.fetch(MAILBOX, "INBOX", cursor, 2)
        assert imap.fetch(MAILBOX, "INBOX", cursor, 2) == batch
        seen += [m.uid for m in batch.messages]
        cursor, pages = batch.next_cursor, pages + 1
        if not batch.has_more:
            break
    assert seen == [3, 7, 8, 12]
    assert pages == 2
    assert_read_only(server)

    # n:* past the end: the server answers with UID 12, which must not be read again.
    empty = imap.fetch(MAILBOX, "INBOX", cursor, 2)
    assert empty.messages == () and empty.next_cursor == cursor and not empty.has_more
    assert "UID SEARCH UID 13:*" in server.commands


def test_changed_uidvalidity_raises_before_reading(imap, server):
    cursor = imap.fetch(MAILBOX, "INBOX", None, 2).next_cursor
    server.uid_validity = 78
    mark = len(server.commands)

    with pytest.raises(UidValidityChanged):
        imap.fetch(MAILBOX, "INBOX", cursor, 2)

    after = server.verbs()[mark:]
    assert "EXAMINE" in after
    assert "UID FETCH" not in after[after.index("EXAMINE") :]


@pytest.mark.filterwarnings("error:IMAP4.file:RuntimeWarning")
def test_intercepting_antivirus_is_named_and_no_login_is_sent(intercepting_cert, password):
    fake = FakeImap(intercepting_cert.server_context(), {3: PLAIN})
    try:
        imap = source(fake.port, password, cafile=intercepting_cert.cert)
        with pytest.raises(TlsCheckFailed) as caught:
            imap.fetch(MAILBOX, "INBOX", None, 5)
        assert "Avast" in str(caught.value)
        assert "exclude only the host 127.0.0.1" in str(caught.value)
        assert "LOGIN" not in fake.verbs()
    finally:
        fake.close()


@pytest.mark.filterwarnings("error:IMAP4.file:RuntimeWarning")
def test_unexpected_issuer_fails_before_login(imap, server, password, tls_cert):
    strict = source(server.port, password, cafile=tls_cert.cert, expected_issuers=("Other CA",))
    with pytest.raises(TlsCheckFailed, match="unexpected issuer"):
        strict.fetch(MAILBOX, "INBOX", None, 5)
    assert "LOGIN" not in server.verbs()

    matching = source(server.port, password, cafile=tls_cert.cert, expected_issuers=("Example",))
    assert len(matching.fetch(MAILBOX, "INBOX", None, 5).messages) == 4


@pytest.mark.filterwarnings("error")
def test_shutdown_error_preserves_issuer_failure(server, password, tls_cert, monkeypatch):
    shutdown = ReadOnlyIMAP4.shutdown
    closed = []

    def interrupted(connection):
        shutdown(connection)
        closed.append(connection.sock.fileno())
        raise OSError("peer disconnected")

    monkeypatch.setattr(ReadOnlyIMAP4, "shutdown", interrupted)
    strict = source(server.port, password, cafile=tls_cert.cert, expected_issuers=("Other CA",))
    with pytest.raises(TlsCheckFailed, match="unexpected issuer"):
        strict.fetch(MAILBOX, "INBOX", None, 5)
    assert closed == [-1]
    assert "LOGIN" not in server.verbs()


def test_untrusted_certificate_fails_before_login(server, password):
    with pytest.raises(TlsCheckFailed, match="failed verification"):
        source(server.port, password).fetch(MAILBOX, "INBOX", None, 5)
    assert "LOGIN" not in server.verbs()


def test_password_never_leaks(server, tls_cert, monkeypatch, caplog, capsys):
    monkeypatch.setenv("WRONG_IMAP_PASSWORD", PASSWORD + "-old")
    wrong = source(server.port, Secret(env="WRONG_IMAP_PASSWORD"), cafile=tls_cert.cert)
    caplog.set_level("DEBUG")

    with pytest.raises(MailError) as caught:
        wrong.fetch(MAILBOX, "INBOX", None, 5)

    assert any(PASSWORD in c for c in server.commands)  # the server did echo it back
    out = capsys.readouterr()
    for text in (str(caught.value), caplog.text, out.out, out.err):
        assert PASSWORD not in text
    assert "[redacted]" in str(caught.value)


def test_guard_refuses_writes_without_sending_them(server, tls_cert):
    context = ssl.create_default_context(cafile=tls_cert.cert)
    conn = ReadOnlyIMAP4("127.0.0.1", server.port, ssl_context=context, timeout=2)
    try:
        conn.login(MAILBOX, PASSWORD)
        conn.select('"INBOX"', readonly=True)  # SELECTED state, so imaplib itself lets STORE by
        refused = [
            lambda: conn.store("1", "+FLAGS", "\\Deleted"),
            lambda: conn.uid("STORE", "3", "+FLAGS", "(\\Seen)"),
            lambda: conn.uid("FETCH", "3", "(BODY[])"),  # not PEEK: would set \Seen
            lambda: conn.select("INBOX"),
            lambda: conn.expunge(),
            lambda: conn.copy("3", "Archive"),
            lambda: conn.append("INBOX", None, None, b"x"),
        ]
        for call in refused:
            with pytest.raises(MailError, match="refused"):
                call()
        conn.noop()
    finally:
        conn.logout()
    # Some imaplib versions refresh capabilities after authentication.
    assert server.verbs() in (
        ["CAPABILITY", "LOGIN", "EXAMINE", "NOOP", "LOGOUT"],
        ["CAPABILITY", "LOGIN", "CAPABILITY", "EXAMINE", "NOOP", "LOGOUT"],
    )


def test_bad_arguments_are_rejected(imap):
    with pytest.raises(ValueError):
        imap.fetch(MailboxId("other@company.example"), "INBOX", None, 5)
    for limit in (0, 501):
        with pytest.raises(ValueError):
            imap.fetch(MAILBOX, "INBOX", None, limit)
    with pytest.raises(ValueError, match="modified UTF-7"):
        quote_folder("Sent è")
    with pytest.raises(ValueError):
        quote_folder("INBOX\r\nA1 STORE 1 +FLAGS (\\Deleted)")
    assert quote_folder('a "b" \\c') == '"a \\"b\\" \\\\c"'


@pytest.mark.parametrize("charset", ["undefined", "idna", "no-such-charset"])
def test_a_body_in_an_unusable_charset_is_still_read(charset) -> None:
    raw = f"Content-Type: text/plain; charset={charset}\r\n\r\nStop".encode()
    message = parse_message(1, raw, len(raw), 1000)
    assert message.body == "Stop" and message.body_truncated


@pytest.mark.parametrize(
    "raw",
    [
        b"Content-Transfer-Encoding: base64\r\n\r\nU3RvcA==!",
        b"Content-Type: multipart/mixed; boundary=x\r\n\r\n--x\r\n\r\nStop",
        b"Subject: one\r\nSubject: two\r\n\r\nStop",
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\nStop=XX",
        b"Content-Type: multipart/report; report-type=delivery-status; boundary=x\r\n"
        b"\r\n--x\r\n\r\nStop\r\n--x--\r\n",
        b"Content-Transfer-Encoding: unknown\r\n\r\nStop",
    ],
)
def test_unverifiable_mime_is_incomplete(raw):
    assert parse_message(1, raw, len(raw), 100).body_truncated


@pytest.mark.parametrize(
    ("raw", "body"),
    [
        (b"Content-Type: text/plain; charset=utf-8\r\n\r\nStop\xff", "Stop\ufffd"),
        (b"Content-Type: message/rfc822\r\n\r\nFrom: a@example.test\r\n\r\nStop", ""),
        (b"Content-Type: text/html\r\n\r\n<script>Stop</script>", ""),
        (b"Content-Type: text/plain\r\n\r\n", ""),
    ],
)
def test_complete_mail_without_readable_text_is_not_truncated(raw, body):
    message = parse_message(1, raw, len(raw), 100)
    assert message.body == body and not message.body_truncated


def test_html_that_the_parser_rejects_is_incomplete_not_fatal(monkeypatch):
    # html.parser asserts on "<![ endif]-->" in some Python releases, such as 3.13.0.
    def rejects(self, data):
        raise AssertionError("expected name token")

    monkeypatch.setattr(imap_readonly._TextOfHtml, "feed", rejects)
    raw = b"Content-Type: text/html\r\n\r\n<p>Hello.</p><![ endif]--><p>Thanks</p>"
    message = parse_message(1, raw, len(raw), 100)
    assert message.body == "" and message.body_truncated


def test_size_mismatch_in_either_direction_is_incomplete():
    raw = b"Subject: request\r\n\r\nStop"
    for delta in (-1, 1):
        assert parse_message(1, raw, len(raw) + delta, 100).body_truncated


def test_missing_search_response_is_not_an_empty_folder(password):
    from unittest.mock import Mock

    conn = Mock()
    conn.select.return_value = ("OK", [])
    conn.response.return_value = ("UIDVALIDITY", [b"1"])
    conn.uid.return_value = ("OK", [None])
    with pytest.raises(MailError, match="missing UID SEARCH"):
        source(993, password)._read(conn, MAILBOX, "INBOX", '"INBOX"', Cursor(1, 2), 1)
