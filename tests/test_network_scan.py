from __future__ import annotations

import json
import os
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.analysis import waveform_envelope
from soundexplorer_services import workers


def test_input_temporarily_limits_dispatch_and_coalesces_only_progress(tmp_path, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="soundexplorer.analysis")
    db = workers.AudioDatabase(str(tmp_path / "interaction.db"))
    paths = [str(tmp_path / f"sound{i}.wav") for i in range(10)]
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,analysis_state,source_size,mtime_ns) VALUES(?,'pending',128,1)",
                [(path,) for path in paths],
            )
        now = [10.0]
        timer = MagicMock(wraps=workers.time)
        timer.monotonic.side_effect = lambda: now[0]
        monkeypatch.setattr(workers, "time", timer)
        monkeypatch.setattr(workers, "is_network_path", lambda _: False)
        worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False}, progress_interval=1.0)
        worker.record_ui_tick()
        worker.yield_to_input()
        now[0] += 0.15
        worker.yield_to_input()
        now[0] += 0.10
        worker.record_ui_tick()
        claims, notifications, progress = [], [], []
        claim = workers.AudioDatabase.claim_analysis
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)

        def record_claim(database, jobs):
            claims.append(len(jobs))
            return claim(database, jobs)

        def analyze(job, preview):
            if job[0] == paths[1]:
                now[0] += 0.10
            return workers._AnalysisResult(job, features=features)

        monkeypatch.setattr(workers.AudioDatabase, "claim_analysis", record_claim)
        monkeypatch.setattr(worker, "_analyze", analyze)
        worker.progress.connect(lambda done, total: progress.append((done, total)))
        worker.rowUpdated.connect(notifications.append)
        worker.run()
        assert claims[:2] == [1, 1] and claims[2] > 1
        assert sorted(notifications) == paths and not db.has_pending_analysis()
        assert progress == [(1, 10), (10, 10)]
        assert '"ui_tick_max_ms": 250' in caplog.text and '"ui_ticks_over_200ms": 1' in caplog.text


def test_late_ui_timer_stops_extra_dispatch_until_next_tick(tmp_path, monkeypatch):
    db = workers.AudioDatabase(str(tmp_path / "ui.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,analysis_state,source_size,mtime_ns) VALUES(?,'pending',128,1)",
                [(str(tmp_path / f"sample{i}.wav"),) for i in range(8)],
            )
        monkeypatch.setattr(workers, "is_network_path", lambda _: False)
        worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        worker.record_ui_tick()
        worker._last_ui_tick -= 0.2
        claims = []
        claim = workers.AudioDatabase.claim_analysis
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)

        def record_claim(database, jobs):
            claims.append(len(jobs))
            return claim(database, jobs)

        monkeypatch.setattr(workers.AudioDatabase, "claim_analysis", record_claim)
        monkeypatch.setattr(worker, "_analyze", lambda job, preview: workers._AnalysisResult(job, features=features))
        worker.progress.connect(lambda *_: worker.record_ui_tick())
        worker.run()
        assert claims[0] == 1 and claims[1] > 1
        assert not db.has_pending_analysis()


@pytest.mark.parametrize("network", [False, True])
def test_closed_large_read_overlaps_with_reservation_but_not_extra_cpu_slots(tmp_path, monkeypatch, network):
    monkeypatch.setattr(workers, "is_network_path", lambda _: network)
    db = workers.AudioDatabase(str(tmp_path / "pipeline.db"))
    with closing(db.conn):
        db.upsert_many(
            dict(path=str(tmp_path / f"{i}.wav"), name=f"{i}.wav", fmt="WAV", bits=24, size=20000000,
                 dur=60, rate=48000, ch=2, analysis_state="pending")
            for i in range(2)
        )
        worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        with closing(worker._gpu):
            worker._stage_rows(db.analysis_page(None, 2, 2))
            reading, computing = {}, set()
            first, *_ = worker._take_job(worker._pending_paths, reading)
            assert worker._take_job(worker._pending_paths, reading) is None
            worker._events.put((first, None, 60 * 48000 * 2 * 4, False))
            worker._wait_for_results(reading, computing, {}, 0)
            assert not reading and not computing and worker._working_bytes
            worker._memory_budget = sum(worker._working_bytes.values())
            assert worker._take_job(worker._pending_paths, reading) is None
            worker._memory_budget *= 2
            assert worker._take_job(worker._pending_paths, reading) is not None


