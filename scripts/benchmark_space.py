"""Offscreen SPACE measurements. Pass a PortAudio device index for silent sweeps."""

import argparse
import logging
import os
import sys
import tempfile
from pathlib import Path
from random import Random

import numpy as np
import soundfile as sf
from benchmark_frontend import clock, item, process_events, release_window, stats, wait_until
from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


def populate(db, root, count):
    from soundexplorer_core.analysis import ANALYSIS_VERSION
    from soundexplorer_core.storage import METADATA_VERSION

    rng = Random(24)
    fields = dict(item(root / "base.wav", 1, 240), analysis_version=ANALYSIS_VERSION, metadata_version=METADATA_VERSION)
    for start in range(0, count, 1000):
        batch = []
        for i in range(start, min(start + 1000, count)):
            path = root / f"Impact_{i:06}_Take_{i % 10}.wav"
            brightness = rng.uniform(2, 45)
            batch.append(
                dict(
                    fields,
                    path=str(path),
                    name=path.name,
                    brightness=brightness,
                    noisiness=rng.random() * 90,
                    harmonicity=rng.random() * 100,
                    spectral_rolloff=brightness * 300,
                    spectral_flatness=rng.random(),
                    transient_density=rng.random() * 46,
                    zero_crossing_rate=rng.random() * 0.2,
                    integrated_lufs=rng.uniform(-36, -12),
                    crest_factor=rng.uniform(9, 28),
                    log_duration=rng.uniform(0.2, 2.8),
                )
            )
        db.upsert_many(batch)


def sweep(window, device, buffer, rounds):
    space = window.space
    player = window.player
    player.configure_output(device, buffer)
    window._settings["auto_play"] = True
    # Materialize only the actual hit targets as distinct silent PCM files.
    targets = []
    for i in np.random.default_rng(42).permutation(space.targets):
        point = QPointF(*space.xy[i]).toPoint()
        if space.hit(QPointF(point))[:2] != ("pick", i):
            continue
        path = space.row(i)["path"]
        sf.write(path, np.zeros((48000, 2), np.float32), 48000, subtype="PCM_24")
        targets.append((point, path))
        if len(targets) == rounds + 1:
            break
    assert len(targets) == rounds + 1
    received = {}
    callback = player._callback

    def observe(out, frames, timestamp, status):
        generation = player._generation
        before = player.current_frame
        callback(out, frames, timestamp, status)
        if generation == player._generation and player.current_frame > before:
            received.setdefault(player._path, clock())

    player._callback = observe
    first, path = targets[0]
    QTest.mousePress(space, Qt.LeftButton, Qt.NoModifier, first)
    wait_until(lambda: path in received, 5)
    print("output", player.output_status(), flush=True)
    latency = []
    interval = []
    previous = clock()
    for point, path in targets[1:]:
        wait_until(lambda: clock() - previous >= 0.055)
        start = clock()
        interval.append((start - previous) * 1000)
        previous = start
        QTest.mouseMove(space, point)
        wait_until(lambda: path in received, 3)
        latency.append((received[path] - start) * 1000)
    QTest.mouseRelease(space, Qt.LeftButton, Qt.NoModifier, point)
    window._stop()
    print("pointer interval", stats(interval), "pointer to callback", stats(latency, 50), flush=True)

    # Move faster than the sweep cadence. Release on a distinct final take.
    # Measure the tail independently of any intermediate previews that coalesced.
    tails = []
    for start in range(0, len(targets) - 6, 7):
        burst = targets[start : start + 7]
        point, path = burst[-1]
        received.pop(path, None)
        QTest.mousePress(space, Qt.LeftButton, Qt.NoModifier, burst[0][0])
        for intermediate, _ in burst[1:-1]:
            deadline = clock() + 0.008
            wait_until(lambda: clock() >= deadline)
            QTest.mouseMove(space, intermediate)
        released = clock()
        QTest.mouseRelease(space, Qt.LeftButton, Qt.NoModifier, point)
        wait_until(lambda: path in received, 3)
        tails.append((received[path] - released) * 1000)
        assert window.tbl.get_selected_paths() == [path]
    if tails:
        wait_until(lambda: window.infoPanel.path == path, 3)
        assert window._loaded_fp == path
        print("burst release to callback", stats(tails, 50), flush=True)
        window._stop()


def measure(window, root, args):
    populate(window.db, root, args.rows)
    window._refresh()
    model = window.tbl.model()
    wait_until(lambda: len(model.rows) == args.rows and not window._search._busy)
    space = window.space
    start = clock()
    window.bSpace.click()
    wait_until(lambda: space.layer is not None and space.count == args.rows)
    print("map ms", round((clock() - start) * 1000, 2), "targets", len(space.targets), flush=True)
    index = space.index
    assert len(index.keys) == args.rows
    render = []
    for i in range(60):
        start = clock()
        space.zoom_at(space.center, 1.06 if i % 20 < 10 else 1 / 1.06)
        space.repaint()
        wait_until(lambda: space.layer is not None)
        render.append((clock() - start) * 1000)
    print("zoom", stats(render, 16), flush=True)
    timings = []
    for i in range(1000):
        point = QPointF(*space.xy[space.targets[i % len(space.targets)]])
        start = clock()
        action, _, _ = space.hit(point)
        if action == "pick":
            timings.append((clock() - start) * 1000)
    assert len(timings) >= 900
    print("hit", stats(timings), flush=True)
    for text, expected in (("take 7", args.rows // 10), ("", args.rows)):
        start = clock()
        window.inp.setText(text)
        window._refresh()
        wait_until(lambda: not window._search._busy and space.layer is not None and space.count == expected)
        assert space.index is index
        print("search to paint", expected, round((clock() - start) * 1000, 2), flush=True)
    window.bList.click()
    process_events()
    start = clock()
    window.bSpace.click()
    wait_until(lambda: space.layer is not None)
    assert space.index is index
    print("reopen ms", round((clock() - start) * 1000, 2), flush=True)
    if args.device is not None:
        sweep(window, args.device, args.buffer, args.auditions)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--device", type=int)
    parser.add_argument("--buffer", type=int, default=256)
    parser.add_argument("--auditions", type=int, default=48)
    args = parser.parse_args()
    if args.rows < 100 or args.rows % 10 or args.auditions < 1:
        parser.error("Use a multiple of ten (at least 100) and positive audition count")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-space-") as tmp:
        root = Path(tmp)
        for kind in ("DATA", "TRANSFER", "LEGACY"):
            os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / kind)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import soundexplorer as se

        assert se.RUNTIME_PATHS.data.is_relative_to(root)
        app = QApplication([])
        app.setStyle("Fusion")
        window = se.MainWindow()
        window.resize(1620, 1000)
        window.show()
        window.bSidebar.setChecked(False)
        process_events()
        try:
            measure(window, root, args)
        finally:
            release_window(window)
            logging.shutdown()


if __name__ == "__main__":
    main()
