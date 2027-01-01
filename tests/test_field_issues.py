"""Regression tests for field failures using private databases and synthetic media."""
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import schema
from soundexplorer_core.cache import AnalysisCache, WaveformCache
from soundexplorer_core.storage import AudioDatabase
from soundexplorer_services import workers
from soundexplorer_ui.startup import lock_storage


def test_exclusive_writer_between_processes(tmp_path):
    code = """
import sys
from soundexplorer_ui.startup import lock_storage
try:
    guard = lock_storage(sys.argv[1])
except BlockingIOError:
    sys.exit(12)
guard.unlock()
"""
    def attempt():
        return subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=20,
                              env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}).returncode

    lock = lock_storage(tmp_path)
    try:
        assert attempt() == 12
    finally:
        lock.unlock()
    assert attempt() == 0


def test_busy_setup_retries_only_busy(tmp_path, monkeypatch):
    original = schema._open_once
    attempts = []

    def retry_once(path, remaining):
        attempts.append(remaining)
        if len(attempts) != 2:
            error = sqlite3.OperationalError()
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY if len(attempts) == 1 else sqlite3.SQLITE_IOERR_TRUNCATE
            raise error
        return original(path, remaining)

    monkeypatch.setattr(schema, "_open_once", retry_once)
    with closing(schema.connect(tmp_path / "library")) as conn:
        assert conn.execute("pragma busy_timeout").fetchone()[0] == 5000
    assert attempts[1] < attempts[0]
    with pytest.raises(sqlite3.OperationalError):
        schema.connect(tmp_path / "library")
    assert len(attempts) == 3


def test_busy_scan_rollback_and_retry(tmp_path):
    db = AudioDatabase(str(tmp_path / "db"))
    with closing(db.conn), closing(schema.connect(db.path)) as other:
        db.begin_scan_sessions([str(tmp_path)], "one")
        db.conn.execute("PRAGMA busy_timeout=1")
        other.execute("BEGIN IMMEDIATE")
        release = threading.Timer(0.03, other.commit)
        release.start()
        try:
            db.finish_scan_sessions(iter([str(tmp_path)]), "one", "failed", 1, 1, 1)
        finally:
            release.join()
        assert db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "failed"
        assert not db.conn.in_transaction

def scan(db, root, recovery=False):
    scanner = workers.Scanner([str(root)], db, recovery=recovery)
    reports = []
    scanner.done.connect(reports.append)
    scanner.run()
    assert "fatal_error" not in reports[0]
    return reports[0]


