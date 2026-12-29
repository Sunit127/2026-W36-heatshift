"""Safe SQLite backup, verification, and restore operations for HeatShift."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REQUIRED_COLUMNS = {
    "plans": {"share_token", "payload", "created_at", "expires_at"},
    "schema_migrations": {"version", "applied_at"},
}
RATE_LIMIT_COLUMNS = {
    "rate_limit_config": {"id", "salt"},
    "rate_limit_buckets": {"client_hash", "window_start", "request_count"},
}
BACKUP_NAME_RE = re.compile(r"^heatshift-(\d{8}T\d{6}Z)\.sqlite3$")


class DatabaseAdminError(RuntimeError):
    """Raised when an administration operation cannot be completed safely."""


def _connect_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5)


def verify_database(path: Path) -> dict[str, int]:
    """Check SQLite integrity, the HeatShift schema, and stored JSON payloads."""
    path = path.resolve()
    if not path.is_file():
        raise DatabaseAdminError(f"Database does not exist: {path}")

    try:
        with _connect_read_only(path) as connection:
            result = connection.execute("PRAGMA quick_check").fetchone()
            if result is None or result[0] != "ok":
                raise DatabaseAdminError("SQLite integrity check failed")

            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            missing_tables = REQUIRED_COLUMNS.keys() - tables
            if missing_tables:
                missing = ", ".join(sorted(missing_tables))
                raise DatabaseAdminError(f"Missing required tables: {missing}")

            for table, required_columns in REQUIRED_COLUMNS.items():
                columns = {
                    row[1]
                    for row in connection.execute(f"PRAGMA table_info({table})")
                }
                missing_columns = required_columns - columns
                if missing_columns:
                    missing = ", ".join(sorted(missing_columns))
                    raise DatabaseAdminError(
                        f"Table {table} is missing required columns: {missing}"
                    )

            migration_one = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version=1"
            ).fetchone()
            if migration_one is None:
                raise DatabaseAdminError("Required schema migration 1 is missing")

            migration_two = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version=2"
            ).fetchone()
            if migration_two is not None:
                for table, required_columns in RATE_LIMIT_COLUMNS.items():
                    if table not in tables:
                        raise DatabaseAdminError(f"Missing required table: {table}")
                    columns = {
                        row[1]
                        for row in connection.execute(f"PRAGMA table_info({table})")
                    }
                    missing_columns = required_columns - columns
                    if missing_columns:
                        missing = ", ".join(sorted(missing_columns))
                        raise DatabaseAdminError(
                            f"Table {table} is missing required columns: {missing}"
                        )
                salt = connection.execute(
                    "SELECT salt FROM rate_limit_config WHERE id=1"
                ).fetchone()
                if salt is None or len(salt[0]) != 32:
                    raise DatabaseAdminError("Rate-limit configuration is invalid")

            # Older backups gain retry support at startup. For v3, require the
            # same unique conflict target as the live save path, without writing.
            if connection.execute("SELECT 1 FROM schema_migrations WHERE version=3").fetchone():
                connection.execute(
                    "EXPLAIN INSERT INTO plans(retry_hash) VALUES(NULL) "
                    "ON CONFLICT(retry_hash) DO NOTHING"
                )
                if connection.execute(
                    "SELECT 1 FROM plans WHERE retry_hash IS NOT NULL AND "
                    "(typeof(retry_hash) != 'blob' OR length(retry_hash) != 32) LIMIT 1"
                ).fetchone():
                    raise DatabaseAdminError("Invalid plan retry digest")

            plan_count = 0
            for (payload,) in connection.execute("SELECT payload FROM plans"):
                plan_count += 1
                try:
                    decoded = json.loads(payload)
                except (TypeError, json.JSONDecodeError) as exc:
                    raise DatabaseAdminError(
                        "Stored plan payload is not valid JSON"
                    ) from exc
                if not isinstance(decoded, dict):
                    raise DatabaseAdminError("Stored plan payload is not a JSON object")
    except sqlite3.Error as exc:
        raise DatabaseAdminError(f"Could not verify SQLite database: {exc}") from exc

    return {"plans": plan_count}


def _sync_path(path: Path) -> None:
    with path.open("rb") as file_handle:
        os.fsync(file_handle.fileno())
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _temporary_path(destination: Path) -> Path:
    handle, name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    os.close(handle)
    return Path(name)


def _copy_database(source: Path, destination: Path) -> None:
    temporary = _temporary_path(destination)
    try:
        with _connect_read_only(source) as source_connection:
            with sqlite3.connect(temporary) as destination_connection:
                source_connection.backup(destination_connection)
                # Quota buckets are operational ephemera and may represent
                # pseudonymous client activity; never extend their lifetime in
                # a backup or restored database.
                has_rate_buckets = destination_connection.execute(
                    "SELECT 1 FROM sqlite_schema "
                    "WHERE type='table' AND name='rate_limit_buckets'"
                ).fetchone()
                if has_rate_buckets is not None:
                    destination_connection.execute("DELETE FROM rate_limit_buckets")
        os.chmod(temporary, 0o600)
        verify_database(temporary)
        os.replace(temporary, destination)
        _sync_path(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def backup_database(source: Path, destination: Path) -> dict[str, int]:
    """Create a verified, atomic online backup without replacing an old backup."""
    source = source.resolve()
    destination = destination.resolve()
    if source == destination:
        raise DatabaseAdminError("Backup destination must differ from the source")
    if not destination.parent.is_dir():
        raise DatabaseAdminError(
            f"Backup directory does not exist: {destination.parent}"
        )
    if destination.exists():
        raise DatabaseAdminError(f"Refusing to overwrite existing backup: {destination}")

    details = verify_database(source)
    try:
        _copy_database(source, destination)
    except sqlite3.Error as exc:
        raise DatabaseAdminError(f"Could not create SQLite backup: {exc}") from exc
    return details


def _sidecar_paths(database: Path) -> tuple[Path, Path]:
    return (Path(f"{database}-wal"), Path(f"{database}-shm"))


def restore_database(
    backup: Path,
    destination: Path,
    *,
    service_stopped: bool = False,
) -> tuple[dict[str, int], Path]:
    """Restore a verified backup and retain a verified pre-restore safety copy."""
    if not service_stopped:
        raise DatabaseAdminError(
            "Restore requires --confirm-service-stopped after stopping Uvicorn"
        )

    backup = backup.resolve()
    destination = destination.resolve()
    if backup == destination:
        raise DatabaseAdminError("Restore source must differ from the destination")
    if not destination.is_file():
        raise DatabaseAdminError(f"Restore destination does not exist: {destination}")

    active_sidecars = [path for path in _sidecar_paths(destination) if path.exists()]
    if active_sidecars:
        names = ", ".join(path.name for path in active_sidecars)
        raise DatabaseAdminError(
            f"Refusing restore while SQLite sidecars exist: {names}. "
            "Stop the service and checkpoint/close the database first."
        )

    details = verify_database(backup)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safety_copy = destination.with_name(
        f"{destination.name}.before-restore-{timestamp}"
    )
    if safety_copy.exists():
        raise DatabaseAdminError(f"Safety copy already exists: {safety_copy}")

    backup_database(destination, safety_copy)
    try:
        _copy_database(backup, destination)
    except Exception:
        safety_copy.replace(destination)
        raise
    return details, safety_copy


def prune_backups(
    directory: Path,
    *,
    retention_days: int,
    keep: int = 3,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, list[str]]:
    """Select or remove old managed backups while preserving verified copies."""
    if not 1 <= retention_days <= 3_650:
        raise DatabaseAdminError("Retention days must be between 1 and 3650")
    if not 1 <= keep <= 100:
        raise DatabaseAdminError("Keep count must be between 1 and 100")
    if directory.is_symlink():
        raise DatabaseAdminError("Backup directory must not be a symlink")

    directory = directory.resolve()
    if not directory.is_dir():
        raise DatabaseAdminError(f"Backup directory does not exist: {directory}")

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        raise DatabaseAdminError("Current time must include a timezone")
    current_time = current_time.astimezone(timezone.utc)

    backups: list[tuple[datetime, Path, os.stat_result]] = []
    for path in directory.iterdir():
        match = BACKUP_NAME_RE.fullmatch(path.name)
        if match is None:
            continue
        if path.is_symlink() or not path.is_file():
            raise DatabaseAdminError(
                f"Managed backup path is not a regular file: {path.name}"
            )
        try:
            timestamp = datetime.strptime(
                match.group(1),
                "%Y%m%dT%H%M%SZ",
            ).replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise DatabaseAdminError(
                f"Invalid managed backup timestamp: {path.name}"
            ) from exc
        if timestamp > current_time + timedelta(minutes=5):
            raise DatabaseAdminError(
                f"Managed backup has a future timestamp: {path.name}"
            )
        backups.append((timestamp, path, path.stat(follow_symlinks=False)))

    backups.sort(key=lambda item: item[0], reverse=True)
    retained = backups[:keep]
    # Never remove an older recovery point until the protected recent set is
    # known to contain structurally valid, readable backups.
    for _, path, _ in retained:
        verify_database(path)

    cutoff = current_time - timedelta(days=retention_days)
    candidates = [item for item in backups[keep:] if item[0] < cutoff]
    if apply and candidates:
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            for _, path, original_stat in candidates:
                current_stat = path.stat(follow_symlinks=False)
                if (
                    path.is_symlink()
                    or current_stat.st_dev != original_stat.st_dev
                    or current_stat.st_ino != original_stat.st_ino
                ):
                    raise DatabaseAdminError(
                        f"Managed backup changed during pruning: {path.name}"
                    )
                os.unlink(path.name, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    return {
        "candidates": [path.name for _, path, _ in candidates],
        "retained": [path.name for _, path, _ in backups if path.exists()],
    }


def _default_database() -> Path:
    return Path(os.getenv("HEATSHIFT_DB_PATH", "server/heatshift.sqlite3"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify, back up, restore, or prune HeatShift SQLite backups."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify = subparsers.add_parser("verify", help="verify integrity and schema")
    verify.add_argument("database", nargs="?", type=Path, default=_default_database())

    backup = subparsers.add_parser("backup", help="create a new verified backup")
    backup.add_argument("destination", type=Path)
    backup.add_argument("--database", type=Path, default=_default_database())

    restore = subparsers.add_parser("restore", help="restore a verified backup")
    restore.add_argument("backup", type=Path)
    restore.add_argument("--database", type=Path, default=_default_database())
    restore.add_argument(
        "--confirm-service-stopped",
        action="store_true",
        help="confirm Uvicorn is stopped and no process has the database open",
    )

    prune = subparsers.add_parser(
        "prune",
        help="dry-run or apply retention to timestamped managed backups",
    )
    prune.add_argument("directory", type=Path)
    prune.add_argument("--retention-days", type=int, required=True)
    prune.add_argument("--keep", type=int, default=3)
    prune.add_argument(
        "--apply",
        action="store_true",
        help="delete selected backups; without this flag only report them",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "verify":
        details = verify_database(args.database)
        print(f"Verified {args.database}: {details['plans']} plan(s)")
    elif args.command == "backup":
        details = backup_database(args.database, args.destination)
        print(f"Backed up {details['plans']} plan(s) to {args.destination}")
    elif args.command == "restore":
        details, safety_copy = restore_database(
            args.backup,
            args.database,
            service_stopped=args.confirm_service_stopped,
        )
        print(
            f"Restored {details['plans']} plan(s) to {args.database}; "
            f"previous database saved at {safety_copy}"
        )
    else:
        result = prune_backups(
            args.directory,
            retention_days=args.retention_days,
            keep=args.keep,
            apply=args.apply,
        )
        mode = "Deleted" if args.apply else "Would delete"
        candidates = ", ".join(result["candidates"]) or "none"
        print(f"{mode}: {candidates}")
        print(f"Retained {len(result['retained'])} managed backup(s)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DatabaseAdminError as exc:
        raise SystemExit(f"Database operation failed: {exc}") from exc
