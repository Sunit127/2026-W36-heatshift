import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from server.db_admin import (
    DatabaseAdminError,
    backup_database,
    prune_backups,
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


def test_verify_requires_retry_storage_after_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "plans.sqlite"
    create_database(path, "Sample")
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            INSERT INTO schema_migrations VALUES(3, 'now');
            ALTER TABLE plans ADD COLUMN retry_hash BLOB;
            CREATE UNIQUE INDEX plans_retry_idx ON plans(retry_hash);
            UPDATE plans SET retry_hash = randomblob(32);
        """)
    assert verify_database(path) == {"plans": 1}
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE plans SET retry_hash = 42")
    with pytest.raises(DatabaseAdminError, match="retry digest"):
        verify_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE plans SET retry_hash = NULL")
        connection.execute("DROP INDEX plans_retry_idx")
    with pytest.raises(DatabaseAdminError, match="ON CONFLICT"):
        verify_database(path)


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


def test_prune_backups_is_dry_run_first_and_preserves_verified_minimum(
    tmp_path: Path,
) -> None:
    names = [
        "heatshift-20260901T000000Z.sqlite3",
        "heatshift-20261001T000000Z.sqlite3",
        "heatshift-20261220T000000Z.sqlite3",
        "heatshift-20261221T000000Z.sqlite3",
    ]
    for name in names:
        create_database(tmp_path / name, name)
    unrelated = tmp_path / "manual-copy.sqlite3"
    create_database(unrelated, "Manual")
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)

    preview = prune_backups(
        tmp_path,
        retention_days=30,
        keep=2,
        now=now,
    )
    assert preview["candidates"] == list(reversed(names[:2]))
    assert all((tmp_path / name).exists() for name in names)

    applied = prune_backups(
        tmp_path,
        retention_days=30,
        keep=2,
        apply=True,
        now=now,
    )
    assert applied["candidates"] == list(reversed(names[:2]))
    assert not any((tmp_path / name).exists() for name in names[:2])
    assert all((tmp_path / name).exists() for name in names[2:])
    assert unrelated.exists()


def test_prune_backups_rejects_unsafe_or_unverified_managed_paths(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    future = tmp_path / "heatshift-20270101T000000Z.sqlite3"
    create_database(future, "Future")
    with pytest.raises(DatabaseAdminError, match="future timestamp"):
        prune_backups(tmp_path, retention_days=30, now=now)
    future.unlink()

    invalid_date = tmp_path / "heatshift-20261340T000000Z.sqlite3"
    invalid_date.write_text("not reached", encoding="utf-8")
    with pytest.raises(DatabaseAdminError, match="Invalid managed backup timestamp"):
        prune_backups(tmp_path, retention_days=30, now=now)
    invalid_date.unlink()

    invalid = tmp_path / "heatshift-20261221T000000Z.sqlite3"
    invalid.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(DatabaseAdminError, match="Could not verify SQLite database"):
        prune_backups(tmp_path, retention_days=30, now=now)
    invalid.unlink()

    target = tmp_path / "target.sqlite3"
    create_database(target, "Target")
    symlink = tmp_path / "heatshift-20261220T000000Z.sqlite3"
    symlink.symlink_to(target)
    with pytest.raises(DatabaseAdminError, match="not a regular file"):
        prune_backups(tmp_path, retention_days=30, now=now)
