from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest

from soundexplorer_core.analysis import ANALYSIS_VERSION, PREVIEW_VERSION
from soundexplorer_core.storage import (
    SCHEMA_VERSION,
    AudioDatabase,
    AudioRepository,
    DBManager,
    feature_statistics_signature,
    is_network_path,
    load_feature_statistics,
    normalize_path,
    parse_search_query,
    save_feature_statistics,
)


def _row(path: Path, name: str, scan: str) -> dict[str, object]:
    values = {column: None for column in AudioRepository.UPSERT_COLUMNS}
    values.update(
        path=str(path.resolve()),
        name=name,
        size=1,
        source_size=1,
        mtime_ns=2,
        fmt="WAV",
        duration=1.0,
        rate=48_000,
        channels=1,
        bits="PCM_16",
        title="Metal impact",
        artist="MEI",
        descr="Heavy door",
        category="DOOR",
        subcategory="Metal",
        cateid="DRMetal",
        library="Test",
        artwork=0,
        waveform_data="[]",
        loudness_rms=-20.0,
        loudness_peak=-1.0,
        brightness=30.0,
        harmonicity=10.0,
        noisiness=40.0,
        metadata_json="{}",
        analysis_version=2,
        metadata_version=1,
        last_seen_scan=scan,
        is_missing=0,
        preview_version=PREVIEW_VERSION,
        analysis_state="pending",
        analysis_error="",
    )
    return values


def test_schema_migration_search_and_incremental_state(tmp_path: Path) -> None:
    repository = AudioRepository(tmp_path / "library.db")
    audio = tmp_path / "root" / "door.wav"
    repository.upsert_many([_row(audio, "door.wav", "scan-one")])
    assert repository.connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert not repository.needs_scan(audio, 1, 2, PREVIEW_VERSION)
    assert repository.needs_scan(audio, 2, 2, PREVIEW_VERSION)

    results = repository.search(parse_search_query('"metal impact" door -glass'))
    assert [row["name"] for row in results] == ["door.wav"]
    assert repository.search(parse_search_query("door -heavy")) == []

    missing = repository.finish_scan(tmp_path / "root", "scan-two")
    assert missing == 1
    assert repository.search(parse_search_query("door")) == []
    repository.touch_unchanged(audio, "scan-three")
    repository.connection.commit()
    assert len(repository.search(parse_search_query("door"))) == 1


def test_search_parser_keeps_global_exclusions() -> None:
    query = parse_search_query('door metal | impact -glass "heavy hit"')
    assert query.excluded_terms == ("glass",)
    assert "OR" in query.fts_expression
    assert '"heavy hit"' in query.fts_expression


def test_unc_paths_are_detected_as_network_sources() -> None:
    assert is_network_path(r"\\audio-server\library\kick.wav")


def test_path_keys_preserve_platform_normalization(tmp_path: Path) -> None:
    for path in (
        tmp_path / "SFX" / "IMPACT.WAV",
        tmp_path / "採集" / "Áudio_İ.wav",
        "C:/SFX/../FX/Metal.wav",
        r"C:\Mixed\\.\Sound.wav",
        r"D:\Folder.\TRAILING.wav. ",
        r"C:\SFX\NUL",
        r"C:\SFX\COM1.wav",
        r"\\server\share\SFX\Metal.wav",
        r"\\?\C:\SFX\LONG.wav",
        r"..\Metal.wav",
    ):
        expected = os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))
        assert normalize_path(path) == expected


