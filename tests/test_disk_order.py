from __future__ import annotations

import os
import struct
from contextlib import closing
from unittest.mock import MagicMock

import numpy as np
import pytest

from soundexplorer_services import disk_order, workers


def test_unknown_and_network_drives_never_probe_file_extents(monkeypatch):
    query = MagicMock()
    monkeypatch.setattr(disk_order, "_query", query)
    for drive in ("", r"\\nas\share", r"\\?\D:", "?", "0:"):
        assert not disk_order.incurs_seek_penalty(drive)
    query.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Win32 disk query")
def test_position_and_seek_queries_fail_closed(monkeypatch):
    monkeypatch.setattr(disk_order, "_kernel", MagicMock(GetDriveTypeW=lambda _: 3))
    query = MagicMock(return_value=struct.pack("<IIB3x", 12, 12, 1))
    monkeypatch.setattr(disk_order, "_query", query)
    assert disk_order.incurs_seek_penalty("O:")
    query.return_value = struct.pack("<IIB3x", 12, 12, 0)
    assert not disk_order.incurs_seek_penalty("O:")
    query.return_value = struct.pack("<I4xqqq", 1, 0, 15, 2**34)
    assert disk_order.first_cluster("clip.wav") == 2**34
    for data in (b"", bytes(31), struct.pack("<I4xqqq", 1, 0, 5, -1), struct.pack("<I4xqqq", 0, 0, 1, 1)):
        query.return_value = data
        assert disk_order.first_cluster("clip.wav") is None
    query.side_effect = PermissionError
    assert not disk_order.incurs_seek_penalty("O:")
    assert disk_order.first_cluster("clip.wav") is None


def test_ordering_bounds_reuse_and_interrupts_without_losing_rows(monkeypatch):
    rows = list(range(512))
    order = disk_order.DiskOrder("d:")
    get = MagicMock(side_effect=lambda key: key)
    monkeypatch.setattr(disk_order, "first_cluster", get)
    assert order.arrange(rows, int, lambda: False) == rows
    assert get.call_count == 32
    monkeypatch.setattr(disk_order, "_MAX_HINTS", 64)
    get.side_effect = lambda key: None if key % 11 == 0 else 512 - key
    expected = [i for i in reversed(rows) if i % 11] + [i for i in rows if not i % 11]
    assert order.arrange(rows, int, lambda: False, remember=True) == expected
    assert len(order._hints) == 64
    assert order.arrange(rows, int, lambda: False) == expected
    assert order.reused == 64
    before = get.call_count
    assert order.arrange(rows, int, lambda: get.call_count >= before + 20) is rows
    assert get.call_count == before + 20


def test_priority_interrupts_position_lookup_and_preserves_next_page(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "incurs_seek_penalty", lambda _: True)
    paths = [str(tmp_path / f"{i:05}.wav") for i in range(1100)]
    db = workers.AudioDatabase(str(tmp_path / "lib.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,source_size,mtime_ns,analysis_state) VALUES(?,1024,1,'pending')",
                ((p,) for p in paths),
            )
        co = workers.AnalysisCoordinator(db.path)
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)
        opened = []
        positions = []

        def interrupt(path):
            if not positions:
                co.prioritize([paths[-1]])
            positions.append(path)
            return 9999 - len(positions)

        def analyze(job, preview):
            opened.append(job[0])
            return workers._AnalysisResult(job, features=features, bytes_read=1024, read_seconds=0.01)

        monkeypatch.setattr(disk_order, "first_cluster", interrupt)
        monkeypatch.setattr(co, "_analyze", analyze)
        co.run()
        assert positions[0] == paths[disk_order.FIRST_READS]
        assert opened[disk_order.FIRST_READS] == paths[-1]
        assert len(opened) == len(paths) and set(opened) == set(paths)
        assert not db.pending_analysis()


