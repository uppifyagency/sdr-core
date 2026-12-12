"""Local HTTP API on 127.0.0.1: read the state, post commands."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt, WriterLease

MAX_BODY = 1_000_000


def _handler_for(store: Store) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, status: int, body: object) -> None:
            # ASCII escapes keep a lone surrogate echoed from the request encodable.
            payload = json.dumps(body, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(payload)

        def _error(self, status: int, message: str) -> None:
            self._respond(status, {"error": message})

        def _host_allowed(self) -> bool:
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self) -> None:
            if not self._host_allowed():
                return self._error(403, "host not allowed")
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

        def do_POST(self) -> None:
            try:
                length: int | None = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = None
            # Read the body before any refusal: closing with unread bytes resets the connection
            # and the client could lose the response.
            raw = self.rfile.read(length) if length is not None and 0 < length <= MAX_BODY else b""
            if not self._host_allowed():
                return self._error(403, "host not allowed")
            if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                return self._error(403, "origin not allowed")
            if self.path != "/api/commands":
                return self._error(404, "not found")
            if length is None:
                return self._error(400, "invalid Content-Length")
            if not 0 < length <= MAX_BODY:
                return self._error(413, f"body must be 1 to {MAX_BODY} bytes")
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
                executed = store.execute(body["revision"], Command.parse(body["command"]))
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