def test_extra_bulk_slots_require_a_memory_estimate(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    co = workers.AnalysisCoordinator("unused", settings={"enable_gpu_analysis": False})
    with closing(co._gpu):
        co._large_queue = True
        co._stage_rows((i, str(tmp_path / f"{i}.wav"), 5000000, 1, None, None) for i in range(3))
        window, = co._read_windows.values()
        clip = workers._AnalysisResult(("file", 0, 0), bytes_read=8 << 20, read_seconds=0.2)
        for depth in (1, 2):
            clip.read_share_seconds = clip.read_seconds / depth
            for _ in range(4):
                window.record(clip)
        assert window.limit == 3
        reading = {}
        assert co._take_job(co._pending_paths, reading)
        assert co._take_job(co._pending_paths, reading)
        assert co._take_job(co._pending_paths, reading) is None


def test_mixed_scan_publishes_headers_while_a_share_is_blocked(tmp_path, monkeypatch):
    remote = tmp_path / "nas"
    remote.mkdir()
    slow = remote / "slow.wav"
    sf.write(slow, np.ones((4800, 2), dtype=np.float32) * 0.5, 48000)
    for index in range(10):
        (remote / f"{index}.wav").write_bytes(slow.read_bytes())
    local = tmp_path / "local.wav"
    local.write_bytes(slow.read_bytes())
    monkeypatch.setattr(workers, "is_network_path", lambda root: Path(root) == remote)
    original = workers.read_wave_index
    release = threading.Event()
    lock = threading.Lock()
    first_four = threading.Barrier(4, timeout=5)
    active = peak = entered = 0
    published = []

    def index(path, size):
        nonlocal active, peak, entered
        with lock:
            entered += 1
            initial = entered <= 4
            active += 1
            peak = max(peak, active)
        try:
            if initial:
                first_four.wait()
            if path == slow and not release.wait(5):
                raise TimeoutError
            return original(path, size)
        finally:
            with lock:
                active -= 1

    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):

        def on_batch(paths):
            # Ignore filename placeholders. The last partial batch must be
            # visible even when the remaining open has not returned.
            if str(local) in paths and db.get_by_path(str(local))["rate"]:
                published.append(db.get_by_path(str(slow))["rate"])
                release.set()

        monkeypatch.setattr(workers, "read_wave_index", index)
        scanner = workers.Scanner([str(remote), str(local)], db)
        summaries = []
        scanner.batchReady.connect(on_batch)
        scanner.done.connect(summaries.append)
        scanner.run()
        assert summaries[0]["network"] and summaries[0]["updated"] == 12
        assert summaries[0]["failed"] == 0
        assert peak == 4 and entered == 12
        assert published == [0]
        assert db.get_by_path(str(slow))["rate"] == 48000


def test_network_trailing_ucs_and_preview_share_a_single_background_decode(tmp_path, monkeypatch):
    path = tmp_path / "armor.wav"
    samples = np.random.default_rng(61).uniform(-0.5, 0.9, (19200, 2)).astype(np.float32)
    sf.write(path, samples, 48000, subtype="FLOAT")
    xml = (
        b"<BWFXML><USER><LIBRARY>FOLEY</LIBRARY></USER>"
        b"<UCS><CATID>WEAPArmr</CATID><CATEGORY>WEAPONS</CATEGORY>"
        b"<SUBCATEGORY>ARMOR</SUBCATEGORY></UCS></BWFXML>\0"
    )
    data = path.read_bytes() + b"iXML" + len(xml).to_bytes(4, "little") + xml + b"\0" * (len(xml) % 2)
    original = data[:4] + (len(data) - 8).to_bytes(4, "little") + data[8:]
    path.write_bytes(original)
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(path), db).run()
        (row,) = db.search("WEAPArmr")
        assert (row["category"], row["subcategory"], row["library"]) == ("WEAPONS", "ARMOR", "FOLEY")
        assert row["analysis_state"] == "pending"
        coordinator = workers.AnalysisCoordinator(db.path)
        coordinator.prioritize([str(path)])
        previews, colors, regions = [], [], []
        coordinator.detailReady.connect(lambda _, value: previews.append(value))
        coordinator.colorsReady.connect(lambda _, value: colors.append(value))
        coordinator.regionsReady.connect(lambda _, value: regions.append(value))
        reads = MagicMock(wraps=sf.SoundFile)
        monkeypatch.setattr(sf, "SoundFile", reads)
        coordinator.run()
        reads.assert_called_once_with(str(path))
        row = db.get_by_path(str(path))
        assert row["analysis_state"] == "ready"
        assert json.loads(row["waveform_data"]) == [list(pair) for pair in waveform_envelope(samples, 240)]
        assert previews[0] == tuple(waveform_envelope(channel, 2400) for channel in samples.T)
        assert len(colors) == len(regions) == 1
        assert path.read_bytes() == original


