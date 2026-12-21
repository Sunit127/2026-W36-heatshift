import json
import os
import sqlite3
from pathlib import Path

import pytest

from server.db_admin import (
    DatabaseAdminError,
    backup_database,
    restore_database,
    verify_database,
)


def create_database(path: Path, name: str) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(1, 'now')"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(2, 'now')"
        )
        connection.execute(
            "CREATE TABLE plans ("
            "share_token TEXT PRIMARY KEY, payload TEXT NOT NULL, "
            "created_at TEXT NOT NULL, expires_at TEXT)"
        )
        connection.execute(
            "INSERT INTO plans(share_token,payload,created_at,expires_at) "
            "VALUES(?,?,?,?)",
            ("token", json.dumps({"shiftName": name}), "now", "later"),
        )
        connection.execute(
            "CREATE TABLE rate_limit_config ("
            "id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL)"
        )
        connection.execute(
            "INSERT INTO rate_limit_config(id,salt) VALUES(1,?)",
            (os.urandom(32),),
        )
        connection.execute(
            "CREATE TABLE rate_limit_buckets ("
            "client_hash BLOB PRIMARY KEY, window_start INTEGER NOT NULL, "
            "request_count INTEGER NOT NULL)"
        )


def read_shift_name(path: Path) -> str:
    with sqlite3.connect(path) as connection:
        payload = connection.execute("SELECT payload FROM plans").fetchone()[0]
    return json.loads(payload)["shiftName"]


def test_backup_and_restore_preserve_verified_data(tmp_path: Path) -> None:
    database = tmp_path / "heatshift.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    create_database(database, "Original")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO rate_limit_buckets"
            "(client_hash,window_start,request_count) VALUES(?,?,?)",
            (os.urandom(32), 1_800_000_000, 1),
        )

    assert backup_database(database, backup) == {"plans": 1}
    assert verify_database(backup) == {"plans": 1}
    assert os.stat(backup).st_mode & 0o777 == 0o600
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM rate_limit_buckets"
        ).fetchone()[0] == 1
    with sqlite3.connect(backup) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM rate_limit_buckets"
        ).fetchone()[0] == 0

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE plans SET payload=?",
            (json.dumps({"shiftName": "Changed"}),),
        )

    with pytest.raises(DatabaseAdminError, match="confirm-service-stopped"):
        restore_database(backup, database)

    details, safety_copy = restore_database(
        backup,
        database,
        service_stopped=True,
    )
    assert details == {"plans": 1}
    assert read_shift_name(database) == "Original"
    assert read_shift_name(safety_copy) == "Changed"
    assert os.stat(safety_copy).st_mode & 0o777 == 0o600


def test_backup_refuses_overwrite_and_invalid_schema(tmp_path: Path) -> None:
    database = tmp_path / "heatshift.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    create_database(database, "Original")
    backup_database(database, backup)

    with pytest.raises(DatabaseAdminError, match="Refusing to overwrite"):
        backup_database(database, backup)

    invalid = tmp_path / "invalid.sqlite3"
    with sqlite3.connect(invalid) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(DatabaseAdminError, match="Missing required tables"):
        verify_database(invalid)

    legacy = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(1, 'now')"
        )
        connection.execute(
            "CREATE TABLE plans ("
            "share_token TEXT PRIMARY KEY, payload TEXT NOT NULL, "
            "created_at TEXT NOT NULL, expires_at TEXT)"
        )
    assert verify_database(legacy) == {"plans": 0}


def test_restore_refuses_database_with_sidecars(tmp_path: Path) -> None:
    database = tmp_path / "heatshift.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    create_database(database, "Current")
    create_database(backup, "Backup")
    Path(f"{database}-wal").touch()

    with pytest.raises(DatabaseAdminError, match="sidecars exist"):
        restore_database(backup, database, service_stopped=True)
