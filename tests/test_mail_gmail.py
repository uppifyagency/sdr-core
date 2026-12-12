"""GmailApiSender against a local HTTPS server that imitates the Gmail API and token endpoint."""

import base64
import email
import email.policy
import json
import logging
import threading
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from sdr_core.adapters.mail.base import (
    MailboxId,
    MailError,
    MessageId,
    PreparedMessage,
    Secret,
    ThreadRef,
    reply_subject,
)
from sdr_core.adapters.mail.gmail_api import GmailApiSender, GmailConfig

AGENT = MailboxId("agent@sender.example")
LEAD = "lead@buyer.example"
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
ENV = "SDR_TEST_GMAIL_CREDENTIALS"
TOKEN = "fake-gmail-token-XYZ"
REFRESH = "fake-refresh-token-XYZ"
CLIENT_SECRET = "fake-client-secret-XYZ"


@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: Any  # parsed JSON for the API, the parsed form for the token endpoint


@dataclass
class FakeGmail:
    base: str = ""
    requests: list[Request] = field(default_factory=list)
    valid_tokens: set[str] = field(default_factory=lambda: {TOKEN})
    issued: int = 0
    stored: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> threadId, Msg-ID
    rewrite_message_id: bool = False
    fail_status: int | None = None  # answer every API call with this, echoing the request
    metadata_status: int | None = None  # answer the metadata read with this, echoing too
    token_status: int | None = None  # answer the token endpoint with this, echoing too

    def api(self) -> list[Request]:
        return [r for r in self.requests if r.path.startswith("/gmail/")]

    def handle(self, method: str, path: str, headers: dict[str, str], raw: bytes):
        echo = {"error": {"authorization": headers.get("Authorization"), "body": raw.decode()}}
        if path == "/token":
            form = dict(urllib.parse.parse_qsl(raw.decode()))
            self.requests.append(Request(method, path, headers, form))
            if self.token_status:
                return self.token_status, echo
            if form.get("refresh_token") != REFRESH or form.get("client_secret") != CLIENT_SECRET:
                return 400, {"error": "invalid_grant"}
            self.issued += 1
            token = f"refreshed-token-{self.issued}"
            self.valid_tokens.add(token)
            return 200, {"access_token": token, "expires_in": 3599, "token_type": "Bearer"}
        body = json.loads(raw) if raw else None
        self.requests.append(Request(method, path, headers, body))
        if headers.get("Authorization", "").removeprefix("Bearer ") not in self.valid_tokens:
            return 401, {"error": {"code": 401, "message": "Invalid Credentials"}}
        if self.fail_status:
            return self.fail_status, echo
        if method == "POST" and path == "/gmail/v1/users/me/messages/send":
            n = len(self.stored) + 1
            sent = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
            message_id = sent["Message-ID"]
            if self.rewrite_message_id:
                message_id = f"<rewritten-{n}@mail.gmail.test>"
            thread = body.get("threadId") or f"thread-{n}"
            self.stored[f"id-{n}"] = (thread, message_id)
            return 200, {"id": f"id-{n}", "threadId": thread, "labelIds": ["SENT"]}
        if method == "GET" and path.startswith("/gmail/v1/users/me/messages/id-"):
            if self.metadata_status:
                return self.metadata_status, echo
            gid = urllib.parse.urlsplit(path).path.rsplit("/", 1)[1]
            thread, message_id = self.stored[gid]
            headers_out = [{"name": "Message-Id", "value": message_id}]
            return 200, {"id": gid, "threadId": thread, "payload": {"headers": headers_out}}
        return 404, {"error": "not found"}


@pytest.fixture
def gmail(tls_cert) -> Iterator[FakeGmail]:
    fake = FakeGmail()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, reply = fake.handle(self.command, self.path, dict(self.headers), raw)
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _serve

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = tls_cert.server_context().wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    fake.base = f"https://127.0.0.1:{server.server_port}"
    yield fake
    server.shutdown()
    server.server_close()
    thread.join()


