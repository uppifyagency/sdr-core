"""Persisted first-contact experiments and their declaration payload."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime


def _identifier(value: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,30}", value):
        raise ValueError("expected 1 to 30 letters, digits or hyphens")


@dataclass(frozen=True)
class Variant:
    label: str
    rule: str

    def __post_init__(self) -> None:
        _identifier(self.label)
        if not 10 <= len(self.rule.strip()) <= 200:
            raise ValueError("variant rules require 10 to 200 characters")


@dataclass(frozen=True)
class DeclareExperiment:
    id: str
    dimension: str
    variants: tuple[Variant, ...]
    eligible: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _identifier(self.id)
        if not 2 <= len(self.variants) <= 3:
            raise ValueError("expected two or three variants")
        labels = {v.label.casefold() for v in self.variants}
        rules = {" ".join(v.rule.casefold().split()) for v in self.variants}
        if min(len(labels), len(rules)) != len(self.variants):
            raise ValueError("variant labels and rules must be distinct")


@dataclass(frozen=True)
class Assignment:
    segment: str
    label: str


@dataclass(frozen=True)
class Experiment:
    id: str
    dimension: str
    variants: tuple[Variant, ...]
    started_at: datetime
    closed_at: datetime | None = None
    assignments: Mapping[str, Assignment] = field(default_factory=dict)
