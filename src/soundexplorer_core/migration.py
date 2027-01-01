from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .runtime import RuntimePaths
from .safety import error_code, read_object, recovery_advice, temporary_sibling, write_object


@dataclass(slots=True)
class MigrationReport:
    attempted: bool = False
    completed: bool = False
    skipped: bool = False
    copied_databases: list[str] = field(default_factory=list)
    copied_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _database_counts(connection: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    names = {str(row[0]) for row in rows}
    for table in ("libraries", "files", "collections", "collection_items", "history", "favorites"):
        if table in names:
            counts[table] = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    return counts


def _check_database(connection: sqlite3.Connection) -> None:
    result = connection.execute("PRAGMA integrity_check").fetchone()
    if not result or result[0] != "ok":
        raise sqlite3.DatabaseError("Database integrity check failed")


def _copy_database(source: Path, destination: Path) -> bool:
    # A prior attempt may have finished this file. Never replace a live profile.
    existing = destination.exists()
    path = destination if existing else source
    if path.stat().st_size == 0:
        raise sqlite3.DatabaseError("Empty database")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as database:
        if existing:
            _check_database(database)
            return False
        with temporary_sibling(destination) as temporary:
            with closing(sqlite3.connect(temporary)) as backup:
                # Keep counts and backup on the same snapshot, including committed WAL pages.
                database.execute("BEGIN")
                counts = _database_counts(database)
                database.backup(backup)
                _check_database(backup)
                if _database_counts(backup) != counts:
                    raise sqlite3.DatabaseError("Database record counts changed")
            temporary.replace(destination)
    return True


def _copy_legacy_files(paths: RuntimePaths, report: MigrationReport) -> None:
    config_file = paths.legacy / paths.config_file.name
    layout_file = paths.legacy / paths.layout_file.name
    ucs_file = paths.legacy / "UCS" / "ucs_data.json"
    config = read_object(config_file) if config_file.exists() else {}
    db_dir = config.get("db_dir", "")
    if not isinstance(db_dir, str):
        raise ValueError("Invalid legacy database location")
    db_dir = db_dir.strip()
    source = Path(db_dir).expanduser() if db_dir else paths.legacy / "data"
    if not source.is_absolute():
        source = paths.legacy / source
    # Path.glob silently skips directory access errors. An unavailable custom
    # location must never look like a successful first launch with no data.
    if db_dir or source.exists():
        for item in sorted(source.iterdir()):
            if item.suffix.lower() != ".db" or not item.is_file():
                continue
            report.attempted = True
            if _copy_database(item, paths.data / item.name):
                report.copied_databases.append(item.name)

    for item, destination in (
        (config_file, paths.config_file),
        (layout_file, paths.layout_file),
        (ucs_file, paths.config / "ucs_data.json"),
    ):
        if not item.exists():
            continue
        report.attempted = True
        if destination.exists():
            read_object(destination)
            continue
        if item == config_file:
            # Only the newly imported legacy configuration points to our copy.
            # A current profile's explicit storage settings are never rewritten.
            if db_dir:
                config["db_dir"] = ""
            write_object(destination, config)
        else:
            write_object(destination, read_object(item))
        report.copied_files.append(item.name)


def migrate_legacy_data(paths: RuntimePaths, logger: logging.Logger | None = None) -> MigrationReport:
    """Copy legacy state once. Source files are never moved or removed."""

    log = logger or logging.getLogger(__name__)
    report = MigrationReport()
    stage = "runtime directories"
    try:
        paths.ensure_writable_directories()
        stage = "migration_v1.json"
        if paths.migration_marker.exists():
            if read_object(paths.migration_marker).get("completed") is not True:
                raise ValueError("Invalid migration marker")
            report.skipped = True
            report.completed = True
            return report
        stage = "legacy settings and databases"
        _copy_legacy_files(paths, report)
        report.skipped = not report.attempted
        stage = "migration_v1.json"
        write_object(
            paths.migration_marker,
            {**asdict(report), "completed": True, "completed_at": datetime.now(UTC).isoformat()},
        )
        report.completed = True
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        report.errors.append(f"Check {stage}. {recovery_advice(error)}")
        log.error("Legacy migration failed at %s (%s)", stage, error_code(error))
    return report
