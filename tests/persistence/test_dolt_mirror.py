from __future__ import annotations

import csv
import io
import json
import subprocess
import warnings
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.exc import SAWarning

from lab_tracker import dolt_mirror
from lab_tracker.db import Base
from lab_tracker.db_models import ProjectModel, QuestionModel
from tests.support.database import create_test_engine


def _bootstrap_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'mirror.db'}"
    monkeypatch.setenv("LAB_TRACKER_DATABASE_URL", database_url)
    monkeypatch.setenv("LAB_TRACKER_AUTH_SECRET_KEY", "test-secret")
    engine = create_test_engine(
        database_url,
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            insert(ProjectModel),
            [
                {
                    "project_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                    "name": "B",
                    "description": "",
                    "status": "active",
                },
                {
                    "project_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "name": "A",
                    "description": "",
                    "status": "active",
                },
            ],
        )
    engine.dispose()
    return database_url


def test_retained_table_exports_exclude_users() -> None:
    table_names = {table.name for table in dolt_mirror.retained_tables()}

    assert "users" not in table_names
    assert "projects" in table_names
    assert "questions" in table_names
    assert "notes" in table_names
    assert "graph_change_sets" in table_names
    assert "graph_change_operations" in table_names


@pytest.mark.parametrize(
    "table_name",
    [
        "users",
        "invitations",
        "personal_access_tokens",
        "device_tokens",
        "device_enrollments",
        "usage_events",
        "usage_event_rollups",
        "review_email_outbox",
        "create_receipts",
    ],
)
def test_retained_tables_exclude_credentials_personal_data_and_telemetry(
    table_name: str,
) -> None:
    assert table_name in Base.metadata.tables
    table_names = {table.name for table in dolt_mirror.retained_tables()}

    assert table_name not in table_names


def test_retained_tables_never_export_token_hash_columns() -> None:
    for table in dolt_mirror.retained_tables():
        hashed = [column.name for column in table.columns if "token_hash" in column.name]
        assert hashed == [], f"{table.name} exports {hashed}"


def test_excluded_columns_name_real_columns_of_retained_tables() -> None:
    retained = {table.name: table for table in dolt_mirror.retained_tables()}
    for table_name, columns in dolt_mirror.EXCLUDED_COLUMNS.items():
        assert table_name in retained
        assert columns <= set(retained[table_name].columns.keys())


def test_export_tables_omit_notification_email_columns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _bootstrap_db(monkeypatch, tmp_path)

    exports = dolt_mirror.export_tables(tmp_path / "export")
    settings_export = next(
        export for export in exports if export.name == "graph_draft_batch_settings"
    )

    with settings_export.csv_path.open(encoding="utf-8", newline="") as handle:
        header = next(csv.reader(handle))

    assert "project_id" in header
    assert "email_notifications_enabled" in header
    assert "notification_email" not in header
    assert "notification_email_confirmed_at" not in header


def test_retained_tables_sort_without_graph_change_note_fk_cycle_warning() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "error",
            message="Cannot correctly sort tables.*graph_change_sets, notes",
            category=SAWarning,
        )
        table_names = {table.name for table in dolt_mirror.retained_tables()}

    assert {"graph_change_sets", "notes"}.issubset(table_names)


def test_export_tables_writes_deterministic_primary_key_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _bootstrap_db(monkeypatch, tmp_path)

    exports = dolt_mirror.export_tables(tmp_path / "export")
    projects_export = next(export for export in exports if export.name == "projects")

    with projects_export.csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert [row["project_id"] for row in rows] == [
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    ]
    assert projects_export.primary_keys == ("project_id",)
    assert projects_export.row_count == 2


