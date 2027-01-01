"""SQLite file formats, connection setup and backed-up migrations."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .safety import temporary_sibling

SCHEMA_VERSION = 5


def _schema_version(connection: sqlite3.Connection) -> int:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise sqlite3.NotSupportedError("Database was created by a newer version")
    return version


def configure_connection(connection: sqlite3.Connection, *, timeout_ms: int = 5000) -> None:
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(f"PRAGMA busy_timeout={int(timeout_ms)}")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")


def _open_database(path: str | Path) -> sqlite3.Connection:
    # Some WAL setup/lock upgrades return BUSY without invoking busy_timeout.
    # Only retry a fresh connection, never replay a user's transaction.
    deadline = time.monotonic() + 5
    for delay in (0.025, 0.075, 0.15, 0.0):
        try:
            return _open_once(path, max(0, deadline - time.monotonic()))
        except sqlite3.OperationalError as exc:
            if not delay or getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY or time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
    raise AssertionError("Unreachable")


def _open_once(path: str | Path, remaining: float) -> sqlite3.Connection:
    try:
        if Path(path).stat().st_size == 0:
            raise sqlite3.DatabaseError("Empty database file")
    except FileNotFoundError:
        pass
    connection = sqlite3.connect(path, timeout=remaining, check_same_thread=False)
    try:
        _schema_version(connection)
        configure_connection(connection, timeout_ms=int(remaining * 1000))
        connection.execute("PRAGMA busy_timeout=5000")
        return connection
    except Exception:
        connection.close()
        raise


def connect(path: str | Path) -> sqlite3.Connection:
    connection = _open_database(path)
    connection.row_factory = sqlite3.Row
    return connection


def _backup_before_migration(connection: sqlite3.Connection, path: Path, target_version: int) -> Path:
    destination = path.with_suffix(path.suffix + f".pre-v{target_version}.bak")
    # A short write must not displace the last known good backup.
    with temporary_sibling(destination) as temporary:
        with closing(sqlite3.connect(temporary)) as backup:
            connection.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise sqlite3.DatabaseError("Invalid pre-upgrade backup")
        if destination.exists():
            destination.replace(destination.with_suffix(destination.suffix + ".1"))
        temporary.replace(destination)
    return destination


_COMPAT_COLUMNS = {
    "artwork": "INTEGER DEFAULT 0",
    "subcategory": "TEXT DEFAULT ''",
    "cateid": "TEXT DEFAULT ''",
    "library": "TEXT DEFAULT ''",
    "waveform_data": "TEXT DEFAULT ''",
    "loudness_rms": "REAL DEFAULT -999",
    "loudness_peak": "REAL DEFAULT -999",
    "brightness": "REAL DEFAULT -1",
    "harmonicity": "REAL DEFAULT -1",
    "noisiness": "REAL DEFAULT -1",
    "metadata_json": "TEXT DEFAULT ''",
}

_FILE_COLUMNS = {
    **_COMPAT_COLUMNS,
    "mtime_ns": "INTEGER DEFAULT 0",
    "source_size": "INTEGER DEFAULT 0",
    "analysis_version": "INTEGER DEFAULT 0",
    "metadata_version": "INTEGER DEFAULT 0",
    "last_seen_scan": "TEXT DEFAULT ''",
    "is_missing": "INTEGER DEFAULT 0",
    "integrated_lufs": "REAL",
    "true_peak": "REAL",
    "crest_factor": "REAL",
    "spectral_rolloff": "REAL",
    "spectral_flatness": "REAL",
    "zero_crossing_rate": "REAL",
    "transient_density": "REAL",
    "log_duration": "REAL",
    "preview_version": "INTEGER DEFAULT 0",
    "analysis_state": "TEXT DEFAULT 'pending'",
    "analysis_error": "TEXT DEFAULT ''",
}


def migrate_library_database(connection: sqlite3.Connection, path: str | Path) -> None:
    db_path = Path(path)
    current_version = _schema_version(connection)
    has_files = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone() is not None
    if not has_files:
        connection.execute(
            """CREATE TABLE files (
                id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, name TEXT, size INTEGER,
                fmt TEXT, duration REAL, rate INTEGER, channels INTEGER, bits TEXT,
                title TEXT DEFAULT '', artist TEXT DEFAULT '', descr TEXT DEFAULT '', category TEXT DEFAULT '',
                subcategory TEXT DEFAULT '', cateid TEXT DEFAULT '', library TEXT DEFAULT '', artwork INTEGER DEFAULT 0,
                waveform_data TEXT DEFAULT '', loudness_rms REAL DEFAULT -999, loudness_peak REAL DEFAULT -999,
                brightness REAL DEFAULT -1, harmonicity REAL DEFAULT -1, noisiness REAL DEFAULT -1,
                metadata_json TEXT DEFAULT '', added TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
    if has_files and current_version < SCHEMA_VERSION and db_path.exists() and db_path.stat().st_size:
        _backup_before_migration(connection, db_path, SCHEMA_VERSION)
    if current_version < SCHEMA_VERSION:
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
            for column, declaration in _FILE_COLUMNS.items():
                if column not in existing:
                    connection.execute(f'ALTER TABLE files ADD COLUMN "{column}" {declaration}')
            connection.execute("UPDATE files SET source_size=COALESCE(NULLIF(source_size,0),size,0)")
            connection.execute("UPDATE files SET preview_version=1 WHERE preview_version=0 AND waveform_data<>''")
            connection.execute(
                "UPDATE files SET analysis_state=CASE WHEN analysis_version>0 THEN 'ready' ELSE 'pending' END "
                "WHERE analysis_state IS NULL OR analysis_state='' OR analysis_state='running'"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_files_path ON files(path)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_files_scan ON files(last_seen_scan,is_missing)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_files_analysis_version ON files(analysis_version)")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_sessions (
                    root TEXT PRIMARY KEY NOT NULL,
                    scan_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    discovered INTEGER DEFAULT 0,
                    processed INTEGER DEFAULT 0,
                    failed INTEGER DEFAULT 0,
                    error TEXT DEFAULT '',
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS library_feature_stats (
                    analysis_version INTEGER PRIMARY KEY,
                    source_signature TEXT NOT NULL,
                    median_json TEXT NOT NULL,
                    iqr_json TEXT NOT NULL,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            connection.execute(
                """CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                    name, path, title, artist, descr, category, subcategory, cateid, library, metadata_json
                )"""
            )
            connection.execute("DELETE FROM files_fts")
            connection.execute(
                """INSERT INTO files_fts(rowid,name,path,title,artist,descr,category,subcategory,cateid,library,metadata_json)
                   SELECT id,name,path,title,artist,descr,category,subcategory,cateid,library,metadata_json FROM files"""
            )
            connection.execute("DROP TRIGGER IF EXISTS files_fts_au")
            connection.execute(
                """CREATE TRIGGER IF NOT EXISTS files_fts_ai AFTER INSERT ON files BEGIN
                   INSERT INTO files_fts(rowid,name,path,title,artist,descr,category,subcategory,cateid,library,metadata_json)
                   VALUES(new.id,new.name,new.path,new.title,new.artist,new.descr,new.category,new.subcategory,new.cateid,new.library,new.metadata_json); END"""
            )
            connection.execute(
                """CREATE TRIGGER IF NOT EXISTS files_fts_ad AFTER DELETE ON files BEGIN
                   DELETE FROM files_fts WHERE rowid=old.id; END"""
            )
            connection.execute(
                """CREATE TRIGGER files_fts_au AFTER UPDATE OF
                   name,path,title,artist,descr,category,subcategory,cateid,library,metadata_json ON files BEGIN
                   DELETE FROM files_fts WHERE rowid=old.id;
                   INSERT INTO files_fts(rowid,name,path,title,artist,descr,category,subcategory,cateid,library,metadata_json)
                   VALUES(new.id,new.name,new.path,new.title,new.artist,new.descr,new.category,new.subcategory,new.cateid,new.library,new.metadata_json); END"""
            )
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def migrate_shared_database(connection: sqlite3.Connection, path: str | Path) -> None:
    current_version = _schema_version(connection)
    if current_version >= SCHEMA_VERSION:
        return
    db_path = Path(path)
    if db_path.exists() and db_path.stat().st_size:
        _backup_before_migration(connection, db_path, SCHEMA_VERSION)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS favorites (
                path TEXT PRIMARY KEY NOT NULL,
                created TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
