"""Isolated Windows offscreen benchmark for 300k/500k search, traversal and release."""

import argparse
import gc
import json
import logging
import os
import sys
import tempfile
import weakref
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from threading import get_ident
from time import perf_counter
from unittest.mock import patch


def fixture(db, root, count):
    from soundexplorer_core.analysis import ANALYSIS_VERSION

    waveform = json.dumps([[0.8, -0.5]] * 96, separators=(",", ":"))
    # Limit index churn during setup. This connection is closed before timing.
    db.conn.execute("PRAGMA cache_size=-131072")
    for start in range(0, count, 5000):
        rows = []
        for i in range(start, start + 5000):
            j = (i * 7919) % count
            name = f"METL_Impact_{j:06}_Take_{j % 10}.wav"
            description = f"钢板撞击 {j}" if j % 5 == 0 else "Metal hammer strike on steel plate"
            path = str(root / "SFX" / f"Set{j // 1000:03}" / name)
            rows.append((path, name, j % 12 + 0.25, description, ANALYSIS_VERSION, waveform))
        db.conn.executemany(
            "INSERT INTO files(path,name,fmt,duration,rate,channels,artist,descr,category,library,"
            "analysis_state,analysis_version,waveform_data,is_missing) "
            "VALUES(?,?,'WAV',?,48000,2,'Field recordist',?,'Metal','Foley','ready',?,?,0)",
            rows,
        )
        if (start + 5000) % 50000 == 0:
            db.conn.commit()
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def probe_offset(db, count):
    """Same matching, order and index as the default first page. No writes."""
    from soundexplorer_core.storage import KEYWORDS_SQL, RESULT_FIELDS, parse_search_query

    columns = ",".join(f"{KEYWORDS_SQL} AS keywords" if field == "keywords" else "f." + field for field in RESULT_FIELDS)
    expression = parse_search_query("impact").fts_expression
    for offset in (0, count - 500):
        start = perf_counter()
        rows = db.conn.execute(
            f"SELECT {columns} FROM files f INDEXED BY idx_live_names WHERE f.is_missing=0 "
            "AND f.id IN (SELECT rowid FROM files_fts WHERE files_fts MATCH ?) "
            "ORDER BY f.name COLLATE NOCASE, f.name, f.id LIMIT 500 OFFSET ?",
            (expression, offset),
        ).fetchall()
        elapsed = (perf_counter() - start) * 1000
        if len(rows) != 500 or rows[0]["name"] != f"METL_Impact_{offset:06}_Take_0.wav":
            raise RuntimeError("Unexpected page")
        print("offset", count, offset, round(elapsed, 2), flush=True)


@contextmanager
def trace_calls(manager, window=None):
    """Collect nested elapsed times, calling-thread cycles and GC for a single switch."""
    import soundexplorer as se
    import soundexplorer_services.search as search_service
    from scripts.windows_memory import thread_cycles
    from soundexplorer_core import storage
    from soundexplorer_services.search import SearchController

    wall = {}
    cycles = {}
    gui = get_ident()
    started_gc = {}
    queued = {}

    def collect(phase, info):
        key = ("gc" if get_ident() == gui else "worker_gc") + str(info["generation"])
        if phase == "start":
            started_gc[key] = perf_counter()
        elif key in started_gc:
            wall[key] = wall.get(key, 0) + perf_counter() - started_gc.pop(key)

    def watch(obj, method):
        original = getattr(obj, method)

        def measured(*args, **kwargs):
            if get_ident() != gui:
                return original(*args, **kwargs)
            start = perf_counter()
            before = thread_cycles()
            try:
                return original(*args, **kwargs)
            finally:
                cycles[method] = cycles.get(method, 0) + thread_cycles() - before
                wall[method] = wall.get(method, 0) + perf_counter() - start

        return patch.object(obj, method, measured)

    def watch_worker(obj, method, label, *, static=False):
        original = getattr(obj, method)

        def measured(*args, **kwargs):
            started = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                wall[label] = wall.get(label, 0) + perf_counter() - started

        replacement = staticmethod(measured) if static else measured
        return patch.object(obj, method, replacement)

    original_submit = SearchController.submit
    original_execute = SearchController._execute
    original_run_search = search_service.run_search

    def submit_with_queue(self, request):
        queued.setdefault(id(request), []).append(perf_counter())
        return original_submit(self, request)

    def execute_with_queue(self, generation, request, cancel, incremental=False):
        started = perf_counter()
        starts = queued.get(id(request))
        if starts:
            wall["search_queue"] = wall.get("search_queue", 0) + started - starts.pop(0)
            if not starts:
                queued.pop(id(request), None)
        try:
            return original_execute(self, generation, request, cancel, incremental)
        finally:
            wall["search_worker"] = wall.get("search_worker", 0) + perf_counter() - started

    def run_search_with_timing(*args, **kwargs):
        started = perf_counter()
        try:
            return original_run_search(*args, **kwargs)
        finally:
            wall["search_sql"] = wall.get("search_sql", 0) + perf_counter() - started

    with ExitStack() as stack:
        stack.enter_context(watch(manager, "open"))
        stack.enter_context(watch(storage, "configure_connection"))
        stack.enter_context(watch(se, "save_config"))
        stack.enter_context(watch_worker(type(manager), "_close_detached", "close_worker", static=True))
        stack.enter_context(patch.object(SearchController, "submit", submit_with_queue))
        stack.enter_context(patch.object(SearchController, "_execute", execute_with_queue))
        stack.enter_context(patch.object(search_service, "run_search", run_search_with_timing))
        if window is None:
            stack.enter_context(watch(Path, "replace"))
        else:
            for method in (
                "_switch_lib",
                "_open_current_library",
                "_sync_lib_ui",
                "_refresh",
                "_update_folder_tree",
                "_update_col_list",
                "_update_tab_label",
            ):
                stack.enter_context(watch(window, method))
            stack.enter_context(watch(window.tbl.model(), "set_rows"))
            stack.enter_context(watch(window._work, "library_changed"))
        stack.callback(gc.callbacks.remove, collect)
        gc.callbacks.append(collect)
        yield wall, cycles


