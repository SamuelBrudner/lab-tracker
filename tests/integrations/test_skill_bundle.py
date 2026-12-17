"""Behavioral checks for complete skill installation and progressive disclosure."""

from __future__ import annotations

import re
import shutil

import pytest

from lab_tracker.cli import init_consumer_repo, refresh_setup_skills
from lab_tracker.skill_bundle import skill_resources
from lab_tracker_client.setup import _skills_status
from scripts.generate_lab_tracker_skill_reference import main as generate


def test_installed_research_skill_references_are_resolvable(tmp_path, monkeypatch):
    home = tmp_path / "skills"
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home))
    result = refresh_setup_skills()
    assert set(result.created) == {home / p for p in skill_resources()}
    entry = home / "lab-tracker" / "SKILL.md"
    links = re.findall(r"\]\((references/[^)]+)\)", entry.read_text())
    assert links
    for link in links:
        assert (entry.parent / link).is_file()
    assert _skills_status()["all_resources_up_to_date"] is True


def test_reference_drift_is_reported_and_refresh_preserves_customization(tmp_path, monkeypatch):
    home = tmp_path / "skills"
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home))
    refresh_setup_skills()
    changed = home / "lab-tracker/references/evidence.md"
    removed = home / "lab-tracker/references/api.md"
    changed.write_text("custom evidence instructions")
    removed.unlink()
    status = _skills_status()
    assert status["all_resources_up_to_date"] is False
    assert status["bundles"][0]["missing_files"] == ["lab-tracker/references/api.md"]
    assert status["bundles"][0]["stale_files"] == ["lab-tracker/references/evidence.md"]
    preview = refresh_setup_skills(dry_run=True)
    assert changed in preview.overwritten and removed in preview.created
    assert changed.read_text() == "custom evidence instructions"
    assert not removed.exists()
    refresh_setup_skills()
    assert changed.with_name("evidence.md.bak-lt-update").read_text() == (
        "custom evidence instructions"
    )
    assert _skills_status()["all_resources_up_to_date"] is True


def test_uninstall_removes_managed_references_and_preserves_user_files(tmp_path, monkeypatch):
    home = tmp_path / "skills"
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home))
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    refresh_setup_skills()
    user_file = home / "lab-tracker/references/custom.md"
    user_file.write_text("user resource")
    init_consumer_repo(tmp_path / "repo", uninstall=True, install_skills=True)
    assert user_file.read_text() == "user resource"
    assert all(not (home / p).exists() for p in skill_resources())
    assert not (home / "lab-tracker-setup").exists()


@pytest.mark.parametrize("broken_link", [False, True])
def test_uninstall_removes_folder_links_without_deleting_source(
    tmp_path, monkeypatch, broken_link
):
    source = tmp_path / "source"
    home = tmp_path / "skills"
    home.mkdir()
    expected = skill_resources()
    for relative_path, content in expected.items():
        path = source / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for name in ("lab-tracker", "lab-tracker-setup"):
        try:
            (home / name).symlink_to(source / name, target_is_directory=True)
        except OSError:
            pytest.skip("Directory symlinks are unavailable on this host")
    if broken_link:
        destination = tmp_path / "moved-source"
        source.rename(destination)
        source = destination
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home))
    preview = init_consumer_repo(
        tmp_path / "consumer", uninstall=True, install_skills=True, dry_run=True
    )
    assert {home / "lab-tracker", home / "lab-tracker-setup"} <= set(preview.stripped)
    assert all((home / name).is_symlink() for name in ("lab-tracker", "lab-tracker-setup"))
    init_consumer_repo(tmp_path / "consumer", uninstall=True, install_skills=True)
    assert list(home.iterdir()) == []
    assert {
        path.relative_to(source).as_posix(): path.read_text(encoding="utf-8")
        for path in source.rglob("*.md")
    } == expected


@pytest.mark.parametrize(
    "link", ["lab-tracker", "lab-tracker/references", "lab-tracker/references/evidence.md"]
)
def test_skill_maintenance_leaves_linked_sources_untouched(tmp_path, monkeypatch, link):
    home = tmp_path / "skills"
    source = tmp_path / "checkout"
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home))
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    reference = source / "lab-tracker/references/evidence.md"
    reference.parent.mkdir(parents=True)
    original = b"Personal instructions\n"
    reference.write_bytes(original)
    target = home / link
    target.parent.mkdir(parents=True)
    try:
        target.symlink_to(source / link, target_is_directory=(source / link).is_dir())
    except OSError:
        pytest.skip("Symlinks unavailable")

    for preview in (True, False):
        result = refresh_setup_skills(dry_run=preview)
        assert target in result.skipped
        assert target.is_symlink()
        assert reference.read_bytes() == original
    assert (home / "lab-tracker-setup/SKILL.md").is_file()
    for preview in (True, False):
        init_consumer_repo(tmp_path / "repo", uninstall=True, install_skills=True, dry_run=preview)
        assert target.is_symlink() == preview
        assert {p for p in source.rglob("*") if p.is_file()} == {reference}
        assert reference.read_bytes() == original


@pytest.mark.slow
def test_generator_check_covers_source_and_packaged_reference_drift(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    root = tmp_path / "skills"
    shutil.copytree("skills", root)
    package = tmp_path / "packaged"
    args = ["--skill-path", str(root / "lab-tracker/SKILL.md"), "--package-dir", str(package)]
    assert generate(args) == 0
    assert generate([*args, "--check"]) == 0
    obsolete = package / "lab-tracker/references/obsolete.md"
    obsolete.write_text("removed from the source skill")
    assert generate([*args, "--check"]) == 1
    assert generate(args) == 0
    assert not obsolete.exists()
    assert generate([*args, "--check"]) == 0
    source = root / "lab-tracker/references/api.md"
    source.write_text(source.read_text().replace("`text` (required)", "`text` (optional)"))
    assert generate([*args, "--check"]) == 1
    assert generate(args) == 0
    copied = package / "lab-tracker/references/evidence.md"
    copied.write_text("stale packaged resource")
    assert generate([*args, "--check"]) == 1
    assert generate(args) == 0
    assert generate([*args, "--check"]) == 0
