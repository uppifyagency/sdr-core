"""On-disk store: one state.json per data directory, changed only through commands."""

import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.commands import Command, Ledger, apply, replay
from sdr_core.core.model import CrmState

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class Snapshot:
    revision: int = 0
    updated_at: datetime | None = None
    crm: CrmState = field(default_factory=CrmState)
    ledger: Ledger = field(default_factory=dict)


def _restore_received_at(snapshot: Snapshot) -> Snapshot:
    """Older snapshots lack the time the CRM first saw each message."""
    if all(message.received_at is not None for message in snapshot.crm.messages.values()):
        return snapshot

    messages = dict(snapshot.crm.messages)
    # As in rebuild, the first accepted ingest wins even if a duplicate has an earlier clock.
    for entry in sorted(snapshot.ledger.values(), key=lambda entry: entry.revision):
        command = entry.command
        if command.type != "ingest_message":
            continue
        key = command.payload.get("id")
        message = messages.get(key) if isinstance(key, str) else None
        if message is not None and message.received_at is None:
            messages[message.id] = replace(message, received_at=command.at)
    return replace(snapshot, crm=replace(snapshot.crm, messages=messages))


@dataclass(frozen=True)
class Executed:
    revision: int
    result: JsonObject
    replayed: bool


class RevisionConflict(RuntimeError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(
            f"revision {expected} is stale, the store is at revision {actual}; "
            "re-read the state and retry the same command"
        )
        self.expected = expected
        self.actual = actual


class StoreCorrupt(RuntimeError):
    pass


class WriterBusy(RuntimeError):
    pass


def _lock(path: Path, blocking: bool) -> BinaryIO:
    """Open `path` and hold an exclusive lock on it until the returned file is closed."""
    file = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            # Windows locks a byte range and accepts one past the end of the file, so the
            # lock file stays empty. Writing a byte to lock fails with errno 13 when another
            # process already holds the lock on that byte.
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        file.close()
        raise
    return file


class Store:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "state.json"

    def read(self) -> Snapshot:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return Snapshot()
        try:
            document = json.loads(raw)
            if not isinstance(document, dict) or document.pop("schemaVersion", None) != 1:
                raise ValueError(f"schemaVersion must be {SCHEMA_VERSION}")
            # Free-text imports carry no evidence. Keep them out of the qualification count.
            crm = document.get("crm")
            deals = crm.get("deals") if isinstance(crm, dict) else None
            if isinstance(deals, dict):
                for deal in deals.values():
                    facts = deal.get("qualification") if isinstance(deal, dict) else None
                    if (
                        isinstance(facts, dict)
                        and facts
                        and all(isinstance(v, str) for v in facts.values())
                    ):
                        if "historicalQualification" in deal:
                            raise ValueError("ambiguous historical qualification")
                        deal["historicalQualification"] = deal.pop("qualification")
            return _restore_received_at(decode(Snapshot, document))
        except ValueError as error:
            raise StoreCorrupt(f"{self.path} is unreadable: {error}") from None

    @contextmanager
    def guard(self, revision: int) -> Iterator[Snapshot]:
        """Fence a reserved external action against concurrent CRM writes. Do not nest writes."""
        with _lock(self.directory / ".lock", blocking=True):
            current = self.read()
            if current.revision != revision:
                raise RevisionConflict(revision, current.revision)
            yield current

    def execute(self, revision: int, command: Command) -> Executed:
        self.directory.mkdir(parents=True, exist_ok=True)
        with _lock(self.directory / ".lock", blocking=True):
            for stale in self.directory.glob(".state.*.tmp"):
                stale.unlink()
            snapshot = self.read()
            previous = replay(snapshot.ledger, command)
            if previous is not None:
                return Executed(snapshot.revision, previous, replayed=True)
            if revision != snapshot.revision:
                raise RevisionConflict(revision, snapshot.revision)
            applied = apply(snapshot.crm, snapshot.ledger, command, snapshot.revision + 1)
            committed = Snapshot(
                snapshot.revision + 1, datetime.now(UTC), applied.crm, applied.ledger
            )
            self._commit(committed)
            return Executed(committed.revision, applied.result, replayed=False)

    def _commit(self, snapshot: Snapshot) -> None:
        if self.path.exists():
            backups = self.directory / "backups"
            backups.mkdir(exist_ok=True)
            shutil.copyfile(self.path, backups / f"state-r{snapshot.revision - 1:06d}.json")
        encoded = encode(snapshot)
        assert isinstance(encoded, dict)
        document = json.dumps(
            {"schemaVersion": SCHEMA_VERSION, **encoded},
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        fd, temporary = tempfile.mkstemp(prefix=".state.", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(document.encode())
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        if os.name != "nt":
            directory = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


class WriterLease:
    """Lets one long-running writer (the HTTP server) own a data directory."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            self._file = _lock(directory / ".writer.lock", blocking=False)
        except OSError:
            raise WriterBusy(f"another server already writes to {directory}") from None

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> "WriterLease":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