def measure_io(root, rounds):
    """Isolate opening, closing and persisting a switch without queries, rows or Qt widgets."""
    import soundexplorer as se
    from scripts.benchmark_frontend import stats

    settings = se.load_config()
    manager = se.DBManager(root / "libraries")
    names = (manager.list_libs()[0], "Other")
    samples = {key: [] for key in ("open", "close", "close_worker", "save_config", "replace", "total")}
    current = None
    try:
        current = manager.create(names[1])
        for i in range(rounds):
            name = names[i % 2]
            with trace_calls(manager) as (wall, cycles):
                start = perf_counter()
                previous, current = current, manager.open(name)
                opened = perf_counter()
                previous.conn.close()
                wall["close"] = perf_counter() - opened
                settings["last_library"] = name
                if not se.save_config(settings):
                    raise RuntimeError("Temporary configuration write failed")
                wall["total"] = perf_counter() - start
            for key in samples:
                samples[key].append(wall.get(key, 0) * 1000)
            if wall["total"] >= 0.016:
                print("slow IO", i + 1, trace_report(wall, cycles), flush=True)
        if se.load_config()["last_library"] != name:
            raise RuntimeError("Wrong saved library")
    finally:
        if current is not None:
            current.conn.close()
        manager.close_path_checks()
        manager._meta.close()
    for key, values in samples.items():
        print("IO", key, stats(values, 16), flush=True)


def trace_report(wall, cycles):
    return {
        "ms": {k: round(v * 1000, 3) for k, v in wall.items()},
        "mc": {k: round(v / 1e6, 2) for k, v in cycles.items()},
    }


def measure(window, root, rounds, include_empty=False, trace=False):
    from scripts.benchmark_frontend import stats
    from scripts.windows_memory import memory_mib

    sizes = (300_000, 500_000)
    for size in sizes:
        db = window.dbmgr.create(str(size))
        try:
            fixture(db, root, size)
            probe_offset(db, size)
        finally:
            db.conn.close()
    window._populate_lib_list()
    model = window.tbl.model()
    previous = None
    gc.collect()
    print("MiB [working, private, current mapping, peak working] and handles", memory_mib(window.db.path), flush=True)
    started = perf_counter()
    queries = ("impact", "") if include_empty else ("impact",)
    for text in queries:
        window.inp.setText(text)
        print("query", repr(text), flush=True)
        results = {size: [] for size in sizes}
        for i in range(rounds):
            previous = switch_pair(window, previous, results, i, rounds, text, trace)
        for size, rows in results.items():
            print(
                size,
                "dispatch, first, complete",
                [stats(v, budget) for v, budget in zip(zip(*rows), (16, 200, None), strict=True)],
                flush=True,
            )
    print("switch series seconds", round(perf_counter() - started, 2), flush=True)
    # Exercise every index as the view would, separately from streaming iteration.
    if sum(model.rows[i]["duration"] for i in range(len(model.rows))) != expected_duration(sizes[-1]):
        raise RuntimeError("Indexed and streamed values disagree")
    expanded = len(model.rows._expanded)
    if expanded > 2 * model.PAGE_SIZE:
        raise RuntimeError("Expanded rows exceeded the cache budget")
    print("indexed traversal", len(model.rows), "expanded", expanded, memory_mib(window.db.path), flush=True)
    return previous


