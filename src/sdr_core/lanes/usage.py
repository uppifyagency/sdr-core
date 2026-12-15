"""Run ledger and its reader. One typed row per run, never prompts or model text."""

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from sdr_core.adapters.runtime.base import FailureClass, Usage, count
from sdr_core.core.codec import JsonObject, encode

from .queue import Lane, _unique_keys

LEDGER = "runs.jsonl"
UNKNOWN = "(unknown)"
COUNTERS = ("input", "cached", "output", "netInput")
# Identifiers only: no spaces and no address characters, so free text cannot pass.
_LABEL = re.compile(r"[\w.:/\[\]-]{1,64}", re.ASCII)
LABELS = ("requestedModel", "effectiveModel", "effectiveEffort")


class RunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class RunRecord:
    """A failed start keeps the attempted lane and its failed status."""

    id: str
    lane: Lane
    started_at: datetime
    status: RunStatus
    finished_at: datetime | None = None
    failure: FailureClass | None = None
    requested_model: str | None = None
    effective_model: str | None = None
    effective_effort: str | None = None
    usage: Usage | None = None


def label(value: object) -> str | None:
    """A model or effort name as an identifier, otherwise None."""
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


def reported(value: object) -> Usage | None:
    """Counters a runtime reported, with anything that is not a count dropped."""
    if not isinstance(value, Usage):
        return None
    return Usage(count(value.input), count(value.cached), count(value.output))


def append(directory: Path, record: RunRecord) -> None:
    """The caller holds the cycle lock, so rows never interleave."""
    path = directory / LEDGER
    line = json.dumps(encode(record)).encode() + b"\n"
    torn = False
    if path.exists() and path.stat().st_size:
        with path.open("rb") as existing:
            existing.seek(-1, os.SEEK_END)
            torn = existing.read(1) != b"\n"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    with open(os.open(path, flags, 0o600), "ab") as out:
        # A row cut short by a crash must not swallow the next one.
        out.write(b"\n" + line if torn else line)


