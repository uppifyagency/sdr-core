import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_core.core.codec import decode, encode
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.research import load_dossier_policy
from sdr_core.core.segments import load_registry
from sdr_core.profile import load_profile

EXAMPLE = Path("profiles/corvino-labs")


def test_capture_without_paths_comments_or_extra_files(tmp_path):
    directory = shutil.copytree(EXAMPLE, tmp_path / "secret-path")
    (directory / ".env").write_text("private-key")
    with (directory / "profile.toml").open("a") as stream:
        stream.write("\n# private-key\n")
    rules = OperationsProfile.load(directory)
    assert rules == OperationsProfile.load(EXAMPLE)
    assert "private-key" not in rules.document and "secret-path" not in rules.document
    restored = decode(OperationsProfile, encode(rules))
    assert restored.profile == load_profile(directory)
    assert restored.dossier == load_dossier_policy(directory)
    assert restored.registry == load_registry(directory, restored.profile)
    with pytest.raises(ValueError):
        replace(rules, version=2)
    with pytest.raises(ValueError):
        replace(rules, document=rules.document + " ")


@pytest.mark.parametrize("kind", ["configure_operations", "configure_sending"])
def test_model_input_cannot_replace_rules(kind):
    from sdr_core.core.commands import Command

    rules = OperationsProfile.load(EXAMPLE)
    with pytest.raises(ValueError, match="administrator"):
        Command.parse_untrusted(
            dict(commandId="event", type=kind, at="2027-01-01T10:00:00Z", payload=encode(rules))
        )


def test_sending_only_ledger_reconstructs_receipts_but_cannot_reserve_live():
    from test_sequence import BUYER, POLICY, local

    from sdr_core.core.commands import Command, LedgerEntry, apply, fingerprint, rebuild
    from sdr_core.core.model import CommandId, CommandRejected
    from sdr_core.core.sequence import content_hash

    at = local("2027-02-01 10:00")
    entries = []

    def record(kind, payload, result):
        cmd = Command(CommandId(kind), kind, at, payload)
        entries.append(LedgerEntry(cmd, fingerprint(cmd), result, len(entries) + 1))
        return cmd

    record("configure_sending", encode(POLICY), {"configured": True})
    record("add_prospect", dict(name="Acme", contacts=[dict(email=BUYER)]), {})
    pid = next(iter(rebuild(entries).prospects))
    digest = content_hash(BUYER, "Hello", "History")
    record(
        "prepare_step",
        dict(outreachId="old", prospectId=pid, to=BUYER, step=1, subject="Hello", body="History"),
        dict(outreachId="old", contentHash=digest, status="ready", subject="Hello"),
    )
    record("record_mailbox_sync", dict(syncedAt=at.isoformat()), {})
    before = rebuild(entries)
    reserve = record(
        "reserve",
        dict(outreachId="old", attemptId="attempt", contentHash=digest),
        dict(outreachId="old", attemptId="attempt", status="sending"),
    )
    with pytest.raises(CommandRejected, match="operations profile"):
        apply(before, {}, reserve, 5)
    record(
        "outcome",
        dict(
            outreachId="old",
            attemptId="attempt",
            outcome="sent",
            receipt=dict(providerId="receipt", acceptedAt=at.isoformat(), threadId="thread"),
        ),
        {},
    )
    crm = rebuild(decode(LedgerEntry, encode(entry)) for entry in entries)
    assert crm.outbox["old"].receipt.provider_id == "receipt"
    assert crm.outbox["old"].attempts[0].outcome == "sent"
    assert crm.operations is None and crm.outbox["old"].body == "History"