def test_tiny_network_clips_raise_concurrency_and_cancel_restores_both_jobs(tmp_path, monkeypatch):
    folder = tmp_path / "nas"
    folder.mkdir()
    sample = folder / "first.wav"
    sf.write(sample, np.zeros(480), 48000)
    for i in range(20):
        (folder / f"{i}.wav").write_bytes(sample.read_bytes())
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(folder), db).run()
        coordinator = workers.AnalysisCoordinator(db.path)
        analyze = coordinator._analyze
        opened = []
        barrier = threading.Barrier(2, timeout=5, action=coordinator.cancel)

        def analyze_clip(job, preview):
            opened.append(job[0])
            if len(opened) > 16:
                barrier.wait()
            result = analyze(job, preview)
            result.read_seconds = 0.005
            return result

        monkeypatch.setattr(coordinator, "_analyze", analyze_clip)
        coordinator.run()
        assert len(opened) == len(set(opened)) == 18
        assert len(db.pending_analysis()) == 5
        assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_state='ready'").fetchone()[0] == 16
        workers.AnalysisCoordinator(db.path).run()
        assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_state='ready'").fetchone()[0] == 21


def test_analysis_pages_follow_new_priorities_and_keep_a_stable_upper_bound(tmp_path, monkeypatch):
    page = workers._ANALYSIS_PAGE
    paths = [str(tmp_path / f"Ä{i}.wav") for i in range(page * 2 + 13)]
    if os.name == "nt":
        drive = "Y:" if tmp_path.drive.upper() != "Y:" else "Z:"
        paths[page] = str(Path(drive + "/") / "remote.wav")
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(id,path,analysis_state,source_size,mtime_ns) VALUES(?,?,'pending',128,1)",
                enumerate(paths, -2),
            )
        probes = MagicMock(return_value=True)
        monkeypatch.setattr(workers, "is_network_path", probes)
        coordinator = workers.AnalysisCoordinator(db.path)
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)
        reads, progress, staged = [], [], []

        def analyze(job, preview):
            reads.append((job[0], preview))
            staged.append(len(coordinator._pending_paths))
            return workers._AnalysisResult(job, features=features)

        def observe(done, total):
            progress.append((done, total))
            if done == 1:
                with db.conn:
                    db.conn.execute("UPDATE files SET analysis_state='ready' WHERE path=?", (paths[-3],))
                    db.conn.execute("INSERT INTO files(path,analysis_state) VALUES('next.wav','pending')")
                coordinator.prioritize([paths[-2], paths[-3], paths[-1]])

        coordinator.progress.connect(observe)
        coordinator.prioritize([paths[-1].lower() if os.name == "nt" else paths[-1]])
        monkeypatch.setattr(coordinator, "_analyze", analyze)
        coordinator.run()
        assert reads[:2] == [(paths[-1], True), (paths[-2], True)]
        assert sorted(p for p, _ in reads) == sorted(set(paths) - {paths[-3]})
        assert max(staged) <= page + 1
        assert progress[-1] == (len(paths) - 1, len(paths) - 1)
        assert [r["path"] for r in db.pending_analysis()] == ["next.wav"]
        assert probes.call_count == len({Path(p).drive for p in paths})


