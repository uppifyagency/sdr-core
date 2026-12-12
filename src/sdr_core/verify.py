"""`sdr verify`: check repo structure and run the privacy lint."""

from pathlib import Path

from sdr_core.privacy import ALLOWLIST_FILE, scan
from sdr_core.profile import ProfileError, load_profile

REQUIRED_PATHS = (
    "pyproject.toml",
    "LICENSE",
    "README.md",
    "src/sdr_core/__init__.py",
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
    if profile is not None:
        try:
            load_profile(profile)
        except ProfileError as error:
            problems += [f"{profile}: {issue}" for issue in error.issues]
    for problem in problems:
        print(problem)
    print(f"sdr verify: {len(problems)} problem(s) in {root}" if problems else "sdr verify: ok")
    return 1 if problems else 0