def sender(gmail: FakeGmail, tls_cert, monkeypatch, credential: str) -> GmailApiSender:
    monkeypatch.setenv(ENV, credential)
    config = GmailConfig(
        credentials=Secret(env=ENV),
        api_base=gmail.base,
        token_uri=gmail.base + "/token",
        timeout=5,
        cafile=tls_cert.cert,
    )
    return GmailApiSender(config, clock=lambda: NOW)


def refresh_credential(access_token: str | None = None) -> str:
    data = {"client_id": "client.apps.example", "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH}  # fmt: skip
    if access_token:
        data["access_token"] = access_token
    return json.dumps(data)


def step(n: int, thread: ThreadRef | None = None) -> PreparedMessage:
    subject = "Offerta" if thread is None else reply_subject("Offerta")
    return PreparedMessage(
        AGENT, LEAD, subject, f"step {n}", MessageId(f"<step{n}@sender.example>"), thread
    )


def sent_mime(request: Request) -> EmailMessage:
    raw = base64.urlsafe_b64decode(request.body["raw"])
    return email.message_from_bytes(raw, policy=email.policy.default)


def send_requests(gmail: FakeGmail) -> list[Request]:
    return [r for r in gmail.api() if r.method == "POST"]


def test_three_steps_stay_in_one_gmail_thread(gmail, tls_cert, monkeypatch) -> None:
    mail = sender(gmail, tls_cert, monkeypatch, TOKEN)
    r1 = mail.send(step(1))
    t2 = ThreadRef.after(r1)
    r2 = mail.send(step(2, t2))
    r3 = mail.send(step(3, t2))

    posts = send_requests(gmail)
    assert "threadId" not in posts[0].body
    two, three = sent_mime(posts[1]), sent_mime(posts[2])
    assert two["In-Reply-To"] == r1.message_id == "<step1@sender.example>"
    assert two["References"].split() == [r1.message_id]
    assert two["Subject"] == "Re: Offerta"
    assert posts[1].body["threadId"] == r1.thread_id
    assert r2.thread_id == r1.thread_id
    assert three["In-Reply-To"] == r1.message_id
    assert three["References"].split() == [r1.message_id]
    assert posts[2].body["threadId"] == r1.thread_id
    assert r3.thread_id == r1.thread_id

    print("\nstep 2 request:", posts[1].method, posts[1].path)
    print("threadId:", posts[1].body["threadId"])
    for name in ("From", "To", "Subject", "Message-ID", "In-Reply-To", "References"):
        print(f"{name}: {two[name]}")


def test_next_step_references_the_message_id_gmail_stored(gmail, tls_cert, monkeypatch) -> None:
    gmail.rewrite_message_id = True
    mail = sender(gmail, tls_cert, monkeypatch, TOKEN)
    r1 = mail.send(step(1))
    assert r1.message_id == "<rewritten-1@mail.gmail.test>"
    mail.send(step(2, ThreadRef.after(r1)))
    two = sent_mime(send_requests(gmail)[1])
    assert two["In-Reply-To"] == "<rewritten-1@mail.gmail.test>"
    assert two["References"] == "<rewritten-1@mail.gmail.test>"


def test_without_metadata_access_the_sent_message_id_is_kept(
    gmail, tls_cert, monkeypatch, caplog
) -> None:
    gmail.metadata_status = 403
    mail = sender(gmail, tls_cert, monkeypatch, TOKEN)
    with caplog.at_level(logging.WARNING):
        receipt = mail.send(step(1))
    assert receipt.message_id == "<step1@sender.example>"
    assert "403" in caplog.text
    assert TOKEN not in caplog.text


def test_refresh_token_gets_an_access_token_and_refreshes_once_on_401(
    gmail, tls_cert, monkeypatch
) -> None:
    mail = sender(gmail, tls_cert, monkeypatch, refresh_credential())
    mail.send(step(1))
    assert gmail.requests[0].path == "/token"
    assert gmail.requests[0].body["grant_type"] == "refresh_token"
    assert gmail.api()[0].headers["Authorization"] == "Bearer refreshed-token-1"

    gmail.valid_tokens.discard("refreshed-token-1")  # the access token expires
    receipt = mail.send(step(2))
    tokens = [r for r in gmail.requests if r.path == "/token"]
    assert len(tokens) == 2
    assert receipt.provider_id == "id-2"
    assert send_requests(gmail)[-1].headers["Authorization"] == "Bearer refreshed-token-2"


def test_a_rejected_bare_token_is_not_retried(gmail, tls_cert, monkeypatch) -> None:
    mail = sender(gmail, tls_cert, monkeypatch, "some-expired-token")
    with pytest.raises(MailError, match="401"):
        mail.send(step(1))
    assert len(gmail.requests) == 1


def test_sending_the_same_message_again_returns_the_first_receipt(
    gmail, tls_cert, monkeypatch
) -> None:
    mail = sender(gmail, tls_cert, monkeypatch, TOKEN)
    assert mail.send(step(1)) == mail.send(step(1))
    assert len(send_requests(gmail)) == 1


@pytest.mark.parametrize(
    ("credential", "failure"), [("bare", "api"), ("refresh", "api"), ("refresh", "token")]
)
def test_no_credential_leaks_when_the_server_echoes_it(
    gmail, tls_cert, monkeypatch, caplog, capsys, credential, failure
) -> None:
    value = TOKEN if credential == "bare" else refresh_credential(access_token=None)
    gmail.valid_tokens.add("refreshed-token-1")
    if failure == "api":
        gmail.fail_status = 500
    else:
        gmail.token_status = 400
    mail = sender(gmail, tls_cert, monkeypatch, value)
    with caplog.at_level(logging.DEBUG), pytest.raises(MailError) as raised:
        mail.send(step(1))

    secrets = [TOKEN, REFRESH, CLIENT_SECRET, "refreshed-token-1"]
    echoed = json.dumps([r.headers for r in gmail.requests]) + json.dumps(
        [r.body for r in gmail.requests]
    )
    assert any(s in echoed for s in secrets)  # the server did see a credential to echo
    out, err = capsys.readouterr()
    for text in (str(raised.value), caplog.text, out, err):
        for secret in secrets:
            assert secret not in text
    assert "HTTP" in str(raised.value) and "authorization" not in str(raised.value)


@pytest.mark.parametrize(
    "value",
    ["not json but spaced", "{not json", "[1]", json.dumps({"client_id": "x"})],
)
def test_a_malformed_credential_is_a_clear_error(gmail, tls_cert, monkeypatch, value) -> None:
    mail = sender(gmail, tls_cert, monkeypatch, value)
    with pytest.raises(MailError, match="Gmail credential"):
        mail.send(step(1))
    assert gmail.requests == []


def test_access_token_from_file(gmail, tls_cert, tmp_path):
    token_file = tmp_path / "access-token"
    token_file.write_text(TOKEN + "\n")
    config = GmailConfig(Secret(file=token_file), api_base=gmail.base, cafile=tls_cert.cert)
    assert GmailApiSender(config).send(step(1)).provider_id == "id-1"
    assert send_requests(gmail)[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_no_credentials_over_plain_http(gmail, tls_cert, monkeypatch):
    gmail.base = gmail.base.replace("https:", "http:")
    with pytest.raises(MailError, match="HTTPS"):
        sender(gmail, tls_cert, monkeypatch, TOKEN).send(step(1))
    assert not gmail.requests


def test_redirect_does_not_repeat_send(gmail, tls_cert, monkeypatch):
    gmail.fail_status = 302
    with pytest.raises(MailError, match="redirect"):
        sender(gmail, tls_cert, monkeypatch, TOKEN).send(step(1))
    assert len(gmail.requests) == 1
