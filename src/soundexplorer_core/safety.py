"""Storage helpers shared by the migration, database and preferences layers."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any

from .source_identity import same_file_version as same_file_version


def library_id(path: str | Path) -> str:
    """Correlate jobs without recording the directory or the library name."""
    key = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(os.fsencode(key)).hexdigest()[:12]


def error_code(error: BaseException) -> str:
    """Record the class and numeric code only. Exception messages often include local paths."""
    code = getattr(error, "sqlite_errorcode", None)
    if code is None:
        code = getattr(error, "winerror", None) or getattr(error, "errno", None)
    name = type(error).__name__
    return f"{name} ({code})" if isinstance(code, int) else name


def recovery_advice(error: BaseException) -> str:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if isinstance(error, sqlite3.NotSupportedError):
        return "This database needs a newer SoundExplorer. Use a compatible version or restore a pre-upgrade copy."
    if code == sqlite3.SQLITE_FULL or getattr(error, "errno", None) == errno.ENOSPC:
        return "Storage is full. Free space on the destination drive and retry."
    if isinstance(error, PermissionError) or code in (sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY):
        return "Access denied. Check read and write permissions and close other applications using the files."
    if code in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
        return "The database is locked. Close other copies of SoundExplorer and retry."
    if isinstance(error, FileNotFoundError | NotADirectoryError) or code == sqlite3.SQLITE_CANTOPEN:
        return "Reconnect the storage and check the configured folder and its permissions before retrying."
    if isinstance(error, OSError) or code == sqlite3.SQLITE_IOERR:
        return "Check the storage connection, locked files, free space and folder permissions, then retry."
    if isinstance(error, sqlite3.DatabaseError):
        return (
            "Check the database files. Keep a copy and restore the complete database folder from a known good backup."
        )
    if isinstance(error, (ValueError, RecursionError)):
        return "Keep the original files and restore a known good backup before retrying."
    return "Check the input files and storage, then retry."


@contextmanager
def temporary_sibling(destination: Path) -> Iterator[Path]:
    """Keep temporary writes on the target volume and close the handle before SQLite or Windows opens it."""
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def read_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def write_object(path: Path, value: dict[str, Any], *, cancelled: Event | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary_sibling(path) as temporary:
        temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Save cancelled")
        temporary.replace(path)
