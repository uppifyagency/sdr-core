"""Local HTTP API on 127.0.0.1: read the state, post commands."""

import hashlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt, WriterLease

MAX_BODY = 1_000_000
BODY_TIMEOUT = 10
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}


def _handler_for(store: Store) -> type[BaseHTTPRequestHandler]:
    # Scope browser drafts to a data directory even when a port is reused.
    workspace = hashlib.sha256(str(store.directory.resolve()).encode()).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def _respond(self, status: int, body: object) -> None:
            # ASCII escapes keep a lone surrogate echoed from the request encodable.
            payload = json.dumps(body, allow_nan=False).encode()
            self._send(status, payload, "application/json")

        def _send(self, status: int, payload: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-SDR-Workspace", workspace)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(payload)

        def _error(self, status: int, message: str) -> None:
            self._respond(status, {"error": message})

        def _host_allowed(self) -> bool:
            return self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]

        def _local_origin(self) -> bool:
            return self.headers.get_all("Origin") == [f"http://127.0.0.1:{self.server.server_port}"]

        def do_GET(self) -> None:
            if not self._host_allowed():
                return self._error(403, "host not allowed")
            if "Origin" in self.headers and not self._local_origin():
                return self._error(403, "origin not allowed")
            if self.path in ASSETS:
                name, mime = ASSETS[self.path]
                asset = files("sdr_core").joinpath("ui", name)
                return self._send(200, asset.read_bytes(), mime)
            if self.path != "/api/state":
                return self._error(404, "not found")
            try:
                snapshot = store.read()
            except (StoreCorrupt, OSError):
                return self._error(500, "state could not be read")
            self._respond(
                200,
                {
                    "revision": snapshot.revision,
                    "updatedAt": encode(snapshot.updated_at),
                    "crm": encode(snapshot.crm),
                },
            )

        def _read_body(self, length: int) -> bytearray:
            # One deadline across reads, even if a client keeps sending single bytes.
            deadline = time.monotonic() + BODY_TIMEOUT
            body = bytearray()
            while len(body) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(length - len(body))
                if not chunk:
                    break
                body.extend(chunk)
            return body

        def do_POST(self) -> None:
            if (
                "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length", [])) > 1
            ):
                return self._error(400, "ambiguous request length")
            try:
                length: int | None = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = None
            # Read the body before any refusal: closing with unread bytes resets the connection
            # and the client could lose the response.
            try:
                raw = (
                    self._read_body(length)
                    if length is not None and 0 < length <= MAX_BODY
                    else b""
                )
            except TimeoutError:
                return self._error(408, "request body timed out")
            if not self._host_allowed():
                return self._error(403, "host not allowed")
            if not self._local_origin():
                return self._error(403, "origin not allowed")
            if self.path != "/api/commands":
                return self._error(404, "not found")
            if self.headers.get("X-SDR-Workspace", workspace) != workspace:
                return self._error(409, "workspace changed, reload this page")
            if length is None:
                return self._error(400, "invalid Content-Length")
            if not 0 < length <= MAX_BODY:
                return self._error(413, f"body must be 1 to {MAX_BODY} bytes")
            if len(raw) != length:
                return self._error(400, "incomplete body")
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._error(415, "Content-Type must be application/json")
            try:
                body = json.loads(raw)
                if (
                    not isinstance(body, dict)
                    or type(body.get("revision")) is not int
                    or "command" not in body
                ):
                    raise ValueError('body must be {"revision": int, "command": object}')
                command = Command.parse_untrusted(body["command"])
                executed = store.execute(body["revision"], command)
            except RevisionConflict as error:
                return self._error(409, str(error))
            except RecursionError:
                return self._error(400, "body is nested too deeply")
            except ValueError as error:
                retry_at = getattr(error, "retry_at", None)
                if retry_at is None:
                    return self._error(400, str(error))
                return self._respond(400, {"error": str(error), "retryAt": retry_at.isoformat()})
            except (StoreCorrupt, OSError):
                return self._error(500, "state could not be saved")
            self._respond(
                200,
                {
                    "revision": executed.revision,
                    "result": executed.result,
                    "replayed": executed.replayed,
                },
            )

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler


class _Server(ThreadingHTTPServer):
    request_queue_size = 64


def make_server(store: Store, port: int = 0) -> ThreadingHTTPServer:
    return _Server(("127.0.0.1", port), _handler_for(store))


def serve(directory: Path, port: int) -> None:
    with WriterLease(directory):
        server = make_server(Store(directory), port)
        print(f"sdr serving {directory} on http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