def test_library_feature_statistics_are_persisted_and_invalidated(tmp_path: Path) -> None:
    repository = AudioRepository(tmp_path / "statistics.db")
    audio = tmp_path / "root" / "kick.wav"
    row = _row(audio, "kick.wav", "scan-one")
    row.update(analysis_version=ANALYSIS_VERSION, analysis_state="ready")
    repository.upsert_many([row])

    signature = feature_statistics_signature(repository.connection, ANALYSIS_VERSION)
    assert load_feature_statistics(repository.connection, ANALYSIS_VERSION, signature) is None
    save_feature_statistics(
        repository.connection,
        ANALYSIS_VERSION,
        signature,
        {"brightness": 25.0},
        {"brightness": 5.0},
    )
    assert load_feature_statistics(repository.connection, ANALYSIS_VERSION, signature) == (
        {"brightness": 25.0},
        {"brightness": 5.0},
    )

    repository.connection.execute("UPDATE files SET mtime_ns=mtime_ns+1 WHERE path=?", (normalize_path(audio),))
    repository.connection.commit()
    changed = feature_statistics_signature(repository.connection, ANALYSIS_VERSION)
    assert changed != signature
    assert load_feature_statistics(repository.connection, ANALYSIS_VERSION, changed) is None


def test_worker_connection_does_not_reset_running_analysis(tmp_path: Path) -> None:
    database = AudioDatabase(str(tmp_path / "library.db"))
    audio = normalize_path(tmp_path / "kick.wav")
    database.conn.execute(
        "INSERT INTO files(path,name,analysis_version,analysis_state) VALUES(?,?,?,?)",
        (audio, "kick.wav", 0, "running"),
    )
    database.conn.commit()

    worker = AudioDatabase(database.path)
    assert database.conn.execute("SELECT analysis_state FROM files WHERE path=?", (audio,)).fetchone()[0] == "running"

    recovered = database.recover_interrupted_work()
    assert recovered["analysis"] == 1
    assert database.conn.execute("SELECT analysis_state FROM files WHERE path=?", (audio,)).fetchone()[0] == "pending"
    worker.conn.close()
    database.conn.close()


def test_analysis_claims_match_the_original_state_and_file_version(tmp_path: Path) -> None:
    library = AudioDatabase(str(tmp_path / "library.db"))
    worker = AudioDatabase(library.path, worker=True)
    with closing(library.conn), closing(worker.conn):
        with library.conn:
            library.conn.executemany(
                "INSERT INTO files(path,name,source_size,mtime_ns,analysis_state) VALUES(?,?,?,?,'pending')",
                [
                    (str(tmp_path / name), name, 42, stamp)
                    for name, stamp in (("a.wav", 1), ("b.wav", None), ("c.wav", 3))
                ],
            )
        jobs = [tuple(row) for row in worker.iter_pending_analysis()]
        assert library.claim_analysis(jobs[:1]) == jobs[:1]
        assert worker.claim_analysis(jobs) == jobs[1:]
        with library.conn:
            library.conn.execute("UPDATE files SET analysis_state='ready' WHERE name='b.wav'")
            library.conn.execute("UPDATE files SET mtime_ns=4 WHERE name='c.wav'")
        for job in jobs[1:]:
            assert not worker.update_analysis(*job, error="stale read")
        worker.restore_running_analysis(jobs[1:])
        assert [
            (r["analysis_state"], r["mtime_ns"]) for r in library.conn.execute("SELECT * FROM files ORDER BY id")
        ] == [("running", 1), ("ready", None), ("running", 4)]
        assert library.update_analysis(*jobs[0], error="I/O error")
        assert not worker.update_analysis(*jobs[0], error="late error")
        assert library.get_by_path(jobs[0][0])["analysis_error"] == "I/O error"


