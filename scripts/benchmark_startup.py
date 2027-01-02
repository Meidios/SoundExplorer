"""Measure a fresh Qt process on two populated temporary libraries."""

import argparse
import json
import logging
import multiprocessing
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median
from threading import Event
from time import perf_counter
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]


def seed(root, home=None):
    from scripts.benchmark_frontend import populate
    from soundexplorer_core.storage import DBManager

    manager = DBManager((home or root / "DATA") / "data")
    first = manager.open("Default DB")
    other = manager.create("Stress")
    try:
        populate(first, root, 240)
        first.conn.backup(other.conn)
    finally:
        first.conn.close()
        other.conn.close()
        manager._meta.close()


def measure(root, serial, pending_switch):
    # Include all application imports and device discovery. Exclude Python
    # process creation, fixture construction and any frozen-bundle extraction.
    sys.path[:0] = [str(PROJECT), str(PROJECT / "src")]
    start = perf_counter()
    if not serial:
        from soundexplorer_ui.startup import create_application

        app = create_application([])

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    import soundexplorer as se
    from scripts.benchmark_frontend import release_window, wait_until
    from soundexplorer_core import storage

    paths = se.RUNTIME_PATHS
    if not all(
        p.resolve().is_relative_to(root.resolve())
        for p in (paths.data, paths.config, paths.cache, paths.logs, paths.legacy, paths.transfer)
    ):
        raise RuntimeError("Unisolated startup benchmark")
    if serial:
        app = QApplication([])
        app.setStyle("Fusion")

    release = Event()
    original_check = storage._check_inactive_paths

    def paused_check(uri, cancelled):
        # Start the real read at selection time. The current library still
        # receives its ordinary preflight during widget construction.
        if not release.wait(30):
            raise TimeoutError("Inactive path check was not released")
        return original_check(uri, cancelled)

    class TimedWindow(se.MainWindow):
        def _populate_lib_list(self):
            if pending_switch:
                with patch.object(storage, "_check_inactive_paths", paused_check):
                    return super()._populate_lib_list()
            return super()._populate_lib_list()

        def _switch_lib(self, name):
            before = perf_counter()
            super()._switch_lib(name)
            self.activation = perf_counter() - before

        def _apply_theme(self):
            before = perf_counter()
            super()._apply_theme()
            self.theme_ms = (perf_counter() - before) * 1000

    ready = perf_counter()
    window = TimedWindow()
    try:
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.show()
        table = window.tbl

        def first_paint():
            wait_until(lambda: table.rowCount() > 0)
            results = perf_counter()
            table.viewport().repaint()
            painted = perf_counter()
            wait_until(lambda: not window._search._busy)
            model = table.model()
            if len(model.rows) != 100_000 or model.source_for(model.rows[0]["path"]) != window.db.path:
                raise RuntimeError("Incorrect library result")
            return results, painted

        first, painted = first_paint()
        other = "Stress" if window._lib_name == "Default DB" else "Default DB"
        if pending_switch and not window.dbmgr.path_check_pending(other):
            raise RuntimeError("Expected a pending path check at selection")
        item = next(
            window.libList.item(i)
            for i in range(window.libList.count())
            if window.libList.item(i).data(Qt.UserRole) == other
        )
        release.set()
        switching = perf_counter()
        if pending_switch and serial:
            window._switch_lib(other)  # Immediate owner check as a blocking control.
        else:
            window.libList.setCurrentItem(item)
        dispatched = perf_counter()
        wait_until(lambda: window._lib_name == other)
        _, switched = first_paint()
        values = {
            "imports_and_app": ready - start,
            "window_to_results": first - ready,
            "window_to_paint": painted - ready,
            "total_to_paint": painted - start,
            "switch_dispatch": dispatched - switching,
            "switch_activation": window.activation,
            "switch_paint": switched - switching,
        }
        print(
            "serial" if serial else "startup",
            app.platformName(),
            "ms",
            {"theme": round(window.theme_ms, 2), **{k: round(1000 * v, 2) for k, v in values.items()}},
            flush=True,
        )
    finally:
        release.set()
        release_window(window)
        logging.shutdown()


def frozen_pair(root, executables, runs):
    base = root / "beta-runtime"
    environment = os.environ.copy()
    home = base / "data-home"
    for kind, path in (("DATA", home), ("LEGACY", base / "empty-legacy"), ("TRANSFER", base / "transfer")):
        environment[f"SOUNDEXPLORER_{kind}_HOME"] = str(path)
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    seed(root, home)
    config = home / "config" / "soundexplorer_config.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps(dict(
        auto_play=False, auto_check_updates=False, enable_gpu_analysis=False, mcp_enabled=False
    )), encoding="utf-8")
    samples = [[] for exe in executables]
    for turn in range(runs + 1):
        for index in (range(len(executables)) if turn % 2 == 0 else reversed(range(len(executables)))):
            before = set(base.glob("startup-*.json"))
            start = perf_counter()
            subprocess.run([executables[index], "--benchmark-startup"], cwd=root, env=environment, check=True, timeout=120)
            (report,) = set(base.glob("startup-*.json")) - before
            stamps = json.loads(report.read_text(encoding="utf-8"))
            phases = ("entry", "application", "imports", "window", "paint")
            times = [start, *(stamps[key] for key in phases)]
            durations = {key: round(1000 * (end - begin), 1) for key, begin, end in zip(phases, times, times[1:])}
            durations["total"] = round(1000 * (times[-1] - start), 1)
            print(index, "first" if not turn else turn, "ms", durations, flush=True)
            if turn:
                samples[index].append(durations)
    for index, observations in enumerate(samples):
        print(index, "median ms", {key: median(row[key] for row in observations) for key in observations[0]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--frozen", type=Path, nargs="+", help="Compare trusted Windows builds with --benchmark-startup")
    parser.add_argument(
        "--compare", action="store_true", help="Also run a sequential font and audio initialization control"
    )
    parser.add_argument(
        "--pending-switch",
        action="store_true",
        help="Start the inactive path check on selection. With --compare the control opens synchronously.",
    )
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    sys.path[:0] = [str(PROJECT), str(PROJECT / "src")]
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-startup-") as temp:
        root = Path(temp)
        if args.frozen:
            return frozen_pair(root, [path.resolve(strict=True) for path in args.frozen], args.runs)
        for kind in ("DATA", "LEGACY", "TRANSFER"):
            os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / kind)
        seed(root)
        ctx = multiprocessing.get_context("spawn")
        for i in range(args.runs):
            order = (False, True) if i % 2 else (True, False)
            for serial in order if args.compare else (False,):
                child = ctx.Process(target=measure, args=(root, serial, args.pending_switch))
                child.start()
                child.join()
                if child.exitcode:
                    raise RuntimeError(f"Startup child exited with {child.exitcode}")


if __name__ == "__main__":
    main()