@pytest.mark.parametrize(
    "cpus,available,decoded,expected",
    [(32, True, 1024, 8), (24, True, 1024, 6), (32, False, 1024, 4),
     (32, True, 512, 4), (32, True, 17000, 4), (8, True, 1024, 2)],
)
def test_extra_cpu_slots_require_closed_bounded_clips_and_memory(
    tmp_path, monkeypatch, cpus, available, decoded, expected
):
    monkeypatch.setattr(workers.os, "process_cpu_count", lambda: cpus)
    monkeypatch.setattr(workers, "_analysis_memory_available", lambda: available)
    monkeypatch.setattr(workers, "is_network_path", lambda _: False)
    paths = [str(tmp_path / f"{i}.wav") for i in range(12)]
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,analysis_state,source_size,mtime_ns) VALUES(?,'pending',128,1)",
                [(p,) for p in paths],
            )
        coordinator = workers.AnalysisCoordinator(db.path)
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)
        started = []
        gate = threading.Event()
        take = coordinator._take_job
        active_reads = []

        def record(pending, reading):
            result = take(pending, reading)
            active_reads.append(len(reading))
            return result

        def analyze(job, preview):
            if job[0] == paths[0]:
                return workers._AnalysisResult(job, features=features)
            started.append(job)
            coordinator._events.put((job, None, decoded * 1024, preview))
            if len(started) >= expected:
                coordinator.cancel()
                gate.set()
            if not gate.wait(5):
                raise TimeoutError
            return workers._AnalysisResult(job, error="__cancelled__")

        monkeypatch.setattr(coordinator, "_analyze", analyze)
        monkeypatch.setattr(coordinator, "_take_job", record)
        coordinator.run()
        assert len(started) == expected
        assert max(active_reads) <= (4 if cpus >= 16 else 2)
        assert len(db.pending_analysis()) == len(paths) - 1
        assert not db.conn.execute("SELECT 1 FROM files WHERE analysis_state='running'").fetchone()


def test_network_read_window_responds_to_latency_and_failures():
    window = workers._ReadWindow(network=True)
    result = workers._AnalysisResult(("clip.wav", 1024, 1), bytes_read=2048, read_seconds=0.005)
    for _ in range(15):
        window.record(result)
        assert not window.parallel
    window.record(result)
    assert window.parallel
    result.read_seconds = 0.06
    for _ in range(8):
        window.record(result)
    assert not window.parallel
    result.bytes_read = 8 * 1024 * 1024
    window.record(result)
    assert not window.parallel
    window.record(result)
    assert window.parallel
    result.error = "read failed"
    window.record(result)
    assert not window.parallel


def test_small_clip_limits_follow_contention_and_do_not_spread_to_other_drives():
    window = workers._ReadWindow(network=True)
    clip = workers._AnalysisResult(("clip.wav", 1024, 1), bytes_read=96_000, read_seconds=0.012)
    for limit in (1, 2, 2, 4):
        for _ in range(8):
            window.record(clip)
        assert window.limit == limit
    active = {1: ("nas", True), 2: ("nas", True)}
    assert window.can_start("nas", active, True)
    assert not window.can_start("nas", active, False)
    assert not window.can_start("other", active, True)
    assert not window.can_start("nas", {**active, 3: ("nas", False)}, True)
    clip.read_seconds = 0.019
    for _ in range(8):
        window.record(clip)
    assert window.limit == 2
    clip.read_seconds = 0.026
    for _ in range(8):
        window.record(clip)
    assert window.limit == 1
    assert window.can_start("other", {1: ("nas", True)}, True)
    local = workers._ReadWindow(network=False)
    clip.bytes_read, clip.read_seconds = 8 * 1024 * 1024, 0.01
    for _ in range(32):
        local.record(clip)
    assert local.limit == 2


def test_stable_open_latency_uses_short_samples_and_only_buffers_small_wavs():
    window = workers._ReadWindow(network=True)
    job = ("clip.WAV", 72044, 1)
    clip = workers._AnalysisResult(job, bytes_read=96000, open_seconds=0.060, read_seconds=0.061)
    for limit in (1, 2, 2, 4):
        for _ in range(4):
            window.record(clip)
        assert window.limit == limit
    assert window.buffer_size(job, True) == 72044
    assert not window.buffer_size(job, False)
    assert not window.buffer_size(("large.wav", 512 * 1024 + 1, 1), True)
    assert not window.buffer_size(("clip.mp3", 1000, 1), True)
    # Same overall time, but a slow payload instead of an expensive open.
    clip.open_seconds = 0.003
    for _ in range(8):
        window.record(clip)
    assert window.limit == 1 and not window.buffer_size(job, True)
    clip.open_seconds = 0.060
    for _ in range(8):
        window.record(clip)
    assert window.limit == 2
    clip.error = "offline"
    window.record(clip)
    assert window.limit == 1 and not window.buffer_size(job, True)


def test_stalled_opens_do_not_enable_high_latency_parallel_reads():
    window = workers._ReadWindow(network=True)
    clip = workers._AnalysisResult(("tiny.wav", 2048, 1), bytes_read=4096)
    for seconds in [0.042, 0.046, 0.041, 0.099] * 4 + [0.140] * 16:
        clip.open_seconds = seconds
        clip.read_seconds = seconds + 0.001
        window.record(clip)
        assert window.limit == 1 and not window.buffer_small