def test_analysis_batch_checks_versions_and_rolls_back_together(tmp_path: Path) -> None:
    db = AudioDatabase(str(tmp_path / "results.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,source_size,mtime_ns,analysis_state) VALUES(?,42,1,'pending')",
                [(str(tmp_path / name),) for name in ("a.wav", "b.wav", "c.wav")],
            )
        jobs = db.claim_analysis([tuple(row) for row in db.iter_pending_analysis()])
        with db.conn:
            db.conn.execute("UPDATE files SET mtime_ns=2 WHERE path=?", (jobs[1][0],))
        updates = [(job, None, "failed", None) for job in jobs]

        def interrupted():
            yield updates[0]
            raise sqlite3.OperationalError("interrupted")

        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            db.update_analysis_batch(interrupted())
        assert not db.conn.in_transaction
        assert db.conn.execute("SELECT COUNT(*) FROM files WHERE analysis_state='running'").fetchone()[0] == 3
        assert db.update_analysis_batch(updates) == [True, False, True]
        assert not db.conn.in_transaction
        assert db.get_by_path(jobs[1][0])["analysis_state"] == "running"


def test_interrupted_scan_session_is_resumable_and_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "library"
    root.mkdir()
    database = AudioDatabase(str(tmp_path / "library.db"))
    database.add_scan_root(str(root))
    database.begin_scan_sessions([str(root)], "scan-one")

    assert database.incomplete_scan_roots() == [normalize_path(root)]
    recovered = database.recover_interrupted_work()
    assert recovered["scans"] == 1
    assert database.recover_interrupted_work()["scans"] == 0
    assert database.incomplete_scan_roots() == [normalize_path(root)]

    database.finish_scan_sessions([str(root)], "scan-one", "completed", 0, 0, 0)
    assert database.incomplete_scan_roots() == []
    database.conn.close()


def test_inactive_library_count_skips_current_owner_but_migrates_old_schema(tmp_path: Path) -> None:
    manager = DBManager(tmp_path)
    db = manager.create("Inactive")
    path = db.path
    db.conn.execute("INSERT INTO files(path,name) VALUES(?,?)", (str(tmp_path / "hit.wav"), "hit.wav"))
    db.conn.commit()
    db.conn.close()
    manager._meta.close()

    reopened = DBManager(tmp_path)
    assert reopened.library_count("Inactive") == 1
    assert path not in reopened._initialized
    # Model a 2.x library registered before the application restarted.
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION - 1}")
    connection.close()
    assert reopened.library_count("Inactive") == 1
    assert path in reopened._initialized
    backup = Path(f"{path}.pre-v{SCHEMA_VERSION}.bak")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as previous:
        assert previous.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
        assert previous.execute("SELECT name FROM files").fetchone()[0] == "hit.wav"
    migrated = reopened.open("Inactive")
    assert [row["name"] for row in migrated.search("hit")] == ["hit.wav"]
    migrated.conn.close()
    reopened._meta.close()


def test_path_recheck_after_external_write_preserves_oldest_row_and_fts(tmp_path: Path) -> None:
    path = str(tmp_path / "library.db")
    AudioDatabase(path).conn.close()
    canonical = str(tmp_path / "击打.wav")
    variant = os.path.join(str(tmp_path), "sub", "..", "击打.wav")
    other = os.path.join(str(tmp_path), ".", "other.wav")
    with sqlite3.connect(path) as external:
        external.executemany(
            "INSERT INTO files(path,name) VALUES(?,?)",
            [(variant, "original.wav"), (canonical, "duplicate.wav"), (other, "other.wav")],
        )
    external.close()
    for _ in range(2):
        db = AudioDatabase(path)
        assert [tuple(r) for r in db.conn.execute("SELECT id,path FROM files ORDER BY id")] == [
            (1, canonical),
            (3, os.path.normpath(other)),
        ]
        assert db.search("duplicate") == []
        assert [row["path"] for row in db.search("original")] == [canonical]
        db.conn.close()


