import http.client
import json
import socket
import threading

import pytest
from samples import research
from test_sequence import CHOICES, LABELS, RULES

from sdr_core.cli import main
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.store import Store
from sdr_core.http import make_server


@pytest.fixture
def server(tmp_path):
    store = Store(tmp_path)
    httpd = make_server(store, 0)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield store, httpd.server_port
    httpd.shutdown()
    httpd.server_close()


def command(command_id="c1", email="a@acme.example"):
    return {
        "commandId": command_id,
        "type": "add_prospect",
        "at": "2026-12-12T10:00:00+00:00",
        "payload": {"name": "Acme", "contacts": [{"email": email}]},
    }


def request(port, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = None if body is None else json.dumps(body).encode()
    sent = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
    sent |= headers or {}
    connection.request(method, path, data, {k: v for k, v in sent.items() if v is not None})
    response = connection.getresponse()
    payload = json.loads(response.read())
    connection.close()
    return response.status, payload, response


def post(port, revision=0, cmd=None, **headers):
    body = {"revision": revision, "command": cmd or command()}
    return request(port, "POST", "/api/commands", body, headers)


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": None},
        {"Origin": "http://evil.test"},
        {"Origin": "http://localhost:1"},
        {"Host": "evil.test"},
    ],
    ids=["no-origin", "foreign-origin", "other-port-origin", "foreign-host"],
)
def test_post_from_outside_is_refused_and_changes_nothing(server, headers):
    store, port = server
    status, payload, _ = post(port, **headers)
    assert status == 403
    assert "error" in payload
    assert store.read().revision == 0


def test_a_busy_port_is_one_line_and_not_a_traceback(server, tmp_path, capsys):
    _, port = server
    with pytest.raises(SystemExit) as stop:
        main(["serve", "--data-dir", str(tmp_path / "second"), "--port", str(port)])
    assert stop.value.code == 1
    assert capsys.readouterr().err.startswith("sdr serve: ")


def test_get_with_foreign_host_is_refused(server):
    _, port = server
    status, _, _ = request(port, "GET", "/api/state", headers={"Host": "evil.test"})
    assert status == 403


def test_command_then_state(server):
    _, port = server
    status, payload, response = post(port)
    assert status == 200
    assert payload == {
        "revision": 1,
        "result": {"prospectId": payload["result"]["prospectId"], "stage": "to_contact"},
        "replayed": False,
    }
    assert response.getheader("Cache-Control") == "no-store"
    assert response.getheader("X-Content-Type-Options") == "nosniff"
    assert response.getheader("Referrer-Policy") == "no-referrer"

    status, state, _ = request(port, "GET", "/api/state")
    assert status == 200
    assert set(state) == {"revision", "updatedAt", "crm"}
    assert state["revision"] == 1
    assert list(state["crm"]["prospects"]) == [payload["result"]["prospectId"]]


def test_retry_is_replayed(server):
    _, port = server
    first = post(port)[1]
    status, payload, _ = post(port, revision=0)
    assert status == 200
    assert payload == {"revision": 1, "result": first["result"], "replayed": True}


def test_stale_revision_is_a_conflict(server):
    store, port = server
    post(port)
    status, payload, _ = post(port, revision=0, cmd=command("c2", "b@beta.example"))
    assert status == 409
    assert "stale" in payload["error"]
    assert store.read().revision == 1


def test_reused_command_id_is_rejected(server):
    store, port = server
    post(port)
    status, _, _ = post(port, revision=1, cmd=command("c1", "b@beta.example"))
    assert status == 400
    assert store.read().revision == 1


def test_invalid_command_is_rejected(server):
    _, port = server
    status, payload, _ = post(port, cmd=command(email="not-an-email"))
    assert status == 400
    assert "$.payload.contacts[0].email" in payload["error"]


def test_wrong_content_type(server):
    store, port = server
    status, _, _ = post(port, **{"Content-Type": "text/plain"})
    assert status == 415
    assert store.read().revision == 0


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/missing"), ("GET", "/api/state/"), ("POST", "/x")]
)
def test_unknown_path(server, method, path):
    _, port = server
    status, _, _ = request(port, method, path, {} if method == "POST" else None)
    assert status == 404


def test_oversize_body(server):
    _, port = server
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.putrequest("POST", "/api/commands")
    connection.putheader("Origin", f"http://127.0.0.1:{port}")
    connection.putheader("Content-Type", "application/json")
    connection.putheader("Content-Length", "1000001")
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 413
    connection.close()