def test_large_network_queue_expands_only_for_steady_opens_and_backs_off():
    window = workers._ReadWindow(network=True, large_queue=True)
    job = ("clip.wav", 900_000, 1)
    clip = workers._AnalysisResult(job, bytes_read=1_200_000, open_seconds=0.015, read_seconds=0.016)
    assert window.clip_limit == 512 * 1024
    for expected in (1, 2, 2, 4, 4, 4, 4, 6, 6, 6, 6, 8):
        for _ in range(4):
            window.record(clip)
        assert window.limit == expected
    assert window.clip_limit == 2 * 1024 * 1024
    assert window.buffer_size(job, True) == job[1]
    assert not window.buffer_size(("oversized.wav", window.clip_limit + 1, 1), True)
    active = {i: ("nas", True) for i in range(7)}
    assert window.can_start("nas", active, True)
    assert not window.can_start("nas", active, False)
    assert not window.can_start("other", active, True)
    assert not window.can_start("nas", {**active, 0: ("other", True)}, True)
    assert not window.can_start("nas", {**active, 7: ("nas", True)}, True)
    clip.open_seconds = 0.001
    for _ in range(4 * 7):  # Seven 1.2 MB clips fill one 8 MiB sample.
        window.record(clip)
    assert window.limit == 2 and not window.buffer_small
    assert window.clip_limit == 512 * 1024
    clip.open_seconds = 0.015
    for _ in range(48):
        window.record(clip)
    assert window.limit == 8
    clip.open_seconds, clip.read_seconds = 0.030, 0.031
    for _ in range(4):
        window.record(clip)
    assert window.limit == 1 and not window.buffer_small
    for _ in range(48):
        window.record(clip)
    assert window.limit == 8
    clip.read_seconds = 0.12
    window.record(clip)
    assert window.limit == 1 and not window.buffer_small


@pytest.mark.parametrize("replaced", [False, True])
def test_shutdown_commits_buffered_and_just_finished_analysis(tmp_path, monkeypatch, replaced):
    # A large queue starts with one reader. The first result is published
    # immediately, the second is buffered, and the third races the stop signal.
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    paths = [str(tmp_path / f"{i}.wav") for i in range(300)]
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,analysis_state,source_size,mtime_ns) VALUES(?,'pending',48,1)",
                [(p,) for p in paths],
            )
        worker = workers.AnalysisCoordinator(db.path, settings={"enable_gpu_analysis": False})
        features = workers.compute_features_v2(np.ones((100, 1)), 48000)
        started = []
        errors = []
        worker.failed.connect(errors.append)

        def analyze(job, preview):
            started.append(job[0])
            if job[0] == paths[2]:
                if replaced:
                    with db.conn:
                        db.conn.execute(
                            "UPDATE files SET mtime_ns=2,analysis_state='ready',waveform_data='[99]' WHERE path=?",
                            (paths[1],),
                        )
                worker.cancel(shutdown=True)
            return workers._AnalysisResult(job, features=features, waveform_data="[42]")

        monkeypatch.setattr(worker, "_analyze", analyze)
        worker.run()
        assert not errors and started == paths[:3]
        for i, path in enumerate(started):
            row = db.get_by_path(path)
            assert row["analysis_state"] == "ready"
            assert row["waveform_data"] == ("[99]" if replaced and i == 1 else "[42]")
        assert [row["path"] for row in db.pending_analysis()] == paths[3:]


@pytest.mark.parametrize("cpus,memory,slots", [(16, True, 8), (16, False, 4), (8, True, 4)])
def test_cancel_large_share_restores_all_owned_reads(tmp_path, monkeypatch, cpus, memory, slots):
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    monkeypatch.setattr(workers.os, "process_cpu_count", lambda: cpus)
    monkeypatch.setattr(workers, "_analysis_memory_available", lambda: memory)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    paths = [str(tmp_path / f"{i}.wav") for i in range(300)]
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,analysis_state,source_size,mtime_ns,duration,rate,channels) "
                "VALUES(?,'pending',48044,1,0.25,48000,2)", [(p,) for p in paths],
            )
        coordinator = workers.AnalysisCoordinator(db.path)
        gate = threading.Barrier(slots, timeout=5, action=coordinator.cancel)
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)
        blocked = []
        published = []
        coordinator.rowUpdated.connect(published.append)
        warmup = set(paths[:64])

        def analyze(job, preview, *, buffer_bytes=0):
            if job[0] not in warmup:
                blocked.append((job, buffer_bytes))
                gate.wait()
                return workers._AnalysisResult(job, error="__cancelled__")
            return workers._AnalysisResult(job, features=features, bytes_read=96000,
                                           open_seconds=0.015, read_seconds=0.016)

        monkeypatch.setattr(coordinator, "_analyze", analyze)
        coordinator.run()
        assert not gate.broken and len(blocked) == slots
        assert all(size == 48044 for _, size in blocked)
        pending = {row["path"] for row in db.pending_analysis()}
        assert {job[0] for job, _ in blocked} <= pending
        assert len(warmup) - 7 <= len(published) <= len(warmup)
        assert pending == set(paths) - set(published)
        assert not db.conn.execute("SELECT 1 FROM files WHERE analysis_state='running'").fetchone()