def instant(value: object) -> datetime | None:
    """A timestamp with an explicit offset, otherwise None."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return stamp if stamp.utcoffset() is not None else None


def _concluded(row: dict) -> bool:
    status = row.get("status")
    final = isinstance(status, str) and status in set(RunStatus) - {RunStatus.RUNNING}
    return final and instant(row.get("finishedAt")) is not None


def _weight(row: dict) -> tuple[bool, int]:
    """Concluded first, then the number of valid known fields. Anything else weighs nothing."""
    usage = row.get("usage")
    counters = [count(usage.get(name)) for name in COUNTERS[:3]] if isinstance(usage, dict) else []
    known = [
        *(instant(row.get(key)) for key in ("startedAt", "finishedAt")),
        *(
            (isinstance(row.get(key), str) and row[key] in set(kind)) or None
            for key, kind in (("lane", Lane), ("status", RunStatus), ("failure", FailureClass))
        ),
        *(label(row.get(key)) for key in LABELS),
    ]
    return _concluded(row), sum(value is not None for value in (*known, *counters))


def _concludes(first: dict, second: dict) -> bool:
    """The start row and the final row of one run are its history, not a conflict."""
    return (
        first.get("status") == RunStatus.RUNNING
        and first.get("finishedAt") is None
        and first.get("usage") is None
        and _concluded(second)
        and all(first.get(k) == second.get(k) for k in ("lane", "startedAt", "requestedModel"))
    )


def _tokens(row: dict, run_id: str, anomalies: list[JsonObject]) -> JsonObject:
    raw = row.get("usage")
    if not isinstance(raw, dict):
        if raw is not None:
            anomalies.append({"type": "invalidTokens", "id": run_id})
        return dict.fromkeys(COUNTERS)
    values: JsonObject = {name: count(raw.get(name)) for name in COUNTERS[:3]}
    if any(raw.get(name) is not None and values[name] is None for name in values):
        anomalies.append({"type": "invalidTokens", "id": run_id})
    net = None
    if values["input"] is not None and values["cached"] is not None:
        if values["cached"] > values["input"]:
            anomalies.append({"type": "cachedOverInput", "id": run_id})
            values["cached"] = None
        else:
            net = values["input"] - values["cached"]
    return {**values, "netInput": net}


def _public(row: dict, started: datetime, anomalies: list[JsonObject]) -> JsonObject:
    """Copy allowlisted fields only. Anything else in a row never reaches the output."""
    run_id = row["id"]

    def field(key: str, allowed: type[StrEnum] | None = None) -> str | None:
        value = row.get(key)
        if value is None:
            return None
        if isinstance(value, str) and (value in set(allowed) if allowed else label(value)):
            return value
        anomalies.append({"type": "invalidField", "id": run_id, "field": key})
        return None

    seconds = None
    finished = instant(row.get("finishedAt"))
    if finished is not None and finished >= started:
        seconds = round((finished - started).total_seconds(), 1)
    elif row.get("finishedAt") is not None:
        anomalies.append({"type": "invalidField", "id": run_id, "field": "finishedAt"})
        finished = None
    return {
        "id": run_id,
        "lane": field("lane", Lane),
        "startedAt": started.isoformat(),
        "finishedAt": finished.isoformat() if finished else None,
        "status": field("status", RunStatus),
        "failure": field("failure", FailureClass),
        "requestedModel": field("requestedModel"),
        "effectiveModel": field("effectiveModel"),
        "effectiveEffort": field("effectiveEffort"),
        "seconds": seconds,
        **_tokens(row, run_id, anomalies),
    }


def _total(rows: list[JsonObject]) -> JsonObject:
    """Sum known counters only. A missing counter is counted as missing, never as zero."""
    result: JsonObject = {
        "runs": len(rows),
        "withUsage": sum(row["netInput"] is not None for row in rows),
        "statuses": dict(Counter(row["status"] or UNKNOWN for row in rows)),
    }
    missing: JsonObject = {}
    for name in (*COUNTERS, "seconds"):
        known = [row[name] for row in rows if row[name] is not None]
        result[name] = (
            (round(sum(known), 1) if name == "seconds" else sum(known)) if known else None
        )
        if name != "seconds":
            missing[name] = len(rows) - len(known)
    return result | {"missing": missing}


def read_usage(
    directory: Path, start: datetime | None = None, end: datetime | None = None
) -> JsonObject:
    """Runs started in [start, end), totals per lane and anomalies named by line and ID."""
    for bound in (start, end):
        if bound is not None and bound.utcoffset() is None:
            raise ValueError("--from and --to need a UTC offset")
    if start is not None and end is not None and start >= end:
        raise ValueError("--to must be later than --from")
    path = directory / LEDGER
    text = path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
    anomalies: list[JsonObject] = []
    chosen: dict[str, tuple[dict, int]] = {}
    # Split on the row delimiter only, so line numbers match the file.
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            row = None
        if not isinstance(row, dict):
            anomalies.append({"type": "unreadable", "line": number})
            continue
        run_id = row.get("id")
        if label(run_id) is None:
            anomalies.append({"type": "missingId", "line": number})
            continue
        if run_id not in chosen:
            chosen[run_id] = (row, number)
            continue
        previous, origin = chosen[run_id]
        if previous == row:
            continue
        if not _concludes(previous, row) and not _concludes(row, previous):
            anomalies.append({"type": "conflict", "id": run_id, "lines": [origin, number]})
        if _weight(row) > _weight(previous):
            chosen[run_id] = (row, number)

    runs = []
    for run_id, (row, number) in chosen.items():
        started = instant(row.get("startedAt"))
        if started is None:
            anomalies.append({"type": "invalidStart", "id": run_id, "line": number})
        elif (start is None or started >= start) and (end is None or started < end):
            runs.append((started, run_id, _public(row, started, anomalies)))
    rows = [row for _, _, row in sorted(runs, key=lambda run: run[:2])]
    lanes: dict[str, list[JsonObject]] = {}
    for row in rows:
        lanes.setdefault(row["lane"] or UNKNOWN, []).append(row)
    return {
        "schema": "sdr-usage/1",
        "from": start.isoformat() if start else None,
        "to": end.isoformat() if end else None,
        "runs": rows,
        "total": _total(rows),
        "lanes": {lane: _total(lanes[lane]) for lane in sorted(lanes)},
        "anomalies": anomalies,
    }
