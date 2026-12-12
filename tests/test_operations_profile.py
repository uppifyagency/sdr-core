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
