"""Send through the Gmail API over HTTPS, with no third-party client library.

The OAuth grant needs two scopes: gmail.send to send, and gmail.metadata to read back the
Message-ID Gmail stored. Gmail may replace the Message-ID on send, and the next step of the
thread must reference the stored one. Without gmail.metadata the sender falls back to the
Message-ID it set and logs a warning.

The credential is either a bare access token or a Google "authorized_user" JSON object with
client_id, client_secret and refresh_token (token_uri and access_token optional). With a
refresh token the sender gets access tokens itself, keeps them in memory only, and on a 401
refreshes once and retries.
"""

from __future__ import annotations

import base64
import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .base import (
    MESSAGE_ID,
    MailError,
    MessageId,
    PreparedMessage,
    Secret,
    SendReceipt,
    redact,
    to_mime,
)

log = logging.getLogger(__name__)

ERROR_BODY_LIMIT = 300


@dataclass(frozen=True)
class GmailConfig:
    credentials: Secret
    api_base: str = "https://gmail.googleapis.com"
    token_uri: str = "https://oauth2.googleapis.com/token"
    timeout: float = 30
    user: str = "me"
    cafile: Path | None = None  # extra trust anchor, for tests against a local server


@dataclass(frozen=True)
class AccessToken:
    token: str


@dataclass(frozen=True)
class RefreshGrant:
    client_id: str
    client_secret: str
    refresh_token: str
    token_uri: str
    access_token: str | None


Credential = AccessToken | RefreshGrant


def parse_credential(value: str, default_token_uri: str) -> Credential:
    """The credential in a secret's value. The error never quotes the value."""
    if not value.startswith(("{", "[")):
        if any(c.isspace() for c in value):
            raise MailError("Gmail credential is neither an access token nor a JSON object")
        return AccessToken(value)
    try:
        data = json.loads(value)
    except ValueError:
        raise MailError("Gmail credential is not valid JSON") from None
    if not isinstance(data, dict):
        raise MailError("Gmail credential JSON must be an object")
    required = ("client_id", "client_secret", "refresh_token")
    missing = [key for key in required if not isinstance(data.get(key), str) or not data[key]]
    if missing:
        raise MailError(f"Gmail credential JSON lacks {', '.join(missing)}")
    for key in ("token_uri", "access_token"):
        if key in data and not isinstance(data[key], str):
            raise MailError(f"Gmail credential JSON field {key} must be a string")
    return RefreshGrant(
        client_id=data["client_id"],
        client_secret=data["client_secret"],
        refresh_token=data["refresh_token"],
        token_uri=data.get("token_uri") or default_token_uri,
        access_token=data.get("access_token") or None,
    )


def _now() -> datetime:
    return datetime.now(UTC)


