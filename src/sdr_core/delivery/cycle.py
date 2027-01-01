"""One trusted host controls the queue, clock, reservation and transport."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sdr_core.adapters.runtime.base import ModelRuntime, RunResult, Usage
from sdr_core.adapters.scheduler.locked import _try_lock
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, CommandRejected, OutreachStatus, Referral, Reply
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.queue import DailyQueue, build_queue
from sdr_core.core.sequence import OPEN, Reserve, reserve
from sdr_core.core.store import Snapshot, Store
from sdr_core.lanes.capacity import Band
from sdr_core.lanes.cycle import Outcome, run_once
from sdr_core.lanes.prompt import LANES
from sdr_core.lanes.queue import Lane, has_work

from . import alert, research
from .binding import MailBinding
from .draft import Brief, proposal
from .evidence import follow_evidence
from .inbox import read_mail
from .mail import Receipts, prepared
from .report import ReportMode, run_report
from .waiting import NOTHING_PERMITTED, OPERATOR_REVIEW, WINDOW_CLOSED, is_waiting


def uid() -> CommandId:
    return CommandId(uuid4().hex)


def configure(store: Store, rules: OperationsProfile, now: datetime):
    return store.execute(
        store.read().revision, Command(uid(), "configure_operations", now, encode(rules))
    )


def _rows(queue: DailyQueue, lane: Lane):
    data = queue.as_json()
    if lane == Lane.OUTREACH:
        return data["followUps"] + data["newContacts"]
    if lane == Lane.REPLIES:
        return [r for r in data["replies"] if r["state"] == "agent"] + data["deals"]["reminders"]
    return []


class Delivery:
    def __init__(
        self,
        store: Store,
        profile: Path,
        mail: MailBinding,
        clock: Callable[[], datetime],
        *,
        report_mode: ReportMode | None = None,
    ):
        self.store = store
        self.profile = profile
        self.rules = OperationsProfile.load(profile)
        self.mail = mail
        self.clock = clock
        self.report_mode = report_mode
        boxes = self.rules.profile.mailboxes
        if mail.sender != boxes.send or mail.monitored != (boxes.send, *boxes.read_only):
            raise CommandRejected("mail binding does not match profile")

    def checked(self, snapshot: Snapshot | None = None) -> Snapshot:
        current = snapshot or self.store.read()
        if (
            current.crm.operations != self.rules
            or OperationsProfile.load(self.profile) != self.rules
        ):
            raise CommandRejected("trusted profile differs from configured operations")
        return current

    def sync(self, confirmed: dict[str, str] | None = None) -> int:
        """Scan as the only reader. Freshness returns only with nothing left in quarantine."""
        with (self.store.directory / "sync.lock").open("a+b") as lock:
            if not _try_lock(lock):
                raise CommandRejected("mailbox sync already running")
            snap = self.checked()
            start = self.clock()
            if snap.crm.mailbox_synced_at:
                # A reserve sent straight to the store must not trust the scan before this one.
                self.store.execute(snap.revision, Command(uid(), "begin_mailbox_sync", start, {}))
            count = read_mail(self.store, self.mail, start, confirmed)
            snap = self.checked()
            if not Receipts(self.store.directory).quarantined():
                done = Command(
                    uid(), "record_mailbox_sync", self.clock(), {"syncedAt": start.isoformat()}
                )
                self.store.execute(snap.revision, done)
            return count

    def release_hold(self, mailbox: str, folder: str, validity: int, uid: int, reason: str) -> bool:
        """A person read a held message in the mailbox. Record why, then stop retrying it.

        Nothing of the message enters the CRM, so a stop in it holds nobody: record it with
        the suppression commands before the release. The next complete scan restores freshness.
        """
        with (self.store.directory / "sync.lock").open("a+b") as lock:
            if not _try_lock(lock):
                raise CommandRejected("mailbox sync already running")
            journal = Receipts(self.store.directory)
            held = next(
                (h for h in journal.quarantined() if h[:4] == (mailbox, folder, validity, uid)),
                None,
            )
            if held is None:
                raise CommandRejected("no such message in quarantine")
            payload = {
                "mailbox": mailbox,
                "folder": folder,
                "uidValidity": validity,
                "uid": uid,
                "reason": reason,
            }
            place = json.dumps([mailbox, folder, validity, uid])
            key = CommandId("release-hold:" + hashlib.sha256(place.encode()).hexdigest())
            snap = self.checked()
            if key not in snap.ledger:
                # A hold found again at the same place keeps the first recorded reason.
                command = Command(key, "release_mail_hold", self.clock(), payload)
                self.store.execute(snap.revision, command)
            journal.release(held, self.store.read().ledger)
            return True

    def close_set_aside(self, message_id: str, evidence: str) -> dict:
        """A person read a message set aside in the mailbox. Record a stop in it first."""
        snap = self.checked()
        payload = {"messageId": message_id, "evidence": evidence}
        command = Command(uid(), "close_set_aside", self.clock(), payload)
        return self.store.execute(snap.revision, command).result

    def close_from_copy(self, key: str) -> str:
        """A person checked a send that mail about the prospect keeps open. Rescan and close it
        from its Sent copy with every check of an automatic close but what came later."""
        row = self.checked().crm.outbox.get(key)
        if not row:
            raise CommandRejected("unknown outreach")
        if row.status not in OPEN:
            if row.status in (OutreachStatus.SENT, OutreachStatus.FAILED):
                return row.status
            raise CommandRejected("no attempt to close")
        confirmed = {key: "the attempt has a local receipt: run outcome"}
        self.sync(confirmed)
        status = self.store.read().crm.outbox[key].status
        if status in OPEN:
            raise CommandRejected(confirmed[key])
        return status

    def reconcile(self, key: str) -> str:
        # Acceptance remains a fact even after a profile change.
        snap = self.store.read()
        row = snap.crm.outbox.get(key)
        if not row:
            raise CommandRejected("unknown outreach")
        if row.status not in OPEN:
            return row.status
        command = Receipts(self.store.directory).outcome(row, self.clock())
        return self.store.execute(snap.revision, command).result["status"]

    def _lane_queue(self, snap: Snapshot, now: datetime) -> DailyQueue:
        return build_queue(
            snap.crm,
            self.rules,
            now,
            ghost_enabled=research.checkpoint.ghost_enabled(self.store.directory),
        ).for_lanes(automatic_report=self.report_mode is ReportMode.SEND)

    def dispatch(self, key: str) -> str:
        with (self.store.directory / "dispatch.lock").open("a+b") as lock:
            if not _try_lock(lock):
                raise CommandRejected("dispatch already running")
            return self._dispatch(key)

    def _dispatch(self, key: str) -> str:
        if not (self.store.directory / "active").is_file():
            raise CommandRejected("delivery suspended")
        self.sync()
        snap = self.checked()
        if not snap.crm.mailbox_synced_at:
            raise CommandRejected("mailbox scan left messages in quarantine")
        row = snap.crm.outbox.get(key)
        if not row or row.status != OutreachStatus.READY:
            raise CommandRejected("only a ready draft can be dispatched")
        lane = Lane.REPLIES if isinstance(row.purpose, (Reply, Referral)) else Lane.OUTREACH
        now = self.clock()
        queue = self._lane_queue(snap, now)
        selected = next((r for r in _rows(queue, lane) if r["preparedId"] == key), None)
        if not has_work(queue, lane) or not selected:
            raise CommandRejected("draft is not in the active queue")
        if selected.get("firstRecipient") and not follow_evidence(snap, selected):
            raise CommandRejected("missing original send evidence")
        journal = Receipts(self.store.directory)
        parent = journal.parent(snap.crm, row)
        request = Reserve(key, uuid4().hex, row.content_hash)
        result = self.store.execute(snap.revision, Command(uid(), "reserve", now, encode(request)))
        if result.replayed:
            raise CommandRejected("reservation replay")
        with self.store.guard(result.revision) as current:
            self.checked(current)
            sending = current.crm.outbox[key]
            if (
                sending.status != OutreachStatus.SENDING
                or sending.attempts[-1].id != request.attempt_id
                or not (self.store.directory / "active").is_file()
            ):
                raise CommandRejected("dispatch no longer authorized")
            # Recheck the window and freshness on the exact pre-reservation snapshot.
            reserve(snap.crm, request, self.clock())
            # The second evaluation has a later clock. Compare the immutable draft separately.
            if replace(sending, status=row.status, attempts=row.attempts) != row:
                raise CommandRejected("reserved draft changed")
            message = prepared(self.mail.sender, sending, parent)
            receipt = self.mail.send(message)
            journal.save(sending, receipt)
        return self.reconcile(key)

    def cycle(self, runtime: ModelRuntime) -> Outcome:
        def local_queue():
            return self._lane_queue(self.checked(), self.clock())

        def scan():
            self.sync()
            for row in self.checked().crm.outbox.values():
                if row.status in OPEN:
                    self.reconcile(row.id)
            snap = self.checked()
            now = self.clock()
            queue = self._lane_queue(snap, now)
            return research.with_sources(self.store, snap, now, queue)

        calls: list[RunResult] = []
        answers: list[RunResult] = []
        inside: list[Outcome] = []  # The lane whose work is running, while it runs.

        def metered(selected: Outcome, workdir: Path) -> RunResult:
            # A run that never reached the model spent nothing. That is known, not missing.
            inside.append(selected)
            result = perform(selected, workdir)
            inside.pop()
            answers.append(result)
            spent = calls[-1] if calls else RunResult(0, usage=Usage(0, 0, 0))
            return replace(result, usage=spent.usage, model=spent.model, effort=spent.effort)

        def perform(selected: Outcome, workdir: Path) -> RunResult:
            lane = selected.lane
            if lane == Lane.RESEARCH and selected.quota:
                return research.run(self, runtime, workdir, selected.quota, calls)
            snap = self.checked()
            queue = self._lane_queue(snap, self.clock())
            rows = _rows(queue, lane)
            if lane == Lane.OUTREACH and selected.band == Band.PRIORITY:
                # The last due follow-up may have disappeared since selection.
                rows = queue.details["followUps"]
            if not rows or not has_work(queue, lane):
                return NOTHING_PERMITTED
            row = rows[0]
            if lane == Lane.REPLIES:
                # An answer that still waits for an operator must not stop a ready one.
                row = next((r for r in rows if r["preparedId"]), row)
            key = row["preparedId"]
            if not key:
                if lane != Lane.OUTREACH:
                    return OPERATOR_REVIEW
                prospect = snap.crm.prospects[row["prospectId"]]
                if not prospect.dossier or not prospect.dossier.research.notes:
                    return RunResult(0, "BLOCKED: missing research")
                facts = prospect.dossier.research
                step = row.get("step", 1)
                labels = dict(queue.details["labels"]) if step == 1 else {}
                for dimension, arm in row.get("arms", {}).items():
                    labels[dimension] = {arm["label"]: arm["rule"]}
                evidence = follow_evidence(snap, row) if step > 1 else None
                if row.get("firstRecipient") and not evidence:
                    return RunResult(0, "BLOCKED: missing original send evidence")

                brief = Brief(
                    facts.notes,
                    facts.language,
                    step,
                    step == len(self.rules.profile.sequence.step_days),
                    labels,
                    evidence,
                    new_recipient=bool(row.get("firstRecipient")),
                )
                calendar = self.rules.profile.calendar
                now = self.clock()
                if not calendar.in_send_window(now):
                    return WINDOW_CLOSED
                timeout = min(LANES[lane][0], calendar.time_left(now, replies=False))
                result = runtime.run(brief.prompt(), workdir, timeout, None)
                calls.append(result)
                if result.returncode or result.blocked:
                    return result
                draft = proposal(result.stdout)
                key = uuid4().hex
                command = Command.parse_untrusted(
                    {
                        "commandId": uid(),
                        "type": draft.type,
                        "at": self.clock().isoformat(),
                        "payload": {
                            **encode(draft.payload),
                            "outreachId": key,
                            "prospectId": prospect.id,
                            "to": row["email"],
                            "step": step,
                        },
                    }
                )
                if lane != Lane.OUTREACH or command.type != "prepare_step":
                    raise CommandRejected("command forbidden for lane")
                self.checked()
                self.store.execute(snap.revision, command)
            self.dispatch(key)
            return RunResult(0)

        try:
            outcome = run_once(
                self.store.directory,
                self.profile,
                scan,
                runtime,
                self.clock,
                read_paused=local_queue,
                before_pause=lambda: run_report(self),
                perform=metered,
            )
        except Exception as error:
            # An error inside a lane's work is that lane's fault, not a fault everywhere.
            alert.watch(self, None, error, lane=inside[-1].lane if inside else None)
            raise
        alert.watch(self, outcome, waiting=bool(answers) and is_waiting(answers[-1]))
        return outcome
