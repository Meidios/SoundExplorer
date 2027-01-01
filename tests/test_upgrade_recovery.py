"""Upgrade only generated data. No installed library, media tree or audio device is needed."""

import errno
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from soundexplorer_core.cache import AnalysisCache, WaveformCache, analysis_cache_key
from soundexplorer_core.migration import migrate_legacy_data
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.storage import (
    SCHEMA_VERSION,
    AudioDatabase,
    CollectionsDB,
    DBManager,
    SearchHistoryDB,
    migrate_library_database,
    normalize_path,
)
from soundexplorer_services.preferences import Preferences


def _tree(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _legacy_library(path, media):
    # An old table without the extra metadata, waveform and analysis columns or FTS.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL,
                    name TEXT, size INTEGER, fmt TEXT, duration REAL, rate INTEGER, channels INTEGER,
                    bits TEXT, title TEXT, artist TEXT, descr TEXT, category TEXT, added TEXT)""")
        db.execute(
            "INSERT INTO files(id,path,name,size,title,descr) VALUES(7,?,?,?,?,?)",
            (media, "door.wav", 320, "Door", "Heavy impact"),
        )
        db.execute("PRAGMA user_version=1")


@pytest.mark.parametrize("custom", [False, True])
def test_legacy_copy_upgrade_restart_and_rollback(tmp_path, custom):
    paths = RuntimePaths.discover()
    paths.legacy.mkdir()
    source = tmp_path / "音效 #1" if custom else paths.legacy / "data"
    source.mkdir()
    media = tmp_path / "door.wav"
    media.write_bytes(b"source audio sentinel")
    original = str(media)
    _legacy_library(source / "lib_FX.db", original)
    with closing(sqlite3.connect(source / "meta.db")) as db, db:
        db.execute("CREATE TABLE libraries(name TEXT PRIMARY KEY,db_file TEXT NOT NULL)")
        db.execute("INSERT INTO libraries VALUES('FX','lib_FX.db')")
    with closing(sqlite3.connect(source / "collections.db")) as db, db:
        db.execute("CREATE TABLE collections(id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        db.execute("INSERT INTO collections VALUES(3, 'Doors')")
        db.execute("CREATE TABLE collection_items(collection_id INTEGER, file_path TEXT)")
        db.execute("INSERT INTO collection_items VALUES(3, ?)", (original,))
        db.execute("CREATE TABLE favorites(path TEXT PRIMARY KEY)")
        db.execute("INSERT INTO favorites VALUES(?)", (normalize_path(original),))
        db.execute("PRAGMA user_version=1")
    with closing(sqlite3.connect(source / "search_history.db")) as db, db:
        db.execute(
            "CREATE TABLE history(id INTEGER PRIMARY KEY, query TEXT, lib_name TEXT, folder_filter TEXT, collection_id INTEGER, result_count INTEGER, ts REAL)"
        )
        db.execute("INSERT INTO history VALUES(4,'impact','FX','',3,1,123)")
    cfg = {"db_dir": str(source) if custom else "", "last_library": "FX", "show_glow_effect": False}
    (paths.legacy / paths.config_file.name).write_text(json.dumps(cfg), encoding="utf-8")
    slot = {"name": "F1", "columns": [{"logical": 1, "width": 280}]}
    (paths.legacy / paths.layout_file.name).write_text(json.dumps({"slots": {"0": slot}}), encoding="utf-8")
    (paths.legacy / "Caches").mkdir()
    (paths.legacy / "Caches" / "old.bin").write_bytes(b"old cache")
    paths.transfer.mkdir()
    (paths.transfer / "edit.wav").write_bytes(b"delivered audio")
    before = _tree(paths.legacy), _tree(source), _tree(paths.transfer)
    report = migrate_legacy_data(paths)
    assert report.completed and len(report.copied_databases) == 4
    settings = Preferences(paths)
    restored = settings.load_config()
    assert restored["db_dir"] == "" and restored["reduce_motion"]
    assert settings.load_layout() == slot
    assert settings.save_layout(None, {"name": "New layout"}) and settings.save_config(restored)
    manager = DBManager(paths.data)
    library = manager.open(restored["last_library"])
    collections = CollectionsDB(paths.data)
    history = SearchHistoryDB(paths.data)
    with closing(manager._meta), closing(library.conn), closing(collections.conn), closing(history.conn):
        assert library.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert library.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert [r["path"] for r in library.search("impact")] == [original]
        assert library.conn.execute("SELECT rowid FROM files_fts WHERE files_fts MATCH 'impact'").fetchone()[0] == 7
        assert collections.get_favorites() == {normalize_path(original)}
        assert collections.list_collections() == [(3, "Doors")]
        assert collections.get_collection_paths(3) == [original]
        assert history.recent(with_filters=True) == [("impact", "FX", "", 3, 1, 123, "{}")]
        collections.set_favorite(original, False)
    manager.close_path_checks()
    assert migrate_legacy_data(paths).skipped
    assert settings.load_layout(0) == slot and settings.load_layout()["name"] == "New layout"
    with closing(CollectionsDB(paths.data).conn) as current:
        assert current.execute("SELECT count(*) FROM favorites").fetchone()[0] == 0

    # Simulate the old reader against a restored copy, without downgrading in place.
    rollback = tmp_path / "rollback"
    shutil.copytree(source, rollback)
    for folder, name in [(rollback, "lib_FX.db"), (paths.data, f"lib_FX.db.pre-v{SCHEMA_VERSION}.bak")]:
        with closing(sqlite3.connect((folder / name).as_uri() + "?mode=ro", uri=True)) as old:
            assert old.execute("PRAGMA user_version").fetchone()[0] == 1
            assert old.execute("SELECT id,path FROM files").fetchall() == [(7, original)]
            assert "analysis_state" not in {r[1] for r in old.execute("PRAGMA table_info(files)")}
    assert before == (_tree(paths.legacy), _tree(source), _tree(paths.transfer))
    assert media.read_bytes() == b"source audio sentinel"


def test_existing_profile_keeps_custom_database_and_cache_copy(tmp_path):
    paths = RuntimePaths.discover()
    paths.ensure_writable_directories()
    current = tmp_path / "custom"
    db = DBManager(current)
    db.close_path_checks()
    db._meta.close()
    media = tmp_path / "hit.wav"
    media.write_bytes(b"original")
    key = analysis_cache_key(media, 3, "stereo")
    archived = tmp_path / "snapshot"
    AnalysisCache(archived / "analysis").put(key, {"duration": 1})
    waveform = np.ones((2, 4, 2), dtype=np.float32)
    WaveformCache(archived / "waveforms").put(key, "fast", waveform)
    shutil.copytree(archived, paths.cache, dirs_exist_ok=True)
    cfg = {"db_dir": str(current), "last_library": "Default DB"}
    paths.config_file.write_text(json.dumps(cfg), encoding="utf-8")
    paths.migration_marker.write_text('{"completed": true}', encoding="utf-8")
    assert migrate_legacy_data(paths).skipped
    assert Preferences(paths).load_config()["db_dir"] == str(current)
    assert not list(paths.data.iterdir())
    assert AnalysisCache(paths.cache / "analysis").get(key) == {"duration": 1}
    waves = WaveformCache(paths.cache / "waveforms")
    np.testing.assert_equal(waves.get(key, "fast"), waveform)
    (paths.cache / "waveforms" / f"{key}.fast.npy").write_bytes(b"")
    assert waves.get(key, "fast") is None
    waves.put(key, "fast", waveform)
    np.testing.assert_equal(waves.get(key, "fast"), waveform)
    media.write_bytes(b"different length")
    assert waves.get(analysis_cache_key(media, 3, "stereo"), "fast") is None
    assert _tree(paths.cache) == _tree(archived)


def test_failed_schema_upgrade_rolls_back_and_preserves_backup(tmp_path):
    path = tmp_path / "library.db"
    _legacy_library(path, "door.wav")
    with closing(sqlite3.connect(path)) as db:

        def deny_fts(action, *_):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_VTABLE else sqlite3.SQLITE_OK

        db.set_authorizer(deny_fts)
        with pytest.raises(sqlite3.DatabaseError):
            migrate_library_database(db, path)
        db.set_authorizer(None)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT id FROM files").fetchall() == [(7,)]
        assert "analysis_state" not in {r[1] for r in db.execute("PRAGMA table_info(files)")}
    backup = tmp_path / f"library.db.pre-v{SCHEMA_VERSION}.bak"
    previous = backup.read_bytes()
    with closing(AudioDatabase(path).conn) as upgraded:
        assert upgraded.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert backup.with_suffix(".bak.1").read_bytes() == previous


@pytest.mark.parametrize("failure", ["legacy", "offline", "layout", "marker"])
def test_failed_copy_can_retry_without_partial_json_or_overwrite(tmp_path, monkeypatch, caplog, failure):
    paths = RuntimePaths.discover()
    paths.legacy.mkdir()
    secret = "private-name"
    external = tmp_path / secret
    config = paths.legacy / paths.config_file.name
    config.write_text("{broken" if failure == "legacy" else json.dumps({"db_dir": str(external)}), encoding="utf-8")
    (paths.legacy / paths.layout_file.name).write_text('{"slots": {}}', encoding="utf-8")
    if failure != "offline":
        external.mkdir()
        _legacy_library(external / "lib_fx.db", "door.wav")
    paths.ensure_writable_directories()
    existing = paths.data / "keep.db"
    _legacy_library(existing, "keep.wav")
    original = existing.read_bytes()
    target = paths.layout_file if failure == "layout" else paths.migration_marker
    replace = Path.replace
    with monkeypatch.context() as ctx:
        if failure in ("layout", "marker"):

            def fail_publish(path, destination):
                if destination == target:
                    raise OSError(errno.ENOSPC, "disk full", str(external))
                return replace(path, destination)

            ctx.setattr(Path, "replace", fail_publish)
        report = migrate_legacy_data(paths)
    assert not report.completed and report.errors and not paths.migration_marker.exists()
    assert not target.exists()
    assert secret not in caplog.text + repr(report.errors)
    assert not list(paths.config.glob("*.tmp"))
    if failure == "legacy":
        config.write_text(json.dumps({"db_dir": str(external)}), encoding="utf-8")
    if failure == "offline":
        external.mkdir()
        _legacy_library(external / "lib_fx.db", "door.wav")
    assert migrate_legacy_data(paths).completed and paths.migration_marker.is_file()
    assert (paths.data / "lib_fx.db").is_file()
    assert existing.read_bytes() == original
    assert json.loads(paths.layout_file.read_text(encoding="utf-8")) == {"slots": {}}


def test_migration_reads_committed_wal_after_abrupt_exit(tmp_path):
    import subprocess
    import sys

    paths = RuntimePaths.discover()
    data = paths.legacy / "data"
    data.mkdir(parents=True)
    source = data / "library #1.db"
    _legacy_library(source, "door.wav")
    child = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("UPDATE files SET title='Last commit'")
db.commit()
db.execute("UPDATE files SET title='Pending write'")
os._exit(23)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", child, str(source)], cwd=tmp_path, timeout=15)
    assert result.returncode == 23
    wal = source.with_suffix(".db-wal")
    snapshot = source.read_bytes(), wal.read_bytes()
    assert migrate_legacy_data(paths).completed
    assert snapshot == (source.read_bytes(), wal.read_bytes())
    with closing(sqlite3.connect(paths.data / source.name)) as copy:
        assert copy.execute("SELECT title FROM files").fetchone() == ("Last commit",)
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_malformed_marker_and_damaged_destination_do_not_claim_success(tmp_path):
    paths = RuntimePaths.discover()
    paths.ensure_writable_directories()
    (paths.legacy / "data").mkdir(parents=True)
    _legacy_library(paths.legacy / "data" / "library.db", "door.wav")
    destination = paths.data / "library.db"
    destination.write_bytes(b"")
    assert not migrate_legacy_data(paths).completed
    assert not paths.migration_marker.exists() and not destination.read_bytes()
    paths.migration_marker.write_text('{"completed":false}', encoding="utf-8")
    report = migrate_legacy_data(paths)
    assert not report.completed and "migration_v1.json" in report.errors[0]
    assert paths.migration_marker.read_text(encoding="utf-8") == '{"completed":false}'


def test_missing_or_invalid_catalog_never_recreates_a_library(tmp_path):
    folder = tmp_path / "damaged"
    folder.mkdir()
    orphan = folder / "lib_FX.db"
    _legacy_library(orphan, "door.wav")
    before = orphan.read_bytes()
    with pytest.raises(sqlite3.DatabaseError):
        DBManager(folder)
    meta = folder / "meta.db"
    assert not meta.exists()
    with closing(sqlite3.connect(meta)) as db, db:
        db.execute("CREATE TABLE libraries(name TEXT PRIMARY KEY,db_file TEXT NOT NULL)")
        db.execute("INSERT INTO libraries VALUES('FX','../lib_FX.db')")
    with pytest.raises(sqlite3.DatabaseError):
        DBManager(folder)
    assert not (tmp_path / "lib_FX.db").exists() and before == orphan.read_bytes()


def test_backup_failure_before_schema_change_preserves_both_generations(tmp_path, monkeypatch):
    source = tmp_path / "old.db"
    _legacy_library(source, "door.wav")
    backup = tmp_path / f"old.db.pre-v{SCHEMA_VERSION}.bak"
    backup.write_bytes(b"previous snapshot")
    backup.with_suffix(".bak.1").write_bytes(b"older snapshot")
    before = _tree(tmp_path)
    connect = sqlite3.connect

    def full(path, *args, **kwargs):
        if Path(path).suffix == ".tmp":
            raise OSError(errno.ENOSPC, "disk full")
        return connect(path, *args, **kwargs)

    with closing(connect(source)) as db:
        monkeypatch.setattr(sqlite3, "connect", full)
        with pytest.raises(OSError):
            migrate_library_database(db, source)
    assert _tree(tmp_path) == before