def expected_duration(size):
    cycles, tail = divmod(size, 12)
    return cycles * 66 + tail * (tail - 1) // 2 + size * 0.25


def switch_pair(window, previous, results, i, rounds, text, trace=False):
    from scripts.benchmark_frontend import wait_until
    from scripts.windows_memory import memory_mib

    model = window.tbl.model()
    for size in results:
        context = trace_calls(window.dbmgr, window) if trace else nullcontext(({}, {}))
        with context as (wall, cycles):
            start = perf_counter()
            window._switch_lib(str(size))
            dispatched = perf_counter()
            wait_until(lambda: model.rowCount() > 0)
            window.tbl.viewport().repaint()
            first = perf_counter()
            wait_until(lambda: not window._search._busy)
            done = perf_counter()
            wait_until(lambda: not model._retired and window.folderTree.topLevelItemCount() > 0)
            if previous is not None and previous() is not None:
                raise RuntimeError("Previous result still alive")
            previous = weakref.ref(model.rows)
            if window._search._request.text != text:
                raise RuntimeError("Search changed while switching libraries")
            if len(model.rows) != size or window.folderTree.topLevelItem(0).text(0) != f"All Files ({size:,})":
                raise RuntimeError("Wrong library")
            for j in (0, 499, 500, size // 2, size - 1):
                row = model.rows[j]
                if (
                    row["name"] != f"METL_Impact_{j:06}_Take_{j % 10}.wav"
                    or model.position(row["path"]) != j
                    or model.source_for(row["path"]) != window.db.path
                ):
                    raise RuntimeError("Result order or path index mismatch")
            elapsed = [(t - start) * 1000 for t in (dispatched, first, done)]
            results[size].append(elapsed)
            print("switch", i + 1, size, [round(t, 2) for t in elapsed], memory_mib(window.db.path), flush=True)
            if trace:
                report = {
                    "query": text,
                    "round": i + 1,
                    "size": size,
                    **trace_report(wall, cycles),
                    "blocks": sys.getallocatedblocks(),
                    "expanded": len(model.rows._expanded),
                    "waves": len(model._waveform_cache),
                }
                print("trace", json.dumps(report, separators=(",", ":")), flush=True)
            if i == rounds - 1:
                start = perf_counter()
                total = sum(row["duration"] for row in model.rows)
                if total != expected_duration(size):
                    raise RuntimeError("Traversal mismatch")
                print("traversal", size, round((perf_counter() - start) * 1000, 2), memory_mib(window.db.path), flush=True)
    return previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--include-empty", action="store_true", help="Repeat the switch series with the search cleared")
    parser.add_argument(
        "--trace-switch", action="store_true", help="Trace nested dispatch times, GUI megacycles and GC"
    )
    parser.add_argument("--io-only", action="store_true", help="Run one empty-library storage switch per round")
    args = parser.parse_args()
    if args.io_only and (args.include_empty or args.trace_switch):
        parser.error("--io-only already profiles storage and skips searches")
    if sys.platform != "win32" or args.rounds < 1:
        parser.error("Requires Windows and at least one round")
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-scale-") as tmp:
        root = Path(tmp)
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        for kind in ("DATA", "LEGACY", "TRANSFER"):
            os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / kind)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import soundexplorer as se
        from scripts.benchmark_frontend import release_window, wait_until
        from scripts.windows_memory import memory_mib

        paths = se.RUNTIME_PATHS
        if not all(
            p.resolve().is_relative_to(root.resolve())
            for p in (paths.data, paths.config, paths.cache, paths.logs, paths.legacy, paths.transfer)
        ):
            raise RuntimeError("Unisolated paths")
        if args.io_only:
            measure_io(root, args.rounds)
            return
        app = se.QApplication([])
        app.setStyle("Fusion")
        if app.platformName() != "offscreen":
            raise RuntimeError("Offscreen Qt required")
        with patch.object(se, "_resolve_audio_device", return_value=(None, "")):
            window = se.MainWindow()
        window.setAttribute(se.Qt.WA_DontShowOnScreen)
        window.resize(1440, 810)
        window.show()
        try:
            wait_until(lambda: not window._search._busy)
            previous = measure(window, root, args.rounds, args.include_empty, args.trace_switch)
        finally:
            path = window.db.path
            refs = weakref.ref(window), weakref.ref(window.tbl.model())
            release_window(window)
            window = None
            gc.collect()
            logging.shutdown()
        if any(ref() is not None for ref in (*refs, previous)):
            raise RuntimeError("Window, model or last result retained")
        print("released", memory_mib(path), flush=True)


if __name__ == "__main__":
    main()
