"""A repeatable, isolated rehearsal. Only the built-in fictional brief can go off-machine."""

import json
from datetime import UTC, datetime

from sdr_core.adapters.runtime import FakeRuntime, RunResult
from sdr_core.core.codec import encode
from sdr_core.core.commands import Command
from sdr_core.core.model import CommandId, Notes
from sdr_core.core.operations_profile import OperationsProfile
from sdr_core.core.store import Store

from .draft import Brief
from .runtime import RehearsalRuntime

NOW = datetime(2027, 2, 1, 9, tzinfo=UTC)
NOTES = Notes(
    "Glass Bay opened a second dining room.",
    "The restaurant owner",
    ("A vaulted ceiling", "Long shared tables"),
)
LABELS = {
    "opening": {
        "fact": "Open with a specific observation from the research.",
        "question": "Open with a question about the room.",
    },
    "subject": {"detail": "Name a detail of the space.", "question": "Ask one short question."},
    "closing": {
        "permission": "Ask permission to send a suggestion.",
        "question": "Ask about the prospect's experience.",
    },
}


class DemoRuntime(RehearsalRuntime):
    def run(self, prompt, workdir, timeout, effort=None):
        expected = Brief(NOTES, "en", 1, False, LABELS).prompt()
        if prompt != expected:
            raise ValueError("remote rehearsal requires the built-in example")
        return super().run(expected, workdir, timeout, effort)


def _copy(**payload) -> RunResult:
    return RunResult(0, json.dumps({"type": "prepare_step", "payload": payload}))


class OfflineRuntime(FakeRuntime):
    """Match only the three fictional example briefs. Other work needs a local draft."""

    def run(self, prompt, workdir, timeout, effort=None):
        first = super().run(prompt, workdir, timeout, effort)
        if prompt == Brief(NOTES, "en", 1, False, LABELS).prompt():
            return first
        if prompt == Brief(NOTES, "en", 2, False, {}).prompt():
            return _copy(body="Could I send a sketch showing where panels fit below the vault?")
        if prompt == Brief(NOTES, "en", 3, True, {}).prompt():
            farewell = "This is my last note about the dining room."
            return _copy(body=farewell + " Thank you for your time.", farewell=farewell)
        return RunResult(0, "BLOCKED: prepare the message locally")


def offline():
    return OfflineRuntime(
        _copy(
            subject="the vaulted room",
            body="Long tables under a vault can make conversation hard. "
            "May I send a suggestion for quieter lunches?",
            labels={"opening": "fact", "subject": "detail", "closing": "permission"},
        )
    )


def seed(store: Store, rules: OperationsProfile):
    def write(kind, payload):
        return store.execute(
            store.read().revision, Command(CommandId("demo:" + kind), kind, NOW, payload)
        )

    write("configure_operations", encode(rules))
    pid = write(
        "add_prospect",
        {
            "name": "Glass Bay",
            "contacts": [{"email": "pat@glass-bay.example"}],
            "country": "IT",
            "segment": "restaurants",
        },
    ).result["prospectId"]
    write(
        "record_dossier",
        {
            "prospectId": pid,
            "research": {
                "whatTheyDo": "A family restaurant with two dining rooms.",
                "hook": "Diners find it difficult to talk across the new tables.",
                "persona": {"role": "owner"},
                "language": "en",
                "angle": "Reduce echo while keeping the vault visible.",
                "material": "Photographs of the ceiling in the opening announcement.",
                "currentSolution": "The photographs show bare stone with no absorbers.",
                "notes": encode(NOTES),
                "sources": ["https://glass-bay.example/rooms", "https://press.example/opening"],
            },
            "choices": {
                "rooms": "seen",
                "need": "uncovered",
                "timing": "now",
                "budget": "hint",
                "access": "decision_maker",
            },
        },
    )