class _Mirror:
    """A local mirror stand-in that keeps the published tables between CLI runs."""

    def __init__(self, path):
        self.path = path
        self.failure = None
        self.tables = {"retired_table": b"retired data"}
        self.snapshots = []

    def export(self):
        return dolt_mirror.main(["export", "--mirror-path", str(self.path)])

    def run(self, argv, *, cwd, check, **kwargs):
        _, *args = argv
        output = ""
        if args == self.failure:
            if check:
                raise subprocess.CalledProcessError(27, argv, stderr="mirror unavailable")
            return subprocess.CompletedProcess(argv, 27, stdout="", stderr="mirror unavailable")
        if args == ["init"]:
            (cwd / ".dolt").mkdir()
        elif args == ["table", "ls"]:
            output = "\n".join(self.tables)
        elif args[:2] == ["table", "rm"]:
            del self.tables[args[2]]
        elif args[:2] == ["table", "import"]:
            name, path = args[-2:]
            self.tables[name] = (cwd / path).read_bytes()
        elif args == ["add", "."]:
            self.staged = self.tables.copy()
        elif args == ["status", "--porcelain"]:
            if not self.snapshots or self.staged != self.snapshots[-1]:
                output = " M projects\n"
        elif args[0] == "commit":
            self.snapshots.append(self.staged)
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(argv, 0, stdout=output)


@pytest.mark.parametrize("failure", [["table", "ls"], ["status", "--porcelain"]])
def test_failed_mirror_inspection_stops_publication_and_can_be_retried(
    monkeypatch, tmp_path, capsys, failure
):
    _bootstrap_db(monkeypatch, tmp_path)
    mirror = _Mirror(tmp_path / "mirror")
    monkeypatch.setattr(subprocess, "run", mirror.run)

    mirror.failure = failure
    assert mirror.export() != 0
    error = capsys.readouterr().err
    assert " ".join(failure) in error
    assert "mirror unavailable" in error
    assert not mirror.snapshots

    mirror.failure = None
    assert mirror.export() == 0
    assert json.loads(capsys.readouterr().out)["commit_created"] is True
    (snapshot,) = mirror.snapshots
    assert "retired_table" not in snapshot
    assert "create_receipts" not in snapshot
    projects = csv.DictReader(io.StringIO(snapshot["projects"].decode("utf-8")))
    assert [row["name"] for row in projects] == ["A", "B"]

    assert mirror.export() == 0
    assert json.loads(capsys.readouterr().out)["commit_created"] is False
    assert len(mirror.snapshots) == 1


def test_mirror_preserves_empty_and_missing_text_and_refuses_a_literal_null_marker(
    monkeypatch, tmp_path, capsys
):
    database_url = _bootstrap_db(monkeypatch, tmp_path)

    def add_hypotheses(values):
        engine = create_test_engine(database_url)
        try:
            with engine.begin() as db:
                db.execute(
                    insert(QuestionModel),
                    [
                        {
                            "project_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                            "text": text,
                            "question_type": "descriptive",
                            "hypothesis": value,
                        }
                        for text, value in values.items()
                    ],
                )
        finally:
            engine.dispose()

    mirror = _Mirror(tmp_path / "mirror")
    monkeypatch.setattr(subprocess, "run", mirror.run)
    add_hypotheses({"missing": None, "empty": "", "ordinary": "value"})
    assert mirror.export() == 0
    rows = csv.DictReader(io.StringIO(mirror.snapshots[0]["questions"].decode("utf-8")))
    assert {row["text"]: row["hypothesis"] for row in rows} == {
        "missing": "__LAB_TRACKER_NULL__",
        "empty": "",
        "ordinary": "value",
    }

    add_hypotheses({"literal": "__LAB_TRACKER_NULL__"})
    assert mirror.export() != 0
    error = capsys.readouterr().err
    assert "questions.hypothesis" in error
    assert "__LAB_TRACKER_NULL__" in error
    assert len(mirror.snapshots) == 1


def test_missing_dolt_binary_has_clear_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("missing")

    monkeypatch.setattr(dolt_mirror.subprocess, "run", fake_run)
    runner = dolt_mirror.DoltRunner("not-a-real-dolt", tmp_path)

    with pytest.raises(dolt_mirror.DoltMirrorError, match="LAB_TRACKER_DOLT_BIN"):
        runner.run("status")
