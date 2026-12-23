"""Client registration steps, example paths and the files created by setup."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised by Python 3.10 CI
    import tomli as tomllib

from lab_tracker.cli import _skills_homes, init_consumer_repo
from lab_tracker_client.registry import registry_path
from tests.support.guides import AGENT_SETUP_DOC, DOCS, collapsed_whitespace, github_anchor, read

_DOCTOR_NO_ENV_SENTENCE = (
    "For an entry without `env`, `lt auth doctor` reports auth mode `none` and no base URL. "
    "That is expected: the token and URL come from the saved profile, "
    "which `lt auth doctor` does not read."
)


def test_claude_desktop_registration_check_explains_the_doctor_none_result() -> None:
    desktop = next(
        body for name, body in _client_sections().items() if name.startswith("Claude Desktop")
    )
    assert _DOCTOR_NO_ENV_SENTENCE in collapsed_whitespace(desktop)


def test_agent_setup_names_every_hook_event_that_carries_lt_context() -> None:
    from lab_tracker_client.hook_context import CONTEXT_EVENTS

    text = collapsed_whitespace(read(DOCS / "agent-setup.md"))
    assert "`hookSpecificOutput.additionalContext`" in text
    missing = [event for event in sorted(CONTEXT_EVENTS) if f"on `{event}`" not in text]
    assert not missing, missing


# Per-client MCP registration: the matrix in docs/agent-setup.md, the generated setup
# guide, and the web Setup and Agents pages (client-setup.js) must describe one thing.
_CLIENT_MATRIX_HEADING = "Choose your client"
_CLIENT_HEADINGS = (
    "Claude Code",
    "Claude Desktop chat",
    "Codex in the ChatGPT desktop app",
    "Codex CLI",
)
_SHARED_GUIDANCE_HEADING = "All clients"
_INIT_USER_LEVEL_SENTENCE = (
    "Any run without `--dry-run` also records the repository in "
    "`~/.lab-tracker/applied-repos.json`, and `--install-skills` additionally writes "
    "both skills and supporting references into the user-level Claude and Codex skill homes "
    "(`~/.claude/skills` and `~/.agents/skills`)."
)
_CLAUDE_DESKTOP_SUPPORT_STATUS = (
    "Claude Desktop chat is supported by manual registration only: "
    "`lt` never writes `claude_desktop_config.json`."
)
_INIT_WRITES_SENTENCE = (
    "The dry run previews the files; running without `--dry-run` writes them, and "
    "`--yes` additionally consents to the managed code-conventions blocks in "
    "`CLAUDE.md`, `AGENTS.md`, and `.cursor/rules/lab-tracker.mdc`."
)


def _client_matrix() -> str:
    """The "Choose your client" section of agent-setup.md, up to the next h2/h3."""

    text = read(AGENT_SETUP_DOC)
    section = text.split(f"### {_CLIENT_MATRIX_HEADING}", 1)[1]
    return re.split(r"(?m)^#{2,3} ", section, maxsplit=1)[0]


def _matrix_subsections() -> dict[str, str]:
    """Every `####` subsection of the matrix, keyed by its heading."""

    parts = re.split(r"(?m)^#### (.+)$", _client_matrix())
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _client_sections() -> dict[str, str]:
    """The per-client subsections of the matrix, without the shared guidance."""

    return {
        heading: body
        for heading, body in _matrix_subsections().items()
        if heading != _SHARED_GUIDANCE_HEADING
    }


def _shared_guidance() -> str:
    """The cross-client paragraphs, under their own heading rather than a client's."""

    return _matrix_subsections()[_SHARED_GUIDANCE_HEADING]


def test_agent_setup_labels_a_section_for_every_client() -> None:
    headings = list(_client_sections())
    for label in _CLIENT_HEADINGS:
        assert any(heading.startswith(label) for heading in headings), (label, headings)


def test_agent_setup_states_the_claude_desktop_support_status() -> None:
    sections = _client_sections()
    desktop = next(body for name, body in sections.items() if name.startswith("Claude Desktop"))
    assert _CLAUDE_DESKTOP_SUPPORT_STATUS in collapsed_whitespace(desktop)