def test_unfiltered_local_snapshot_uses_sequential_reads_only_for_large_dense_libraries(tmp_path: Path) -> None:
    db = AudioDatabase(str(tmp_path / "order.db"))
    with closing(db.conn) as conn:
        conn.executemany(
            "INSERT INTO files(path,name,is_missing) VALUES(?,?,?)",
            [(str(tmp_path / str(i)), ("Metal", "metal", "Wind")[i % 3], i == 7) for i in reversed(range(12))],
        )
        conn.commit()

        def check(sequential, **options):
            expected = list(db.iter_search(compact=True, **options))
            statements = []
            conn.set_trace_callback(statements.append)
            try:
                rows = list(db.iter_search(compact=True, local_snapshot=True, **options))
            finally:
                conn.set_trace_callback(None)
            assert rows == expected
            assert any("NOT INDEXED" in sql for sql in statements) == sequential

        check(False)
        mapping = conn.execute("PRAGMA mmap_size=4096").fetchone()
        if not mapping or not mapping[0]:
            pytest.skip("SQLite mapping is unavailable")
        check(True)
        check(False, query_text="metal")
        check(False, query_text="-wind")
        check(False, folder=str(tmp_path))
        check(False, limit=3)
        check(False, descending=True)
        check(False, sort_field="duration")
        conn.execute("UPDATE files SET is_missing=1 WHERE id>3")
        check(False)


def test_folder_query_counts_and_scoped_snapshot(tmp_path: Path) -> None:
    db = AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        roots = [tmp_path / f"Pack{i:02}" for i in range(18)]
        root = roots[0] / "Été_100%!" / "鼓组"
        child = root / "Kit" / "hit.wav"
        paths = [child, root / "renamed.wav", *(r / "other.wav" for r in roots[1:])]
        db.conn.executemany("INSERT INTO files(path,name,is_missing) VALUES(?,?,?)",
                            [(str(p), p.name, int(i == 1)) for i, p in enumerate(paths)])
        for interactive in (False, True):
            rows = list(db.iter_search("", str(root), interactive=interactive))
            assert [r["path"] for r in rows] == [str(child)]
            if os.name == "nt":
                assert len(list(db.iter_search("", str(root).lower(), interactive=interactive))) == 1
        assert sum(db.get_dir_counts().values()) == 18
        assert db.total_count() == 19  # Missing records remain available for recovery.
        assert db.live_count() == 18
        scoped = db.scan_states([str(p) for p in roots[:17]])
        assert len(scoped) == 18
        assert not any(row["path"] == str(paths[-1]) for row in scoped.values())
        assert not db.scan_states(roots, cancelled=lambda: True)


def test_rescan_and_remove_use_same_folder_scope_as_search(tmp_path: Path) -> None:
    root = tmp_path / "ÉTÉ_中文%!"
    root.mkdir()
    db = AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        db.add_scan_root(str(root))
        db.add_scan_root(str(root / "Kit"))
        db.add_scan_root(str(tmp_path / "Other"))
        db.conn.executemany("INSERT INTO files(name,path,last_seen_scan) VALUES(?,?,?)", [
            ("lost.wav", str(root / "lost.wav"), "before"),
            ("kept.wav", str(root / "Kit" / "kept.wav"), "now"),
            ("unrelated.wav", str(tmp_path / "ÉTÉX中文x!" / "unrelated.wav"), "before"),
        ])
        other = str(root).lower() if os.name == "nt" else str(root)
        assert len(list(db.iter_search("", other))) == db.folder_file_count(other) == 2
        assert db.finish_scan([other], "now") == 1
        assert [r["name"] for r in db.iter_search("", other)] == ["kept.wav"]
        assert db.folder_file_count(other) == 2
        db.remove_scan_root(other)
        assert db.total_count() == 1 and db.live_count() == 1
        assert [r[0] for r in db.conn.execute("SELECT path FROM scan_roots")] == [str(tmp_path / "Other")]


