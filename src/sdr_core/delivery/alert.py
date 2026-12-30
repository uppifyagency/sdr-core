"""Warn a person when the agent stays stopped in its window: once per stop, and when it runs again.

`Delivery.cycle` calls `watch` after every run. It never raises: its own faults go into
alert.json and the cycle goes on. The texts carry only outcome codes, times and CRM message
IDs, never mail text or sender data. A send left uncertain while prospect mail waits is
announced at any hour, like mail set aside. The channel and the recipient come from `[alerts]`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING

from sdr_core.adapters.mail.base import MessageId, PreparedMessage
from sdr_core.adapters.runtime.base import FailureClass
from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.core.inbound import SET_ASIDE
from sdr_core.core.model import OPEN, CommandRejected, CrmState, Direction, Reply
from sdr_core.core.suppression import _mailbox
from sdr_core.lanes.cycle import Outcome
from sdr_core.lanes.queue import Lane
from sdr_core.profile import BusinessCalendar
from sdr_core.profile.schema import Profile

from .inbox import ASIDE_AFTER
from .mail import Receipts
from .report import _find

if TYPE_CHECKING:
    from .cycle import Delivery

STATE = "alert.json"
FILE = "alerts.jsonl"
# Minutes stopped inside the window before the alert.
THRESHOLD = timedelta(hours=1)
# A scan that has not completed for this long means new mail stays out of the CRM.
STALE_MAIL = timedelta(hours=2)
# Right after a send the copy may not be in Sent yet: a "not found" proves nothing before this.
RECHECK = timedelta(minutes=5)
# A restart notice this old says nothing useful any more. Alerts and set-aside notices never
# expire, but a full queue drops the oldest of them, counted in `dropped`.
EXPIRES = timedelta(hours=24)
MAX_QUEUED = 10
LANE_FAILURES = {"failed:" + f for f in ("timeout", "input_encoding", "other")}
# How long a watch waits for a slower one before it gives up on this run.
LOCK_WAIT = 60

HEALTHY, JUSTIFIED, BLOCK = "healthy", "justified", "block"
# A run that proves only that the scan works. It ends no fault of a lane.
NEUTRAL = "neutral"
# The key of a fault that is not a lane's own: an error, unread mail, a failed sign-in.
EVERYWHERE = "*"
# A send without a certain outcome this long, while mail of its prospect waits, needs a person.
UNCERTAIN_AFTER = timedelta(hours=1)
TITLES = {
    "block": "stopped",
    "restart": "running again",
    "aside": "mail set aside",
    "uncertain": "send without a certain outcome",
}


class PendingDelivery(RuntimeError):
    pass


def in_window(calendar: BusinessCalendar, now: datetime) -> bool:
    """The hours the cycle works: the reply window when there is one, otherwise the send window."""
    if calendar.reply_window:
        return calendar.in_reply_window(now)
    return calendar.in_send_window(now)


def verdict(
    outcome: Outcome | None,
    error: BaseException | None,
    crm: CrmState,
    calendar: BusinessCalendar,
    unread: bool,
    now: datetime,
    auth_suspended: bool,
    waiting: bool = False,
    held: bool = False,
) -> tuple[str | None, str]:
    """(verdict, reason) of one run. None: another run holds the lock and says nothing.

    `unread`: a message held longer than the reader takes to set it aside. `held`: a
    message held for less, which explains a missing complete scan. `waiting`: the run
    ended on a host answer that nothing is permitted now or that a person must act first.
    A model answer never counts as one.
    """
    status = outcome.status if outcome else None
    if status == "busy":
        return None, "busy"
    if not in_window(calendar, now):
        return JUSTIFIED, "outside_window"
    if status == "suspended":
        # A failed sign-in suspends the cycle by itself: that is a stop nobody chose.
        return (BLOCK, "suspended_after_auth") if auth_suspended else (JUSTIFIED, "suspended")
    if error is not None:
        return BLOCK, "error:" + type(error).__name__
    if status == "paused":
        return JUSTIFIED, "paused"
    if status == "failed":
        failure = outcome.failure if outcome else None
        if failure == FailureClass.USAGE_LIMIT:
            return JUSTIFIED, "usage_limit"
        return BLOCK, "failed:" + (failure.value if failure else "other")
    synced = crm.mailbox_synced_at
    # A message the reader can still set aside is announced on its own, not as a stop.
    if unread or (not held and (synced is None or now - synced > STALE_MAIL)):
        return BLOCK, "mail_unread"
    if status in ("idle", "reserved", "completed"):
        return HEALTHY, status
    if status == "blocked" and waiting:
        # Healthy for its own lane only: a fault in another lane stays open.
        return HEALTHY, "waiting"
    if status in ("stalled", "running"):
        return NEUTRAL, status
    if status == "blocked":
        return BLOCK, status
    return BLOCK, "unknown:" + str(status)


def _at(text: object) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else None


def _local(calendar: BusinessCalendar, instant: datetime) -> str:
    return instant.astimezone(calendar.tz).strftime("%Y-%m-%d %H:%M")


def _enqueue(state: dict, kind: str, text: str, now: datetime, ids: list[str] = ()) -> None:
    queue = state["queue"]
    if kind == "restart":
        # The notice replaces the alert of the same stop: it says when the stop began.
        queue[:] = [m for m in queue if m["kind"] != "block"]
    waiting = next((m for m in queue if kind == m["kind"] in LISTS and not m.get("tried")), None)
    if waiting:
        # New IDs join the message not yet tried: one message, no ID lost.
        waiting["ids"] += [i for i in ids if i not in waiting["ids"]]
        waiting["text"] = LISTS[kind](waiting["ids"])
        return
    # The time and a serial: unique even for two messages of the same second.
    state["serial"] = state.get("serial", 0) + 1
    code = f"AL{now:%Y%m%d%H%M%S}{kind[0].upper()}{state['serial']}"
    entry = {"kind": kind, "code": code, "text": text, "created": now.isoformat(), "tried": None}
    queue.append(entry | ({"ids": list(ids)} if ids else {}))
    while len(queue) > MAX_QUEUED:
        # The oldest restart notice goes first. The open alert never goes.
        drop = next((m for m in queue if m["kind"] == "restart"), None)
        queue.remove(drop or next(m for m in queue if m["kind"] != "block"))
        state["dropped"] = state.get("dropped", 0) + 1


def _aside_text(ids: list[str]) -> str:
    count = f"{len(ids)} message" + (" was" if len(ids) == 1 else "s were")
    return (
        f"{count} set aside after an hour unreadable: {', '.join(ids)}. They may be replies "
        "from prospects, and every prospect at the sender's address and company waits. Read "
        "each one in the mailbox, record any stop, then run close-set-aside."
    )


def _uncertain_text(ids: list[str]) -> str:
    count = f"{len(ids)} send" + (" has" if len(ids) == 1 else "s have")
    return (
        f"{count} had no certain outcome for over an hour while mail from the prospect waits: "
        f"{', '.join(ids)}. Nothing retries them, and that mail reaches nobody until they close. "
        "Look for each one in Sent: if it left, run close-from-copy with its ID."
    )


LISTS = {"aside": _aside_text, "uncertain": _uncertain_text}


def uncertain_sends(crm: CrmState, now: datetime) -> list[str]:
    """Open attempts older than UNCERTAIN_AFTER that hide prospect mail: an answer to a
    prospect, or any send with human mail from its recipient read since the reservation."""
    found = []
    for row in crm.outbox.values():
        since = row.attempts[-1].reserved_at if row.attempts else now
        if row.status not in OPEN or now - since < UNCERTAIN_AFTER:
            continue
        if isinstance(row.purpose, Reply) or any(
            m.direction == Direction.INBOUND
            and _mailbox(m.sender) == _mailbox(row.to)
            and (m.received_at or m.at) >= since
            and m.id in crm.classifications
            and crm.classifications[m.id].category.is_human
            and m.id not in crm.reviewed
            for m in crm.messages.values()
        ):
            found.append(row.id)
    return sorted(found)


def _reset(state: dict) -> None:
    for key in (
        "since",
        "first",
        "reason",
        "counted",
        "countingFrom",
        "alerted",
        "delivered",
        "faults",
    ):
        state.pop(key, None)


def _count(state: dict, now: datetime, calendar: BusinessCalendar) -> None:
    last = _at(state.get("countingFrom"))
    # Only time between two counted runs of the same day counts: a night in between does not.
    if last and calendar.local_date(last) == calendar.local_date(now) and now > last:
        state["counted"] = state.get("counted", 0.0) + (now - last).total_seconds()
    state["countingFrom"] = now.isoformat()


def evaluate(
    state: dict,
    found: str | None,
    reason: str,
    now: datetime,
    calendar: BusinessCalendar,
    aside: list[str],
    lane: str | None = None,
    uncertain: list[str] = (),
) -> dict:
    """The state after one run, with the messages it owes. Pure: nothing is sent here.

    A stop stays open while any fault in it does. A lane's fault ends when that lane runs
    well; a fault everywhere ends with any run that gets past the scan.
    """
    state = {**state, "queue": list(state.get("queue", []))}
    faults = set(state.get("faults", []))
    # A failed sign-in, network or configuration hits every lane, whichever one met it.
    lane_fault = lane is not None and (
        reason == "blocked" or reason in LANE_FAILURES or reason.startswith("error:")
    )
    if found == BLOCK:
        faults.add(lane if lane_fault else EVERYWHERE)
        if lane_fault:
            faults.discard(EVERYWHERE)
    elif found == HEALTHY:
        # A run of one lane ends that lane's fault; a run with nothing to choose ends all.
        faults = faults - {lane, EVERYWHERE} if lane else set()
    elif found == NEUTRAL:
        faults.discard(EVERYWHERE)
    state["faults"] = sorted(faults)
    if found == BLOCK:
        if not state.get("since"):
            state.update(since=now.isoformat(), first=reason, counted=0.0, alerted=False)
        _count(state, now, calendar)
        state["reason"] = reason
    elif found == JUSTIFIED:
        # A chosen or expected stop: an open stop stays open, but its time does not count.
        state["countingFrom"] = None
    elif found in (HEALTHY, NEUTRAL) and faults and state.get("since"):
        _count(state, now, calendar)
    elif found in (HEALTHY, NEUTRAL):
        since = _at(state.get("since"))
        if since and state.get("alerted"):
            reasons = state["first"] + (
                "" if state["reason"] == state["first"] else ", then " + state["reason"]
            )
            text = (
                f"The agent runs again at {_local(calendar, now)}, stopped since "
                f"{_local(calendar, since)} ({reasons})."
            )
            if not state.get("delivered"):
                text += " The alert about this stop was not confirmed delivered."
            _enqueue(state, "restart", text, now)
        _reset(state)
    since = _at(state.get("since"))
    counted = timedelta(seconds=state.get("counted", 0.0))
    if since and not state.get("alerted") and counted >= THRESHOLD:
        minutes = int(counted.total_seconds() // 60)
        text = (
            f"The agent has been stopped since {_local(calendar, since)} ({minutes} minutes "
            f"in its working hours). Reason: {state['reason']}."
        )
        if state["reason"] != state["first"]:
            text += f" First reason: {state['first']}."
        text += " Check heartbeat.json and alert.json in the data directory."
        _enqueue(state, "block", text, now)
        state["alerted"] = True
    # Each ID once. One closed and listed again is announced again.
    for kind, ids in (("aside", aside), ("uncertain", uncertain)):
        seen = set(state.get(kind + "Seen", []))
        new = [i for i in ids if i not in seen]
        if new:
            _enqueue(state, kind, LISTS[kind](new), now, new)
        state[kind + "Seen"] = sorted(ids)
    return state


def subject(message: dict) -> str:
    return f"Agent {TITLES[message['kind']]} [{message['code']}]"


class FileChannel:
    """One JSON line per message in the data directory: for rehearsals, nothing leaves."""

    def __init__(self, path: Path):
        self.path = path

    def send(self, message: dict) -> None:
        line = {"code": message["code"], "subject": subject(message), "text": message["text"]}
        data = (json.dumps(line) + "\n").encode()
        with self.path.open("a+b") as stream:
            # After a crash mid-line, start on a line of its own.
            stream.seek(0, os.SEEK_END)
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    data = b"\n" + data
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def delivered(self, message: dict) -> bool:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return False
        for line in lines:
            with suppress(ValueError, AttributeError):
                if json.loads(line).get("code") == message["code"]:
                    return True
        return False


class MailChannel:
    """From the send mailbox to the configured recipient. Sent is the proof of delivery."""

    def __init__(self, host: Delivery, to: str, adopted: str):
        self.host = host
        self.to = to
        self.adopted = adopted

    def _request(self, message: dict) -> PreparedMessage:
        sender = self.host.mail.sender
        if sender != self.adopted:
            # Only from the send mailbox that was adopted, never from an unadopted edit.
            raise CommandRejected("mail binding differs from the adopted send mailbox")
        wire = MessageId(f"<alert-{message['code'].lower()}.{sender}>")
        return PreparedMessage(sender, self.to, subject(message), message["text"], wire)

    def send(self, message: dict) -> None:
        self.host.mail.send(self._request(message))

    def delivered(self, message: dict) -> bool:
        return _find(self.host.mail, self._request(message)) is not None


def deliver(state: dict, channel, now: datetime, save: Callable[[dict], None]) -> None:
    """Send in order. Each try is saved before the send: after a lost answer, the next run
    looks for the code on the channel and sends again only if it is not there."""
    queue = state["queue"]
    kept = [
        m for m in queue if m["kind"] != "restart" or now - (_at(m["created"]) or now) < EXPIRES
    ]
    state["dropped"] = state.get("dropped", 0) + len(queue) - len(kept)
    queue[:] = kept
    while queue:
        message = queue[0]
        try:
            tried = _at(message.get("tried"))
            if not (tried and channel.delivered(message)):
                if tried and now - tried < RECHECK:
                    raise PendingDelivery("last send not yet visible: checked again next run")
                message["tried"] = now.isoformat()
                save(state)
                channel.send(message)
        except Exception as error:  # A channel fault stays visible and never stops the cycle.
            state["lastError"] = {"at": now.isoformat(), "type": type(error).__name__}
            return
        queue.pop(0)
        state["lastError"] = None
        state["lastSent"] = {
            "at": now.isoformat(),
            "kind": message["kind"],
            "code": message["code"],
        }
        if message["kind"] == "block" and state.get("since"):
            state["delivered"] = True


def _save(path: Path, state: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(state, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _channel(host: Delivery, profile: Profile):
    alerts = profile.alerts
    if alerts.channel == "mail":
        return MailChannel(host, alerts.to, profile.mailboxes.send)
    return FileChannel(host.store.directory / FILE)


def watch(
    host: Delivery,
    outcome: Outcome | None,
    error: BaseException | None = None,
    waiting: bool = False,
    lane: Lane | None = None,
) -> None:
    """Judge the run that just ended and send what is owed. Never raises.

    `lane` names the lane whose work raised `error`, when it was raised there.
    """
    if outcome is not None and outcome.status == "busy":
        # Another run holds the cycle. Its own watch judges it.
        return
    directory = host.store.directory
    try:
        handle = (directory / "alert.lock").open("a+b")
    except OSError:
        return
    with handle as lock:
        # Wait for a slower watch: dropping this run could hide a recovery or a stop.
        deadline = monotonic() + LOCK_WAIT
        while not _try_lock(lock):
            if monotonic() > deadline:
                return
            sleep(0.2)
        path = directory / STATE
        try:
            _watch(host, outcome, error, waiting, path, lane)
        except Exception as failure:  # The cycle never stops for its alerts.
            with suppress(Exception):
                state = _load(path)
                state["watchError"] = {
                    "at": host.clock().isoformat(),
                    "type": type(failure).__name__,
                }
                _save(path, state)


def _load(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _watch(
    host: Delivery,
    outcome: Outcome | None,
    error: BaseException | None,
    waiting: bool,
    path: Path,
    lane: Lane | None = None,
):
    directory = host.store.directory
    crm = host.store.read().crm
    # The adopted settings, never an edit of profile.toml that nobody adopted.
    profile = crm.operations.profile if crm.operations else None
    alerts = profile.alerts if profile else None
    if alerts is None:
        return
    state = _load(path)
    now = host.clock()
    if outcome and outcome.status == "failed" and outcome.failure == FailureClass.AUTH:
        state["authSuspended"] = True
    elif outcome and outcome.status != "suspended":
        state.pop("authSuspended", None)
    held = Receipts(directory).held_since()
    found, reason = verdict(
        outcome,
        error,
        crm,
        profile.calendar,
        any(s is None or now - s >= ASIDE_AFTER for s in held),
        now,
        bool(state.get("authSuspended")),
        waiting,
        bool(held),
    )
    aside = sorted(
        key
        for key, item in crm.classifications.items()
        if item.evidence == SET_ASIDE and key not in crm.reviewed
    )
    ran = outcome.lane if outcome and outcome.lane else lane
    lane_name = ran and ran.value
    uncertain = uncertain_sends(crm, now)
    state = evaluate(state, found, reason, now, profile.calendar, aside, lane_name, uncertain)
    # Detection is saved before any send: a slow or stuck channel cannot lose it.
    _save(path, state)
    deliver(state, _channel(host, profile), now, lambda value: _save(path, value))
    state.pop("watchError", None)
    _save(path, state)
