"""Delegated curation defaults for existing projects after migration."""

from __future__ import annotations

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from tests.support.database import alembic_config, create_test_engine

_MIGRATION_PREVIOUS = "0065_note_hash_and_external_context_policy"


_MIGRATION = "0066_delegated_curation"


_MIGRATION_COLUMNS = {
    "delegated_curation",
    "delegated_curation_granted_at",
    "delegated_curation_granted_by",
}


def _columns(database_url: str, table_name: str) -> set[str]:
    engine = create_test_engine(database_url, future=True)
    try:
        return {column["name"] for column in inspect(engine).get_columns(table_name)}
    finally:
        engine.dispose()


def test_delegated_curation_revision_extends_the_single_chain() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_revision(_MIGRATION).down_revision == _MIGRATION_PREVIOUS
    heads = script.get_heads()
    assert len(heads) == 1
    assert _MIGRATION in {
        revision.revision for revision in script.iterate_revisions(heads[0], "base")
    }


def test_delegated_curation_migration_defaults_existing_rows_to_off(monkeypatch, tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'delegation.db'}"
    monkeypatch.setenv("LAB_TRACKER_DATABASE_URL", database_url)
    config = alembic_config()
    command.upgrade(config, _MIGRATION_PREVIOUS)
    assert not _MIGRATION_COLUMNS & _columns(database_url, "graph_draft_batch_settings")
    engine = create_test_engine(database_url, future=True)
    project_id = "00000000-0000-4000-8000-0000000000cc"
    settings_id = "00000000-0000-4000-8000-0000000000dd"
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO projects (project_id, name, status, created_at, updated_at, "
                    "created_by) VALUES (:project_id, 'Existing', 'active', CURRENT_TIMESTAMP, "
                    "CURRENT_TIMESTAMP, 'existing')"
                ),
                {"project_id": project_id},
            )
            connection.execute(
                text(
                    "INSERT INTO graph_draft_batch_settings (settings_id, project_id, enabled, "
                    "cadence_minutes, run_at_local_time, timezone_name, "
                    "email_notifications_enabled, external_context_policy, created_at, "
                    "updated_at) VALUES (:settings_id, :project_id, TRUE, 1440, '06:00', 'UTC', "
                    "FALSE, 'own_notes_only', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"settings_id": settings_id, "project_id": project_id},
            )
    finally:
        engine.dispose()

    command.upgrade(config, _MIGRATION)

    assert _columns(database_url, "graph_draft_batch_settings") >= _MIGRATION_COLUMNS
    engine = create_test_engine(database_url, future=True)
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT delegated_curation, delegated_curation_granted_at, "
                    "delegated_curation_granted_by FROM graph_draft_batch_settings "
                    "WHERE settings_id = :settings_id"
                ),
                {"settings_id": settings_id},
            ).one()
    finally:
        engine.dispose()
    assert tuple(row) == ("off", None, None)

    command.downgrade(config, _MIGRATION_PREVIOUS)

    assert not _MIGRATION_COLUMNS & _columns(database_url, "graph_draft_batch_settings")
    engine = create_test_engine(database_url, future=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM graph_draft_batch_settings")) == 1
    finally:
        engine.dispose()
