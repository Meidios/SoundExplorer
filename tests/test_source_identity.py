"""Exercise source changes across worker, GUI memory, disk cache and metadata boundaries."""
import os
from contextlib import closing
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.analysis import WAVEFORM_CACHE_VERSION
from soundexplorer_core.cache import analysis_cache_key
from soundexplorer_core.clips import RequestError
from soundexplorer_core.source_identity import SourceIdentity, same_file_version
from soundexplorer_core.storage import METADATA_VERSION, AudioDatabase
from soundexplorer_services import file_tasks, waveform_cache, workers
from soundexplorer_services.automation import Asset
from soundexplorer_services.waveform_cache import PreviewMemory, WaveformStore
from soundexplorer_services.waveform_jobs import FastWaveformWorker, WaveformWorker
from soundexplorer_services.workers import Scanner


def test_preview_identity_preserves_legacy_rows_and_tuple_keys():
    current = SourceIdentity(4000, 77)
    assert current == (4000, 77)
    assert current.stale_index(SourceIdentity(4000, 76))
    assert current.stale_index(SourceIdentity(3900, 77))
    legacy = SourceIdentity(512, 0)
    assert not current.stale_index(legacy)
    assert current.conflicts_with(legacy)
    assert not current.conflicts_with(SourceIdentity(0, 0))


def _same_version_files(tmp_path):
    path = tmp_path / "edit.wav"
    replacement = tmp_path / "replacement.wav"
    sf.write(path, np.zeros(2048), 48000)
    sf.write(replacement, np.ones(2048) * 0.25, 48000)
    before = path.stat()
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = replacement.stat()
    if not before.st_ino or not after.st_ino:
        pytest.skip("Filesystem does not expose file serial numbers")
    assert SourceIdentity.from_stat(before) == SourceIdentity.from_stat(after)
    assert not same_file_version(before, after)
    return path, replacement


def test_ucs_refresh_rejects_replacement_during_tag_read(tmp_path, monkeypatch):
    path, replacement = _same_version_files(tmp_path)
    db = AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        scanner = Scanner(str(path), db)
        scanner.run()
        with db.conn:
            db.conn.execute("UPDATE files SET metadata_version=? WHERE path=?", (METADATA_VERSION - 1, str(path)))
        read = workers.read_wave_index

        def concurrent_render(source, size):
            tags = read(source, size)
            os.replace(replacement, source)
            return tags

        monkeypatch.setattr(workers, "read_wave_index", concurrent_render)
        assert scanner._refresh_ucs(db) == (0, 1)
        assert db.get_by_path(str(path))["metadata_version"] == METADATA_VERSION - 1


def test_metadata_task_rechecks_physical_file_after_index_check(tmp_path, monkeypatch):
    path, replacement = _same_version_files(tmp_path)
    contents = replacement.read_bytes()
    db = AudioDatabase(str(tmp_path / "library.db"))
    with closing(db.conn):
        Scanner(str(path), db).run()
        asset = Asset("preview", db.path, dict(db.get_by_path(str(path))))
        asset.check()
        write = file_tasks.write_metadata

        def concurrent_render(*args, **kwargs):
            os.replace(replacement, path)
            return write(*args, **kwargs)

        monkeypatch.setattr(file_tasks, "write_metadata", concurrent_render)
        task = file_tasks.MetadataTask([(str(path), db.path)], {"title": "Earlier recording"})
        task.run()
        assert task.written == 0 and len(task.failures) == 1
        assert "Source changed" in str(task.failures[0])
        assert path.read_bytes() == contents
        assert db.get_by_path(str(path))["title"] != "Earlier recording"
        with pytest.raises(RequestError, match="Source changed"):
            asset.check()


def test_prefetch_reuses_cache_probe_and_never_relabels_delayed_results(tmp_path, monkeypatch):
    path = tmp_path / "same.wav"
    sf.write(path, np.full(4096, 0.25), 48000)
    original = SourceIdentity.from_stat(path.stat())
    results = []
    with closing(WaveformStore(tmp_path / "cache")) as store:
        probe = MagicMock(wraps=waveform_cache.analysis_cache_identity)
        monkeypatch.setattr(waveform_cache, "analysis_cache_identity", probe)
        prefetch = FastWaveformWorker([str(path)], prefetch_source=store.uncached_source("sig"))
        prefetch.waveformReady.connect(lambda name, values, source: results.append((name, values, source)))
        prefetch.run()
        probe.assert_called_once()
        assert len(results) == 1
        name, peaks, source = results[0]
        assert source == original
        sf.write(path, np.full(4096, -0.5), 48000)
        os.utime(path, ns=(original.mtime_ns, original.mtime_ns + 2_000_000_000))
        current = SourceIdentity.from_stat(path.stat())
        assert current.size == original.size and current != original
        memory = PreviewMemory()
        memory.install(name, current, {"regions": [(5, 10)]})
        assert memory.for_result(name, source, name, current) is None
        assert memory[name]["regions"] == [(5, 10)]
        store.save_waveform(name, "sig", "fast", peaks, source=source)
        store._pool.submit(lambda: None).result(timeout=5)
        key = analysis_cache_key(path, WAVEFORM_CACHE_VERSION, "sig")
        assert not store.waveforms.contains(key, "fast")


def test_detail_worker_reports_the_same_source_for_all_layers(tmp_path):
    path = str(tmp_path / "detail.wav")
    sf.write(path, np.ones(48000) * 0.2, 48000)
    source = SourceIdentity.from_stat(os.stat(path))
    worker = WaveformWorker(path, 120, {}, True, source=source)
    received = []
    for signal in (worker.waveformReady, worker.colorsReady, worker.regionsReady):
        signal.connect(lambda name, values, version: received.append((name, version)))
    worker.run()
    assert received == [(path, source)] * 3


def test_preview_memory_merges_only_same_version_and_evicts_oldest():
    memory = PreviewMemory(max_items=2)
    previous, current = SourceIdentity(100, 1), SourceIdentity(100, 2)
    memory.install("a", previous, {"colors": ["old"]})
    memory.install("b", current, {})
    memory.for_result("a", current, None, None)["regions"] = [(1, 2)]
    entry = memory.install("a", current, {"waveform": "new"})
    assert entry == {"waveform": "new", "regions": [(1, 2)], "_source": current}
    memory.install("c", current, {})
    assert list(memory) == ["a", "c"]
