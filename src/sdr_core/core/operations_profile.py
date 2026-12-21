"""Versioned operating rules. Replay never reads the profile directory or TOML comments."""

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from datetime import date, time
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from sdr_core.profile import Profile, ProfileError, parse_profile

if TYPE_CHECKING:
    from sdr_core.core.research import DossierPolicy
    from sdr_core.core.segments import Registry


def _scalar(value: object) -> str:
    if isinstance(value, time):
        if value.second or value.microsecond:
            return value.isoformat()
        return value.strftime("%H:%M")
    if type(value) is date:
        return value.isoformat()
    raise ValueError("expected a local time or date")


def _digest(version: int, document: str) -> str:
    return hashlib.sha256(f"{version}:{document}".encode()).hexdigest()


@dataclass(frozen=True)
class OperationsProfile:
    version: int
    document: str
    digest: str

    @classmethod
    def load(cls, directory: Path) -> "OperationsProfile":
        def read(name: str) -> str:
            return (directory / name).read_text(encoding="utf-8")

        # Keep decimal shares lossless and never capture arbitrary files or their paths.
        data = {
            "profile": tomllib.loads(read("profile.toml")),
            "dossier": tomllib.loads(read("dossier.toml")),
            "segments": {
                p.stem: p.read_text(encoding="utf-8")
                for p in sorted((directory / "segments").glob("*.json"))
            },
            "proofs": read("proofs.json"),
        }
        document = json.dumps(data, default=_scalar, allow_nan=False)
        return cls(1, document, _digest(1, document))

    def __post_init__(self) -> None:
        if self.version != 1 or self.digest != _digest(self.version, self.document):
            raise ValueError("unsupported or inconsistent operations profile")
        try:
            if set(self._data) != {"profile", "dossier", "segments", "proofs"}:
                raise ValueError("invalid operations profile keys")
            _ = self.profile, self.dossier, self.registry
            if self.dossier.track_access and "access" in self.profile.labels:
                raise ValueError("access is assigned by the CRM")
        except (ProfileError, AttributeError, TypeError, KeyError) as error:
            raise ValueError(f"invalid operations profile: {error}") from error

    @cached_property
    def _data(self) -> dict:
        return json.loads(self.document)

    @cached_property
    def profile(self) -> Profile:
        return parse_profile(self._data["profile"])

    @cached_property
    def dossier(self) -> "DossierPolicy":
        from sdr_core.core.research import parse_dossier_policy

        return parse_dossier_policy(self._data["dossier"])

    @cached_property
    def registry(self) -> "Registry":
        from sdr_core.core.segments import parse_registry

        segments = self._data["segments"]
        if any(not re.fullmatch(r"[a-z0-9-]{2,30}", key) for key in segments):
            raise ValueError("invalid segment id")
        paths = {Path(f"{key}.json"): text for key, text in segments.items()}
        return parse_registry(self.profile, paths, self._data["proofs"])
