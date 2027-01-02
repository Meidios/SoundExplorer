"""Regression coverage for library scheduling, foreground priority and playback."""

from __future__ import annotations

import importlib.util
import os
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from soundexplorer_core.storage import AudioDatabase
from soundexplorer_services import workers
from soundexplorer_ui import library_work


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("multi_library_frontend", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = QApplication.instance() or QApplication([])
    monkeypatch.setattr(module, "_resolve_audio_device", lambda cfg: (None, ""))
    original_font = application.font()
    yield module
    application.setFont(original_font)
    application.processEvents()


@pytest.fixture
def window(app_module):
    win = app_module.MainWindow()
    win._work._cancel_first_paint()
    win._resume_timer.stop()
    win.show()
    QApplication.processEvents()
    yield win
    win.close()
    wait_until(lambda: win._closed)


def wait_until(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    QApplication.processEvents()
    assert predicate()


def make_audio_files(root, prefix, count=4):
    root.mkdir()
    files = []
    samples = np.linspace(-0.25, 0.25, 4800, dtype=np.float32)
    for index in range(count):
        path = root / f"{prefix}_{index}.wav"
        sf.write(path, np.roll(samples, index * 37), 48000, subtype="PCM_16")
        files.append(str(path))
    return files


def scan_library(db_path, root):
    scanner = workers.Scanner([str(root)], AudioDatabase(db_path, worker=False))
    try:
        scanner.run()
    finally:
        scanner.db.conn.close()


def item_for(window, name):
    for index in range(window.libList.count()):
        item = window.libList.item(index)
        if item.data(Qt.UserRole) == name:
            return item
    raise AssertionError(f"Library item not found: {name}")


def assert_spinner_item(item):
    assert not item.icon().isNull()
    assert item.toolTip()


def queue_analysis_rows(db_path, paths):
    db = AudioDatabase(db_path, worker=True)
    try:
        with db.conn:
            for path in paths:
                db.queue_analysis(path)
    finally:
        db.conn.close()


def test_real_a_b_a_c_analysis_order_and_ui(window, monkeypatch, tmp_path):
    window._work.set_gpu_enabled(False)

    roots = {name: tmp_path / name for name in ("A", "B", "C")}
    files = {name: make_audio_files(root, name) for name, root in roots.items()}
    db_paths = {}
    for name in ("A", "B", "C"):
        database = window.dbmgr.create(name)
        db_paths[name] = database.path
        database.conn.close()
        scan_library(db_paths[name], roots[name])

    window._switch_lib("A")
    window._populate_lib_list()
    QApplication.processEvents()

    class SpyCoordinator(library_work.AnalysisCoordinator):
        created = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            type(self).created.append(self)

        def start(self):
            # Other readers can finish before the event loop observes the
            # blocked first file. Capture preparation before progress begins.
            self.initial_tooltip = item_for(window, "B").toolTip()
            super().start()

    monkeypatch.setattr(library_work, "AnalysisCoordinator", SpyCoordinator)

    gate_queues = {
        os.path.normcase(os.path.abspath(files["A"][0])): deque(),
        os.path.normcase(os.path.abspath(files["B"][0])): deque(),
        os.path.normcase(os.path.abspath(files["C"][0])): deque(),
    }
    gates = []
    gate_lock = threading.Lock()

    def add_gate(path):
        gate = {
            "entered": threading.Event(),
            "release": threading.Event(),
        }
        key = os.path.normcase(os.path.abspath(path))
        with gate_lock:
            gate_queues.setdefault(key, deque()).append(gate)
        gates.append(gate)
        return gate

    a_first = add_gate(files["A"][0])
    b_first = add_gate(files["B"][0])
    c_first = add_gate(files["C"][0])
    reads = []
    original_stream = workers.stream_waveform_and_prefix

    def gated_stream(path, *args, **kwargs):
        key = os.path.normcase(os.path.abspath(path))
        gate = None
        with gate_lock:
            reads.append(key)
            queue = gate_queues.get(key)
            if queue:
                gate = queue.popleft()
        if gate is not None:
            gate["entered"].set()
            gate["release"].wait(12)
        return original_stream(path, *args, **kwargs)

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", gated_stream)

    try:
        window._start_background_analysis()
        wait_until(lambda: a_first["entered"].is_set())
        wait_until(lambda: window._analysis_coordinator is not None)
        assert window._analysis_coordinator.db_path == db_paths["A"]
        assert not window.task.isHidden()
        assert window.task.owner is window._analysis_coordinator

        # All three libraries are represented in the sidebar while A runs.
        for name in ("A", "B", "C"):
            assert_spinner_item(item_for(window, name))
        assert "background analysis" in item_for(window, "A").toolTip().lower()
        # The coordinator first reports its preparation state, then emits the
        # per-file progress signal from the real analysis worker.
        wait_until(lambda: "/4" in item_for(window, "A").toolTip())
        assert "/4" in item_for(window, "A").toolTip()
        wait_until(lambda: all(window.db.get_by_path(path)["analysis_state"] == "ready" for path in files["A"][1:]))
        a_second = add_gate(files["A"][1])
        queue_analysis_rows(db_paths["A"], files["A"][1:2])

        # Switching to B queues A ahead of untouched C, then starts B after A exits.
        window._switch_lib("B")
        wait_until(lambda: "waiting in queue" in item_for(window, "A").toolTip().lower())
        assert not window.task.isVisible()
        a_first["release"].set()
        wait_until(lambda: b_first["entered"].is_set())
        assert window._analysis_coordinator.db_path == db_paths["B"]
        assert not window.task.isHidden()
        assert window.task.owner is window._analysis_coordinator
        assert "Preparing" in window._analysis_coordinator.initial_tooltip
        assert "waiting in queue" in item_for(window, "A").toolTip().lower()
        assert "waiting in queue" in item_for(window, "C").toolTip().lower()

        # Waiting is a static clock. The active waveform is visually distinct.
        frame_before = item_for(window, "A").icon().cacheKey()
        assert frame_before != item_for(window, "B").icon().cacheKey()
        time.sleep(0.11)
        QApplication.processEvents()
        frame_after = item_for(window, "A").icon().cacheKey()
        assert frame_before == frame_after

        b_first["release"].set()
        wait_until(lambda: a_second["entered"].is_set())
        assert window._analysis_coordinator.db_path == db_paths["A"]
        # A is running in the background while B remains focused.
        assert window.task.isHidden()
        assert "background analysis" in item_for(window, "A").toolTip().lower()
        assert "waiting in queue" in item_for(window, "C").toolTip().lower()

        a_second["release"].set()
        wait_until(lambda: c_first["entered"].is_set())
        assert reads.count(os.path.normcase(os.path.abspath(files["A"][0]))) == 1
        assert window._analysis_coordinator.db_path == db_paths["C"]
        assert window.task.isHidden()
        assert "background analysis" in item_for(window, "C").toolTip().lower()

        assert [coordinator.db_path for coordinator in SpyCoordinator.created[:4]] == [
            db_paths["A"], db_paths["B"], db_paths["A"], db_paths["C"]
        ]

        c_first["release"].set()
        wait_until(lambda: window._analysis_coordinator is None)
        for name in ("A", "B", "C"):
            db = AudioDatabase(db_paths[name], worker=True)
            try:
                assert not db.has_pending_analysis()
            finally:
                db.conn.close()

        # With A ready and B pending, a background B job stays out of the top row
        # while A remains focused.
        queue_analysis_rows(db_paths["B"], files["B"])
        b_second = add_gate(files["B"][0])
        window._switch_lib("A")
        window._start_background_analysis()
        wait_until(lambda: b_second["entered"].is_set())
        assert window._lib_name == "A"
        assert window._analysis_coordinator.db_path == db_paths["B"]
        assert window.task.isHidden()
        assert not item_for(window, "A").toolTip()
        assert "background analysis" in item_for(window, "B").toolTip().lower()
        assert not item_for(window, "B").icon().isNull()
        b_second["release"].set()
        wait_until(lambda: window._analysis_coordinator is None)
    finally:
        for gate in gates:
            gate["release"].set()
        if window._analysis_coordinator is not None:
            window._analysis_coordinator.cancel()
            wait_until(lambda: window._analysis_coordinator is None, timeout=12)


@pytest.fixture
def media_volumes(tmp_path, monkeypatch):
    """Use real volume routing on request, otherwise simulate two physical disks."""
    from tempfile import TemporaryDirectory

    from soundexplorer_services import library_disks

    second = os.environ.get("SOUNDEXPLORER_TEST_SECOND_VOLUME")
    if second:
        with TemporaryDirectory(dir=second, prefix="soundexplorer-disks-") as folder:
            a = library_disks.source_disks(str(tmp_path), {})
            b = library_disks.source_disks(folder, {})
            assert a and b and a.isdisjoint(b), (a, b)
            yield tmp_path, Path(folder)
    else:
        disk_b = tmp_path / "second"
        disk_b.mkdir()

        def physical(path, volumes):
            assert threading.current_thread() is not threading.main_thread()
            return frozenset({2 if Path(path).is_relative_to(disk_b) else 1})

        monkeypatch.setattr(library_disks, "source_disks", physical)
        yield tmp_path, disk_b


def test_disk_identity_and_span_reservations():
    import struct

    from soundexplorer_services.library_disks import _disk_numbers, conflicts

    # Two partitions with the same disk number, plus one spanned volume.
    def extents(*numbers):
        return struct.pack("<I4x", len(numbers)) + b"".join(struct.pack("<I4xqq", n, i * 4096, 4096)
                                                            for i, n in enumerate(numbers))

    first = _disk_numbers(extents(7))
    other = _disk_numbers(extents(2))
    assert not conflicts(first, other)
    assert conflicts(first, _disk_numbers(extents(7, 7)))
    assert conflicts(other, _disk_numbers(extents(7, 2)))
    assert conflicts(first, _disk_numbers(extents(2)[:-1]))
    assert conflicts(first, frozenset())


def prepare_libraries(window, names):
    window._work.set_gpu_enabled(False)
    window._settings.update(enable_gpu_analysis=False, auto_play=False)
    paths = {}
    for name in names:
        db = window.dbmgr.create(name)
        paths[name] = db.path
        db.conn.close()
    window._populate_lib_list()
    return paths


def test_parallel_analysis_preempts_only_the_competing_disk(media_volumes, window, monkeypatch):
    first, second = media_volumes
    paths = prepare_libraries(window, "ABC")
    for name, root in (("A", first), ("B", second), ("C", first)):
        make_audio_files(root / name, name, count=1)
        scan_library(paths[name], root / name)
    work = window._work
    window._switch_lib("A")
    gates = {name: threading.Event() for name in paths}
    calls = []
    read = workers.stream_waveform_and_prefix

    def slow(path, *args, **kwargs):
        name = Path(path).parent.name
        calls.append(name)
        gates[name].wait(10)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(workers, "stream_waveform_and_prefix", slow)
    try:
        window._start_background_analysis()
        wait_until(lambda: "A" in calls and "B" in calls)
        assert set(calls) == {"A", "B"}
        a, b = (work._active[paths[n]] for n in "AB")
        assert a.parallel_jobs == 2 and a.foreground and not b.foreground
        assert window.task.owner is a
        window._switch_lib("C")
        wait_until(lambda: a.draining)
        assert not a._stop and not b.draining and not b._stop and "C" not in calls
        gates["A"].set()
        wait_until(lambda: "C" in calls)
        assert window.task.owner is work._active[paths["C"]]
        assert work._active[paths["B"]] is b and not b._stop
        assert calls.count("A") == 1
        gates["C"].set()
        gates["B"].set()
        wait_until(lambda: not work._active and not work._analysis_queue)
        assert sorted(calls) == ["A", "B", "C"]
        for path in paths.values():
            db = AudioDatabase(path, worker=True)
            try:
                assert db.conn.execute("SELECT analysis_state FROM files").fetchone()[0] == "ready"
            finally:
                db.conn.close()
    finally:
        for gate in gates.values():
            gate.set()
        wait_until(lambda: not work._active)


def test_parallel_scans_and_analysis_yield_to_playback(media_volumes, window, monkeypatch):
    from soundexplorer_core.monitor import Monitor

    first, second = media_volumes
    paths = prepare_libraries(window, "ABC")
    roots = {"A": first / "A", "B": second / "B", "C": first / "C"}
    for name, root in roots.items():
        make_audio_files(root, name, count=10)
    work = window._work
    started = set()
    release = {name: threading.Event() for name in roots}
    headers, reads = [], []
    probe, read = workers.Scanner._probe, workers.stream_waveform_and_prefix
    analysis_gate = threading.Event()

    def held(scanner, path, *args):
        name = Path(path).parent.name
        started.add(name)
        headers.append(name)
        release[name].wait(10)
        return probe(scanner, path, *args)

    def decoding(path, *args, **kwargs):
        reads.append(Path(path).parent.name)
        analysis_gate.wait(10)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(workers.Scanner, "_probe", held)
    monkeypatch.setattr(workers, "stream_waveform_and_prefix", decoding)
    player = window.player
    monkeypatch.setattr(player, "_ensure_stream", lambda: True)
    player._output_sr, player._output_ch, player.vol = 48000, 2, 1.0
    player.configure_monitor(Monitor())
    samples = np.random.default_rng(137).uniform(-0.3, 0.3, (32768, 2)).astype(np.float32)
    clip = first / "audition.wav"
    sf.write(clip, samples, 48000, subtype="FLOAT")
    try:
        for name in "ABC":
            window._switch_lib(name)
            window._start_scan([str(roots[name])])
        wait_until(lambda: {"A", "B"} <= started)
        assert started == {"A", "B"}
        assert work.analysis_status(paths["C"])["state"] == "queued"
        assert window.task.isHidden()
        release["B"].set()
        wait_until(lambda: "B" in reads)
        assert "C" not in started
        states = [work.analysis_status(paths[name])["state"] for name in "ABC"]
        assert states == ["scanning", "running", "queued"]
        for mode in ("light", "dark", "graphite"):
            window._settings.update(theme=mode, reduce_motion=True)
            window._apply_theme()
            window._refresh_library_analysis_indicators()
            images = [item_for(window, n).icon().pixmap(20, 20).toImage() for n in "ABC"]
            assert all(not image.isNull() for image in images)
            assert images[0] != images[1] and images[0] != images[2] and images[1] != images[2]
            for n in "ABC":
                item = item_for(window, n)
                assert item.data(Qt.AccessibleDescriptionRole) == item.toolTip() != ""
        assert player.load(str(clip)) and player.play()
        assert work.analysis_io_pause.is_set()
        before = (len(headers), len(reads))
        release["A"].set()
        analysis_gate.set()
        output = np.empty_like(samples)
        for i in range(0, len(output), 512):
            wait_until(lambda: player._ring_frames >= 512)
            player._callback(output[i:i + 512], 512, None, None)
            QApplication.processEvents()
        np.testing.assert_array_equal(output, samples)
        assert (len(headers), len(reads)) == before
        player.stop()
        wait_until(lambda: "C" in started)
        assert work._active[paths["C"]] is window.task.owner
        release["C"].set()
        wait_until(lambda: not work._active and not work._scan_queue and not work._analysis_queue)
        for path in paths.values():
            db = AudioDatabase(path, worker=True)
            try:
                assert db.conn.execute("SELECT count(*) FROM files WHERE analysis_state='ready'").fetchone()[0] == 10
                assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            finally:
                db.conn.close()
    finally:
        player.stop()
        analysis_gate.set()
        for gate in release.values():
            gate.set()
        wait_until(lambda: not work._active)


def test_spanning_library_waits_for_both_disks_and_keeps_queued_drops(media_volumes, window, monkeypatch):
    first, second = media_volumes
    paths = prepare_libraries(window, "ABC")
    work = window._work
    work._parallel_limit = 3
    roots = (first / "A", second / "B", first / "C-one", second / "C-two")
    for root in roots:
        make_audio_files(root, root.name, count=1)
    probe = workers.Scanner._probe
    gates = {n: threading.Event() for n in "AB"}
    started = []

    def hold(scanner, path, *args):
        name = Path(path).parent.name
        started.append(name)
        if name in gates:
            gates[name].wait(10)
        return probe(scanner, path, *args)

    monkeypatch.setattr(workers.Scanner, "_probe", hold)
    try:
        for name, root in zip("ABCC", roots, strict=True):
            if name != window._lib_name:
                window._switch_lib(name)
            window._start_scan([str(root)])
            if name == "B":
                wait_until(lambda: set(started) == {"A", "B"})
        wait_until(lambda: len(started) == 2 and not work._probes)
        assert set(started) == {"A", "B"}
        assert work._scan_queue[paths["C"]].roots == tuple(map(str, roots[2:]))
        gates["A"].set()
        wait_until(lambda: paths["A"] not in work._active and not work._probes)
        assert paths["C"] in work._scan_queue and len(started) == 2
        gates["B"].set()
        wait_until(lambda: not work._active and not work._analysis_queue and not work._scan_queue)
        assert sorted(started) == ["A", "B", "C-one", "C-two"]
        assert window.db.total_count() == 2 and not window.db.has_pending_analysis()
    finally:
        for gate in gates.values():
            gate.set()
        wait_until(lambda: not work._active)


def test_network_and_unknown_volume_routing(monkeypatch):
    from soundexplorer_services import library_disks

    # SMB and its mapped aliases expose no reliable local physical disk ID.
    share = library_disks.source_disks("//nas/audio/clip.wav", {})
    monkeypatch.setattr(library_disks, "is_network_path", lambda path: path.startswith("Z:"))
    mapped = library_disks.source_disks("Z:/SFX/clip.wav", {})
    assert library_disks.conflicts(share, mapped)
    assert not library_disks.conflicts(mapped, frozenset({0}))
    monkeypatch.setattr(library_disks, "source_disks", lambda path, cache: frozenset({1}) if path == "known" else frozenset())
    request = library_disks.LibraryJob("db", ("known", "offline"))
    disks = library_disks.job_disks(request, library_disks.AnalysisReads())
    assert not disks and library_disks.conflicts(disks, frozenset({2}))


@pytest.mark.skipif(os.name != "nt", reason="Drive letters and volume extents are Windows-specific")
def test_analysis_uses_media_volumes_for_unregistered_files(media_volumes, monkeypatch):
    from soundexplorer_services import library_disks

    first, second = media_volumes
    sources = [make_audio_files(root / "Loose", "Hit", 1)[0] for root in (first, second)]
    db = AudioDatabase(str(first / "loose.db"))
    try:
        workers.Scanner(sources, db).run()
        assert db.conn.execute("SELECT count(*) FROM scan_roots").fetchone()[0] == 0
        if not os.environ.get("SOUNDEXPLORER_TEST_SECOND_VOLUME"):
            with db.conn:
                db.conn.executemany("UPDATE files SET path=? WHERE path=?", zip(("X:/a.wav", "Y:/b.wav"), sources))
            monkeypatch.setattr(library_disks, "source_disks", lambda path, cache: frozenset({path[0]}))
        probe = library_disks.DiskProbe(library_disks.LibraryJob(db.path), None)
        probe.start()
        assert probe.wait(5000)
        assert len(probe.disks) == 2
    finally:
        db.conn.close()