def test_directory_counts_match_platform_dirname_for_legacy_paths(tmp_path: Path) -> None:
    from collections import Counter

    paths = [
        r"D:\音效\冲击\hit.wav",
        r"D:\音效\冲击\hit2.wav",
        r"D:\root.wav",
        r"D:\mixed/path.wav",
        r"D:\repeated\\file.wav",
        r"D:relative.wav",
        r"\\server\share\file.wav",
        r"\\server\share\child\sound.wav",
        r"\\?\D:\abc\file.wav",
        "relative.wav",
        "/var/media/file.wav",
        "C:/folder/take.wav",
    ]
    db = AudioDatabase(str(tmp_path / "directories.db"))
    with closing(db.conn):
        db.conn.executemany("INSERT INTO files(path,is_missing) VALUES(?,?)", [(p, i % 2) for i, p in enumerate(paths)])
        assert db.get_dir_counts(include_missing=True) == Counter(map(os.path.dirname, paths))
        assert db.get_dir_counts() == Counter(map(os.path.dirname, paths[::2]))
        assert isinstance(db.conn.execute("SELECT 1").fetchone(), sqlite3.Row)


def test_path_collision_repair_rolls_back_on_failure(tmp_path: Path) -> None:
    path = str(tmp_path / "library.db")
    db = AudioDatabase(path)
    canonical = str(tmp_path / "hit.wav")
    variant = os.path.join(str(tmp_path), ".", "hit.wav")
    db.conn.executemany("INSERT INTO files(path) VALUES(?)", [(variant,), (canonical,)])
    db.conn.execute("CREATE TRIGGER fail_update BEFORE UPDATE OF path ON files BEGIN SELECT RAISE(ABORT, 'busy'); END")
    db.conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="busy"):
        db._deduplicate_paths()
    assert [r[0] for r in db.conn.execute("SELECT path FROM files ORDER BY id")] == [variant, canonical]
    db.conn.close()


