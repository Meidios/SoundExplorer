"""Windows Qt acceptance measurements. Run in a new process. Audio is opt-in and silent."""

import argparse
import gc
import json
import logging
import os
import platform
import sys
import tempfile
import threading
import time
import weakref
from collections import deque
from pathlib import Path
from statistics import median
from unittest.mock import patch

import numpy as np
import soundfile as sf
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QApplication, QWidget

clock = time.perf_counter


def process_events():
    # The benchmark pumps Qt manually instead of entering app.exec(). Give
    # replaced Inspector widgets and finished workers their normal teardown.
    QApplication.processEvents()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def wait_until(predicate, timeout=30):
    deadline = clock() + timeout
    while not predicate():
        if clock() > deadline:
            raise TimeoutError("Benchmark operation did not finish")
        process_events()
        time.sleep(0.0005)


def stats(values, budget=None):
    result = {
        key: round(float(val), 2)
        for key, val in (
            ("p50_ms", median(values)),
            ("p95_ms", np.percentile(values, 95)),
            ("p99_ms", np.percentile(values, 99)),
            ("max_ms", max(values)),
        )
    }
    if budget is not None:
        result["samples"] = len(values)
        result[f"at_least_{budget}ms"] = sum(v >= budget for v in values)
    return result


def item(path, duration, bins=96, *, metadata_version=None, preview_version=None):
    if metadata_version is None or preview_version is None:
        from soundexplorer_core.analysis import PREVIEW_VERSION
        from soundexplorer_core.storage import METADATA_VERSION

        metadata_version = METADATA_VERSION
        preview_version = PREVIEW_VERSION
    return dict(
        path=str(path),
        name=path.name,
        fmt="WAV",
        dur=duration,
        ch=2,
        bits=24,
        rate=48000,
        size=int(288000 * duration),
        cat="Metal",
        analysis_state="ready",
        metadata_version=metadata_version,
        preview_version=preview_version,
        descr="Metal hammer strike on steel plate",
        waveform=json.dumps([[0.8, -0.5]] * bins, separators=(",", ":")),
    )


def populate(db, root, bins):
    from soundexplorer_core.analysis import ANALYSIS_VERSION, PREVIEW_VERSION
    from soundexplorer_core.storage import METADATA_VERSION

    for start in range(0, 100_000, 1000):
        db.upsert_many(
            dict(
                item(
                    root / f"METL_Impact_{(i * 7919) % 100000:06}_Take_{i % 10}.wav",
                    i % 12 + 0.25,
                    bins,
                    metadata_version=METADATA_VERSION,
                    preview_version=PREVIEW_VERSION,
                ),
                analysis_version=ANALYSIS_VERSION,
            )
            for i in range(start, start + 1000)
        )


class PaintCounter(QObject):
    count = 0

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Paint:
            self.count += 1
        return False


def collection_tracker(collections):
    gc_start = None

    def trace_gc(phase, info):
        nonlocal gc_start
        if phase == "start":
            gc_start = clock()
        elif gc_start is not None:
            collections.append((info["generation"], gc_start, clock()))
            gc_start = None

    return trace_gc


def overlaps(collections, start, end):
    return [(gen, round((min(end, b) - max(start, a)) * 1000, 2)) for gen, a, b in collections if a < end and b > start]


