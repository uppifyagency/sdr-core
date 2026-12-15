"""Temporary diagnostic for the Windows store race. Removed before merge.

Part 1 prints the exact exception each candidate call raises, so the repr seen
in the failed run can be matched to one call.
Part 2 races fresh lock files and counts where each exception comes from.
"""

import collections
import multiprocessing
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

from sdr_core.core import store

WRITERS = 8


def show(label, action):
    try:
        print(f"PROBE {label}: ok {action()!r}", flush=True)
    except Exception as error:
        winerror = getattr(error, "winerror", None)
        print(f"PROBE {label}: {error!r} winerror={winerror}", flush=True)


def probes(directory):
    import msvcrt

    def write_into_locked_byte():
        path = directory / "p1.lock"
        with store._lock(path, blocking=True), path.open("r+b") as other:
            other.write(b"1")
            other.flush()

    def append_while_locked():
        path = directory / "p1b.lock"
        with store._lock(path, blocking=True), path.open("a+b") as other:
            other.write(b"1")
            other.flush()

    def replace_over_open_file():
        target = directory / "p2.json"
        target.write_bytes(b"{}")
        source = directory / "p2.tmp"
        source.write_bytes(b"{}")
        with target.open("rb"):
            os.replace(source, target)

    def blocking_lock_times_out():
        path = directory / "p3.lock"
        started = time.monotonic()
        try:
            with store._lock(path, blocking=True), store._lock(path, blocking=True):
                pass
        finally:
            print(f"PROBE blocking wait lasted {time.monotonic() - started:.1f}s", flush=True)

    def lock_past_end_of_empty_file():
        path = directory / "p4.lock"
        with path.open("a+b") as first, path.open("a+b") as second:
            msvcrt.locking(first.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                msvcrt.locking(second.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                return f"size={path.stat().st_size} second handle refused: {error!r}"
            return f"size={path.stat().st_size} SECOND HANDLE ALSO LOCKED"

    def read_open_while_locked():
        path = directory / "p5.lock"
        with store._lock(path, blocking=True):
            return path.read_bytes()

    show("write into the locked byte", write_into_locked_byte)
    show("append past the locked byte", append_while_locked)
    show("os.replace over an open file", replace_over_open_file)
    show("lock one byte past the end of an empty file", lock_past_end_of_empty_file)
    show("read the locked byte from another handle", read_open_while_locked)
    show("blocking lock that never frees", blocking_lock_times_out)


def racer(directory, iterations, barrier, outcomes):
    tally = collections.Counter()
    for iteration in range(iterations):
        path = Path(directory) / f"fresh-{iteration}.lock"
        barrier.wait(timeout=60)
        try:
            held = store._lock(path, blocking=False)
        except Exception as error:
            frame = traceback.extract_tb(error.__traceback__)[-1]
            tally[f"{error!r} at store.py:{frame.lineno} `{frame.line}`"] += 1
        else:
            time.sleep(0.002)
            held.close()
            tally["locked"] += 1
    outcomes.put(tally)


def stress(directory, iterations):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(WRITERS)
    outcomes = context.Queue()
    workers = [
        context.Process(target=racer, args=(str(directory), iterations, barrier, outcomes))
        for _ in range(WRITERS)
    ]
    for worker in workers:
        worker.start()
    total = collections.Counter()
    for _ in workers:
        total += outcomes.get(timeout=600)
    for worker in workers:
        worker.join(timeout=60)
    print(f"STRESS {WRITERS} processes x {iterations} fresh lock files", flush=True)
    for key, count in total.most_common():
        print(f"STRESS {count:7d}  {key}", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        if os.name == "nt":
            probes(Path(scratch))
        stress(Path(scratch), int(sys.argv[1]))
