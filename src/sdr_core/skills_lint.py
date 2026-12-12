"""Skills lint: frontmatter, profile placeholders, relative links and names of the source company.

A skill names a profile value as `{{profile.<field>.<field>}}`, a path through the typed
`Profile` in sdr_core/profile/schema.py. The lint checks every path against that type, so a
skill cannot cite a field the profile does not have; `render` fills the paths in from a
parsed profile.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from sdr_core.profile import Profile

SKILLS_DIR = Path(__file__).parent / "skills"
PLACEHOLDER = re.compile(r"\{\{(.*?)\}\}")
PROFILE_PATH = re.compile(r"\s*profile((?:\.[a-z_]+)+)\s*")
LINK = re.compile(r"\]\(([^)\s]+)\)")
WORD = re.compile(r"[^\W\d_]+")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
# First 16 hex digits of the SHA-256 of each lowercased name. The names belong to the company
# these skills were extracted from; hashing keeps them out of a repo that will be public.
BANNED_NAME_HASHES = frozenset(
    {
        "62aa8f407679f51f",
        "5f3d6952c5c5e220",
        "2fcc9256ec118662",
        "fe9fc7844a7dfaea",
        "c1d74a37cace4e60",
        "eb1b7fcacf770578",
        "20b866724467bc6e",
    }
)


@dataclass(frozen=True)
class Problem:
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


def name_hash(word: str) -> str:
    return hashlib.sha256(word.lower().encode()).hexdigest()[:16]


def _fields(cls: type) -> dict[str, Any]:
    return get_type_hints(cls) if dataclasses.is_dataclass(cls) else {}


def _is_collection_of_tables(cls: Any) -> bool:
    origin = get_origin(cls)
    if origin is not None and isinstance(origin, type) and issubclass(origin, Mapping):
        return True
    return origin is tuple and any(dataclasses.is_dataclass(arg) for arg in get_args(cls))


def check_path(path: str) -> str | None:
    """Return why `profile.<path>` does not name a value of Profile, or None if it does."""
    cls: Any = Profile
    walked = "profile"
    for name in path.split("."):
        fields = _fields(cls)
        if not fields:
            return f"{walked} is a value, it has no field {name}"
        if name not in fields:
            return f"{walked} has no field {name}; fields: {', '.join(sorted(fields))}"
        cls = fields[name]
        walked += f".{name}"
    if _fields(cls):
        return f"{walked} is a table; name one of its fields: {', '.join(sorted(_fields(cls)))}"
    if _is_collection_of_tables(cls):
        return f"{walked} holds several tables; a skill cannot cite it"
    return None


def _format(value: Any) -> str:
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, frozenset | set):
        return ", ".join(sorted(str(item) for item in value))
    if isinstance(value, tuple | list):
        return ", ".join(str(item) for item in value)
    return str(value)


def render(text: str, profile: Profile) -> str:
    """Replace each `{{profile.a.b}}` with its value. Lint the text first: paths must exist."""

    def value(match: re.Match[str]) -> str:
        found: Any = profile
        for name in PROFILE_PATH.fullmatch(match.group(1)).group(1)[1:].split("."):
            found = getattr(found, name)
        return _format(found)

    return PLACEHOLDER.sub(value, text)


def _placeholders(text: str) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), 1):
        for match in PLACEHOLDER.finditer(line):
            path = PROFILE_PATH.fullmatch(match.group(1))
            if path is None:
                yield number, f"placeholder {match.group(0)} is not {{{{profile.<field>}}}}"
            elif (why := check_path(path.group(1)[1:])) is not None:
                yield number, f"placeholder {match.group(0)}: {why}"
        rest = PLACEHOLDER.sub("", line)
        if "{{" in rest or "}}" in rest or "{profile." in rest:
            yield (
                number,
                "unbalanced braces: write a placeholder as {{profile.<field>}} on one line",
            )


def _links(file: Path, text: str) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), 1):
        for target in LINK.findall(line):
            if "://" in target or target.startswith(("#", "mailto:")):
                continue
            if not (file.parent / target.split("#")[0]).exists():
                yield number, f"link target {target} does not exist"


def _names(text: str, banned: frozenset[str]) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), 1):
        for word in WORD.findall(line):
            if name_hash(word) in banned:
                yield number, f"name {word} belongs to the source company; use a profile field"


def _frontmatter(skill_dir: Path) -> Iterator[tuple[int, str]]:
    skill = skill_dir / "SKILL.md"
    if not skill.is_file():
        yield 0, "skill folder has no SKILL.md"
        return
    block = FRONTMATTER.match(skill.read_text(encoding="utf-8", errors="replace"))
    if block is None:
        yield 1, "SKILL.md must start with a --- frontmatter block"
        return
    keys = dict(line.split(":", 1) for line in block.group(1).splitlines() if ":" in line)
    keys = {key.strip(): value.strip().strip("\"'") for key, value in keys.items()}
    if keys.get("name") != skill_dir.name:
        yield 2, f"frontmatter name must be {skill_dir.name}"
    if not keys.get("description"):
        yield 2, "frontmatter needs a description"


def lint(
    skills_dir: Path = SKILLS_DIR,
    banned: frozenset[str] = BANNED_NAME_HASHES,
    root: Path | None = None,
) -> list[Problem]:
    """Lint every skill folder and Markdown file under skills_dir; paths print from root."""
    problems: list[Problem] = []
    base = root or skills_dir.parent

    def add(file: Path, found: Iterator[tuple[int, str]]) -> None:
        shown = str(file.relative_to(base))
        problems.extend(Problem(shown, line, message) for line, message in found)

    for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        if skill_dir.name != "__pycache__":
            add(skill_dir / "SKILL.md", _frontmatter(skill_dir))
    for file in sorted(f for f in skills_dir.rglob("*.md") if f.is_file()):
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            add(file, iter([(0, f"not UTF-8 text: {error.reason} at byte {error.start}")]))
            continue
        add(file, _placeholders(text))
        add(file, _links(file, text))
        add(file, _names(text, banned))
    return problems
