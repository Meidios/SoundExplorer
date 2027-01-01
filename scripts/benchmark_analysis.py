"""Compare background analysis runs on disposable WAV files, with optional simulated open latency."""

import argparse
import hashlib
import io
import json
import logging
import sqlite3
import sys
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from statistics import median
from threading import Event, Thread
from unittest.mock import patch

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from soundexplorer_core import analysis  # noqa: E402
from soundexplorer_services import workers  # noqa: E402
from soundexplorer_services.waveform_cache import WaveformStore  # noqa: E402


def media_path(folder, index, directories):
    if directories:
        group = index % directories
        folder = folder / f"pack-{group % 16:02}" / f"scene-{group:04}"
    return folder / f"{index:06}.wav"


def generate(folder, count, frames, rate, *, channels=2, decay=False, directories=0):
    rng = np.random.default_rng(41)
    if directories:
        for group in range(directories):
            media_path(folder, group, directories).parent.mkdir(parents=True, exist_ok=True)
    order = np.random.default_rng(42).permutation(count) if directories else range(count)
    # Write long multichannel fixtures in blocks so the generator's heap
    # does not dominate memory measurements. Preserve the stereo RNG stream.
    for i, index in enumerate(order):
        pos = min(frames, frames // 3 + i % 11)
        with sf.SoundFile(media_path(folder, int(index), directories), "w", rate, channels, subtype="PCM_24") as output:
            for start in range(0, frames, 65536):
                end = min(start + 65536, frames)
                audio = rng.uniform(-0.8, 0.8, size=(end - start, channels)).astype("float32")
                if decay:
                    axis = np.arange(start, end)
                    envelope = np.exp(-8 * axis / frames)
                    if i % 3 == 1 and end > pos:
                        offset = max(0, pos - start)
                        tail = 0.72 * np.exp(-10 * (axis[offset:] - pos) / frames)
                        envelope[offset:] = np.maximum(envelope[offset:], tail)
                        if start < pos + 2:
                            audio[offset : pos + 2 - start] = np.resize([0.94, -0.91], channels)
                    if start == 0:
                        audio[:2] = np.resize([0.99, -0.97], channels)
                    audio *= envelope[:, None]
                output.write(audio)


def measure_queue(db_path, count, rounds):
    """Measure dispatch separately from tracemalloc overhead. No media is opened."""
    import tracemalloc

    db = workers.AudioDatabase(str(db_path))
    with closing(db.conn):
        with db.conn:
            db.conn.executemany(
                """INSERT INTO files(path,name,analysis_state,is_missing,source_size,mtime_ns,rate,channels,duration)
                   VALUES(?, 'short.wav', 'pending', 0, 4192, 1, 48000, 2, 0.25)""",
                ((str(db_path.parent / f"{i:08}.wav"),) for i in range(count)),
            )
        target = str(db_path.parent / f"{count - 1:08}.wav")

        def dispatch():
            coordinator = workers.AnalysisCoordinator(db.path)
            coordinator.prioritize([target])
            first = []

            def stop(job, preview, **kwargs):
                first.append((job[0], time.perf_counter()))
                coordinator.cancel()
                return workers._AnalysisResult(job, error="__cancelled__")

            coordinator._analyze = stop
            started = time.perf_counter()
            coordinator.run()
            if not first or first[0][0] != target:
                raise RuntimeError("Last row was not dispatched first")
            return (first[0][1] - started) * 1000

        times = [dispatch() for _ in range(rounds)]
        tracemalloc.start()
        try:
            dispatch()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        return dict(rows=count, first_dispatch_ms=round(median(times), 3), peak_python_mib=round(peak / 2**20, 3))


@contextmanager
def sample_memory(stats):
    """Sample the parent process only, excluding child workers and GPU VRAM."""
    from scripts.windows_memory import process_memory

    stop = Event()
    baseline = process_memory().private

    def sample():
        peak = baseline
        while not stop.wait(0.02):
            peak = max(peak, process_memory().private)
        peak = max(peak, process_memory().private)
        stats["private_peak_mib"] = round(peak / 2**20, 1)
        stats["private_growth_mib"] = round((peak - baseline) / 2**20, 1)

    sampler = Thread(target=sample)
    sampler.start()
    try:
        yield
    finally:
        stop.set()
        sampler.join()


def measure(folder, db_path, args, *, gpu=None):
    db = workers.AudioDatabase(str(db_path))
    with closing(db.conn):
        summary = []
        scanner = workers.Scanner(str(folder), db, gpu=gpu)
        scanner.done.connect(summary.append)
        scan_started = time.perf_counter()
        scanner.run()
        if summary[0]["failed"] or summary[0]["updated"] != args.files:
            raise RuntimeError("Incomplete scan")
        coordinator = workers.AnalysisCoordinator(db.path, gpu=gpu)
        coordinator.disk_order = scanner.disk_order
        coordinator.prioritize([
            str(media_path(folder, i, getattr(args, "directories", 0))) for i in range(min(args.priority, args.files))
        ])
        first = []
        first_gpu = []

        def record_progress(completed, _total):
            if not first:
                first.append(time.perf_counter())
            if not first_gpu and (coordinator.gpu_peaks or coordinator.gpu_transforms):
                first_gpu.append((completed, time.perf_counter()))

        coordinator.progress.connect(record_progress)
        open_file = sf.SoundFile

        def delayed_open(*a, **kw):
            time.sleep(args.open_ms / 1000)
            return open(*a, **kw)

        def delayed_decoder(*a, **kw):
            if not isinstance(a[0], io.BytesIO):
                time.sleep(args.open_ms / 1000)
            return open_file(*a, **kw)

        cache_stats = {}
        with ExitStack() as stack:
            store = None
            if getattr(args, "waveform_cache", False):
                store = stack.enter_context(closing(WaveformStore(Path(db_path).with_suffix(".cache"))))
                writes = 0
                put = store.waveforms.put

                def record_write(*a):
                    nonlocal writes
                    put(*a)
                    writes += 1

                stack.enter_context(patch.object(store.waveforms, "put", record_write))
                coordinator.fastReady.connect(
                    lambda path, peaks, source: store.save_waveform(path, "benchmark", "fast", peaks, source=source)
                )
            if args.open_ms:
                # Delay exactly one source open, including bounded reads.
                stack.enter_context(patch.object(analysis, "open", delayed_open, create=True))
                stack.enter_context(patch.object(sf, "SoundFile", delayed_decoder))
            memory_stats = {}
            with sample_memory(memory_stats) if args.memory else nullcontext():
                started = time.perf_counter()
                coordinator.run()
                ended = time.perf_counter()
                coordinator.progress.disconnect(record_progress)
                elapsed = ended - started
            if store is not None:
                # The cache thread yields after every 32 writes, so a single
                # executor barrier would miss later batches.
                while store._draining:
                    time.sleep(0.001)
                cache_stats = dict(
                    analysis_and_cache_s=round(time.perf_counter() - started, 4),
                    fast_writes=writes,
                    fast_retained=sum(1 for _ in store.waveforms.directory.glob("*.fast.npy")),
                )
        rows = db.conn.execute(
            """SELECT name, waveform_data, loudness_rms, loudness_peak, brightness, harmonicity, noisiness,
               integrated_lufs, true_peak, crest_factor, spectral_rolloff, spectral_flatness, zero_crossing_rate,
               transient_density, log_duration, analysis_version FROM files
               WHERE analysis_state='ready' AND waveform_data <> '[]' ORDER BY name"""
        )
        digest = hashlib.sha256()
        count = 0
        for row in rows:
            digest.update(json.dumps(tuple(row), allow_nan=False).encode())
            count += 1
        # Check on a fresh connection, as in the application's library checks.
        with closing(sqlite3.connect(db_path)) as check:
            status = check.execute("PRAGMA quick_check").fetchall()
            if count != args.files or status != [("ok",)]:
                raise RuntimeError(f"Ready {count}/{args.files}, quick_check {status}")
        return dict(
            index_s=summary[0]["elapsed_seconds"],
            scan_and_analysis_s=round(ended - scan_started, 4),
            first_s=round(first[0] - started, 4),
            scan_to_first_s=round(first[0] - scan_started, 4),
            first_gpu_s=round(first_gpu[0][1] - started, 4) if first_gpu else None,
            first_gpu_file=first_gpu[0][0] if first_gpu else None,
            analysis_s=round(elapsed, 4),
            files_s=round(count / elapsed, 2),
            gpu_peaks=coordinator.gpu_peaks,
            gpu_transforms=coordinator.gpu_transforms,
            process_clips=coordinator.process_clips,
            scan_seek_windows=summary[0].get("seek_windows", 0),
            analysis_seek_windows=coordinator.seek_windows,
            scan_position_probes=summary[0].get("position_probes", 0),
            analysis_position_probes=coordinator.position_probes,
            positions_reused=coordinator.disk_order.reused if coordinator.disk_order else 0,
            digest=digest.hexdigest(),
            **memory_stats,
            **cache_stats,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media-parent", type=Path, help="Existing parent for temporary synthetic WAVs only")
    parser.add_argument("--files", type=int, default=256)
    parser.add_argument("--directories", type=int, default=0, help="Distribute files across folders in shuffled write order")
    parser.add_argument("--rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=2, help="Generate 1 to 8 interleaved channels")
    parser.add_argument("--memory", action="store_true", help="Sample parent private commit every 20 ms on Windows")
    parser.add_argument("--compare-cpu", action="store_true", help="Warm GPU, require GPU activity and compare a CPU-only pass")
    parser.add_argument("--seconds", type=float, default=0.25)
    parser.add_argument("--decay", action="store_true", help="Generate attacks and decaying tails")
    parser.add_argument("--gpu", action=argparse.BooleanOptionalAction, default=True, help="Reuse one GPU across rounds")
    parser.add_argument("--queue-rows", type=int, help="Only measure dispatch of the last row of a synthetic queue")
    parser.add_argument("--priority", type=int, default=0)
    parser.add_argument("--open-ms", type=float, default=0, help="Simulate a share and delay each source open")
    parser.add_argument("--waveform-cache", action="store_true", help="Include asynchronous fast waveform cache writes")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    frames = round(args.seconds * args.rate)
    if args.memory and sys.platform != "win32":
        parser.error("--memory uses Windows process counters")
    if not 1 <= args.channels <= 8:
        parser.error("Choose between 1 and 8 channels")
    if args.compare_cpu and (not args.gpu or args.queue_rows is not None):
        parser.error("--compare-cpu needs a GPU-enabled audio benchmark")
    if args.queue_rows is not None:
        if args.memory:
            parser.error("--memory needs an audio benchmark")
        if min(args.queue_rows, args.rounds) <= 0:
            parser.error("Queue size and rounds must be positive")
        with tempfile.TemporaryDirectory(prefix="sound-queue-") as db:
            print(json.dumps(measure_queue(Path(db) / "queue.db", args.queue_rows, args.rounds)))
        return
    if min(args.files, args.rate, frames, args.rounds) <= 0 or min(args.open_ms, args.priority) < 0:
        parser.error("Invalid sample dimensions, rounds, priority or delay")
    if not 0 <= args.directories <= args.files:
        parser.error("Directory count must be between zero and the file count")
    logging.basicConfig(level=logging.INFO)
    results = []
    with (
        tempfile.TemporaryDirectory(prefix="sound-analysis-", dir=args.media_parent) as media,
        tempfile.TemporaryDirectory(prefix="sound-index-") as db,
        closing(workers.GpuAnalysis(args.gpu)) as gpu,
        patch.object(workers, "is_network_path", return_value=True) if args.open_ms else nullcontext(),
    ):
        generate(Path(media), args.files, frames, args.rate, channels=args.channels,
                 decay=args.decay, directories=args.directories)
        if args.compare_cpu:
            # A small high-resolution batch may be entirely dispatched before
            # first progress. Warm the real driver only in explicit parity mode.
            startup = gpu.warm_up()
            if startup is None:
                raise RuntimeError("OpenCL analysis is unavailable on this platform")
            startup.result(timeout=60)
        for i in range(args.rounds):
            result = measure(Path(media), Path(db) / f"{i}.db", args, gpu=gpu)
            if results and result["digest"] != results[0]["digest"]:
                raise RuntimeError("Stored waveforms or analysis features changed between runs")
            print(json.dumps(result), flush=True)
            results.append(result)
        if args.compare_cpu:
            if not any(r["gpu_peaks"] or r["gpu_transforms"] for r in results):
                raise RuntimeError("No GPU result was used. Check device availability and clip duration.")
            with closing(workers.GpuAnalysis(False)) as cpu:
                reference = measure(Path(media), Path(db) / "cpu.db", args, gpu=cpu)
            if reference["digest"] != results[0]["digest"]:
                raise RuntimeError("CPU and GPU stored different results")
            print(json.dumps({"cpu_reference": reference, "identical": True}), flush=True)
    keys = ["index_s", "first_s", "scan_to_first_s", "analysis_s", "scan_and_analysis_s", "files_s"]
    if args.waveform_cache:
        keys.extend(("analysis_and_cache_s", "fast_writes", "fast_retained"))
    print(json.dumps({key: median(row[key] for row in results) for key in keys}))


if __name__ == "__main__":
    main()