def test_cancel_four_small_network_reads_restores_only_owned_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    monkeypatch.setattr(workers.os, "process_cpu_count", lambda: 16)
    folder = tmp_path / "clips"
    folder.mkdir()
    for i in range(37):
        sf.write(folder / f"{i:03}.wav", np.zeros(480), 48000)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(folder), db).run()
        coordinator = workers.AnalysisCoordinator(db.path)
        analyze = coordinator._analyze
        barrier = threading.Barrier(4, timeout=5, action=coordinator.cancel)
        last = {row["path"] for row in db.pending_analysis()[32:]}
        blocked = []

        def analyze_clip(job, preview):
            if job[0] in last:
                blocked.append(job)
                barrier.wait()
            result = analyze(job, preview)
            result.read_seconds = 0.030
            return result

        restore = workers.AudioDatabase.restore_running_analysis

        def replace_one_then_restore(worker, jobs):
            with db.conn:
                db.conn.execute("UPDATE files SET mtime_ns=1,analysis_state='ready' WHERE path=?", (blocked[0][0],))
            restore(worker, jobs)

        monkeypatch.setattr(coordinator, "_analyze", analyze_clip)
        monkeypatch.setattr(workers.AudioDatabase, "restore_running_analysis", replace_one_then_restore)
        coordinator.run()
        assert not barrier.broken and len(set(blocked)) == 4
        assert db.get_by_path(blocked[0][0])["analysis_state"] == "ready"
        assert len(db.pending_analysis()) == 4
        assert not db.conn.execute("SELECT 1 FROM files WHERE analysis_state='running'").fetchone()


def test_four_active_readers_pause_at_block_boundary_and_resume_without_skipping(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    pause = threading.Event()
    co = workers.AnalysisCoordinator("unused", pause, settings={"enable_gpu_analysis": False})
    paths = [str(tmp_path / f"{i}.wav") for i in range(4)]
    for path in paths:
        sf.write(path, np.zeros((150000, 2), dtype="float32"), 48000)
    co._network_drives[os.path.splitdrive(workers.normalize_path(paths[0]))[0]] = True
    first_blocks = threading.Barrier(4, action=pause.set, timeout=5)
    paused = threading.Barrier(5, timeout=5)
    wait = co._wait_for_io
    read = sf.SoundFile.read
    blocks = {}

    def wait_for_pause():
        paused.wait()
        return wait()

    def read_block(stream, *args, **kwargs):
        data = read(stream, *args, **kwargs)
        chunks = blocks.setdefault(stream, [])
        chunks.append(len(data))
        if len(chunks) == 1:
            first_blocks.wait()
        return data

    monkeypatch.setattr(co, "_wait_for_io", wait_for_pause)
    monkeypatch.setattr(sf.SoundFile, "read", read_block)
    with closing(co._gpu), ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(co._analyze, (path, 0, 0)) for path in paths]
        try:
            paused.wait()
            assert co._read_activity.peak == 4 and co._read_activity._active == 0
            assert [len(chunks) for chunks in blocks.values()] == [1] * 4
        finally:
            pause.clear()
        results = [job.result(timeout=5) for job in jobs]
    assert all(not result.error and result.bytes_read == 150000 * 2 * 4 for result in results)
    assert all(sum(chunks) == 150000 for chunks in blocks.values())
    assert co._read_activity._active == 0