_SHARED_GUIDANCE_PHRASES = (
    "Official references",
    "The saved connection profile normally supplies the API URL and LPAT.",
    "Server-side AI drafting uses the Lab Tracker operator's configured provider",
    "Every scaffolded instruction file carries the same policy",
)


def test_shared_client_guidance_has_its_own_heading_not_a_clients() -> None:
    # These paragraphs apply to every client. Under the Cursor and GitHub Copilot
    # heading, heading navigation scopes them to those two and `_client_sections()`
    # hands them to the wrong client.
    shared = collapsed_whitespace(_shared_guidance())
    for phrase in _SHARED_GUIDANCE_PHRASES:
        assert phrase in shared, phrase
    cursor = collapsed_whitespace(
        next(body for name, body in _client_sections().items() if name.startswith("Cursor"))
    )
    assert "lab-tracker-cursor.md" in cursor
    for phrase in _SHARED_GUIDANCE_PHRASES:
        assert phrase not in cursor, phrase
    # It stays inside the matrix, after the client sections, so the matrix-wide checks
    # below (banned vendor phrases, credential placement) still scan it.
    assert f"#### {_SHARED_GUIDANCE_HEADING}" in _client_matrix()
    assert list(_matrix_subsections())[-1] == _SHARED_GUIDANCE_HEADING


_CODEX_WINDOWS_PATH = r"C:\Users\someone\bin\lt-mcp.exe"


def test_codex_desktop_toml_note_gives_windows_path_forms_that_parse() -> None:
    # A Windows path pasted into a TOML basic string is a parse error (`\U` opens a
    # unicode escape), and ~/.codex/config.toml is shared by the Codex products.
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(f'command = "{_CODEX_WINDOWS_PATH}"')
    body = collapsed_whitespace(
        next(
            body
            for name, body in _client_sections().items()
            if name.startswith("Codex in the ChatGPT desktop app")
        )
    )
    assert body.index("[mcp_servers.lab-tracker]") < body.index("single-quoted TOML literal")
    assert body.index("single-quoted TOML literal") < body.index("Verify:")
    assert "double every backslash" in body
    forms = re.findall(r"`(command = [^`]+)`", body)
    assert [form[len("command = ")] for form in forms] == ["'", '"']
    for form in forms:
        parsed = tomllib.loads(form.replace("<user>", "someone"))
        assert parsed == {"command": _CODEX_WINDOWS_PATH}, form


def test_scaffold_files_are_written_without_yes_and_the_docs_say_so(tmp_path: Path) -> None:
    def created(root: Path, **options: bool) -> set[str]:
        result = init_consumer_repo(root, **options)
        return {path.relative_to(root).as_posix() for path in result.created}

    plain = created((tmp_path / "plain").resolve())
    consenting = created((tmp_path / "consenting").resolve(), yes=True)
    # `--yes` is not what writes the scaffold: it only adds the conventions blocks,
    # and `.cursor/rules/lab-tracker.mdc` is the file that only exists because of it.
    assert ".mcp.json" in plain
    assert ".cursor/rules/lab-tracker.mdc" not in plain
    assert ".cursor/rules/lab-tracker.mdc" in consenting
    sections = _client_sections()
    claude_code = next(body for name, body in sections.items() if name.startswith("Claude Code"))
    prose = collapsed_whitespace(claude_code)
    assert _INIT_WRITES_SENTENCE in prose
    assert "`--yes` writes" not in prose


