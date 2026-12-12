"""`sdr verify`: check the repository, a company profile, or both."""

from pathlib import Path

from sdr_core.core.research import load_dossier_policy
from sdr_core.core.segments import load_registry
from sdr_core.privacy import ALLOWLIST_FILE, find_root, scan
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


def _repo_problems(root: Path) -> list[str]:
    problems = [f"{p}: required path is missing" for p in REQUIRED_PATHS if not _exists(root, p)]
    problems += [str(finding) for finding in scan(root)]
    if _exists(root, SKILLS_PATH):
        problems += [str(problem) for problem in lint_skills(root / SKILLS_PATH, root=root)]
    return problems


def verify(root: Path | None, profile: Path | None = None) -> int:
    if root is None and profile is None:
        root = find_root()
    problems = _repo_problems(root) if root is not None else []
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
    if problems:
        print(f"sdr verify: {len(problems)} problem(s) in {root or profile}")
    else:
        print("sdr verify: ok")
    return 1 if problems else 0