def test_serial_reader_overlaps_features_but_waits_for_playback(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    for i in range(3):
        sf.write(tmp_path / f"{i}.wav", np.full((12000, 2), i * 0.125), 48000)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    pause = threading.Event()
    computing, next_read = threading.Event(), threading.Event()
    read = workers.stream_waveform_and_prefix
    features = workers.compute_features_v2
    opened = []

    def decode(path, *args, **kwargs):
        result = read(path, *args, **kwargs)
        opened.append(path)
        if len(opened) == 1:
            pause.set()
        return result

    def measure(data, rate, **kwargs):
        if data[0, 0] == first_value:
            computing.set()
            assert next_read.wait(5)
        return features(data, rate, **kwargs)

    def open_audio(path):
        if opened:
            next_read.set()
        return sound_file(path)

    sound_file = sf.SoundFile
    with closing(db.conn):
        workers.Scanner(str(tmp_path), db).run()
        first_value = int(Path(db.pending_analysis()[0]["path"]).stem) * 0.125
        monkeypatch.setattr(workers, "stream_waveform_and_prefix", decode)
        monkeypatch.setattr(workers, "compute_features_v2", measure)
        monkeypatch.setattr(sf, "SoundFile", open_audio)
        coordinator = workers.AnalysisCoordinator(db.path, pause)
        coordinator.start()
        try:
            assert computing.wait(5)
            assert not next_read.wait(0.15)
            pause.clear()
            assert next_read.wait(3)
        finally:
            pause.clear()
            next_read.set()
            assert coordinator.wait(10000)
        assert len(set(opened)) == len(opened) == 3
        assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_state='ready'").fetchone()[0] == 3


def test_network_partial_read_never_replaces_the_full_list_waveform(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    path = tmp_path / "long.wav"
    sf.write(path, np.zeros(301 * 8000), 8000)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(path), db).run()
        original_read = sf.SoundFile.read
        frames = []

        def read(stream, *args, **kwargs):
            block = original_read(stream, *args, **kwargs)
            frames.append(len(block))
            return block

        monkeypatch.setattr(sf.SoundFile, "read", read)
        features = workers.compute_features_v2(np.zeros((480, 1), dtype=np.float32), 8000)
        monkeypatch.setattr(workers, "compute_features_v2", MagicMock(return_value=features))
        workers.AnalysisCoordinator(db.path).run()
        row = db.get_by_path(str(path))
        assert row["analysis_state"] == "ready" and row["waveform_data"] == "[]"
        assert sum(frames) == 300 * 8000
        db.queue_analysis(str(path))
        db.conn.commit()
        monkeypatch.setattr(sf.SoundFile, "read", lambda *args, **kwargs: np.empty((0, 1), dtype=np.float32))
        workers.AnalysisCoordinator(db.path).run()
        row = db.get_by_path(str(path))
        assert row["analysis_state"] == "failed" and row["waveform_data"] == "[]"


def test_discovery_and_metadata_overlap_and_skip_duplicate_targets(tmp_path, monkeypatch):
    root = tmp_path / "library"
    slow, fast = root / "slow", root / "fast"
    slow.mkdir(parents=True)
    fast.mkdir()
    path = fast / "clip.wav"
    sf.write(path, np.zeros(240), 48000)
    (fast / "second.wav").write_bytes(path.read_bytes())
    blocked, ready = threading.Event(), threading.Event()
    original = workers.os.scandir

    def stall(directory):
        if Path(directory) == slow:
            blocked.set()
            if not ready.wait(5):
                raise TimeoutError
        if Path(directory) == fast:
            assert blocked.wait(5)
        return original(directory)

    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    monkeypatch.setattr(workers.os, "scandir", stall)
    read = MagicMock(wraps=workers.read_wave_index)
    monkeypatch.setattr(workers, "read_wave_index", read)
    db = workers.AudioDatabase(str(tmp_path / "db"))
    with closing(db.conn):
        def on_batch(paths):
            if str(fast / "second.wav") in paths and db.get_by_path(str(fast / "second.wav"))["rate"]:
                ready.set()

        scan = workers.Scanner([str(root), str(fast), str(path)], db)
        summaries = []
        scan.batchReady.connect(on_batch)
        scan.done.connect(summaries.append)
        scan.run()
        assert ready.is_set() and summaries[0]["failed"] == 0
        assert summaries[0]["discovered"] == read.call_count == 2
        assert db.total_count() == 2


def test_explicit_stop_and_unreadable_files_wait_for_rescan(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    bad = root / "bad.wav"
    bad.write_bytes(b"invalid")
    db = workers.AudioDatabase(str(tmp_path / "db"))
    with closing(db.conn):
        scanner = workers.Scanner([str(root)], db)
        scanner.batchReady.connect(lambda _: scanner.stop_by_user())
        scanner.run()
        assert db.conn.execute("SELECT status FROM scan_sessions").fetchone()[0] == "stopped"
        assert db.get_by_path(str(bad))["analysis_state"] == "deferred"
        db.recover_interrupted_work()
        assert not db.incomplete_scan_candidates() and not db.has_pending_analysis()
        workers.Scanner([str(root)], db).run()
        assert db.get_by_path(str(bad))["analysis_state"] == "unreadable"
        db.recover_interrupted_work()
        assert not db.incomplete_scan_candidates() and not db.has_pending_analysis()
        sf.write(bad, np.zeros(480), 48000)
        workers.Scanner([str(root)], db).run()
        assert db.has_pending_analysis() and db.get_by_path(str(bad))["rate"] == 48000


def test_waveform_visible_while_features_running_and_long_preview_read_once(tmp_path, monkeypatch):
    path = tmp_path / "long.wav"
    samples = np.zeros((301 * 8000, 2), dtype=np.float32)
    samples[-1] = (.5, -.25)
    sf.write(path, samples, 8000)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    monkeypatch.setattr(workers, "is_network_path", lambda _: True)
    with closing(db.conn):
        workers.Scanner(str(path), db).run()
        coordinator = workers.AnalysisCoordinator(db.path, settings={"enable_spectral_colors": False})
        coordinator.prioritize([str(path)])
        release = threading.Event()
        original = workers.compute_features_v2
        def wait_for_waveform(data, rate, **kwargs):
            assert release.wait(5)
            return original(data[:480], rate, **kwargs)

        def on_row(fp):
            row = db.get_by_path(fp)
            if row["analysis_state"] == "running" and json.loads(row["waveform_data"])[-1][0] == .125:
                release.set()

        reads = MagicMock(wraps=sf.SoundFile)
        monkeypatch.setattr(sf, "SoundFile", reads)
        monkeypatch.setattr(workers, "compute_features_v2", wait_for_waveform)
        coordinator.rowUpdated.connect(on_row)
        coordinator.run()
        assert release.is_set()
        reads.assert_called_once_with(str(path))
        row = db.get_by_path(str(path))
        assert row["analysis_state"] == "ready"
        assert json.loads(row["waveform_data"]) == [list(pair) for pair in waveform_envelope(samples, 240)]


def test_discovery_overflow_when_headers_lag_is_lossless(tmp_path, monkeypatch):
    folder = tmp_path / "nas"
    folder.mkdir()
    db = workers.AudioDatabase(str(tmp_path / "index.db"))
    with closing(db.conn):
        scan = workers.Scanner(str(folder), db)
        count = 9500
        def listing(directory, targets, publish):
            for start in range(0, count, 128):
                entries = [(str(folder / f"{i}.wav"), 44, i) for i in range(start, min(start + 128, count))]
                publish("entries", (entries, []))
            return []
        def probe(fp, size, stamp, scan_id):
            return dict(scan._placeholder(fp, size, stamp, scan_id), rate=48000, metadata_version=4, preview_version=3)
        monkeypatch.setattr(scan, "_read_directory", listing)
        monkeypatch.setattr(scan, "_probe", probe)
        summaries = []
        scan.done.connect(summaries.append)
        scan.run()
        assert summaries[0]["updated"] == summaries[0]["discovered"] == count
        assert db.total_count() == count and len(db.pending_analysis()) == count
        assert not db.incomplete_scan_candidates()


def test_nas_preview_reuses_verified_wav_header_and_checks_identity(tmp_path, monkeypatch):
    from soundexplorer_services import preview

    path = tmp_path / "file.wav"
    sf.write(path, np.zeros((2017, 2)), 44100)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        workers.Scanner(str(path), db).run()
        monkeypatch.setattr(preview, "is_network_path", lambda _: True)
        info = MagicMock(wraps=sf.info)
        tags = MagicMock()
        monkeypatch.setattr(preview.sf, "info", info)
        monkeypatch.setattr(preview, "MutagenFile", tags)
        controller = MagicMock()
        controller._analysis.get.return_value = None
        controller._waveform.get.return_value = None
        def prepare():
            preview.PreviewController._prepare(controller, 1, threading.Event(), str(path), db.path, "", {}, 0)
            return controller._post_ready.call_args.args[1].info
        cached = prepare()
        assert cached.channels == 2 and cached.frames == 2017 and cached.duration == 2017 / 44100
        info.assert_not_called()
        tags.assert_not_called()
        sf.write(path, np.zeros(150), 48000)
        assert prepare().frames == 150
        info.assert_called_once()
        tags.assert_called_once()
