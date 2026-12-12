import http.client
import json
import threading
from pathlib import Path

import pytest

from sdr_core.core.codec import encode
from sdr_core.core.model import SendingPolicy
from sdr_core.core.store import Store
from sdr_core.http import make_server
from sdr_core.profile import load_profile

EXAMPLE = Path(__file__).resolve().parent.parent / "profiles/corvino-labs"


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


@pytest.mark.parametrize(("method", "path"), [("GET", "/"), ("GET", "/api/state/"), ("POST", "/x")])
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
    _, port = server
    at = "2027-02-01T08:00:00+01:00"
    policy = encode(SendingPolicy.from_profile(load_profile(EXAMPLE)))
    steps = [
        ("configure_sending", policy),
        ("add_prospect", {"name": "Acme", "contacts": [{"email": "a@acme.example"}]}),
    ]
    for revision, (type, payload) in enumerate(steps):
        cmd = {"commandId": f"c{revision}", "type": type, "at": at, "payload": payload}
        status, body, _ = post(port, revision, cmd)
        assert status == 200
    prepare = {
        "outreachId": "O-1",
        "prospectId": body["result"]["prospectId"],
        "to": "a@acme.example",
        "step": 1,
        "subject": "Hello",
        "body": "Hello there.",
    }
    cmd = {"commandId": "c2", "type": "prepare_step", "at": at, "payload": prepare}
    _, body, _ = post(port, 2, cmd)
    reserve = {
        "outreachId": "O-1",
        "attemptId": "A-1",
        "contentHash": body["result"]["contentHash"],
    }
    cmd = {"commandId": "c3", "type": "reserve", "at": at, "payload": reserve}
    status, body, _ = post(port, 3, cmd)
    assert status == 400
    assert body == {
        "error": "outside the send window 09:00-19:00 Europe/Rome",
        "retryAt": "2027-02-01T09:00:00+01:00",
    }