class GmailApiSender:
    def __init__(self, config: GmailConfig, clock: Callable[[], datetime] = _now) -> None:
        self._config = config
        self._clock = clock
        self._context = ssl.create_default_context(cafile=config.cafile)
        self._credential: Credential | None = None
        self._access: str | None = None
        self._issued: list[str] = []  # every access token held so far, to redact
        self._receipts: dict[str, SendReceipt] = {}

    def send(self, msg: PreparedMessage) -> SendReceipt:
        if msg.message_id in self._receipts:  # a retry of a message this sender already sent
            return self._receipts[msg.message_id]
        now = self._clock()
        raw = base64.urlsafe_b64encode(to_mime(msg, now).as_bytes()).decode("ascii")
        request: dict[str, str] = {"raw": raw}
        if msg.thread:
            request["threadId"] = msg.thread.thread_id
        user = urllib.parse.quote(self._config.user, safe="")
        sent = self._api("POST", f"/gmail/v1/users/{user}/messages/send", request)
        provider_id, thread_id = _text(sent, "id"), _text(sent, "threadId")
        if msg.thread and thread_id != msg.thread.thread_id:
            log.warning(
                "Gmail put message %s in thread %s, not in the requested thread %s",
                provider_id,
                thread_id,
                msg.thread.thread_id,
            )
        receipt = SendReceipt(
            provider_id, thread_id, self._stored_message_id(msg, provider_id), now
        )
        self._receipts[msg.message_id] = receipt
        return receipt

    def _stored_message_id(self, msg: PreparedMessage, provider_id: str) -> MessageId:
        """The Message-ID Gmail stored, which can differ from the one sent."""
        user = urllib.parse.quote(self._config.user, safe="")
        path = (
            f"/gmail/v1/users/{user}/messages/{urllib.parse.quote(provider_id, safe='')}"
            "?format=metadata&metadataHeaders=Message-ID"
        )
        try:
            stored = self._api("GET", path)
        except MailError as error:
            log.warning("cannot read back the Message-ID of %s, keeping the sent one: %s",
                        provider_id, error)  # fmt: skip
            return msg.message_id
        payload = stored.get("payload")
        headers = payload.get("headers") if isinstance(payload, dict) else None
        for header in headers if isinstance(headers, list) else ():
            if (
                isinstance(header, dict)
                and str(header.get("name", "")).lower() == "message-id"
                and isinstance(header.get("value"), str)
                and MESSAGE_ID.fullmatch(header["value"].strip())
            ):
                return MessageId(header["value"].strip())
        log.warning("Gmail returned no Message-ID for %s, keeping the sent one", provider_id)
        return msg.message_id

    def _api(self, method: str, path: str, body: dict[str, str] | None = None) -> dict[str, Any]:
        url = self._config.api_base.rstrip("/") + path
        data = json.dumps(body).encode() if body is not None else None
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self._token()}", "Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            status, reply = self._http(method, url, data, headers)
            if status == 401 and attempt == 1 and isinstance(self._credential, RefreshGrant):
                self._access = None
                continue
            break
        if status >= 400:
            raise MailError(
                f"Gmail API {method} {path.split('?')[0]} failed: {self._why(status, reply)}"
            )
        return self._json(reply, "Gmail API")

    def _token(self) -> str:
        if self._credential is None:
            self._credential = parse_credential(
                self._config.credentials.read(), self._config.token_uri
            )
            if isinstance(self._credential, AccessToken):
                self._access = self._credential.token
            else:
                self._access = self._credential.access_token
        if self._access is None:
            assert isinstance(self._credential, RefreshGrant)
            self._access = self._refresh(self._credential)
            self._issued.append(self._access)
        return self._access

    def _refresh(self, grant: RefreshGrant) -> str:
        form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "client_id": grant.client_id,
                "client_secret": grant.client_secret,
                "refresh_token": grant.refresh_token,
            }
        ).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        status, reply = self._http("POST", grant.token_uri, form, headers)
        if status >= 400:
            raise MailError(f"Gmail token refresh failed: {self._why(status, reply)}")
        token = self._json(reply, "Gmail token endpoint").get("access_token")
        if not isinstance(token, str) or not token:
            raise MailError("Gmail token endpoint returned no access_token")
        return token

    def _http(
        self, method: str, url: str, data: bytes | None, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                request, timeout=self._config.timeout, context=self._context
            ) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise MailError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: "
                            f"{redact(str(reason), *self._secrets())}") from None  # fmt: skip

    def _why(self, status: int, reply: bytes) -> str:
        text = redact(reply.decode("utf-8", "replace"), *self._secrets())
        return f"HTTP {status}: {text[:ERROR_BODY_LIMIT]}"

    def _secrets(self) -> list[str]:
        found = [self._access or "", *self._issued]
        if isinstance(self._credential, AccessToken):
            found.append(self._credential.token)
        elif isinstance(self._credential, RefreshGrant):
            grant = self._credential
            found += [grant.access_token or "", grant.refresh_token, grant.client_secret]
        return [form for s in found if s for form in (s, urllib.parse.quote_plus(s))]

    def _json(self, reply: bytes, what: str) -> dict[str, Any]:
        try:
            data = json.loads(reply)
        except ValueError:
            raise MailError(f"{what} returned a reply that is not JSON") from None
        if not isinstance(data, dict):
            raise MailError(f"{what} returned JSON that is not an object")
        return data


def _text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise MailError(f"Gmail API reply lacks {key}")
    return value
