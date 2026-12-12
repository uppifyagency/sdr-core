from pathlib import Path

import pytest

from sdr_core.cli import main
from sdr_core.profile import load_profile
from sdr_core.skills_lint import SKILLS_DIR, check_path, lint, name_hash, render

EXAMPLE_PROFILE = Path(__file__).parent.parent / "profiles" / "corvino-labs"
GOOD = "---\nname: {name}\ndescription: Use when testing.\n---\n\n# Test\n\n{body}\n"


def write_skill(root: Path, name: str, body: str = "Hello.", text: str | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        text if text is not None else GOOD.format(name=name, body=body)
    )
    return folder


def messages(root: Path, **kwargs) -> list[str]:
    return [str(problem) for problem in lint(root, **kwargs)]


def test_shipped_skills_pass():
    assert messages(SKILLS_DIR) == []


def test_unknown_profile_field_fails_and_names_it(tmp_path):
    write_skill(tmp_path, "probe", "Write to {{profile.nonexistent}} today.")
    [problem] = messages(tmp_path)
    assert problem.startswith(f"{tmp_path.name}/probe/SKILL.md:8: ")
    assert "{{profile.nonexistent}}" in problem
    assert "profile has no field nonexistent" in problem


@pytest.mark.parametrize(
    ("path", "why"),
    [
        ("owner.name", None),
        ("calendar.window.start", None),
        ("call.languages", None),
        ("owner.phone", "profile.owner has no field phone"),
        ("owner", "profile.owner is a table"),
        ("owner.name.first", "profile.owner.name is a value"),
        ("markets", "holds several tables"),
        ("legal_footer", "holds several tables"),
    ],
)
def test_paths_are_checked_against_the_profile_schema(path, why):
    found = check_path(path)
    assert found == why if why is None else why in found


def test_braces_that_are_not_a_profile_path_fail(tmp_path):
    write_skill(tmp_path, "probe", "Hi {{owner}}.")
    [problem] = messages(tmp_path)
    assert "is not {{profile.<field>}}" in problem


def test_reference_files_are_checked_too(tmp_path):
    folder = write_skill(tmp_path, "probe")
    (folder / "references").mkdir()
    (folder / "references" / "more.md").write_text("Ask {{profile.agent.age}}.\n")
    [problem] = messages(tmp_path)
    assert "probe/references/more.md:1:" in problem


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("# No frontmatter\n", "must start with a --- frontmatter block"),
        ("---\nname: other\ndescription: x\n---\n", "frontmatter name must be probe"),
        ("---\nname: probe\n---\n", "frontmatter needs a description"),
    ],
)
def test_frontmatter_is_required(tmp_path, text, message):
    write_skill(tmp_path, "probe", text=text)
    assert any(message in problem for problem in messages(tmp_path))


def test_folder_without_skill_file_fails(tmp_path):
    (tmp_path / "empty").mkdir()
    assert messages(tmp_path) == [f"{tmp_path.name}/empty/SKILL.md:0: skill folder has no SKILL.md"]


def test_broken_relative_link_fails(tmp_path):
    write_skill(
        tmp_path, "probe", "See [the guide](references/missing.md) and [site](https://a.example)."
    )
    [problem] = messages(tmp_path)
    assert "link target references/missing.md does not exist" in problem


def test_banned_name_fails_in_any_case(tmp_path):
    write_skill(tmp_path, "probe", "Ask Zorblax, or ZORBLAX.")
    found = messages(tmp_path, banned=frozenset({name_hash("zorblax")}))
    assert len(found) == 2
    assert "name Zorblax belongs to the source company" in found[0]


def test_render_fills_every_placeholder_from_the_example_profile():
    profile = load_profile(EXAMPLE_PROFILE)
    for file in SKILLS_DIR.rglob("*.md"):
        assert "{{" not in render(file.read_text(encoding="utf-8"), profile), file
    text = "{{profile.owner.name}} at {{ profile.report.at }}, in {{profile.call.languages}}."
    assert render(text, profile) == "Marta Ferri at 18:30, in en, it."


def test_verify_fails_on_a_bad_skill(tmp_path, capsys):
    for required in ("pyproject.toml", "LICENSE", "README.md", ".privacy-allowlist"):
        (tmp_path / required).write_text("clean\n")
    for folder in ("tests", ".github/workflows", "src/sdr_core"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("clean\n")
    (tmp_path / "src/sdr_core/__init__.py").write_text("")
    write_skill(tmp_path / "src/sdr_core/skills", "probe", "Ask {{profile.nonexistent}}.")
    assert main(["verify", "--root", str(tmp_path)]) == 1
    expected = "src/sdr_core/skills/probe/SKILL.md:8: placeholder {{profile.nonexistent}}"
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "body",
    ["Ask {{profile.agent.name}.", "Ask {profile.agent.name}}.", "Ask {{profile.agent\n.name}}."],
)
def test_unbalanced_braces_fail(tmp_path, body):
    write_skill(tmp_path, "probe", body)
    assert any("unbalanced braces" in problem for problem in messages(tmp_path))


def test_quoted_frontmatter_values_are_read_and_empty_description_fails(tmp_path):
    write_skill(tmp_path, "probe", text='---\nname: "probe"\ndescription: ""\n---\n')
    assert messages(tmp_path) == [
        f"{tmp_path.name}/probe/SKILL.md:2: frontmatter needs a description"
    ]


def test_odd_files_are_problems_not_crashes(tmp_path):
    folder = write_skill(tmp_path, "probe")
    (folder / "latin1.md").write_bytes(b"caf\xe9\n")
    (folder / "folder.md").mkdir()
    (folder / "broken.md").symlink_to(tmp_path / "nowhere.md")
    (tmp_path / "dirskill" / "SKILL.md").mkdir(parents=True)
    found = messages(tmp_path)
    assert any("latin1.md:0: not UTF-8 text" in problem for problem in found)
    assert any("dirskill/SKILL.md:0: skill folder has no SKILL.md" in problem for problem in found)