@pytest.fixture
def inactive_library(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Path preflight uses Windows normpath rules")
    original = DBManager(tmp_path)
    db = original.create("Other")
    db.conn.execute("INSERT INTO files(path,name) VALUES(?,?)", (str(tmp_path / "hit.wav"), "original.wav"))
    db.conn.commit()
    db.conn.close()
    original._meta.close()
    manager = DBManager(tmp_path)
    monkeypatch.setattr(manager, "PREFLIGHT_MIN_ROWS", 1)
    try:
        yield manager, db.path
    finally:
        manager.close_path_checks()
        manager._meta.close()


def test_retire_rolls_back_uncommitted_ui_changes_before_returning(tmp_path):
    manager = DBManager(tmp_path)
    db = manager.create("Original")
    try:
        db.conn.execute("INSERT INTO files(path,name) VALUES('take.wav','pending.wav')")
        assert db.conn.in_transaction
        manager.retire(db)
        assert manager._retiring is None
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.conn.execute("SELECT 1")
        with closing(manager.open("Original").conn) as current:
            assert current.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
    finally:
        manager.close_path_checks()
        manager._meta.close()


def test_removal_waits_for_detached_connection_even_after_rename(tmp_path, monkeypatch):
    manager = DBManager(tmp_path)
    db = manager.create("Original")
    try:
        manager.retire(db)
        manager.rename("Original", "Renamed")
        pending = manager._retiring[1]
        join = pending.result
        steps = []

        def wait_for_close():
            join(5)
            steps.append("closed")

        monkeypatch.setattr(pending, "result", wait_for_close)
        with monkeypatch.context() as context:
            context.setattr(os, "remove", steps.append)
            manager.delete("Renamed")
        assert steps == ["closed", db.path]
        assert manager._retiring is None
    finally:
        manager.close_path_checks()
        manager._meta.close()


def test_inactive_preflight_reuses_only_a_clean_read(inactive_library, monkeypatch):
    manager, path = inactive_library
    assert manager.library_count("Other", prepare=True) == 1
    check = manager._path_checks[path]
    assert check.result.result(5)
    assert not check.guard.in_transaction
    assert manager.library_count("Other", prepare=True) == 1
    assert manager._path_checks[path] is check
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        check.guard.execute("CREATE TABLE unexpected(x)")
    assert path not in manager._initialized
    monkeypatch.setattr(AudioDatabase, "_deduplicate_paths", lambda self: pytest.fail("Repeated path check"))
    manager.rename("Other", "Renamed")
    db = manager.open("Renamed")
    with closing(db.conn):
        assert [row["name"] for row in db.search("original")] == ["original.wav"]
    assert not manager._path_checks
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        check.guard.execute("SELECT 1")


@pytest.mark.parametrize("during", [False, True])
def test_preflight_rechecks_dirty_paths_and_external_commits(inactive_library, tmp_path, during):
    manager, path = inactive_library

    def write_variant():
        with closing(sqlite3.connect(path)) as external, external:
            variant = os.path.join(str(tmp_path), ".", "hit.wav")
            external.execute("INSERT INTO files(path,name) VALUES(?,?)", (variant, "duplicate.wav"))

    if not during:
        write_variant()
    manager.library_count("Other", prepare=True)
    assert manager._path_checks[path].result.result(5) is during
    if during:
        write_variant()
    db = manager.open("Other")
    with closing(db.conn):
        assert db.total_count() == 1
        assert db.search("duplicate") == []
        assert [row["path"] for row in db.search("original")] == [str(tmp_path / "hit.wav")]


def test_open_during_preflight_cancels_and_does_not_wait(inactive_library, monkeypatch):
    manager, path = inactive_library
    started, release = Event(), Event()
    calls = []
    original = AudioDatabase._deduplicate_paths

    def slow_check(uri, cancelled):
        started.set()
        release.wait(5)
        return True

    def repair(db):
        calls.append(db.path)
        original(db)

    monkeypatch.setattr("soundexplorer_core.storage._check_inactive_paths", slow_check)
    monkeypatch.setattr(AudioDatabase, "_deduplicate_paths", repair)
    try:
        manager.library_count("Other", prepare=True)
        check = manager._path_checks[path]
        assert started.wait(5)
        manager.open("Other").conn.close()
        assert check.cancelled.is_set() and not check.result.done()
        assert calls == [path]
    finally:
        release.set()


def test_skip_network_preflight_and_release_on_shutdown(inactive_library, monkeypatch):
    manager, path = inactive_library
    with monkeypatch.context() as context:
        context.setattr("soundexplorer_core.storage.is_network_path", lambda _: True)
        assert manager.library_count("Other", prepare=True) == 1
        assert not manager._path_checks
    manager.library_count("Other", prepare=True)
    check = manager._path_checks[path]
    manager.close_path_checks()
    assert not manager._path_checks and check.result.done()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        check.guard.execute("SELECT 1")


def test_startup_preflight_preserves_current_owner_setup(inactive_library, monkeypatch):
    manager, path = inactive_library
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP INDEX idx_analysis_jobs")
    manager.prepare_open("Other")
    assert path in manager._path_checks
    monkeypatch.setattr(AudioDatabase, "_deduplicate_paths", lambda self: pytest.fail("Repeated startup check"))
    db = manager.open("Other", startup=True)
    with closing(db.conn):
        assert db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_analysis_jobs'").fetchone()
        assert not manager._path_checks


def test_startup_preflight_skips_old_library_and_keeps_backup(inactive_library):
    manager, path = inactive_library
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION - 1}")
    manager.prepare_open("Other")
    assert not manager._path_checks
    db = manager.open("Other", startup=True)
    with closing(db.conn):
        assert db.total_count() == 1
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    backup = Path(f"{path}.pre-v{SCHEMA_VERSION}.bak")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as previous:
        assert previous.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
        assert previous.execute("SELECT name FROM files").fetchone()[0] == "original.wav"


def test_preflight_limits_guard_handles(inactive_library, monkeypatch):
    manager, path = inactive_library
    monkeypatch.setattr(manager, "PREFLIGHT_LIMIT", 1)
    manager.prepare_open("Other")
    manager.prepare_open("Default DB")
    assert list(manager._path_checks) == [path]
    manager.open("Other").conn.close()
    manager.prepare_open("Default DB")
    assert len(manager._path_checks) == 1 and path not in manager._path_checks
