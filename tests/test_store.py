import json
import multiprocessing
import os
import random
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

import pytest

import sdr_core
from sdr_core.core.commands import Command, CommandIdReused, rebuild
from sdr_core.core.store import RevisionConflict, Store, StoreCorrupt, WriterBusy, WriterLease

WRITERS = 8
ROUNDS = 10
SRC = str(Path(sdr_core.__file__).resolve().parents[1])


def add(command_id, email, at="2026-12-12T10:00:00+00:00"):
    return Command.parse(
        {
            "commandId": command_id,
            "type": "add_prospect",
            "at": at,
            "payload": {"name": "Acme", "contacts": [{"email": email}]},
        }
    )


def race(directory, writer, barrier, outcomes, fresh):
    store = Store(Path(directory))
    for round_ in range(ROUNDS):
        if fresh:
            # Race the first lock acquisition in every round.
            store = Store(Path(directory) / f"round-{round_}")
        barrier.wait(timeout=30)
        key = f"w{writer}-r{round_}"
        try:
            store.execute(0 if fresh else round_, add(key, f"{key}@acme.example"))
            outcomes.put((round_, "ok"))
        except RevisionConflict:
            outcomes.put((round_, "conflict"))
        except Exception:
            outcomes.put((round_, traceback.format_exc()))


def run_race(directory, fresh):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(WRITERS)
    outcomes = context.Queue()
    writers = [
        context.Process(
            target=race, args=(str(directory), writer, barrier, outcomes, fresh), daemon=True
        )
        for writer in range(WRITERS)
    ]
    try:
        for process in writers:
            process.start()
        results = [outcomes.get(timeout=30) for _ in range(WRITERS * ROUNDS)]
        for process in writers:
            process.join(timeout=30)
            assert process.exitcode == 0
    finally:
        for process in writers:
            process.kill()
    for round_ in range(ROUNDS):
        assert sorted(o for r, o in results if r == round_) == ["conflict"] * (WRITERS - 1) + ["ok"]


def test_concurrent_writer_processes_commit_exactly_one_command_per_revision(tmp_path):
    run_race(tmp_path, fresh=False)
    snapshot = Store(tmp_path).read()
    assert snapshot.revision == ROUNDS
    assert len(snapshot.ledger) == ROUNDS
    assert rebuild(snapshot.ledger.values()) == snapshot.crm
    json.loads((tmp_path / "state.json").read_text())


def test_concurrent_first_writers_commit_exactly_one_command_per_new_directory(tmp_path):
    run_race(tmp_path, fresh=True)
    for round_ in range(ROUNDS):
        snapshot = Store(tmp_path / f"round-{round_}").read()
        assert (tmp_path / f"round-{round_}" / ".lock").stat().st_size == 0
        assert snapshot.revision == len(snapshot.ledger) == 1
        assert rebuild(snapshot.ledger.values()) == snapshot.crm


def child(script, directory):
    env = os.environ | {"PYTHONPATH": os.pathsep.join([SRC, os.environ.get("PYTHONPATH", "")])}
    return subprocess.Popen([sys.executable, "-c", script, str(directory)], env=env)


CRASH_BEFORE_REPLACE = """
import os, sys
from pathlib import Path
from sdr_core.core.commands import Command
from sdr_core.core.store import Store

os.replace = lambda *args: os._exit(9)
Store(Path(sys.argv[1])).execute(1, Command.parse({
    "commandId": "crash", "type": "add_prospect", "at": "2026-12-12T10:00:00+00:00",
    "payload": {"name": "Beta", "contacts": [{"email": "b@beta.example"}]},
}))
"""


def test_crash_before_replace_keeps_the_previous_state_and_the_next_write_cleans_up(tmp_path):
    store = Store(tmp_path)
    store.execute(0, add("c1", "a@acme.example"))
    before = store.read()

    assert child(CRASH_BEFORE_REPLACE, tmp_path).wait(timeout=30) == 9

    assert store.read() == before
    assert list(tmp_path.glob(".state.*.tmp"))
    executed = store.execute(1, add("c2", "b@beta.example"))
    assert executed.revision == 2
    assert not list(tmp_path.glob(".state.*.tmp"))
    assert store.read().revision == 2


