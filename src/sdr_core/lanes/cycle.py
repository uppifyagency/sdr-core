"""One writer per state directory. No prompts, addresses or model text in durable state."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import uuid4

from sdr_core.adapters.runtime.base import FailureClass, ModelRuntime, RunResult
from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.core.codec import decode, encode
from sdr_core.profile import load_profile

from . import batches
from .capacity import Band, excluded
from .prompt import LANES, instructions
from .queue import Lane, QueueSummary, ReplyState, Snapshot, choose_lane, fingerprint
from .quota import ObservedQuota, capacity
from .usage import RunRecord, RunStatus, append, label, reported

HOUR = timedelta(hours=1)
HEARTBEAT_SECONDS = 30
PAUSE_READ_SECONDS = 5


@dataclass(frozen=True)
class Attempts:
    digest: str
    count: int
    started: datetime


@dataclass(frozen=True)
class State:
    history: dict[Lane, Attempts]
    resume_at: datetime | None


@dataclass(frozen=True)
class Outcome:
    status: str
    lane: Lane | None = None
    failure: FailureClass | None = None
    resume_at: datetime | None = None
    band: Band | None = None
    quota: ObservedQuota | None = field(default=None, metadata={"omit_empty": True})


def _write(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(encode(value)) + "\n", encoding="utf-8")
    temporary.replace(path)


def _local_time() -> datetime:
    return datetime.now().astimezone()


def _select(
    queue: QueueSummary,
    history: dict[Lane, Attempts],
    now: datetime,
    band: Band,
    quota: ObservedQuota | None,
) -> Outcome:
    stalled = {
        lane
        for lane, record in history.items()
        if record.count >= 3
        and now - record.started < HOUR
        and record.digest == fingerprint(queue, lane, follow_ups_only=band == Band.PRIORITY)
    }
    restricted = excluded(band, queue, now)
    lane = choose_lane(queue, stalled | restricted)
    if lane:
        return Outcome("running", lane, band=band, quota=quota)
    if choose_lane(queue, restricted):
        return Outcome("stalled", band=band, quota=quota)
    return Outcome("reserved" if choose_lane(queue) else "idle", band=band, quota=quota)


@contextmanager
def _heartbeat(beat: Callable[[], Outcome]) -> Iterator[None]:
    stop = Event()

    def pulse() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            beat()

    beat()
    thread = Thread(target=pulse, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _pause_warning(read: Callable[[], QueueSummary]) -> str | None:
    # A slow reader can outlive the lock. It must only inspect local state.
    warning = "queue_unavailable"

    def inspect() -> None:
        nonlocal warning
        try:
            queue = read()
            pending = any(row.state == ReplyState.AGENT for row in queue.replies)
            warning = "work_pending" if pending or queue.reminders or queue.uncertain else None
        except Exception:
            # Never persist reader diagnostics or turn a failed read into permission to run.
            return

    reader = Thread(target=inspect, daemon=True)
    reader.start()
    reader.join(PAUSE_READ_SECONDS)
    return "queue_unavailable" if reader.is_alive() else warning


def run_once(
    directory: Path,
    profile: Path,
    read_queue: Callable[[], QueueSummary],
    runtime: ModelRuntime,
    clock: Callable[[], datetime] = _local_time,
    *,
    read_paused: Callable[[], QueueSummary] | None = None,
    before_pause: Callable[[], None] | None = None,
    perform: Callable[[Outcome, Path], RunResult] | None = None,
) -> Outcome:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    active = directory / "active"
    state_path = directory / "cycle.json"

    def beat(outcome: Outcome, warning: str | None = None) -> Outcome:
        heartbeat = {"at": clock(), "outcome": outcome}
        if warning:
            heartbeat["warning"] = warning
        _write(directory / "heartbeat.json", heartbeat)
        return outcome

    with (directory / "cycle.lock").open("a+b") as lock:
        if not _try_lock(lock):
            return Outcome("busy")
        if not active.is_file():
            return beat(Outcome("suspended"))
        config = load_profile(profile) if (profile / "profile.toml").is_file() else None
        calendar = config.calendar if config else None
        if calendar and calendar.reply_window and not calendar.in_reply_window(clock()):
            return beat(Outcome("idle"))
        if before_pause and (
            not calendar or not calendar.reply_window or calendar.in_send_window(clock())
        ):
            before_pause()
            if not active.is_file():
                return beat(Outcome("suspended"))
        try:
            state = decode(State, json.loads(state_path.read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError):
            # Damaged state would stop every run. A pause that still holds comes back at once.
            state = State({}, None)
        if state.resume_at and clock() < state.resume_at:
            return beat(
                Outcome("paused", resume_at=state.resume_at),
                _pause_warning(read_paused or read_queue),
            )

        queue = read_queue()
        now = clock()
        replies_only = False
        if calendar and calendar.reply_window:
            if not calendar.in_reply_window(now):
                return beat(Outcome("idle"))
            replies_only = not calendar.in_send_window(now)
            if replies_only:
                queue = Snapshot(replies=queue.replies)
        band, quota = capacity(directory, now, state.resume_at)
        selected = _select(queue, state.history, now, band, quota)
        lane = selected.lane
        if lane is None:
            return beat(selected)
        prompt = instructions(config or load_profile(profile), lane) if perform is None else ""
        if replies_only:
            prompt += "Only answer pending inbound messages. No reminders, reports or outreach.\n"
        if lane == Lane.OUTREACH and band == Band.PRIORITY:
            prompt += "Only due followUps. Skip first contacts and historical follow-ups.\n"
        if lane == Lane.RESEARCH and quota and perform is None:
            batch = batches.assign(
                directory,
                queue,
                batches.size(quota),
                {},
                web_first=bool(config and config.web_first),
            )
            prompt += (
                "\nRead-only research. No writes or new collection. Only this assignment: "
                + json.dumps(encode(batch))
                + ". If empty return BLOCKED."
            )
        digest = fingerprint(queue, lane, follow_ups_only=band == Band.PRIORITY)
        previous = state.history.get(lane)
        count = previous.count if previous and previous.digest == digest else 0
        attempts = Attempts(digest, count + 1, now)
        history = state.history | {lane: attempts}
        requested = label(getattr(runtime, "model", None))
        run = RunRecord(uuid4().hex, lane, now, RunStatus.RUNNING, requested_model=requested)
        with TemporaryDirectory() as workdir:
            if not active.is_file():
                return beat(Outcome("suspended"))
            # An unwritable ledger stops here, before the start is counted or a model is called.
            append(directory, run)
            # Count starts, including crashed or timed-out calls, so they cannot starve other work.
            _write(state_path, State(history, state.resume_at))
            try:
                with _heartbeat(lambda: beat(selected)):
                    if perform is None:
                        timeout = LANES[lane][0]
                        if lane == Lane.RESEARCH and quota:
                            timeout = batches.timeout(quota)
                        if calendar and calendar.reply_window:
                            timeout = min(
                                timeout, calendar.time_left(now, replies=lane == Lane.REPLIES)
                            )
                        result = runtime.run(prompt, Path(workdir), timeout, None)
                    else:
                        result = perform(selected, Path(workdir))
            except Exception:
                beat(replace(selected, status="failed"))
                failed = replace(run, status=RunStatus.FAILED, failure=FailureClass.OTHER)
                with suppress(OSError):
                    append(directory, replace(failed, finished_at=clock()))
                raise

        finished = clock()
        resume = None
        failure = runtime.classify_failure(result.diagnostics) if result.returncode else None
        if not result.returncode:
            status = RunStatus.BLOCKED if result.blocked else RunStatus.COMPLETED
            outcome = replace(selected, status=status.value)
        else:
            status = RunStatus.FAILED
            if failure == FailureClass.USAGE_LIMIT:
                resume = runtime.resume_at(result.diagnostics, finished) or finished + HOUR
                _write(state_path, State(history, resume))
            elif failure == FailureClass.AUTH:
                active.unlink(missing_ok=True)
            outcome = replace(selected, status="failed", failure=failure, resume_at=resume)
        beat(outcome)
        # Accounting comes last: the pause, the suspension and the heartbeat are already durable.
        append(
            directory,
            replace(
                run,
                status=status,
                finished_at=finished,
                failure=failure,
                effective_model=label(result.model),
                effective_effort=label(result.effort),
                usage=reported(result.usage),
            ),
        )
        return outcome
