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

from .queue import Lane

LEDGER = "runs.jsonl"
UNKNOWN = "(unknown)"
COUNTERS = ("input", "cached", "output", "netInput")
_LABEL = re.compile(r"[\w.:/\[\]@+-]{1,120}", re.ASCII)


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


def append(directory: Path, record: RunRecord) -> None:
    """The caller holds the cycle lock, so rows never interleave."""
    handle = os.open(directory / LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with open(handle, "a", encoding="utf-8") as out:
        out.write(json.dumps(encode(record)) + "\n")


def instant(value: object) -> datetime | None:
    """A timestamp with an explicit offset, otherwise None."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return stamp if stamp.utcoffset() is not None else None


def _weight(row: dict) -> tuple[bool, bool, int]:
    usage = row.get("usage")
    counters = usage.values() if isinstance(usage, dict) else ()
    known = sum(value is not None for value in (*row.values(), *counters))
    return row.get("status") != RunStatus.RUNNING, row.get("finishedAt") is not None, known


def _concludes(first: dict, second: dict) -> bool:
    """The start row and the final row of one run are its history, not a conflict."""
    return (
        first.get("status") == RunStatus.RUNNING
        and first.get("finishedAt") is None
        and second.get("status") != RunStatus.RUNNING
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
        if isinstance(value, str) and (
            value in set(allowed) if allowed else _LABEL.fullmatch(value)
        ):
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
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    anomalies: list[JsonObject] = []
    chosen: dict[str, tuple[dict, int]] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            anomalies.append({"type": "unreadable", "line": number})
            continue
        run_id = row.get("id")
        if not isinstance(run_id, str) or not _LABEL.fullmatch(run_id):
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