def post_raw(port, data):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
    connection.request("POST", "/api/commands", data, headers)
    response = connection.getresponse()
    payload = json.loads(response.read())
    connection.close()
    return response.status, payload


@pytest.mark.parametrize(
    "data",
    [
        b"[" * 200_000 + b"]" * 200_000,
        b'{"revision": 0, "command": {"\\ud800": 1}}',
    ],
    ids=["deep-nesting", "lone-surrogate-key"],
)
def test_hostile_body_gets_a_400_not_a_dropped_connection(server, data):
    store, port = server
    status, payload = post_raw(port, data)
    assert status == 400
    assert payload["error"]
    assert store.read().revision == 0


def test_send_rejection_carries_retry_at(server):
    store, port = server
    at = "2027-02-01T08:00:00+01:00"

    def event(key, kind, payload):
        return {"commandId": key, "type": kind, "at": at, "payload": payload}

    store.execute(0, Command.parse(event("config", "configure_operations", encode(RULES))))
    add = event(
        "add",
        "add_prospect",
        {
            "name": "Acme",
            "segment": "restaurants",
            "country": "IT",
            "contacts": [{"email": "a@acme.example"}],
        },
    )
    status, body, _ = post(port, 1, add)
    assert status == 200
    pid = body["result"]["prospectId"]
    dossier = event(
        "research",
        "record_dossier",
        dict(prospectId=pid, research=encode(research()), choices=CHOICES),
    )
    assert post(port, 2, dossier)[0] == 200
    prepare = {
        "outreachId": "O-1",
        "prospectId": pid,
        "to": "a@acme.example",
        "step": 1,
        "subject": "Dining room",
        "body": "Hello there.",
        "labels": LABELS,
    }
    status, body, _ = post(port, 3, event("prepare", "prepare_step", prepare))
    assert status == 200
    reserve = {
        "outreachId": "O-1",
        "attemptId": "A-1",
        "contentHash": body["result"]["contentHash"],
    }
    cmd = {"commandId": "c3", "type": "reserve", "at": at, "payload": reserve}
    status, body, _ = post(port, 4, cmd)
    assert status == 400
    assert body == {
        "error": "outside the send window 09:00-19:00 Europe/Rome",
        "retryAt": "2027-02-01T09:00:00+01:00",
    }


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css"])
def test_assets_are_local_only(server, path):
    _, port = server
    for headers in [{"Host": "other.test"}, {"Origin": "http://other.test"}]:
        assert request(port, "GET", path, headers=headers)[0] == 403
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", path)
    response = connection.getresponse()
    assert response.status == 200 and response.read()
    assert "frame-ancestors 'none'" in response.getheader("Content-Security-Policy")
    assert response.getheader("Cross-Origin-Resource-Policy") == "same-origin"
    connection.close()


@pytest.mark.parametrize(("eof", "expected"), [(False, 408), (True, 400)])
def test_incomplete_request_never_executes_valid_json(server, monkeypatch, eof, expected):
    store, port = server
    monkeypatch.setattr("sdr_core.http.BODY_TIMEOUT", 0.1)
    body = json.dumps({"revision": 0, "command": command()}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {
        "Content-Length": str(len(body) + 1),
        "Content-Type": "application/json",
        "Origin": f"http://127.0.0.1:{port}",
    }
    connection.request("POST", "/api/commands", body, headers)
    if eof:
        connection.sock.shutdown(socket.SHUT_WR)
    response = connection.getresponse()
    assert response.status == expected
    assert json.loads(response.read())["error"]
    connection.close()
    assert store.read().revision == 0
    assert post(port)[0] == 200


def test_workspace_change_at_same_port_rejects_browser_write(server):
    store, port = server
    status, _, response = request(port, "GET", "/api/state")
    assert status == 200 and response.getheader("X-SDR-Workspace")
    assert post(port, **{"X-SDR-Workspace": "previous-directory"})[0] == 409
    assert store.read().revision == 0


@pytest.mark.parametrize(
    "kind",
    [
        "configure_operations",
        "configure_sending",
        "resume_history",
        "ingest_message",
        "begin_mailbox_sync",
        "record_mailbox_sync",
        "release_mail_hold",
        "outcome",
    ],
)
def test_profile_and_mailbox_facts_cannot_be_forged_over_http(server, kind):
    store, port = server
    status, payload, _ = post(port, cmd=command() | {"type": kind, "payload": {}})
    assert status == 400
    assert "administrator" in payload["error"]
    assert store.read().revision == 0
