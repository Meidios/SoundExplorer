from __future__ import annotations

import json
import os
from contextlib import closing
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import analysis
from soundexplorer_services import workers


def test_cpu_process_preserves_samples_features_and_peak_precision():
    rng = np.random.default_rng(421)
    with closing(workers._ClipPool(2)) as pool:
        for frames, channels, rate in [(7, 1, 8000), (5454, 2, 48000), (16383, 6, 32000)]:
            data = rng.uniform(-0.8, 0.8, size=(frames, channels)).astype("float32")
            assert analysis.short_cpu_clip(data, rate)
            result = workers._AnalysisResult(("unused.wav", 1, 2))
            pool.analyze(result, data, rate)
            assert result.process_clip and not pool.failed
            assert result.waveform_data == json.dumps(analysis.waveform_envelope(data, analysis.LIST_WAVEFORM_BINS))
            assert not result.fast.flags.writeable
            np.testing.assert_array_equal(
                result.fast, analysis.packed_waveform_envelope(data, analysis.MAIN_FAST_WAVEFORM_BINS)
            )
            assert result.features == analysis.compute_features(data, rate)


@pytest.mark.parametrize("frames,channels,rate", [(16384, 2, 48000), (100, 9, 48000), (320, 1, 4000)])
def test_ineligible_clip_preserves_inline_overview(tmp_path, frames, channels, rate):
    path = tmp_path / "clip.wav"
    sf.write(path, np.zeros((frames, channels), np.float32), rate)
    peaks, data, *_ = analysis.stream_waveform_and_prefix(path, 240, mono=True, defer_short_mono=True)
    assert not analysis.short_cpu_clip(data, rate)
    assert peaks == (analysis.waveform_envelope(data, 240),)


def test_process_failure_reuses_decoded_samples_without_reopening(tmp_path, monkeypatch):
    path = tmp_path / "short.wav"
    sf.write(path, np.random.default_rng(8).normal(size=(5120, 2)), 48000)
    job = (str(path), path.stat().st_size, path.stat().st_mtime_ns)
    co = workers.AnalysisCoordinator("unused.db")
    co._network_drives = {os.path.splitdrive(workers.normalize_path(str(path)))[0]: False}
    co._include_detail = False
    with closing(workers._ClipPool(2)) as pool:
        expected = co._analyze(job)
        submit = MagicMock(side_effect=RuntimeError("worker failed"))
        monkeypatch.setattr(pool.executor, "submit", submit)
        decode = MagicMock(wraps=workers.stream_waveform_and_prefix)
        monkeypatch.setattr(workers, "stream_waveform_and_prefix", decode)
        actual = co._analyze(job, clip_pool=pool)
        assert not actual.error and pool.failed and not actual.process_clip
        assert actual.features == expected.features and actual.waveform_data == expected.waveform_data
        np.testing.assert_array_equal(actual.fast, expected.fast)
        np.testing.assert_array_equal(actual.head, expected.head)
        decode.assert_called_once()
        co._analyze(job, clip_pool=pool)
        submit.assert_called_once()
    co._gpu.close()


def _queue(db, tmp_path, count):
    paths = [str(tmp_path / f"{i:04}.wav") for i in range(count)]
    with db.conn:
        db.conn.executemany(
            "INSERT INTO files(path,analysis_state,source_size,mtime_ns,duration,rate,channels) "
            "VALUES(?,'pending',2444,1,0.025,48000,1)", ((p,) for p in paths),
        )
    return paths


@pytest.mark.skipif(os.name != "nt", reason="Windows process and memory admission")
def test_pool_respects_pages_priority_and_waits_for_first_results(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "_PROCESS_QUEUE", 256)
    monkeypatch.setattr(workers.os, "process_cpu_count", lambda: 8)
    monkeypatch.setattr(workers, "_analysis_memory_available", lambda: True)
    monkeypatch.setattr(workers, "is_network_path", lambda _: False)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        paths = _queue(db, tmp_path, 530)
        sf.write(paths[0], np.zeros(1200), 48000)
        for path in paths[1:]:
            os.link(paths[0], path)
        co = workers.AnalysisCoordinator(db.path)
        seen, progress, errors = [], [], []
        co.failed.connect(errors.append)
        co.progress.connect(lambda done, total: progress.append((done, total)))
        original = co._analyze

        def track(job, preview, **kw):
            seen.append((job[0], kw.get("clip_pool") is not None))
            return original(job, preview, **kw)

        def promote(path):
            if path == paths[65]:
                co.prioritize([paths[-1]])

        co.rowUpdated.connect(promote)
        monkeypatch.setattr(co, "_analyze", track)
        co.run()
        assert not errors and progress[-1] == (len(paths), len(paths))
        assert len(seen) == len(paths) == len(dict(seen))
        assert not any(offload for _, offload in seen[:32])
        assert (paths[-1], False) in seen[:100]
        assert co.process_clips > 450
        assert not db.pending_analysis()


@pytest.mark.skipif(os.name != "nt", reason="Windows process and memory admission")
@pytest.mark.parametrize("available", [False, True])
def test_cancel_releases_unstarted_reservations_without_overwriting_new_versions(tmp_path, monkeypatch, available):
    monkeypatch.setattr(workers, "_PROCESS_QUEUE", 256)
    monkeypatch.setattr(workers.os, "process_cpu_count", lambda: 16)
    monkeypatch.setattr(workers, "_analysis_memory_available", lambda: available)
    monkeypatch.setattr(workers, "is_network_path", lambda _: False)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        paths = _queue(db, tmp_path, 300)
        co = workers.AnalysisCoordinator(db.path)
        features = workers.compute_features_v2(np.zeros((48, 1)), 48000)
        claimed, started, errors = [], [], []
        co.failed.connect(errors.append)
        claim = workers.AudioDatabase.claim_analysis

        def record(worker, jobs):
            claimed.append(len(jobs))
            return claim(worker, jobs)

        def analyze(job, preview, **kw):
            started.append(job[0])
            if kw.get("clip_pool") is not None or len(started) == 60:
                co.cancel()
                return workers._AnalysisResult(job, error="__cancelled__")
            return workers._AnalysisResult(job, features=features, short_clip=True)

        restore = workers.AudioDatabase.restore_running_analysis
        changed = []

        def replace_reserved(worker, jobs):
            if available:
                reserved = [job[0] for job in jobs if job[0] not in started]
                changed.append(reserved[0])
                with db.conn:
                    db.conn.execute("UPDATE files SET analysis_state='ready',mtime_ns=2 WHERE path=?", (changed[0],))
            restore(worker, jobs)

        monkeypatch.setattr(workers.AudioDatabase, "claim_analysis", record)
        monkeypatch.setattr(workers.AudioDatabase, "restore_running_analysis", replace_reserved)
        monkeypatch.setattr(co, "_analyze", analyze)
        co.run()
        assert not errors and max(claimed) == (8 if available else 1)
        assert not db.conn.execute("SELECT 1 FROM files WHERE analysis_state='running'").fetchone()
        assert set(changed).isdisjoint(started)
        assert set(paths) - set(started) - set(changed) <= {r["path"] for r in db.pending_analysis()}
        if available:
            assert db.get_by_path(changed[0])["analysis_state"] == "ready"