def test_client_matrix_names_the_user_level_files_init_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LAB_TRACKER_SKILLS_HOME", raising=False)
    monkeypatch.delenv("LAB_TRACKER_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _path_cls: tmp_path))
    user_level = [
        f"~/{path.relative_to(tmp_path).as_posix()}"
        for path in [home for _name, home in _skills_homes()] + [registry_path()]
    ]
    assert user_level == [
        "~/.claude/skills",
        "~/.agents/skills",
        "~/.lab-tracker/applied-repos.json",
    ]
    intro = collapsed_whitespace(_client_matrix().split("\n#### ", 1)[0])
    # `--install-skills` and the applied-repos registry write outside the repository,
    # so the intro must not claim that init writes only the repository files.
    for location in user_level:
        assert location in intro, location
    assert "writes only the repository files" not in intro
    assert "never writes a client's own MCP registration file" in intro


def test_init_records_the_repo_registry_on_every_real_run_and_the_docs_say_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LAB_TRACKER_SKILLS_HOME", raising=False)
    monkeypatch.delenv("LAB_TRACKER_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _path_cls: tmp_path))
    skill_homes = [home for _name, home in _skills_homes()]

    init_consumer_repo((tmp_path / "preview").resolve(), dry_run=True)
    assert not registry_path().exists()

    # The registry is written by a real run whether or not skills are installed; only
    # `--install-skills` touches the skill homes.
    init_consumer_repo((tmp_path / "plain").resolve())
    assert registry_path().is_file()
    assert not any(home.exists() for home in skill_homes)
    init_consumer_repo((tmp_path / "with-skills").resolve(), install_skills=True)
    assert all(home.is_dir() for home in skill_homes)

    intro = collapsed_whitespace(_client_matrix().split("\n#### ", 1)[0])
    assert _INIT_USER_LEVEL_SENTENCE in intro
    assert "With `--install-skills` it also writes" not in intro


def test_every_client_section_gives_the_three_part_verification() -> None:
    sections = _client_sections()
    for label in _CLIENT_HEADINGS:
        name = next(heading for heading in sections if heading.startswith(label))
        body = sections[name]
        assert "lt setup verify-mcp --expected-revision <full-revision>" in body, name
        assert "lab_tracker_list_projects" in body, name


def test_codex_cli_section_names_the_missing_executable_failure() -> None:
    sections = _client_sections()
    body = next(body for name, body in sections.items() if name.startswith("Codex CLI"))
    assert "command not found: codex" in body
    assert "codex mcp add lab-tracker -- lt-mcp" in body


_CREDENTIALS_RULE_CLIENTS = ("Claude Desktop chat", "Codex")
# Clients whose own pages put credentials in a settings file, so the matrix rule must
# not claim to cover them.
_CREDENTIALS_RULE_EXCLUDED = ("Cursor", ".cursor", "Copilot")


def _credentials_rule() -> str:
    intro = collapsed_whitespace(_client_matrix().split("\n#### ", 1)[0])
    start = intro.index("**No credentials")
    return intro[start : intro.index("**Verify in three parts", start)]


def test_credentials_rule_is_scoped_to_the_clients_registered_by_hand() -> None:
    intro = collapsed_whitespace(_client_matrix().split("\n#### ", 1)[0])
    rule = _credentials_rule()
    # docs/lab-tracker-cursor.md sends credentials to ~/.cursor/mcp.json, so a rule
    # stated for "every client" would contradict a page the matrix links to.
    assert "~/.cursor/mcp.json" in collapsed_whitespace(read(DOCS / "lab-tracker-cursor.md"))
    shared = collapsed_whitespace(_shared_guidance())
    for text in (intro, shared):
        assert "every client" not in text
        assert "another client settings file" not in text
    assert "keep them out of the Claude Desktop and Codex settings files" in shared
    for client in _CREDENTIALS_RULE_CLIENTS:
        assert client in rule, client
    for excluded in _CREDENTIALS_RULE_EXCLUDED:
        assert excluded not in rule, excluded


def test_client_matrix_makes_no_unverified_vendor_claims() -> None:
    # A bare command failing in a GUI, and the deprecation status of
    # `codex mcp add`, are claims the vendors' own documentation does not make.
    lowered = collapsed_whitespace(_client_matrix()).lower()
    for claim in ("silently", "will fail", "always fails"):
        assert claim not in lowered, claim
    for name, body in _client_sections().items():
        if name.startswith("Codex"):
            assert "deprecat" not in body.lower(), name


def test_agent_setup_has_the_heading_linked_from_the_app() -> None:
    headings = re.findall(r"(?m)^#{1,6} (.+)$", read(AGENT_SETUP_DOC))
    assert "choose-your-client" in {github_anchor(heading) for heading in headings}