def test_scattered_headers_sort_across_folders_without_reordering_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "incurs_seek_penalty", lambda _: True)
    monkeypatch.setattr(workers, "SEEK_WINDOW", 384)
    db = workers.AudioDatabase(str(tmp_path / "lib.db"))
    paths = [str(tmp_path / str(i % 35) / f"{i:05}.wav") for i in range(32 + 384 * 3)]
    positions = dict(zip(paths, np.random.default_rng(41).permutation(len(paths)), strict=True))
    probes = []
    monkeypatch.setattr(disk_order, "first_cluster", positions.get)

    def listing(directory, targets, publish):
        publish("entries", ([(p, 12044, 12) for p in paths], []))
        return []

    def probe(path, size, stamp, scan_id):
        probes.append(path)
        item = workers.Scanner._placeholder(path, size, stamp, scan_id)
        item.update(dur=0.125, rate=48000, ch=1, bits="PCM_16",
                    metadata_version=workers.METADATA_VERSION, preview_version=workers.PREVIEW_VERSION)
        return item

    with closing(db.conn):
        scanner = workers.Scanner(str(tmp_path), db)
        summaries = []
        scanner.done.connect(summaries.append)
        monkeypatch.setattr(scanner, "_read_directory", listing)
        monkeypatch.setattr(scanner, "_probe", probe)
        scanner.run()
        assert summaries[0]["updated"] == len(paths) and summaries[0]["failed"] == 0
        assert summaries[0]["seek_windows"] == 3
        assert len(probes) == len(set(probes)) == len(paths)
        assert [r["path"] for r in db.pending_analysis()] == paths
        # Worker starts can swap neighbours. Most requests should stay close.
        turns = [positions[p] for p in probes[32:]]
        assert np.mean(np.abs(np.diff(turns)) < 40) > 0.9
        scanner.run()
        assert summaries[-1]["skipped"] == len(paths)
        assert summaries[-1]["position_probes"] == 0


@pytest.mark.parametrize("elapsed,expect_order", [(0.0004, False), (0.008, True)])
def test_analysis_sweeps_slow_reads_only_and_preserves_priority(tmp_path, monkeypatch, elapsed, expect_order):
    monkeypatch.setattr(workers, "incurs_seek_penalty", lambda _: True)
    monkeypatch.setattr(workers, "SEEK_WINDOW", 384)
    paths = [str(tmp_path / f"{i:05}.wav") for i in range(1300)]
    positions = {p: i * 73 % len(paths) for i, p in enumerate(paths)}
    db = workers.AudioDatabase(str(tmp_path / "lib.db"))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                "INSERT INTO files(path,source_size,mtime_ns,analysis_state) VALUES(?,5000,2,'pending')",
                ((p,) for p in paths),
            )
        co = workers.AnalysisCoordinator(db.path)
        co.disk_order = disk_order.DiskOrder(os.path.splitdrive(workers.normalize_path(paths[0]))[0])
        co.disk_order._hints = {hash(path): pos for path, pos in positions.items()}
        co.prioritize([paths[-1]])
        features = workers.compute_features_v2(np.zeros((5, 1)), 48000)
        seen, progress, errors = [], [], []
        co.progress.connect(lambda n, t: progress.append((n, t)))
        co.failed.connect(errors.append)

        def analyze(job, preview):
            seen.append(job[0])
            return workers._AnalysisResult(job, features=features, bytes_read=5000, read_seconds=elapsed)

        monkeypatch.setattr(co, "_analyze", analyze)
        co.run()
        assert not errors and progress[-1] == (len(paths), len(paths))
        assert seen[0] == paths[-1]
        assert len(seen) == len(paths) and set(seen) == set(paths)
        assert not db.pending_analysis()
        assert co.disk_order.probes == 0
        if expect_order:
            assert co.disk_order.windows == 3
            assert seen[33:417] == sorted(paths[32:416], key=positions.get)
        else:
            assert co.disk_order.windows == 0 and seen[1:] == paths[:-1]
