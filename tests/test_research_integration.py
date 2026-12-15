"""Command replay, profile verification and first-contact admission at the JSON boundary."""

import json
import shutil
from pathlib import Path

import pytest
from samples import AT, research

from sdr_core.cli import main
from sdr_core.core.codec import DecodeError, decode, encode
from sdr_core.core.commands import Command, apply, rebuild
from sdr_core.core.model import CommandRejected, CrmState
from sdr_core.core.research import first_step_refusal, load_dossier_policy, to_research
from sdr_core.core.segments import load_registry
from sdr_core.profile import load_profile

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "profiles/corvino-labs"


def command(key, kind, **payload):
    return Command.parse({"commandId": key, "type": kind, "at": AT.isoformat(), "payload": payload})


def add(key):
    return command(
        key,
        "add_prospect",
        name="Cafe",
        country="IT",
        segment="restaurants",
        contacts=[{"email": f"{key}@cafe.example"}],
    )


def test_rebuild_keeps_both_records_after_adding_another_prospect():
    initial = apply(CrmState(), {}, add("first"), 1)
    pid = initial.result["prospectId"]
    choices = dict(
        rooms="seen", need="uncovered", timing="now", budget="hint", access="decision_maker"
    )
    payload = dict(prospectId=pid, research=encode(research()), choices=choices)
    dossier = command("research", "record_dossier", **payload)
    block = command(
        "block",
        "record_prospecting",
        day=AT.date().isoformat(),
        market="italy",
        region="Emilia-Romagna",
        prospectIds=[pid],
        evidence="Trade press",
    )
    state = initial
    for revision, event in enumerate([dossier, block, add("second")], 2):
        state = apply(state.crm, state.ledger, event, revision)
    assert state.crm == rebuild(state.ledger.values()) == decode(CrmState, encode(state.crm))
    assert state.crm.prospecting[0].prospect_ids == (pid,)
    policy = load_dossier_policy(EXAMPLE)
    registry = load_registry(EXAMPLE, load_profile(EXAMPLE))
    assert first_step_refusal(policy, registry, state.crm.prospects[pid], AT) is None

    snapshot = encode(state.crm)
    del snapshot["prospects"][pid]["dossier"]["research"]["notes"]
    incomplete = decode(CrmState, snapshot)
    assert pid in to_research(policy, incomplete, AT)
    assert first_step_refusal(policy, registry, incomplete.prospects[pid], AT)
    del payload["research"]["notes"]
    with pytest.raises(CommandRejected, match="notes"):
        apply(initial.crm, initial.ledger, command("missing", "record_dossier", **payload), 2)


def test_invalid_local_day_fails_at_payload_path():
    invalid = command(
        "bad",
        "record_prospecting",
        day="2026-02-29",
        market="italy",
        region="Lazio",
        prospectIds=[],
        evidence="Press",
    )
    with pytest.raises(DecodeError, match=r"payload\.day"):
        apply(CrmState(), {}, invalid, 1)


@pytest.mark.parametrize("problem", ["quota", "unknown segment", "maximum points"])
def test_verify_rejects_each_profile_error_independently(tmp_path, capsys, problem):
    directory = shutil.copytree(EXAMPLE, tmp_path / "profile")
    if problem == "quota":
        path = directory / "segments/workspaces.json"
        path.write_text(path.read_text().replace("0.4", "0.3"))
    elif problem == "unknown segment":
        path = directory / "proofs.json"
        proofs = json.loads(path.read_text())
        proofs[0]["excluded_for"] = ["missing"]
        path.write_text(json.dumps(proofs))
    else:
        path = directory / "dossier.toml"
        path.write_text(path.read_text().replace("seen = 2", "seen = 1"))
    assert main(["verify", "--root", str(ROOT), "--profile", str(directory)]) == 1
    assert problem in capsys.readouterr().out