def paint_frames(widget, action, count, *, activity=None):
    if sys.platform == "win32":
        from scripts.windows_memory import thread_cycles

    counter = PaintCounter()
    widget.installEventFilter(counter)
    elapsed = []
    slow = []
    collections = []
    view = widget.parentWidget() if widget.objectName() == "qt_scrollarea_viewport" else widget
    paint = view.paintEvent
    painting = 0.0
    paint_times = []
    paint_counts = []
    deletes = []
    cycles = []

    def timed_paint(event):
        nonlocal painting
        start = clock()
        paint(event)
        painting += clock() - start

    trace_gc = collection_tracker(collections)
    gc.callbacks.append(trace_gc)
    probe = patch.object(view, "paintEvent", timed_paint)
    probe.start()
    try:
        for i in range(count):
            painting = 0.0
            jobs = activity() if activity else ()
            before = counter.count
            if sys.platform == "win32":
                initial_cycles = thread_cycles()
            start = clock()
            action(i)
            dispatched = clock()
            QApplication.processEvents()
            handled = clock()
            QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            processed = clock()
            if before == counter.count:
                wait_until(lambda: counter.count > before, 2)
            end = clock()
            if sys.platform == "win32":
                cycles.append((thread_cycles() - initial_cycles) / 1_000_000)
            paint_times.append(painting * 1000)
            paint_counts.append(counter.count - before)
            deletes.append((processed - handled) * 1000)
            elapsed.append((end - start) * 1000)
            if elapsed[-1] >= 16:
                slow.append((i + 1, start, dispatched, processed, end, painting, jobs, activity() if activity else ()))
    finally:
        probe.stop()
        gc.callbacks.remove(trace_gc)
        widget.removeEventFilter(counter)

    if not all(paint_times):
        raise RuntimeError("Missing target widget paint")
    # Report after the loop. Logging inside the measurement changes event timing.
    for frame, start, dispatched, processed, end, painting, jobs, after in slow:
        phases = [dispatched - start, processed - dispatched, end - processed]
        overlap = overlaps(collections, start, end)
        print(
            "slow frame",
            frame,
            "action/events/wait ms",
            [round(v * 1000, 2) for v in phases],
            "of which target paint ms",
            round(painting * 1000, 2),
            "paints / deferred delete ms",
            (paint_counts[frame - 1], round(deletes[frame - 1], 2)),
            "frame/median GUI thread cycles (millions)",
            (round(cycles[frame - 1], 2), round(median(cycles), 2)) if cycles else None,
            "jobs before/after",
            jobs,
            after,
            "GC (gen, ms)",
            overlap,
        )
    return {
        **stats(elapsed, 16),
        "paint": stats(paint_times),
        "other": stats([total - paint for total, paint in zip(elapsed, paint_times, strict=True)]),
        "paints": sum(paint_counts),
    }


