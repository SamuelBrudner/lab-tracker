from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lab_tracker.backup import (
    BackupError,
    create_sqlite_backup,
    database_lock_path,
    restore_sqlite_backup,
    sqlite_database_path,
)
from lab_tracker.cli import main
from lab_tracker.process_lock import ProcessLock


def _sqlite_url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def _read_values(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as connection, connection:
        rows = connection.execute("SELECT value FROM example ORDER BY value").fetchall()
    return [row[0] for row in rows]


def _write_example_database(path: Path, value: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE example (value TEXT NOT NULL)")
        connection.execute("INSERT INTO example (value) VALUES (?)", (value,))


def test_sqlite_database_path_resolves_file_backed_urls(tmp_path: Path) -> None:
    db_path = tmp_path / "lab-tracker.db"

    assert sqlite_database_path(_sqlite_url(db_path)) == db_path.resolve()
    assert sqlite_database_path("sqlite+pysqlite:///:memory:") is None
    assert sqlite_database_path("postgresql+psycopg://example") is None


@pytest.mark.parametrize("read_only", [False, True])
def test_standalone_wal_backup_restores_without_writing_beside_it(tmp_path, read_only):
    db_path = tmp_path / "live.db"
    backup_dir = tmp_path / "backups"
    live_connection = sqlite3.connect(db_path)
    try:
        live_connection.execute("PRAGMA journal_mode=WAL")
        live_connection.execute("CREATE TABLE example (value TEXT NOT NULL)")
        live_connection.execute("INSERT INTO example (value) VALUES ('committed')")
        live_connection.commit()

        result = create_sqlite_backup(_sqlite_url(db_path), backup_dir=backup_dir)
    finally:
        live_connection.close()

    assert result.backup_path is not None
    snapshot = result.backup_path
    original = snapshot.read_bytes()
    target = tmp_path / "restored.db"
    if read_only:
        snapshot.chmod(0o444)
        backup_dir.chmod(0o555)
    try:
        restore_sqlite_backup(snapshot, _sqlite_url(target))
        assert _read_values(target) == ["committed"]
        assert list(backup_dir.iterdir()) == [snapshot]
        assert snapshot.read_bytes() == original
    finally:
        if read_only:
            backup_dir.chmod(0o755)
            snapshot.chmod(0o600)
    newest = create_sqlite_backup(_sqlite_url(db_path), backup_dir=backup_dir, keep=1)
    assert list(backup_dir.iterdir()) == [newest.backup_path]


def test_restore_reads_commits_in_an_existing_wal(tmp_path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _write_example_database(source, "original")
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE example SET value = 'committed later'")
        writer.commit()
        restore_sqlite_backup(source, _sqlite_url(target))
    assert _read_values(target) == ["committed later"]


@pytest.mark.parametrize(
    "other_name",
    [
        "lab.db",
        "lab.sqlite",
        pytest.param(
            "lab*.db",
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows forbids * in filenames"),
        ),
    ],
)
def test_retention_keeps_each_sources_latest_snapshot(tmp_path: Path, other_name: str) -> None:
    destination = tmp_path / "backups"
    destination.mkdir()
    legacy = destination / "lab.backup-20260101T000000000000Z.sqlite3"
    _write_example_database(legacy, "legacy")
    first = tmp_path / ("lab1.db" if "*" in other_name else "lab.db")
    other = tmp_path / "other" / other_name
    other.parent.mkdir()
    _write_example_database(first, "first")
    _write_example_database(other, "other")
    old = create_sqlite_backup(_sqlite_url(first), backup_dir=destination, keep=1)
    second = create_sqlite_backup(_sqlite_url(other), backup_dir=destination, keep=1)
    assert old.backup_path and _read_values(old.backup_path) == ["first"]
    with closing(sqlite3.connect(first)) as db, db:
        db.execute("UPDATE example SET value = 'new'")

    latest = create_sqlite_backup(_sqlite_url(first), backup_dir=destination, keep=1)

    assert not old.backup_path.exists()
    assert second.backup_path and _read_values(second.backup_path) == ["other"]
    assert latest.backup_path and _read_values(latest.backup_path) == ["new"]
    assert _read_values(legacy) == ["legacy"]


def test_backup_cli_keeps_the_two_most_recent_snapshots(tmp_path, capsys):
    source = tmp_path / "live.db"
    destination = tmp_path / "backups"
    _write_example_database(source, "first")
    for value in ("first", "second", "third"):
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE example SET value = ?", (value,))
        main(
            [
                "backup",
                "--database-url",
                _sqlite_url(source),
                "--to",
                str(destination),
                "--keep",
                "2",
            ]
        )
        snapshot = Path(json.loads(capsys.readouterr().out)["backup_path"])
        assert _read_values(snapshot) == [value]

    assert sorted(_read_values(path) for path in destination.iterdir()) == [["second"], ["third"]]


def test_empty_source_cannot_displace_a_good_backup(tmp_path: Path) -> None:
    source = tmp_path / "lab.db"
    _write_example_database(source, "keep this")
    destination = tmp_path / "backups"
    saved = create_sqlite_backup(_sqlite_url(source), backup_dir=destination, keep=1)
    source.write_bytes(b"")

    with pytest.raises(BackupError):
        create_sqlite_backup(_sqlite_url(source), backup_dir=destination, keep=1)

    assert saved.backup_path and _read_values(saved.backup_path) == ["keep this"]
    assert list(destination.iterdir()) == [saved.backup_path]


@pytest.mark.parametrize("contents", [b"", b"broken"])
def test_forced_restore_rejects_unusable_snapshot_and_keeps_data(tmp_path, contents):
    snapshot = tmp_path / "bad.sqlite3"
    snapshot.write_bytes(contents)
    target = tmp_path / "target.db"
    _write_example_database(target, "keep this")

    with pytest.raises(SystemExit) as error:
        main(["restore", str(snapshot), "--database-url", _sqlite_url(target), "--force"])

    assert error.value.code == 1
    assert _read_values(target) == ["keep this"]


def test_damaged_live_database_preserves_the_last_backup_and_can_restore_elsewhere(
    tmp_path, capsys
):
    live = tmp_path / "live.db"
    snapshots = tmp_path / "backups"
    _write_example_database(live, "last good row")
    saved = create_sqlite_backup(_sqlite_url(live), backup_dir=snapshots, keep=1).backup_path
    assert saved is not None
    damaged = b"unreadable database" * 32
    live.write_bytes(damaged)

    for command in (
        ["backup", "--to", str(snapshots), "--keep", "1"],
        ["restore", str(saved), "--force"],
    ):
        with pytest.raises(SystemExit) as error:
            main([*command, "--database-url", _sqlite_url(live)])
        assert error.value.code == 1
        message = capsys.readouterr().err
        assert str(live.resolve()) in message
        if command[0] == "restore":
            assert "--database-url" in message
        assert live.read_bytes() == damaged
        assert list(snapshots.iterdir()) == [saved]

    recovered = tmp_path / "recovered.db"
    main(["restore", str(saved), "--database-url", _sqlite_url(recovered)])
    assert _read_values(recovered) == ["last good row"]


def test_restore_refuses_existing_database_without_force(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    with pytest.raises(BackupError, match="Refusing to overwrite"):
        restore_sqlite_backup(backup_path, _sqlite_url(target_path))

    assert _read_values(target_path) == ["target"]


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_restore_refuses_an_open_reader_and_succeeds_after_close(
    tmp_path: Path, journal: str
) -> None:
    backup = tmp_path / "backup.db"
    target = tmp_path / "target.db"
    _write_example_database(backup, "backup")
    _write_example_database(target, "current")
    with closing(sqlite3.connect(target)) as reader:
        assert reader.execute(f"PRAGMA journal_mode={journal}").fetchone() == (journal,)
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM example").fetchone() == ("current",)
        with pytest.raises(BackupError, match="in use"):
            restore_sqlite_backup(backup, _sqlite_url(target), force=True)
        assert _read_values(target) == ["current"]

    restore_sqlite_backup(backup, _sqlite_url(target), force=True)
    assert _read_values(target) == ["backup"]


@pytest.mark.parametrize("writer_open", [True, False], ids=["idle-writer", "interrupted-writer"])
def test_failed_restore_preserves_uncheckpointed_rows(tmp_path, monkeypatch, writer_open):
    backup = tmp_path / "backup.db"
    target = tmp_path / "target.db"
    current = target if writer_open else tmp_path / "original.db"
    _write_example_database(backup, "backup")
    _write_example_database(current, "current")
    replace = Path.replace

    def refuse_swap(source, destination):
        if destination == target.resolve():
            raise PermissionError("destination unavailable")
        return replace(source, destination)

    with closing(sqlite3.connect(current)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO example VALUES ('latest')")
        writer.commit()
        if not writer_open:
            # Recreate the files left by an abrupt exit, before SQLite folds
            # the last commit into the main file on a clean shutdown.
            target.write_bytes(current.read_bytes())
            target.with_suffix(".db-wal").write_bytes(current.with_suffix(".db-wal").read_bytes())
        with monkeypatch.context() as fault:
            fault.setattr(Path, "replace", refuse_swap)
            with pytest.raises(BackupError if writer_open else PermissionError):
                restore_sqlite_backup(backup, _sqlite_url(target), force=True)
        assert _read_values(target) == ["current", "latest"]
    assert _read_values(target) == ["current", "latest"]
    restore_sqlite_backup(backup, _sqlite_url(target), force=True)
    assert _read_values(target) == ["backup"]


def test_restore_refuses_locked_target_database(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    lock_connection = sqlite3.connect(target_path)
    lock_connection.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(BackupError, match="appears to be in use"):
            restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    finally:
        lock_connection.rollback()
        lock_connection.close()

    assert _read_values(target_path) == ["target"]


def test_restore_refuses_when_database_lock_is_held(tmp_path: Path) -> None:
    # Simulates a *running* server: it holds the advisory lock but has no active
    # SQLite transaction (an idle WAL pool connection), which the old
    # BEGIN EXCLUSIVE probe could not detect.
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    lock_path = database_lock_path(_sqlite_url(target_path))
    assert lock_path is not None
    server_lock = ProcessLock(lock_path)
    assert server_lock.acquire()
    try:
        with pytest.raises(BackupError, match="appears to be running"):
            restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    finally:
        server_lock.release()

    assert _read_values(target_path) == ["target"]

    # Once the "server" releases the lock, restore proceeds normally.
    result = restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    assert result.restored_path == target_path.resolve()
    assert _read_values(target_path) == ["backup"]


def test_database_lock_path_only_for_file_backed_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "lab.db"
    assert database_lock_path(_sqlite_url(db_path)) is not None
    assert database_lock_path("sqlite+pysqlite:///:memory:") is None
    assert database_lock_path("postgresql+psycopg://example") is None


def test_backup_does_not_create_a_missing_database(tmp_path, capsys):
    missing = tmp_path / "absent %3F #1.db"
    folder = tmp_path / "backups"

    with pytest.raises(SystemExit) as failure:
        main(["backup", "--database-url", _sqlite_url(missing), "--to", str(folder)])

    assert failure.value.code != 0
    assert missing.name in capsys.readouterr().err
    assert not missing.exists()
    assert not list(folder.glob("*"))


def test_restore_replaces_target_database_with_backup(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    result = restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)

    assert result.restored_path == target_path.resolve()
    assert _read_values(target_path) == ["backup"]


def test_backup_and_restore_cli_round_trip(tmp_path: Path, capsys) -> None:
    # A literal %3F must survive SQLite URI decoding, including on Windows.
    db_path = tmp_path / "source %3F #1.db"
    restored_path = tmp_path / "restored %3F #2.db"
    backup_dir = tmp_path / ("my backups #1" if os.name == "nt" else "my backups ? #1")
    _write_example_database(db_path, "from-cli")

    main(
        [
            "backup",
            "--database-url",
            _sqlite_url(db_path),
            "--to",
            str(backup_dir),
            "--keep",
            "1",
        ]
    )
    backup_output = json.loads(capsys.readouterr().out)

    main(
        [
            "restore",
            backup_output["backup_path"],
            "--database-url",
            _sqlite_url(restored_path),
        ]
    )
    restore_output = json.loads(capsys.readouterr().out)

    assert Path(backup_output["backup_path"]).exists()
    assert restore_output["restored_path"] == str(restored_path.resolve())
    assert _read_values(restored_path) == ["from-cli"]
    assert _read_values(db_path) == ["from-cli"]


@pytest.mark.parametrize("location", ["file:current.db", "file:current%20one.db", "absolute"])
def test_restore_reopens_the_same_file_as_the_app(tmp_path, monkeypatch, location):
    from lab_tracker.config import Settings
    from lab_tracker.db import get_engine

    monkeypatch.chdir(tmp_path)
    if location == "absolute":
        location = (tmp_path / "test #1.db").as_uri()
    url = f"sqlite+pysqlite:///{location}?uri=true&mode=rwc"
    engine = get_engine(Settings(database_url=url))
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE example (value TEXT)")
            conn.exec_driver_sql("INSERT INTO example VALUES ('before')")
            path = Path(conn.exec_driver_sql("PRAGMA database_list").one()[2])
        saved = create_sqlite_backup(url, backup_dir=tmp_path / "backups", skip_missing=True)
        assert saved.backup_path and _read_values(saved.backup_path) == ["before"]
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE example SET value = 'after'")
        engine.dispose()
        lock = ProcessLock(database_lock_path(_sqlite_url(path)))
        assert lock.acquire()
        try:
            with pytest.raises(BackupError, match="lock"):
                restore_sqlite_backup(saved.backup_path, url, force=True)
        finally:
            lock.release()
        assert _read_values(path) == ["after"]
        restore_sqlite_backup(saved.backup_path, url, force=True)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT value FROM example").scalar_one() == "before"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "name",
    ["file::memory:?uri=true", "file:%3Amemory:?uri=true", "file:shared?mode=memory&uri=true"],
)
def test_memory_uri_has_no_disk_backup_or_lock(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    url = f"sqlite:///{name}"
    assert database_lock_path(url) is None
    with pytest.raises(BackupError, match="file-backed"):
        create_sqlite_backup(url, backup_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_recovery_reports_a_blocked_directory_without_touching_data(tmp_path, capsys, command):
    source = tmp_path / "live.db"
    _write_example_database(source, "keep")
    saved = create_sqlite_backup(_sqlite_url(source), backup_dir=tmp_path / "good").backup_path
    blocked = tmp_path / "occupied"
    blocked.write_bytes(b"existing file")
    args = (
        ["backup", "--database-url", _sqlite_url(source), "--to", str(blocked)]
        if command == "backup"
        else ["restore", str(saved), "--database-url", _sqlite_url(blocked / "target.db")]
    )
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert f"{command.title()} failed" in message and str(blocked) in message
    assert "Traceback" not in message
    assert _read_values(source) == _read_values(saved) == ["keep"]
    assert blocked.read_bytes() == b"existing file"


@pytest.mark.parametrize(
    "location",
    [
        "file://remote/test.db?uri=true",
        "file:test.db?uri=true&vfs=custom",
        "file:test.db?uri=maybe",
        "file:test.db#different?uri=true",
    ],
)
def test_restore_refuses_an_ambiguous_destination_before_writing(tmp_path, monkeypatch, location):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "saved.db"
    target = tmp_path / "test.db"
    _write_example_database(source, "backup")
    _write_example_database(target, "live")
    with pytest.raises(BackupError):
        restore_sqlite_backup(source, f"sqlite+pysqlite:///{location}", force=True)
    assert _read_values(target) == ["live"]
    assert _read_values(source) == ["backup"]
    assert set(tmp_path.iterdir()) == {source, target}
