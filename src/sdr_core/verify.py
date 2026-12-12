"""`sdr verify`: check repo structure and run the privacy and skills lints."""

from pathlib import Path

from sdr_core.core.research import load_dossier_policy
from sdr_core.core.segments import load_registry
from sdr_core.privacy import ALLOWLIST_FILE, scan
from sdr_core.profile import ProfileError, load_profile
from sdr_core.skills_lint import lint as lint_skills

SKILLS_PATH = "src/sdr_core/skills/"
REQUIRED_PATHS = (
    "pyproject.toml",
    "LICENSE",
    "README.md",
    "src/sdr_core/__init__.py",
    SKILLS_PATH,
    "tests/",
    ".github/workflows/ci.yml",
    ALLOWLIST_FILE,
)


def _exists(root: Path, required: str) -> bool:
    path = root / required
    return path.is_dir() if required.endswith("/") else path.is_file()


def verify(root: Path, profile: Path | None = None) -> int:
    problems = [f"{p}: required path is missing" for p in REQUIRED_PATHS if not _exists(root, p)]
    problems += [str(finding) for finding in scan(root)]
    if _exists(root, SKILLS_PATH):
        problems += [str(problem) for problem in lint_skills(root / SKILLS_PATH, root=root)]
    if profile is not None:
        try:
            parsed = load_profile(profile)
            directory = profile if profile.is_dir() else profile.parent
            try:
                load_registry(directory, parsed)
            except ProfileError as error:
                problems += [f"{profile}: {issue}" for issue in error.issues]
            load_dossier_policy(directory)
        except ProfileError as error:
            problems += [f"{profile}: {issue}" for issue in error.issues]
    for problem in problems:
        print(problem)
    print(f"sdr verify: {len(problems)} problem(s) in {root}" if problems else "sdr verify: ok")
    return 1 if problems else 0