def test_checkpoint_probe_errors_on_stop_and_repair(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    media = tmp_path / "secret-recordings"
    media.mkdir()
    bad = media / "private.wav"
    bad.write_bytes(b"invalid")
    db = AudioDatabase(str(tmp_path / "library"))
    with closing(db.conn):
        job = workers.Scanner([str(media)], db)
        original = AudioDatabase.record_probe_errors
        def interrupt(self, failures, scan_id):
            original(self, failures, scan_id)
            job.cancel(shutdown=True)
        with monkeypatch.context() as patch:
            patch.setattr(AudioDatabase, "record_probe_errors", interrupt)
            job.run()
        assert db.get_by_path(str(bad))["analysis_state"] == "unreadable"
        assert '"status": "shutdown"' in caplog.text and "Scan completed" not in caplog.text
        assert "secret-recordings" not in caplog.text
        recovered = scan(db, media, recovery=True)
        assert recovered["known_unreadable"] == recovered["skipped"] == 1
        assert scan(db, media)["failed"] == 1
        with db.conn:
            db.conn.execute("UPDATE files SET analysis_error='LibsndfileError (2, system)'")
        assert scan(db, media, recovery=True)["failed"] == 1
        sf.write(bad, np.zeros(1000), 48000)
        assert scan(db, media, recovery=True)["updated"] == 1
        assert db.get_by_path(str(bad))["analysis_state"] == "pending"


def test_recovery_skips_rewrites_and_only_marks_unseen_in_scope(tmp_path):
    media = tmp_path / "root"
    media.mkdir()
    for path in (media / "one.wav", media / "two.wav", tmp_path / "other.wav"):
        sf.write(path, np.zeros(1000), 48000)
    db = AudioDatabase(str(tmp_path / "db"))
    with closing(db.conn):
        first = scan(db, tmp_path)
        (media / "two.wav").rename(tmp_path / "moved.wav")
        result = scan(db, media, recovery=True)
        assert result["missing"] == result["skipped"] == 1
        assert db.get_by_path(str(media / "one.wav"))["last_seen_scan"] == first["scan_id"]
        assert db.get_by_path(str(tmp_path / "other.wav"))["is_missing"] == 0
        (tmp_path / "moved.wav").rename(media / "two.wav")
        assert scan(db, media, recovery=True)["skipped"] == 2
        assert db.get_by_path(str(media / "two.wav"))["is_missing"] == 0


def test_analysis_counts_committed_errors_separately(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    db = AudioDatabase(str(tmp_path / "private.db"))
    with closing(db.conn):
        path = tmp_path / "private.wav"
        sf.write(path, np.zeros(1000), 48000)
        scan(db, path)
        path.write_bytes(b"bad")
        job = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        job.run()
        metrics = next(json.loads(r.message.split(" metrics ")[1]) for r in caplog.records
                       if r.message.startswith("Analysis metrics "))
        assert metrics["completed"] == metrics["failed"] == 1 and metrics["succeeded"] == 0
        assert metrics["succeeded_per_s"] == 0 and metrics["effective_mib_s"] == 0
        assert metrics["task"] and metrics["library"] and "private" not in caplog.text
        assert db.get_by_path(str(path))["analysis_state"] == "failed"


def test_analysis_speed_counts_overlap_once_and_includes_wall_time(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(workers.time, "perf_counter", lambda: now[0])
    activity = workers.ReadActivity()
    first = activity.enter()
    now[0] = 1.0
    second = activity.enter()
    now[0] = 3.0
    a = activity.leave(first)
    now[0] = 4.0
    b = activity.leave(second)
    assert activity.peak == 2 and a == b == 2
    rates = workers._AnalysisRates()
    assert all(value == 0 for value in rates.metrics(0, 0).values())
    for share in (a, b):
        rates.add(workers._AnalysisResult(("test", 0, 0), bytes_read=12 << 20, read_seconds=3,
                                          read_share_seconds=share))
    summary = rates.metrics(8, 2)
    assert summary["read_seconds"] == 6 and summary["read_active_seconds"] == 4
    assert summary["reader_mib_s"] == summary["throughput_mib_s"] == 4
    assert summary["active_read_mib_s"] == 6
    assert summary["effective_mib_s"] == 3 and summary["succeeded_per_s"] == 0.25


@pytest.mark.parametrize("network,rate", [(False, 24), (False, 48), (True, 3.8), (True, 55)])
def test_bulk_concurrency_requires_measured_gain_and_respects_drive(network, rate):
    window = workers._ReadWindow(network, large_queue=True)
    clip = workers._AnalysisResult(("source", 0, 0), bytes_read=8 << 20, read_seconds=8 / rate)
    for active in (1, 2, 3, 4):
        clip.read_share_seconds = clip.read_seconds / active
        for _ in range(4):
            window.record(clip)
        assert window.limit == min(active + 1, 4)
    reading = {index: ("source", False) for index in range(3)}
    assert window.can_start("source", reading, False)
    assert not window.can_start("other", reading, False)
    # A fourth reader adds only 6.7% over three. Fall back even if each
    # reader retains 80% of the original rate.
    clip.read_seconds /= 0.8
    clip.read_share_seconds = clip.read_seconds / 4
    window.record(clip)
    assert window.limit == 3
    clip.error = "offline"
    window.record(clip)
    assert window.limit == 1


def test_seek_drives_pauses_and_mixed_sources_do_not_trigger_bulk_growth():
    window = workers._ReadWindow(False, large_queue=True)
    clip = workers._AnalysisResult(("file", 0, 0), bytes_read=8 << 20, read_seconds=0.25, read_share_seconds=0.125)
    window.seek_sensitive = True
    for _ in range(16):
        window.record(clip)
    assert window.limit == 1
    window.seek_sensitive = False
    clip.pause_seconds = 1
    for _ in range(16):
        window.record(clip)
    assert window.limit == 1
    clip.pause_seconds = 0
    for _ in range(16):
        window.record(clip, single_drive=False)
    assert window.limit == 2


def test_medium_slow_network_payloads_probe_but_stalled_tiny_clips_drain():
    window = workers._ReadWindow(True, large_queue=True)
    clip = workers._AnalysisResult(("file", 0, 0), bytes_read=1 << 20, read_seconds=0.3, read_share_seconds=0.3)
    for _ in range(32):
        window.record(clip)
    assert window.limit == 2
    clip.bytes_read = 32768
    window.record(clip)
    assert window.limit == 1


def test_long_network_transfers_distinguish_file_length_from_stalled_open():
    window = workers._ReadWindow(True, large_queue=True)
    clip = workers._AnalysisResult(("long", 0, 0), bytes_read=100 << 20, read_seconds=25, read_share_seconds=25)
    for _ in range(4):
        window.record(clip)
    assert window.limit == 2
    clip.open_seconds = 2.0
    window.record(clip)
    assert window.limit == 1


def test_sustained_slow_network_trial_backoff_and_recovery():
    window = workers._ReadWindow(network=True, large_queue=True)
    result = workers._AnalysisResult(("large.wav", 12 << 20, 1), bytes_read=12 << 20, read_seconds=3.0)
    for expected in (1, 1, 1, 2, 2):
        window.record(result)
        assert window.limit == expected
    result.read_seconds = 5.0
    window.record(result)
    assert window.limit == 1
    result.read_seconds = 3.0
    for _ in range(16):
        window.record(result)
        assert window.limit == 1
    for _ in range(4):
        window.record(result)
    assert window.limit == 2
    result.error = "offline"
    window.record(result)
    assert window.limit == 1


def test_local_alternation_requires_sustained_improvement():
    window = workers._ReadWindow(network=False)
    result = workers._AnalysisResult(("test.wav", 8 << 20, 1), bytes_read=8 << 20)
    for read_time in [0.1, 0.5] * 50:
        result.read_seconds = read_time
        window.record(result)
        assert window.limit == 1
    for read_time in [0.08] * 8:
        result.read_seconds = read_time
        window.record(result)
    assert window.limit == 2
    result.read_seconds = 0.8
    for _ in range(4):
        window.record(result)
    assert window.limit == 1


def test_playback_pause_excluded_from_source_rate(tmp_path, monkeypatch):
    path = str(tmp_path / "pause.wav")
    sf.write(path, np.zeros(480), 48000)
    job = workers.AnalysisCoordinator("fake", settings={"enable_gpu_analysis": False})
    job._network_drives[os.path.splitdrive(os.path.normcase(path))[0]] = True
    stream = workers.stream_waveform_and_prefix
    now = [0.0]

    def delayed(*args, **kwargs):
        job.pause_event.set()
        assert kwargs["wait_for_io"]()
        now[0] += 0.25
        return stream(*args, **kwargs)

    def resume():
        now[0] += 5
        job.pause_event.clear()
        return True

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", delayed)
    monkeypatch.setattr(job, "_wait_for_io", resume)
    monkeypatch.setattr(workers.time, "perf_counter", lambda: now[0])
    with closing(job._gpu):
        result = job._analyze((path, 0, 0))
    assert not result.error
    assert result.pause_seconds == 5 and result.read_seconds == 0.25
    assert result.read_share_seconds == 0.25


@pytest.mark.parametrize("kind", ["analysis", "fast"])
def test_transient_cache_conflict_and_permanent_denial_preserve_previous(tmp_path, monkeypatch, kind):
    cache = AnalysisCache(tmp_path) if kind == "analysis" else WaveformCache(tmp_path)
    attempts = []
    original = Path.replace
    def denied(self, target):
        attempts.append(self)
        if len(attempts) != 3:
            raise PermissionError(5, "denied", "private.wav")
        return original(self, target)

    def put(n):
        if kind == "analysis":
            cache.put("item", {"value": n})
        else:
            cache.put("item", "fast", np.full((2, 2, 2), n, np.float32))

    monkeypatch.setattr(Path, "replace", denied)
    put(1)
    assert len(attempts) == 3 and len(set(attempts)) == 1
    with pytest.raises(PermissionError):
        put(2)
    assert len(attempts) == 7 and not list(tmp_path.glob("*.tmp"))
    if kind == "analysis":
        assert AnalysisCache(tmp_path).get("item") == {"value": 1}
    else:
        assert np.all(cache.get("item", "fast") == 1)


def test_competing_publishers_never_share_a_temporary(tmp_path, monkeypatch):
    original = Path.replace
    barrier = threading.Barrier(2, timeout=5)
    seen = set()

    def replace(self, target):
        # Synchronize the first attempts only. Windows can legitimately
        # refuse a concurrent replacement, leaving a single retrying writer.
        if self not in seen:
            seen.add(self)
            barrier.wait()
        return original(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(AnalysisCache(tmp_path).put, "same", {"n": i}) for i in range(2)]
        for task in tasks:
            task.result()
    assert len(seen) == 2
    assert AnalysisCache(tmp_path).get("same") in ({"n": 0}, {"n": 1})
    assert not list(tmp_path.glob("*.tmp"))


def test_long_job_progress_links_to_summary_without_paths(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    db = AudioDatabase(str(tmp_path / "private-library.db"))
    with closing(db.conn):
        path = tmp_path / "private-take.wav"
        sf.write(path, np.zeros(1000), 48000)
        scan(db, path)
        assert "Scan progress" not in caplog.text
        caplog.clear()
        monkeypatch.setattr(workers, "_PROGRESS_LOG_SECONDS", 0)
        scan(db, path)
        workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False}).run()
        report = next(m for m in caplog.messages if m.startswith("Analysis progress "))
        assert all(f"{field}=" in report for field in ("reader_mib_s", "active_read_mib_s", "effective_mib_s",
                                                      "succeeded_per_s", "elapsed_seconds"))
        for name in ("Scan", "Analysis"):
            summary = next(json.loads(message.split(" metrics ")[1]) for message in caplog.messages
                           if message.startswith(name + " metrics "))
            for event in ("started", "progress"):
                prefix = f"{name} {event} library={summary['library']} task={summary['task']} "
                assert any(message.startswith(prefix) for message in caplog.messages)
        assert "private-" not in caplog.text and str(tmp_path) not in caplog.text
