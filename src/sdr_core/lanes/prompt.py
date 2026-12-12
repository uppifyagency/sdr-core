"""Bind packaged instructions to the validated profile and one scheduled lane."""

import re
from datetime import timedelta
from operator import attrgetter
from pathlib import Path

from sdr_core.profile import Profile

from .queue import Lane

SKILLS = Path(__file__).parent.parent / "skills"
LANES = {
    Lane.REPLIES: (timedelta(minutes=15), ("handle-replies", "voice")),
    Lane.OUTREACH: (timedelta(minutes=15), ("first-contact", "clean-sending", "voice")),
    Lane.RESEARCH: (timedelta(minutes=20), ("research-account", "find-prospects")),
}


def instructions(profile: Profile, lane: Lane) -> str:
    def field(match: re.Match[str]) -> str:
        value = attrgetter(match[1])(profile)
        if isinstance(value, frozenset):
            value = sorted(value)
        if isinstance(value, tuple | list):
            return ", ".join(map(str, value))
        return str(value)

    _, skills = LANES[lane]
    paths = [SKILLS / "AGENTS.md", *(SKILLS / name / "SKILL.md" for name in skills)]
    text = "\n\n".join(path.read_text(encoding="utf-8") for path in paths)
    name = "contacts" if lane == Lane.OUTREACH else lane.value
    return (
        re.sub(r"\{\{profile\.([a-z_.]+)\}\}", field, text)
        + f"\n\nScheduled lane: {name} ({lane.value}). Do only this lane. "
        "If the CRM is unavailable, start your answer with BLOCKED. Never send mail directly.\n"
    )
