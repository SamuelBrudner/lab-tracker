"""Read examples and headings from the maintained user guides."""

import re
from pathlib import Path

from tests.support.paths import REPO_ROOT

DOCS = REPO_ROOT / "docs"
SKILL_PATH = REPO_ROOT / "skills" / "lab-tracker" / "SKILL.md"
CAPTURE_REFERENCE_PATH = SKILL_PATH.parent / "references" / "capture.md"
DEVELOPMENT_REFERENCE_PATH = SKILL_PATH.parent / "references" / "development.md"
MCP_SKILLS_DOC = DOCS / "lab-tracker-mcp-skills.md"
AGENT_SETUP_DOC = DOCS / "agent-setup.md"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def fenced_blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"(?ms)^```{language}\n(.*?)^```", text)


def maintained_docs() -> list[Path]:
    """Current docs; review run reports and the archive quote history verbatim."""

    return [
        path
        for path in sorted(DOCS.rglob("*.md"))
        if not {"runs", "archive"} & set(path.relative_to(DOCS).parts)
    ]


def collapsed_whitespace(text: str) -> str:
    return " ".join(text.split())


def github_anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
