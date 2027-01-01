from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from soundexplorer_core.migration import migrate_legacy_data
from soundexplorer_core.runtime import RuntimePaths


def _paths(tmp_path: Path) -> RuntimePaths:
    legacy = tmp_path / "legacy"
    base = tmp_path / "new"
    return RuntimePaths(legacy, legacy, base / "config", base / "data", base / "cache", base / "logs", base / "transfer", legacy)


def test_migration_uses_sqlite_backup_and_is_idempotent(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (paths.legacy / "data").mkdir(parents=True)
    source = paths.legacy / "data" / "library.db"
    with sqlite3.connect(source) as database:
        database.execute("CREATE TABLE files(path TEXT)")
        database.executemany("INSERT INTO files VALUES(?)", [("a.wav",), ("b.wav",)])
    (paths.legacy / "soundexplorer_config.json").write_text(json.dumps({"font_size": 12}), encoding="utf-8")

    first = migrate_legacy_data(paths)
    second = migrate_legacy_data(paths)

    assert first.completed and first.attempted
    assert second.completed and second.skipped
    with sqlite3.connect(paths.data / "library.db") as database:
        assert database.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert database.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2
    assert paths.migration_marker.is_file()
    assert source.is_file()


def test_migration_failure_does_not_write_marker(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (paths.legacy / "data").mkdir(parents=True)
    (paths.legacy / "data" / "broken.db").write_bytes(b"not sqlite")
    report = migrate_legacy_data(paths)
    assert not report.completed
    assert report.errors
    assert not paths.migration_marker.exists()