WRITE_FOREVER = """
import sys, uuid
from pathlib import Path
from sdr_core.core.commands import Command
from sdr_core.core.store import RevisionConflict, Store

store = Store(Path(sys.argv[1]))
while True:
    key = uuid.uuid4().hex
    command = Command.parse({
        "commandId": key, "type": "add_prospect", "at": "2026-12-12T10:00:00+00:00",
        "payload": {"name": key, "contacts": [{"email": key + "@acme.example"}]},
    })
    try:
        store.execute(store.read().revision, command)
    except RevisionConflict:
        pass
"""


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX only")
def test_sigkill_at_random_moments_never_leaves_an_inconsistent_store(tmp_path):
    store = Store(tmp_path)
    rng = random.Random(7)
    for _ in range(20):
        start = store.read().revision
        process = child(WRITE_FOREVER, tmp_path)
        deadline = time.monotonic() + 30
        while store.read().revision == start:
            assert process.poll() is None, "writer exited on its own"
            assert time.monotonic() < deadline, "writer made no progress"
            time.sleep(0.005)
        time.sleep(rng.uniform(0, 0.03))
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)

        snapshot = store.read()
        assert snapshot.revision == len(snapshot.ledger)
        assert rebuild(snapshot.ledger.values()) == snapshot.crm
    assert store.read().revision >= 20


def test_missing_file_reads_as_empty_and_is_not_created(tmp_path):
    snapshot = Store(tmp_path).read()
    assert snapshot.revision == 0
    assert snapshot.updated_at is None
    assert not snapshot.crm.prospects
    assert not (tmp_path / "state.json").exists()


def test_replay_at_a_stale_revision_returns_the_stored_result_without_writing(tmp_path):
    store = Store(tmp_path)
    first = store.execute(0, add("c1", "a@acme.example"))
    store.execute(1, add("c2", "b@beta.example"))
    state_bytes = (tmp_path / "state.json").read_bytes()
    backups = sorted((tmp_path / "backups").iterdir())

    again = store.execute(0, add("c1", "a@acme.example"))

    assert again.replayed
    assert again.result == first.result
    assert again.revision == 2
    assert (tmp_path / "state.json").read_bytes() == state_bytes
    assert sorted((tmp_path / "backups").iterdir()) == backups


def test_stale_revision_and_reused_id_change_nothing(tmp_path):
    store = Store(tmp_path)
    store.execute(0, add("c1", "a@acme.example"))
    state_bytes = (tmp_path / "state.json").read_bytes()
    with pytest.raises(RevisionConflict):
        store.execute(0, add("c2", "b@beta.example"))
    with pytest.raises(CommandIdReused):
        store.execute(1, add("c1", "other@acme.example"))
    assert (tmp_path / "state.json").read_bytes() == state_bytes


def test_each_commit_backs_up_the_previous_revision(tmp_path):
    store = Store(tmp_path)
    store.execute(0, add("c1", "a@acme.example"))
    revision_one = (tmp_path / "state.json").read_bytes()
    store.execute(1, add("c2", "b@beta.example"))
    assert (tmp_path / "backups" / "state-r000001.json").read_bytes() == revision_one


def test_unreadable_state_is_reported_as_corrupt(tmp_path):
    (tmp_path / "state.json").write_text('{"schemaVersion": 1, "revision": "x"}')
    with pytest.raises(StoreCorrupt, match=r"\$\.revision"):
        Store(tmp_path).read()


def test_second_writer_lease_is_refused_until_the_first_closes(tmp_path):
    with WriterLease(tmp_path), pytest.raises(WriterBusy):
        WriterLease(tmp_path)
    WriterLease(tmp_path).close()