def library(window, root, rounds, bins=96):
    print("thumbnail bins", bins, flush=True)
    populate(window.db, root, bins)
    # Run scheduled startup work before measuring the first user query.
    process_events()
    wait_until(lambda: not window._analysis_coordinator or not window._analysis_coordinator.isRunning())
    table = window.tbl
    model = table.model()
    results = []
    for i in range(rounds):
        word = ("impact", "", "strike", "take")[i % 4]
        window.inp.setText(word)
        start = clock()
        window._refresh()
        dispatch = clock()
        wait_until(lambda: table.rowCount() > 0)
        table.viewport().repaint()
        first = clock()
        wait_until(lambda: not window._search._busy)
        if len(model.rows) != 100_000:
            raise RuntimeError(window.cnt.text())
        results.append([round((t - start) * 1000, 2) for t in (dispatch, first, clock())])
    print("first dispatch / first repaint / complete (ms)", results[0], flush=True)
    if rounds > 1:
        print("warm dispatch / first repaint / complete", [stats(v) for v in zip(*results[1:])], flush=True)
    model.expose(len(model.rows))
    table.doItemsLayout()
    bar = table.verticalScrollBar()
    print(
        "scroll",
        paint_frames(table.viewport(), lambda i: bar.setValue((i + 1) * bar.maximum() // 120), 120),
        flush=True,
    )
    from soundexplorer_ui.results import COL_WAVEFORM

    requests = []
    record = requests.append
    model.thumbnailRequested.connect(record)
    print(
        "random jumps",
        paint_frames(table.viewport(), lambda i: bar.setValue(1 + i * 7907 % (bar.maximum() - 2)), 460),
        flush=True,
    )
    # Include deferred work after the last jump and verify that actual peaks arrive.
    last = table.rowAt(0)
    start = clock()
    wait_until(lambda: model.index(last, COL_WAVEFORM).data(Qt.UserRole))
    print("thumbnail batches", len(requests), "last ready after ms", round((clock() - start) * 1000, 2), flush=True)
    model.thumbnailRequested.disconnect(record)
    bar.setValue(0)
    process_events()
    end = table.rowAt(table.viewport().height() - 1) + 30
    if end < 30:
        raise RuntimeError("Unexpected viewport size")
    wait_until(lambda: all([model.index(i, COL_WAVEFORM).data(Qt.UserRole) for i in range(end + 1)]))
    print(
        "warm row scroll",
        paint_frames(table.viewport(), lambda i: bar.setValue(30 - abs((i + 1) % 60 - 30)), 120),
        flush=True,
    )
    wave = window.wav
    peaks = [(float(x), float(-x)) for x in np.random.default_rng(77).random(16384)]
    wave.load_summary([peaks, peaks], 48000, 3600, "")

    def zoom(i):
        wave.timeline.zoom(1.06 if i % 60 < 30 else 1 / 1.06, 0.5)
        wave._view_changed()

    print("zoom", paint_frames(wave, zoom, 120), flush=True)


def playback(window, root, device, buffer, auditions):
    import sounddevice as sd

    dev = sd.query_devices(device, "output")
    print(sd.query_hostapis(dev["hostapi"])["name"], dev["name"], flush=True)
    player = window.player
    player.configure_output(device, buffer)
    data = np.zeros((48000, 2), dtype="float32")
    paths = [root / f"audition_{i}.wav" for i in range(2)]
    for path in paths:
        sf.write(path, data, 48000, subtype="PCM_24")
    window.db.upsert_many(item(p, 1) for p in paths)
    window.inp.setText("audition")
    window._refresh()
    wait_until(lambda: not window._search._busy)
    assert len(window.tbl.model().rows) == 2
    window._settings["auto_play"] = True
    received = []
    started = []
    prepared = []
    delivered = []
    queued = []
    gaps = []
    last_callback = None
    callback = player._callback
    load = window._load
    post_ready = window._preview._post_ready

    def observe_load(preview):
        delivered.append(clock())
        return load(preview)

    class TimedRing(deque):
        def append(self, block):
            super().append(block)
            if not queued:
                queued.append(clock())

    if player._stream or player.playing or player._ring_frames:
        raise RuntimeError("Playback probe needs an idle player with no open stream")
    player._ring = TimedRing()

    def observe_preview(generation, preview):
        prepared.append(clock())
        post_ready(generation, preview)

    def observe_start(playing):
        if playing:
            started.append(clock())

    window._preview._post_ready = observe_preview
    player.playbackStateChanged.connect(observe_start)

    def observe(out, frames, timestamp, status):
        nonlocal last_callback
        now = clock()
        if last_callback is not None and not received:
            gaps.append((now - last_callback) * 1000)
        last_callback = now
        before = player.current_frame
        callback(out, frames, timestamp, status)
        if player.current_frame > before and not received:
            received.append(clock())

    player._callback = observe
    window._load = observe_load

    def audition(i, *, warm=True):
        player.stop()
        received.clear()
        prepared.clear()
        delivered.clear()
        started.clear()
        queued.clear()
        gaps.clear()
        start = clock()
        window.tbl.setCurrentCell(i % 2, 1)
        window.tbl.viewport().repaint()
        painted = clock()
        wait_until(lambda: bool(received), 5)
        if window._loaded_fp != str(paths[i % 2]):
            raise RuntimeError("Unexpected preview")
        if warm and player.data is None:
            raise RuntimeError("Expected a cached audio head")
        stages = [(v[0] - start) * 1000 for v in (prepared, delivered, queued, started, received)]
        return start, ((painted - start) * 1000, *stages, max(gaps, default=0))

    print(
        "first selection / preview / GUI load / queued / playing / consumed / callback gap ms",
        audition(0, warm=False)[1],
        player.output_status(),
        flush=True,
    )
    for i, path in enumerate(paths):
        window._audio_cache.put(str(path), data, 48000)
        if i:
            audition(i)
    wait_until(lambda: all(str(p) in window._analysis_cache for p in paths))
    for path in paths:
        if window._audio_cache.get(str(path)) is None:
            raise RuntimeError("Missing audio head")

    def measure():
        collections = []
        trace_gc = collection_tracker(collections)
        gc.callbacks.append(trace_gc)
        try:
            trials = [audition(i) for i in range(auditions)]
        finally:
            gc.callbacks.remove(trace_gc)
        samples = [sample for _, sample in trials]
        names = ("selection", "preview", "GUI load", "queued", "playing", "consumed", "max callback gap")
        budgets = (16, None, None, None, None, 50, None)
        # Independent column maxima may belong to different selections.
        worst = max(range(auditions), key=lambda i: samples[i][5])
        for i, (start, sample) in enumerate(trials):
            if i == worst or sample[5] >= 50:
                print(
                    "worst audition" if i == worst else "slow audition",
                    i + 1,
                    "ms",
                    dict(zip(names, (round(v, 2) for v in sample), strict=True)),
                    "GC (gen, ms)",
                    overlaps(collections, start, start + sample[5] / 1000),
                    flush=True,
                )
        print(
            {k: stats(v, budget) for k, v, budget in zip(names, zip(*samples), budgets, strict=True)},
            "Inspector widgets",
            len(window.infoPanel.findChildren(QWidget)),
            flush=True,
        )

    measure()
    folder = root / "scan"
    folder.mkdir()
    scan_count = max(180, auditions * 6)
    for i in range(scan_count):
        sf.write(folder / f"scan_{i}.wav", data, 48000, subtype="PCM_24")
    window._start_scan([str(folder)])
    wait_until(lambda: getattr(window, "_scanner", None) is not None)
    summaries = []
    window._scanner.done.connect(summaries.append)
    probed = []
    window._scanner.found.connect(lambda name, updated: probed.append(updated))
    print("scan startup", flush=True)
    measure()
    wait_until(lambda: probed or summaries)
    print("scan probing after", len(probed), "files", flush=True)
    measure()
    print("scan probing through", len(probed), "files", flush=True)
    if not probed or not window._scanner.isRunning():
        raise RuntimeError("Scan ended before the last audition. Increase the scan workload.")
    wait_until(lambda: summaries)
    summary = summaries[0]
    print("scan", summary, flush=True)
    print("audio cache bytes", window._audio_cache._total, "limit", window._audio_cache._max_bytes, flush=True)
    if window._audio_cache._total > window._audio_cache._max_bytes:
        raise RuntimeError("Audio cache exceeded its byte budget")
    if not summary["completed"] or summary["failed"] or summary["updated"] != scan_count:
        raise RuntimeError("Incomplete benchmark scan")
    player.stop()
    player._kill()
    del player._callback, window._load
    player._ring = deque()
    del window._preview._post_ready
    player.playbackStateChanged.disconnect(observe_start)


def rapid_search(window):
    """Supersede background queries while the scan and silent stream are active."""
    frame = window.player.current_frame
    elapsed = []
    overlap = 0
    for word in ("hammer", "probe", "unmatched", "impact") * 6:
        overlap += int(window._scan_active)
        start = clock()
        window.inp.setText(word)
        window._refresh()
        elapsed.append((clock() - start) * 1000)
        wait_until(lambda: clock() >= start + 0.012)
    model = window.tbl.model()
    wait_until(lambda: model.rowCount() > 0)
    window.tbl.viewport().repaint()
    if not overlap or not window.player.playing or window.player.current_frame <= frame:
        raise RuntimeError("Rapid queries missed the scan or playback")
    if window.inp.text() != "impact" or not model.rows[0]["name"].startswith("METL_"):
        raise RuntimeError("Superseded queries replaced the last results")
    print(
        "rapid query dispatch",
        stats(elapsed, 16),
        "during scan",
        overlap,
        "last first paint ms",
        round((clock() - start) * 1000, 2),
        flush=True,
    )


def scroll_playback(window, root, args, *, scanning=False, run=1):
    table = window.tbl
    player = window.player
    player.configure_output(args.device, args.buffer)
    path = root / "silent.wav"
    if not path.exists():
        sf.write(path, np.zeros((48000 * 10, 2), dtype="float32"), 48000, subtype="PCM_24")
    if scanning:
        folder = root / f"scroll_scan_{run}"
        folder.mkdir()
        data = np.zeros((24000, 2), dtype="float32")
        for i in range(200):
            sf.write(folder / f"probe_{i}.wav", data, 48000, subtype="PCM_24")
    if not player.load(str(path)) or not player.play():
        raise RuntimeError("Silent playback failed")
    try:
        wait_until(lambda: player.current_frame > 0)
        table.model().expose(100000)
        table.doItemsLayout()
        bar = table.verticalScrollBar()
        if scanning:
            bar.setValue(0)
            process_events()
            summaries = []
            window._start_scan([str(folder)])
            window._scanner.done.connect(summaries.append)
            if args.rapid_search:
                rapid_search(window)
                table.model().expose(100000)
                table.doItemsLayout()
        overlap = 0
        query_overlap = 0
        simultaneous = 0

        def jump(i):
            nonlocal overlap, query_overlap, simultaneous
            overlap += int(window._scan_active)
            query_overlap += int(window._search._busy)
            simultaneous += int(window._scan_active and window._search._busy)
            if args.rapid_search and scanning and table.model().visible < len(table.model().rows):
                table.model().expose(100000)
                table.doItemsLayout()
            bar.setValue(1 + i * 7907 % (bar.maximum() - 2))

        def jobs():
            return [
                name
                for name, active in (
                    ("scan", window._scan_active),
                    ("search", window._search._busy),
                    ("folders", not window.folderTree.topLevelItemCount()),
                    ("analysis", window._analysis_coordinator is not None),
                )
                if active
            ]

        before = player.current_frame
        result = paint_frames(table.viewport(), jump, 600, activity=jobs)
        if not player.playing or player.current_frame <= before:
            raise RuntimeError("Playback did not advance during scrolling")
        print(
            "scroll during playback",
            result,
            "frames consumed",
            player.current_frame - before,
            "jumps during scan",
            overlap,
            "during search",
            query_overlap,
            "during both",
            simultaneous,
            flush=True,
        )
    finally:
        player.stop()
        player._kill()  # Next trial installs a fresh callback before opening the stream.
    if scanning:
        wait_until(
            lambda: (
                summaries and not window._scan_active and not window._analysis_coordinator and not window._search._busy
            ),
            90,
        )
        summary = summaries[0]
        if args.rapid_search:
            rows = table.model().rows
            if not simultaneous:
                raise RuntimeError("Scrolling missed concurrent playback, scan and search")
            if len(rows) != 100000 or window.inp.text() != "impact" or not rows[-1]["name"].startswith("METL_"):
                raise RuntimeError("Superseded queries replaced the last results")
        if (
            not overlap
            or not summary["completed"]
            or summary["failed"]
            or summary["updated"] != 200
            or window.db.has_pending_analysis()
        ):
            raise RuntimeError(f"Concurrent scan failed: {summary}")
        print("concurrent scroll scan seconds", summary["elapsed_seconds"], flush=True)


def switch_library(window, name, count, previous_rows, *, sample=False, total=None):
    from scripts.windows_memory import memory_mib

    table = window.tbl
    started = clock()
    window._switch_lib(name)
    dispatched = clock()
    wait_until(lambda: table.rowCount() > 0)
    table.viewport().repaint()
    painted = clock()
    active = memory_mib(window.db.path) if sample else None
    wait_until(lambda: not window._search._busy and window.folderTree.topLevelItemCount() > 0)
    elapsed = [(t - started) * 1000 for t in (dispatched, painted, clock())]
    wait_until(lambda: not table.model()._retired)
    if (
        len(table.model().rows) != count
        or window.folderTree.topLevelItem(0).text(0) != f"All Files ({total or count:,})"
    ):
        raise RuntimeError("Stale results or folders after switching")
    if previous_rows is not None and previous_rows() is not None:
        raise RuntimeError("Previous result container retained")
    return elapsed, active, weakref.ref(table.model().rows)


def rescan(window, folder, run):
    if run:
        # Rotate through the same fixtures. Exercise both changed and
        # unchanged paths while keeping the final cache workload constant.
        for i in range(run % 5, 100, 5):
            path = folder / f"cancel_{i}.wav"
            stamp = path.stat()
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
    previous = window._scanner
    resumed = []
    window._start_scan([str(folder)])
    wait_until(lambda: window._scanner is not previous)
    window._scanner.done.connect(resumed.append)
    wait_until(lambda: resumed and not window._scan_active)
    result = resumed[0]
    if not result["completed"] or result["failed"] or result["updated"] + result["skipped"] != 100:
        raise RuntimeError(f"Rescan failed: {result}")
    if run and result["updated"] != 20:
        raise RuntimeError(f"Unexpected incremental rescan: {result}")
    wait_until(
        lambda: (
            not window._analysis_coordinator
            and not window._work._analysis_refresh_timer.isActive()
            and not window._search._busy
            and not window.tbl.model()._retired
            and window.folderTree.topLevelItemCount() > 0
        ),
        90,
    )
    cache = window._audio_cache
    if cache._total > cache._max_bytes or len(cache._cache) > cache._max_items or len(window._analysis_cache) > 128:
        raise RuntimeError("Cache budget exceeded")
    if window.db.total_count() != 100100 or window.db.has_pending_analysis():
        raise RuntimeError("Unexpected row count or pending analysis after rescan")
    return result


def soak(window, folder, first, cycles, start_run):
    """Alternate full searches and rescans over the same 100 WAVs without forcing GC."""
    from scripts.windows_memory import memory_mib

    model = window.tbl.model()
    started = clock()
    previous = weakref.ref(model.rows)
    timings = np.empty((cycles, 2, 3))
    scanners = weakref.WeakSet()
    from scripts.benchmark_large_library import trace_calls, trace_report

    for i in range(cycles):
        sample = i == 0 or i + 1 == cycles or (i + 1) % 10 == 0
        for j, (name, count, total) in enumerate((("Stress", 150000, 150000), (first, 100000, 100100))):
            with trace_calls(window.dbmgr, window) as (wall, cycles_used):
                elapsed, _, previous = switch_library(window, name, count, previous, total=total)
            timings[i, j] = elapsed
            if sample:
                print(
                    "soak trace",
                    i + 1,
                    name,
                    trace_report(wall, cycles_used),
                    flush=True,
                )
            if sample:
                print("soak switch", i + 1, count, memory_mib(window.db.path), sys.getallocatedblocks(), flush=True)
        rescan(window, folder, start_run + i)
        scanners.add(window._scanner)
        if (
            previous() is not None
            or len(model.rows) != 100000
            or model.source_for(model.rows[0]["path"]) != window.db.path
        ):
            raise RuntimeError("Stale results after rescan")
        previous = weakref.ref(model.rows)
        if len(model._waveform_cache) > 2048 or len(model.rows._expanded) > 2 * model.PAGE_SIZE:
            raise RuntimeError("Result cache budget exceeded")
        if sample:
            print(
                "soak settled",
                i + 1,
                round(clock() - started, 2),
                memory_mib(window.db.path),
                "blocks",
                sys.getallocatedblocks(),
                "audio bytes",
                window._audio_cache._total,
                "analysis",
                len(window._analysis_cache),
                "thumbnails",
                len(model._waveform_cache),
                "expanded",
                len(model.rows._expanded),
                "live scanners",
                len(scanners),
                "Python threads",
                threading.active_count(),
                flush=True,
            )
    for name, samples in zip(("150k", "100k"), timings.transpose(1, 2, 0), strict=True):
        print(
            "soak",
            name,
            "dispatch, first, complete",
            [stats(v.tolist(), b) for v, b in zip(samples, (16, 200, 1000), strict=True)],
            flush=True,
        )


def stress(window, root, args):
    from scripts.windows_memory import memory_mib
    from soundexplorer_core.analysis import ANALYSIS_VERSION

    first = window._lib_name
    other = window.dbmgr.create("Stress")
    try:
        window.db.conn.backup(other.conn)
        for start in range(0, 50000, 1000):
            other.upsert_many(
                dict(
                    item(root / "Extra" / f"Impact_Extra_{i:06}.wav", 1, args.thumbnail_bins),
                    analysis_version=ANALYSIS_VERSION,
                )
                for i in range(start, start + 1000)
            )
    finally:
        other.conn.close()
    window._populate_lib_list()
    window.inp.setText("impact")
    table = window.tbl
    measurements = []
    previous_rows = None
    print("memory MiB [working set, private commit, current DB mapping, peak working set] and handles", flush=True)
    for i in range(args.switches):
        name, count = ("Stress", 150000) if i % 2 == 0 else (first, 100000)
        sample = i < 2 or i >= args.switches - 2 or i % 20 >= 18
        elapsed, active, previous_rows = switch_library(window, name, count, previous_rows, sample=sample)
        if sample:
            print(
                "switch",
                i + 1,
                name,
                [round(t, 2) for t in elapsed],
                active,
                memory_mib(window.db.path),
                "allocated blocks",
                sys.getallocatedblocks(),
                "retired batches",
                len(table.model()._retired),
                flush=True,
            )
        measurements.append(elapsed)
    print(
        "switch dispatch, first, complete",
        [stats(v, b) for v, b in zip(zip(*measurements), (16, 200, 1000))],
        flush=True,
    )
    for name, values in (("150k", measurements[::2]), ("100k", measurements[1::2])):
        print(name, "complete", stats([row[2] for row in values], 1000), flush=True)

    for i in range(8):
        window._switch_lib("Stress")
        wait_until(lambda: table.rowCount() > 0)
        window._switch_lib(first)
        wait_until(lambda: table.rowCount() > 0)
    wait_until(lambda: not window._search._busy and window.folderTree.topLevelItemCount() > 0)
    if len(table.model().rows) != 100000 or table.model().source_for(table.model().rows[0]["path"]) != window.db.path:
        raise RuntimeError("Cancelled search replaced current results")
    print("superseded searches settled", memory_mib(window.db.path), flush=True)

    if args.device is not None:
        scroll_playback(window, root, args)

    folder = root / "cancellation"
    folder.mkdir()
    for i in range(100):
        sf.write(folder / f"cancel_{i}.wav", np.zeros((48000, 2), dtype="float32"), 48000)
    window._start_scan([str(folder)])
    scanner = window._scanner
    summaries = []
    progress = []
    scanner.done.connect(summaries.append)
    scanner.progress.connect(lambda *_: progress.append(True))
    # Do not reuse the task-bar value from a previous scan. The current
    # scanner's first progress signal is the only valid cancellation point.
    wait_until(lambda: progress or summaries)
    started = clock()
    if summaries:
        # Local SSDs can finish this small fixture before the cancel button is
        # reached. Keep that observation separate from a cancelled scan.
        if summaries[0].get("fatal_error"):
            raise RuntimeError("Scan failed before cancellation")
        print("scan completed before cancel ms", round((clock() - started) * 1000, 2), flush=True)
    else:
        window.task.cancel.click()
        # A long switch series can leave the scanner's first progress callback
        # behind the event queue. Keep the cancellation assertion strict while
        # allowing the worker to finish its already-open directory handle.
        wait_until(lambda: summaries and not window._scan_active, 90)
        if summaries[0]["completed"] or summaries[0].get("fatal_error"):
            raise RuntimeError("Scan cancellation failed")
        print("scan cancel ms", round((clock() - started) * 1000, 2), flush=True)
    for run in range(args.rescans):
        result = rescan(window, folder, run)
        cache = window._audio_cache
        print(
            "rescan",
            run + 1,
            result["updated"],
            "updated",
            memory_mib(window.db.path),
            "audio bytes",
            cache._total,
            "analysis entries",
            len(window._analysis_cache),
            flush=True,
        )
    if args.soak_cycles:
        soak(window, folder, first, args.soak_cycles, args.rescans)
    if args.scan_scroll:
        for run in range(1, args.scan_scroll_runs + 1):
            print("concurrent run", run, flush=True)
            scroll_playback(window, root, args, scanning=True, run=run)
    window.inp.setText("unmatched")
    window._refresh()
    wait_until(lambda: not window._search._busy and not table.model()._retired)
    print(
        "after clearing results", memory_mib(window.db.path), "allocated blocks", sys.getallocatedblocks(), flush=True
    )


def release_window(window):
    if not window.close():
        wait_until(lambda: not window.isVisible())
    for db in (window.db, window.coldb, window.search_history):
        db.conn.close()
    window.dbmgr._meta.close()
    window.deleteLater()
    QApplication.sendPostedEvents(window, QEvent.DeferredDelete)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, help="PortAudio output index for silent playback")
    parser.add_argument("--buffer", type=int, default=256)
    parser.add_argument("--auditions", type=int, default=16, help="Even number of cached auditions per workload")
    parser.add_argument("--audio-only", action="store_true", help="Skip the synthetic large-library workload")
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--thumbnail-bins", type=int, default=96, choices=(96, 240))
    parser.add_argument("--switches", type=int, default=0, help="Add Windows library switching and restart checks")
    parser.add_argument("--rescans", type=int, default=1, help="Scan passes after cancellation, used with --switches")
    parser.add_argument(
        "--soak-cycles",
        type=int,
        default=0,
        help="Extra cycles of two full switches and a fixed-size incremental rescan",
    )
    parser.add_argument(
        "--scan-scroll", action="store_true", help="Repeat silent playback scrolling with a concurrent 200-file scan"
    )
    parser.add_argument("--rapid-search", action="store_true", help="Also replace 24 queries during --scan-scroll")
    parser.add_argument(
        "--scan-scroll-runs", type=int, default=1, help="Repeat --scan-scroll with fresh files each time"
    )
    args = parser.parse_args()
    if args.auditions < 2 or args.auditions % 2:
        parser.error("--auditions requires a positive even count")
    if args.audio_only and (args.device is None or args.switches):
        parser.error("--audio-only requires --device and cannot include switches")
    if args.scan_scroll and (args.device is None or not args.switches):
        parser.error("--scan-scroll requires --device and --switches")
    if args.rapid_search and not args.scan_scroll:
        parser.error("--rapid-search requires --scan-scroll")
    if args.scan_scroll_runs < 1 or (args.scan_scroll_runs != 1 and not args.scan_scroll):
        parser.error("--scan-scroll-runs requires a positive count and --scan-scroll")
    if args.rescans < 1 or (args.rescans > 1 and not args.switches):
        parser.error("--rescans requires a positive count and --switches")
    if args.soak_cycles < 0 or (args.soak_cycles and not args.switches):
        parser.error("--soak-cycles requires a nonnegative count and --switches")
    if args.switches and (sys.platform != "win32" or args.switches < 2 or args.switches % 2):
        parser.error("--switches requires Windows and a positive even count")
    if args.rounds < 1:
        parser.error("rounds must be positive")
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-bench-") as tmp:
        root = Path(tmp)
        for kind in ("DATA", "LEGACY", "TRANSFER"):
            os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / kind)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import soundexplorer as se

        paths = se.RUNTIME_PATHS
        for path in (paths.data, paths.cache, paths.config, paths.logs, paths.transfer, paths.legacy):
            if not path.resolve().is_relative_to(root.resolve()):
                raise RuntimeError("Unisolated benchmark path")
        app = QApplication([])
        app.setStyle("Fusion")
        window = se.MainWindow()
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.resize(1440, 810)
        window.show()
        print(
            platform.platform(),
            platform.processor(),
            root.drive,
            app.platformName(),
            window.devicePixelRatioF(),
            flush=True,
        )
        try:
            wait_until(lambda: not window._search._busy)
            if not args.audio_only:
                library(window, root, args.rounds, args.thumbnail_bins)
            if args.switches:
                stress(window, root, args)
            if args.device is not None:
                playback(window, root, args.device, args.buffer, args.auditions)
        finally:
            library_path = window.db.path
            old_window = weakref.ref(window)
            old_model = weakref.ref(window.tbl.model())
            release_window(window)
            window = None
            gc.collect()
            if args.switches and sys.exc_info()[0] is None:
                from scripts.windows_memory import memory_mib

                if old_window() is not None or old_model() is not None:
                    raise RuntimeError("Closed window or model retained after playback")
                print("after window release", memory_mib(library_path), flush=True)
                start = clock()
                reopened = se.MainWindow()
                refs = weakref.ref(reopened), weakref.ref(reopened.tbl.model())
                try:
                    reopened.setAttribute(Qt.WA_DontShowOnScreen)
                    reopened.show()
                    wait_until(lambda: reopened.tbl.rowCount() > 0)
                    print("restart first results ms", round((clock() - start) * 1000, 2), flush=True)
                    wait_until(lambda: not reopened._search._busy and not reopened._scan_active)
                    if reopened.db.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise RuntimeError("Library failed quick_check")
                finally:
                    release_window(reopened)
                if args.soak_cycles:
                    reopened = None
                    gc.collect()
                    if any(ref() is not None for ref in refs):
                        raise RuntimeError("Window or model retained after restart")
                    print("after restart release", memory_mib(library_path), flush=True)
            logging.shutdown()


if __name__ == "__main__":
    main()
