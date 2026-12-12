"""Valid sample values shared by the research, segment and prospecting tests."""

from datetime import UTC, datetime

from sdr_core.core.model import Notes, Persona, Research

AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def notes(**changes) -> Notes:
    return Notes(
        **{
            "read": "They opened a second dining room under a stone vault",
            "for_whom": "the owner, who answers reviews himself",
            "details": ("a vaulted ceiling", "long shared tables"),
        }
        | changes
    )


def research(**changes) -> Research:
    return Research(
        **{
            "what_they_do": "A family restaurant with two dining rooms and a wine bar.",
            "hook": "A review from last month says the new room is too loud to talk.",
            "persona": Persona(role="owner", name="Ada"),
            "language": "en",
            "angle": "Quiet the new room without touching the vault.",
            "material": "Photos of both rooms on their own site, gallery page.",
            "current_solution": "No acoustic panels in any photo of the gallery or reviews.",
            "notes": notes(),
            "sources": ("https://news.example/new-room", "https://bistro.example/gallery"),
        }
        | changes
    )
