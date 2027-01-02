"""Library scan, analysis and preview jobs. Workers own their SQLite connections."""

import concurrent.futures
import json
import logging
import multiprocessing
import os
import queue
import stat as file_stat
import threading
import time
from collections import Counter, OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path

import numpy as np
import soundfile as sf
from mutagen import File as MutagenFile
from PySide6.QtCore import QThread, Signal

from soundexplorer_core.analysis import (
    ANALYSIS_VERSION,
    DETAIL_WAVEFORM_BINS,
    LIST_WAVEFORM_BINS,
    MAIN_FAST_WAVEFORM_BINS,
    MAX_TRANSFORM_SAMPLES,
    NETWORK_BUFFER_BYTES,
    PREVIEW_VERSION,
    SMALL_CLIP_BYTES,
    AudioFeatureVector,
    analyze_short_clip,
    packed_waveform_envelope,
    short_cpu_clip,
    stream_waveform_and_prefix,
    waveform_envelope,
)
from soundexplorer_core.analysis import compute_features as compute_features_v2
from soundexplorer_core.events import RegionDetector, RegionSettings
from soundexplorer_core.metadata import read_aswg as read_aswg_v2
from soundexplorer_core.metadata import read_audio_metadata, read_wave_index
from soundexplorer_core.metadata import read_bext_description as read_bwf_description_v2
from soundexplorer_core.safety import error_code, library_id, recovery_advice
from soundexplorer_core.source_identity import SourceIdentity, same_file_version
from soundexplorer_core.spectral_windows import SpectralWindows
from soundexplorer_core.storage import (
    METADATA_VERSION,
    MIN_FULL_SCAN_VERSION,
    AudioDatabase,
    is_network_path,
    normalize_path,
)
from soundexplorer_services.analysis_io import AnalysisReads, ReadActivity
from soundexplorer_services.disk_order import FIRST_READS, SEEK_WINDOW, DiskOrder, incurs_seek_penalty
from soundexplorer_services.gpu_analysis import GpuAnalysis, gpu_candidate
from soundexplorer_services.waveform_cache import AudioCache as AudioCache
from soundexplorer_services.waveform_jobs import (
    FastWaveformWorker as FastWaveformWorker,
)
from soundexplorer_services.waveform_jobs import (
    WaveformWorker as WaveformWorker,
)
from soundexplorer_services.waveform_jobs import (
    _compute_spectral_colors,
)
from soundexplorer_services.waveform_jobs import (
    _spectral_fc as _spectral_fc,
)
from soundexplorer_services.waveform_jobs import (
    detect_audio_regions as detect_audio_regions,
)


def _media_error(error):
    if isinstance(error, sf.LibsndfileError):
        kind = {1: "format", 2: "system", 3: "malformed", 4: "unsupported"}.get(error.code, "unknown")
        return f"LibsndfileError ({error.code}, {kind})"
    return error_code(error)


def extract_all_metadata(fp):
    all_meta = {}
    try:
        mf = MutagenFile(fp)
        if not mf:
            return all_meta
        if hasattr(mf, "info") and mf.info:
            info = mf.info
            for attr in (
                "length",
                "bitrate",
                "sample_rate",
                "channels",
                "bits_per_sample",
                "codec",
                "encoder_info",
                "encoder_settings",
                "mode",
            ):
                val = getattr(info, attr, None)
                if val is not None:
                    all_meta[f"_info.{attr}"] = str(val)
        if not mf.tags:
            return all_meta
        t = mf.tags
        all_meta["_tag_type"] = type(t).__name__
        if hasattr(t, "getall"):
            for key in t.keys():
                try:
                    frames = t.getall(key) if hasattr(t, "getall") else [t[key]]
                    for frame in frames:
                        if hasattr(frame, "data") and isinstance(getattr(frame, "data", None), bytes):
                            if hasattr(frame, "mime"):
                                all_meta[f"{key} (artwork)"] = f"[binary {len(frame.data)} bytes]"
                                continue
                        sv = str(frame)
                        if len(sv) > 2000:
                            sv = sv[:2000] + "…"
                        if sv.strip():
                            all_meta[str(key)] = sv
                except Exception:
                    pass
        elif hasattr(t, "keys"):
            for key in t.keys():
                try:
                    val = t[key]
                    if isinstance(val, list):
                        parts = []
                        for v in val:
                            if isinstance(v, bytes):
                                parts.append(f"[binary {len(v)} bytes]")
                            elif hasattr(v, "data") and isinstance(getattr(v, "data", None), bytes):
                                parts.append(f"[binary {len(v.data)} bytes]")
                            else:
                                parts.append(str(v))
                        sv = "; ".join(parts)
                    elif isinstance(val, bytes):
                        sv = f"[binary {len(val)} bytes]"
                    else:
                        sv = str(val)
                    if len(sv) > 2000:
                        sv = sv[:2000] + "…"
                    if sv.strip():
                        all_meta[str(key)] = sv
                except Exception:
                    pass
        if hasattr(mf, "pictures") and mf.pictures:
            for i, pic in enumerate(mf.pictures):
                all_meta[f"_picture_{i}"] = f"[{pic.mime if hasattr(pic, 'mime') else 'image'}, {len(pic.data)} bytes]"
    except Exception as e:
        all_meta["_error"] = error_code(e)
    return all_meta


# ═══════════════════════════════════════════════════════════════
#  SCANNER
# ═══════════════════════════════════════════════════════════════
# Leave small requests lazy. Eight clips fill two initial four-reader batches.
_GPU_WARMUP_FILES = 8
_PROGRESS_LOG_SECONDS = 300.0


class Scanner(QThread):
    found = Signal(str, int)
    progress = Signal(int, int)
    discoveryProgress = Signal(int, int)
    foldersReady = Signal(list)
    ucsProgress = Signal(int)
    batchReady = Signal(list)
    sourcesChanged = Signal(list)
    headReady = Signal(str, object, int)
    fastReady = Signal(str, object)
    detailReady = Signal(str, object)
    done = Signal(object)
    EXTS = {".wav", ".flac", ".mp3", ".aif", ".aiff"}

    def __init__(self, roots, db, *, recovery=False, gpu=None):
        super().__init__()
        self._gpu = gpu
        self._recovery = recovery
        self.roots = roots if isinstance(roots, list) else [roots]
        self.requested_roots = tuple(self.roots)
        self.db = db
        self._stop = False
        self._worker_db = None
        self._scan_id = f"{time.time_ns():x}"
        self._stage = "open"
        self._shutdown_requested = False
        self.known_unreadable = 0
        self._tag_issues = Counter()
        self._tag_lock = threading.Lock()
        self._manual_stop = False
        self.disk_order = None
        self.pause_event = threading.Event()
        self.parallel_jobs = 1
        self.foreground = True
        self._reads = AnalysisReads()

    def _wait_for_io(self):
        while self.pause_event.is_set() and not self._stop:
            time.sleep(0.025)
        return not self._stop

    def stop_by_user(self):
        self._manual_stop = True
        self.cancel()

    def _read_directory(self, directory, targets, publish):
        # Only transfer the identity fields used by the index. DirEntry.stat on
        # Windows reuses the enumeration result for regular files.
        entries = []
        children = []
        failures = []
        deadline = time.monotonic() + 0.06
        try:
            if not self._wait_for_io():
                return failures
            with os.scandir(directory) as stream:
                for entry in stream:
                    if not self._wait_for_io():
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not targets or normalize_path(entry.path) not in targets:
                                children.append(entry.path)
                        elif (os.path.splitext(entry.name)[1].lower() in self.EXTS
                              and entry.is_file(follow_symlinks=False)
                              and (not self._files or normalize_path(entry.path) not in self._file_keys)):
                            info = entry.stat(follow_symlinks=False)
                            entries.append((entry.path, info.st_size, info.st_mtime_ns))
                        if len(entries) + len(children) >= 128 or time.monotonic() >= deadline:
                            publish("entries", (entries, children))
                            entries, children = [], []
                            deadline = time.monotonic() + 0.06
                    except OSError as error:
                        failures.append((entry.path, "enumerate", error_code(error)))
        except OSError as error:
            failures.append((directory, "enumerate", error_code(error)))
        if entries or children:
            publish("entries", (entries, children))
        return failures

    @staticmethod
    def _placeholder(fp, size, mtime_ns, scan_id):
        return dict(
            path=fp,
            name=os.path.basename(fp),
            size=size,
            source_size=size,
            mtime_ns=mtime_ns,
            fmt=os.path.splitext(fp)[1][1:].upper(),
            dur=0.0,
            rate=0,
            ch=0,
            bits="",
            title="",
            artist="",
            descr="",
            cat="",
            subcat="",
            cateid="",
            library="",
            art=0,
            waveform="[]",
            loudness_rms=-999,
            loudness_peak=-999,
            brightness=-1,
            harmonicity=-1,
            noisiness=-1,
            metadata_json="",
            analysis_version=0,
            metadata_version=0,
            last_seen_scan=scan_id,
            preview_version=0,
            analysis_state="pending",
            analysis_error="",
        )

    def run(self):
        summary = dict(db_path=self.db.path, discovered=0, skipped=0, updated=0, missing=0, failed=1, completed=False)
        try:
            summary = self._run_scan()
        except Exception as error:
            logging.getLogger("soundexplorer.scan").error(
                "Scan failed (%s) stage=%s library=%s task=%s", error_code(error), self._stage,
                library_id(self.db.path), self._scan_id,
            )
            summary.update(fatal_error=f"{error_code(error)}. {recovery_advice(error)}")
            if self._worker_db is not None:
                try:
                    self._worker_db.finish_scan_sessions(
                        self.roots,
                        self._scan_id,
                        "failed",
                        summary.get("discovered", 0),
                        summary.get("updated", 0),
                        summary.get("failed", 1),
                        summary["fatal_error"],
                    )
                except Exception as persist_error:
                    logging.getLogger("soundexplorer.scan").error(
                        "Could not persist failed scan session (%s) library=%s task=%s",
                        error_code(persist_error), library_id(self.db.path), self._scan_id,
                    )
        finally:
            if self._worker_db is not None:
                try:
                    self._worker_db.conn.close()
                except Exception:
                    pass
                self._worker_db = None
            self.done.emit(summary)

    def _run_scan(self):
        started = time.perf_counter()
        logging.getLogger("soundexplorer.scan").info(
            "Scan started library=%s task=%s recovery=%s roots=%d",
            library_id(self.db.path), self._scan_id, self._recovery, len(self.roots),
        )
        worker_db = AudioDatabase(self.db.path, worker=True)
        self._worker_db = worker_db
        if self._recovery and not self.roots:
            self._stage = "ucs"
            updated, failed = self._refresh_ucs(worker_db)
            summary = dict(
                db_path=self.db.path, updated=updated, failed=failed, completed=not self._stop,
                elapsed_seconds=time.perf_counter() - started, ucs_only=True,
            )
            self._log_scan(summary, [])
            return summary
        scan_id = self._scan_id
        self._stage = "roots"
        # A disconnected share can stall even a single stat. Keep it off the
        # UI thread and do not replace a previous session for an offline root.
        failures = []
        available = []
        unavailable = []
        self._files = {}
        for path in worker_db.scan_targets(self.roots):
            if not self._wait_for_io():
                break
            root = os.path.normpath(path)
            try:
                info = self._reads.call(os.stat, root)
            except concurrent.futures.CancelledError:
                break
            except OSError as error:
                failures.append((root, "stat", error_code(error)))
                unavailable.append(root)
                continue
            if self._stop:
                break
            if self._recovery and os.name == "nt" and root == normalize_path(root):
                # New drops have no registered spelling yet. Keep junctions
                # and mapped drives under their original logical path.
                spelling = os.path.realpath(root)
                if normalize_path(spelling) == root:
                    root = spelling
            if file_stat.S_ISDIR(info.st_mode):
                # A queued directory may have been saved before its first stat.
                worker_db.add_scan_root(root)
            elif file_stat.S_ISREG(info.st_mode):
                self._files[root] = info
            else:
                continue
            available.append(root)
        self.roots = available
        if len(available) > len(self._files):
            self.foldersReady.emit([root for root in available if root not in self._files])
        worker_db.begin_scan_sessions(self.roots, scan_id)
        roots_done = time.perf_counter()
        self._stage = "snapshot"
        if self._files and len(self._files) == len(self.roots):
            states = worker_db.scan_states(self.roots, cancelled=lambda: self._stop, files_only=True)
        else:
            states = worker_db.scan_states(self.roots, cancelled=lambda: self._stop)
        snapshot_done = time.perf_counter()
        self._stage = "index"
        has_network_root = any(is_network_path(root) for root in self.roots)
        self.disk_order = None
        drives = {os.path.splitdrive(normalize_path(root))[0] for root in self.roots}
        if not has_network_root and len(drives) == 1:
            drive = next(iter(drives))
            if incurs_seek_penalty(drive):
                self.disk_order = DiskOrder(drive)
        discovered, skipped, updated, processed, refresh_ucs, enumerate_seconds, probe_started = self._index(
            worker_db, states, failures, has_network_root
        )
        completed = skipped + processed
        self._stage = "finalize"
        if self._manual_stop:
            worker_db.defer_discovery(scan_id)
        # An unreadable subtree is not evidence of deletion. Protect overlapping roots too.
        unreadable = [normalize_path(fp) for fp, stage, *_ in failures if stage in ("enumerate", "stat")]
        incomplete = []
        complete = []
        for root in self.roots:
            key = normalize_path(root)
            prefix = key.rstrip(os.sep) + os.sep
            if any(fp == key or fp.startswith(prefix) for fp in unreadable):
                incomplete.append(root)
            else:
                complete.append(root)
        missing = 0
        if not self._stop:
            missing = (worker_db.finish_recovery(complete, states) if self._recovery
                       else worker_db.finish_scan(complete, scan_id))
        probe_seconds = time.perf_counter() - probe_started
        elapsed = time.perf_counter() - started
        summary = dict(
            scan_id=scan_id,
            db_path=self.db.path,
            discovered=discovered,
            skipped=skipped,
            updated=updated,
            missing=missing,
            failed=len(failures),
            completed=not self._stop,
            incomplete_roots=len(incomplete) + len(unavailable),
            unavailable=unavailable,
            network=has_network_root,
            known_unreadable=self.known_unreadable,
            roots_seconds=round(roots_done - started, 3),
            snapshot_seconds=round(snapshot_done - roots_done, 3),
            enumerate_seconds=round(enumerate_seconds, 3),
            probe_seconds=round(probe_seconds, 3),
            elapsed_seconds=round(elapsed, 3),
            seek_windows=self.disk_order.windows if self.disk_order else 0,
            position_probes=self.disk_order.probes if self.disk_order else 0,
        )
        self._stage = "save_session"
        worker_db.finish_scan_sessions(
            self.roots if self._stop else complete,
            scan_id,
            "completed" if not self._stop else ("stopped" if self._manual_stop else "cancelled"),
            discovered,
            completed,
            len(failures),
        )
        if incomplete and not self._stop:
            worker_db.finish_scan_sessions(
                incomplete, scan_id, "failed", discovered, completed, len(failures), "Directory read incomplete"
            )
        self._stage = "ucs"
        if refresh_ucs and not self._stop:
            refreshed, failed = self._refresh_ucs(worker_db, None if self._recovery else scan_id)
            summary["ucs_updated"] = refreshed
            summary["failed"] += failed
            summary["completed"] = not self._stop
            summary["elapsed_seconds"] = time.perf_counter() - started
        if not self._stop:
            summary["library_count"] = worker_db.live_count()
        summary["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        self._log_scan(summary, failures)
        return summary

    def _log_scan(self, summary, failures):
        logger = logging.getLogger("soundexplorer.scan")
        status = ("completed" if not self._stop else "stopped" if self._manual_stop else
                  "shutdown" if self._shutdown_requested else "cancelled")
        reasons = Counter(f"{stage}/{kind}" for _, stage, kind, *_ in failures)
        metrics = {key: value for key, value in summary.items() if isinstance(value, (int, float))}
        metrics.update(task=self._scan_id, library=library_id(self.db.path), status=status, recovery=self._recovery,
                       reasons=dict(reasons), metadata_issues=dict(self._tag_issues))
        logger.log(logging.WARNING if summary["failed"] else logging.INFO,
                   "Scan metrics %s", json.dumps(metrics, sort_keys=True))

    def _refresh_ucs(self, db, scan_id=None):
        """Read old WAV indexes in bounded batches without re-running audio analysis."""
        after_id = checked = updated = failed = 0
        next_log = time.perf_counter() + _PROGRESS_LOG_SECONDS
        while not self._stop:
            rows = db.pending_ucs_batch(after_id, scan_id)
            if not rows:
                break
            batch = []
            for row in rows:
                if not self._wait_for_io():
                    break
                checked += 1
                current = tuple(row[key] for key in ("category", "subcategory", "cateid", "library"))
                path = Path(row["path"])
                try:
                    before = path.stat()
                    identity = SourceIdentity.from_stat(before)
                    if identity.stale_index(SourceIdentity.from_row(row)):
                        # A different recording at this path needs a full rescan.
                        failed += 1
                        continue
                    tags, _ = self._reads.call(read_wave_index, path, before.st_size)
                    after = path.stat()
                    if not same_file_version(before, after):
                        failed += 1
                        continue
                except concurrent.futures.CancelledError:
                    break
                except (OSError, ValueError, RuntimeError):
                    failed += 1
                    continue
                for issue in tags.index_issues:
                    self._tag_issue(issue)
                fields = (tags.category, tags.sub_category, tags.cat_id, tags.library)
                raw = row["metadata_json"]
                if keywords := tags.raw.get("Keywords"):
                    try:
                        existing = json.loads(raw or "{}")
                    except (TypeError, ValueError):
                        existing = None
                    if not isinstance(existing, dict):
                        failed += 1
                        continue
                    if not any(k.casefold() == "keywords" and v for k, v in existing.items()):
                        existing["Keywords"] = keywords
                        raw = json.dumps(existing, ensure_ascii=False)
                values = tuple(old or new for old, new in zip(current, fields))
                batch.append((row, (*values, raw)))
            changed = db.apply_ucs_batch(batch)
            if changed:
                updated += len(changed)
                self.batchReady.emit(changed)
            self.ucsProgress.emit(checked)
            if time.perf_counter() >= next_log:
                logging.getLogger("soundexplorer.scan").info(
                    "Scan progress library=%s task=%s stage=ucs checked=%d updated=%d failed=%d",
                    library_id(self.db.path), self._scan_id, checked, updated, failed,
                )
                next_log = time.perf_counter() + _PROGRESS_LOG_SECONDS
            after_id = rows[-1]["id"]
        return updated, failed

    def _index(self, db, states, failures, network):
        """Interleave discovery and metadata without waiting on either pool in the SQLite writer."""
        started = time.perf_counter()
        events = queue.SimpleQueue()
        entry_slots = threading.BoundedSemaphore(16)
        closing_pool = threading.Event()
        directories = deque(root for root in self.roots if root not in self._files)
        targets = {normalize_path(root) for root in directories} if len(directories) > 1 else set()
        self._file_keys = {normalize_path(fp) for fp in self._files}
        probes = deque()
        order = self.disk_order
        ready = deque() if order else probes
        sorting = False
        probe_limit = SEEK_WINDOW if order else 8192
        refill = SEEK_WINDOW if order else 1024
        gather_until = started + 2.0
        overflow = False
        scan_id = self._scan_id
        discovered = skipped = updated = processed = 0
        refresh_ucs = self._recovery
        cold_gpu = self._gpu if self._gpu is not None and self._gpu.needs_warmup() else None
        candidates = 0
        placeholders, changed, touches, results, errors, requeue = [], [], [], [], [], []
        # Visit known pending subtrees first on restart. Still reconcile every
        # directory: a parent mtime cannot prove that a child file is unchanged.
        priority_dirs = set()
        if self._recovery:
            for key, row in states.items():
                if self._stop or len(priority_dirs) >= 4096:
                    break
                if row["analysis_state"] == "indexing":
                    parent = os.path.dirname(key)
                    while parent and parent not in priority_dirs:
                        priority_dirs.add(parent)
                        parent = os.path.dirname(parent)
        active_dirs = active_probes = 0
        dir_limit = 3 if network else 1
        batch_size = 25 if network else 128
        deadline = last_progress = started
        next_log = started + _PROGRESS_LOG_SECONDS
        enumeration_end = probe_started = None
        self.progress.emit(0, 0)

        def publish(kind, value):
            # A callback can execute inline on the writer. Only directory
            # workers may block on backpressure, never a completion callback.
            if kind == "entries":
                while not entry_slots.acquire(timeout=0.05):
                    if closing_pool.is_set() or self._stop:
                        return
            events.put((kind, value))

        def discover(entries):
            nonlocal discovered, skipped, refresh_ucs, overflow
            spill = []
            for fp, size, stamp in entries:
                discovered += 1
                key = normalize_path(fp) if states else None
                state = states.pop(key, None) if states else None
                if state is not None:
                    fp = state["path"]
                same = state is not None and SourceIdentity.matches_row(state, size, stamp)
                if (self._recovery and same and state["analysis_state"] == "unreadable"
                        and (state["metadata_version"] or 0) < MIN_FULL_SCAN_VERSION and key not in self._file_keys
                        and (state["probe_error"] or "").startswith(("LibsndfileError (1,", "LibsndfileError (3,",
                                                                     "LibsndfileError (4,"))):
                    self.known_unreadable += 1
                    if state["is_missing"]:
                        touches.append(fp)
                    skipped += 1
                    continue
                if (same and state["analysis_state"] != "unreadable"
                        and state["preview_version"] == PREVIEW_VERSION
                        and (state["metadata_version"] or 0) >= MIN_FULL_SCAN_VERSION):
                    if state["metadata_version"] < METADATA_VERSION and fp.lower().endswith(".wav"):
                        refresh_ucs = True
                    if not self._recovery or state["is_missing"]:
                        touches.append(fp)
                    skipped += 1
                    status = state["analysis_state"]
                    retry = not self._recovery or status != "failed" or key in self._file_keys
                    if retry and status != "pending" and (state["analysis_version"] != ANALYSIS_VERSION or status != "ready"):
                        requeue.append(fp)
                    continue
                if overflow or len(probes) >= probe_limit:
                    spill.append((fp, size, stamp))
                else:
                    probes.append((fp, size, stamp))
                if state is None:
                    placeholders.append((fp, size, stamp))
                else:
                    changed.append(fp)
            if spill:
                # Slow metadata opens must not stall discovery or retain a
                # million file paths in Python. Store overflow in local SQLite.
                with db.conn:
                    if not overflow:
                        db.conn.execute("CREATE TEMP TABLE IF NOT EXISTS scan_queue(path, size, stamp)")
                        overflow = True
                    db.conn.executemany("INSERT INTO scan_queue VALUES(?,?,?)", spill)

        def flush():
            nonlocal updated, deadline
            # Always write names before their headers. One writer also prevents
            # a late placeholder from replacing an already indexed row.
            if placeholders:
                db.add_discovered(placeholder_rows=placeholders, scan_id=scan_id)
                self.batchReady.emit([row[0] for row in placeholders])
                placeholders.clear()
            if errors:
                db.record_probe_errors(errors, scan_id)
                errors.clear()
            if changed:
                self.sourcesChanged.emit(changed.copy())
                changed.clear()
            if touches or requeue:
                # Do not hold the writer lock while a reader is waiting on a share.
                with db.conn:
                    for path in requeue:
                        db.queue_analysis(path)
                    if touches:
                        db.touch_scan_many(touches, scan_id)
                requeue.clear()
                touches.clear()
            if results:
                db.upsert_many(results)
                updated += len(results)
                self.batchReady.emit([item["path"] for item in results])
                results.clear()
            deadline = time.perf_counter() + 0.08

        def read_header(entry):
            if not self._wait_for_io():
                return None, None
            try:
                return self._reads.call(self._probe, *entry, scan_id), None
            except Exception as error:
                return None, (entry[0], "probe", _media_error(error))

        def walk(directory):
            try:
                return self._reads.call(self._read_directory, directory, targets, publish)
            except concurrent.futures.CancelledError:
                return []

        for fp, info in self._files.items():
            if self._stop:
                break
            if os.path.splitext(fp)[1].lower() in self.EXTS:
                discover([(fp, info.st_size, info.st_mtime_ns)])
                if len(placeholders) + len(changed) + len(touches) >= 250:
                    flush()
        with (
            concurrent.futures.ThreadPoolExecutor(dir_limit, thread_name_prefix="sound-directory") as walkers,
            concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="sound-index") as readers,
        ):
            try:
                while not self._stop:
                    background = self.parallel_jobs > 1 and not self.foreground
                    while directories and active_dirs < (1 if background else dir_limit):
                        task = walkers.submit(walk, directories.popleft())
                        active_dirs += 1
                        task.add_done_callback(lambda f: publish("directory", f))
                    if overflow and not probes:
                        with db.conn:
                            rows = db.conn.execute(
                                "SELECT rowid,path,size,stamp FROM scan_queue ORDER BY rowid LIMIT ?", (refill,)
                            ).fetchall()
                            if rows:
                                probes.extend(tuple(row)[1:] for row in rows)
                                db.conn.execute("DELETE FROM scan_queue WHERE rowid<=?", (rows[-1][0],))
                            overflow = len(rows) == refill
                    if order and probes and not ready and not sorting:
                        # Publish the first headers promptly, then gather a
                        # bounded sweep across directories. The writer keeps
                        # discovering names while a reader maps file extents.
                        initial = FIRST_READS - processed - active_probes
                        if initial > 0:
                            for _ in range(min(initial, len(probes))):
                                ready.append(probes.popleft())
                        elif not active_dirs or len(probes) >= probe_limit or time.perf_counter() >= gather_until:
                            task = readers.submit(
                                order.arrange, list(probes), lambda row: row[0],
                                lambda: self._stop or self.pause_event.is_set(), remember=True
                            )
                            probes.clear()
                            sorting = True
                            task.add_done_callback(lambda f: publish("ordered", f))
                    while ready and active_probes < (1 if background else 4):
                        probe_started = probe_started or time.perf_counter()
                        task = readers.submit(read_header, ready.popleft())
                        active_probes += 1
                        task.add_done_callback(lambda f: publish("header", f))
                    now = time.perf_counter()
                    finished = not (active_dirs or active_probes or overflow or probes or ready or sorting)
                    discovery_done = not active_dirs and enumeration_end is None
                    if discovery_done:
                        enumeration_end = now
                    dirty = placeholders or changed or touches or results or errors or requeue
                    if finished or discovery_done or (dirty and now >= deadline) or (
                        len(placeholders) >= 250 or len(changed) >= 250 or len(touches) >= 1000
                        or len(results) + len(errors) >= batch_size or len(requeue) >= 250
                    ):
                        flush()
                        dirty = False
                    if now >= next_log:
                        logging.getLogger("soundexplorer.scan").info(
                            "Scan progress library=%s task=%s stage=%s discovered=%d skipped=%d updated=%d failed=%d",
                            library_id(self.db.path), scan_id, "enumerate" if active_dirs else "probe",
                            discovered, skipped, updated, len(failures),
                        )
                        next_log = now + _PROGRESS_LOG_SECONDS
                    if finished or discovery_done or now - last_progress >= 0.12:
                        if active_dirs:
                            self.discoveryProgress.emit(discovered, updated + skipped)
                            self.progress.emit(discovered, 0)
                        else:
                            self.progress.emit(skipped + processed, discovered)
                        last_progress = now
                    if finished:
                        break
                    try:
                        timeout = max(0, deadline - time.perf_counter()) if dirty else 0.1
                        kind, value = events.get(timeout=timeout)
                    except queue.Empty:
                        continue
                    if kind == "entries":
                        entry_slots.release()
                        entries, children = value
                        for child in children:
                            if priority_dirs and normalize_path(child) in priority_dirs:
                                directories.appendleft(child)
                            else:
                                directories.append(child)
                        discover(entries)
                    elif kind == "directory":
                        active_dirs -= 1
                        failures.extend(value.result())
                    elif kind == "ordered":
                        ready.extend(value.result())
                        sorting = False
                        gather_until = time.perf_counter() + 2.0
                    else:
                        active_probes -= 1
                        info, error = value.result()
                        if self._stop:
                            break
                        processed += 1
                        if error:
                            failures.append(error)
                            errors.append(error)
                        else:
                            results.append(info)
                            if cold_gpu is not None and not self._stop:
                                rate = info["rate"]
                                if gpu_candidate(round(info["dur"] * rate), info["ch"], rate):
                                    candidates += 1
                                    if candidates == _GPU_WARMUP_FILES:
                                        cold_gpu.warm_up()
                                        cold_gpu = None
                            if not active_dirs and (time.perf_counter() - last_progress >= 0.12 or not active_probes):
                                self.found.emit(info["name"], updated + len(results))
            except Exception:
                self._stop = True
                raise
            finally:
                closing_pool.set()
        if self._stop:
            # Save only results delivered before cancellation. Never persist
            # cancellation exceptions as read failures.
            flush()
        end = enumeration_end or time.perf_counter()
        return discovered, skipped, updated, processed, refresh_ucs, end - started, probe_started or end

    def _probe(self, fp, size, mtime_ns, scan_id):
        item = self._placeholder(fp, size, mtime_ns, scan_id)
        metadata = None
        info = None
        if item["fmt"] == "WAV":
            try:
                metadata, info = read_wave_index(Path(fp), size)
            except (ValueError, RuntimeError):
                # Keep the decoder and legacy tag fallbacks for unusual RIFF files.
                pass
        if info is None:
            info = sf.info(fp)
        item.update(dur=info.frames / info.samplerate, rate=info.samplerate, ch=info.channels, bits=info.subtype)
        self._tags(fp, item, metadata)
        item.update(metadata_version=METADATA_VERSION, preview_version=PREVIEW_VERSION)
        return item

    def _tag_issue(self, kind):
        with self._tag_lock:
            self._tag_issues[kind] += 1

    def _tags(self, fp, i, metadata=None):
        if os.path.splitext(fp)[1].lower() in (".wav", ".mp3", ".flac"):
            try:
                if metadata is None:
                    metadata = read_audio_metadata(fp)
                for issue in metadata.index_issues:
                    self._tag_issue(issue)
                i["title"] = metadata.title
                i["artist"] = metadata.artist
                i["descr"] = metadata.description
                i["cat"] = metadata.category
                i["subcat"] = metadata.sub_category
                i["cateid"] = metadata.cat_id
                i["library"] = metadata.library
                i["metadata_json"] = json.dumps(metadata.raw, ensure_ascii=False) if metadata.raw else ""
                i["art"] = 1 if metadata.has_artwork else 0
                return
            except Exception as error:
                self._tag_issue("tags/" + error_code(error))
        try:
            bwf_desc = read_bwf_description_v2(fp) if fp.lower().endswith(".wav") else ""
            if bwf_desc:
                i["descr"] = bwf_desc
        except Exception as e:
            self._tag_issue("bwf/" + error_code(e))

        if fp.lower().endswith(".wav"):
            try:
                a = read_aswg_v2(fp)
            except Exception:
                a = {}
            if a:
                i["cat"] = a.get("category", "") or i["cat"]
                i["subcat"] = a.get("sub_category", "") or i["subcat"]
                i["cateid"] = a.get("cat_id", "") or i["cateid"]
                i["library"] = a.get("library", "") or i["library"]
        all_meta = extract_all_metadata(fp)
        i["metadata_json"] = json.dumps(all_meta, ensure_ascii=False) if all_meta else ""
        try:
            mf = MutagenFile(fp)
            if not mf or not mf.tags:
                return
            t = mf.tags
            if hasattr(t, "getall"):
                for f in t.getall("TIT2"):
                    i["title"] = i["title"] or str(f)
                for f in t.getall("TPE1"):
                    i["artist"] = i["artist"] or str(f)
                # ★ 不从 COMM 读取 descr
                if t.getall("APIC"):
                    i["art"] = 1
                for tx in t.getall("TXXX"):
                    dc = tx.desc.lower().replace(" ", "").replace("_", "")
                    vl = str(tx)
                    # ★ 不从 TXXX 读取 descr
                    if "fxcategory" in dc and "sub" not in dc and "id" not in dc:
                        i["cat"] = i["cat"] or vl
                    elif "fxsubcategor" in dc:
                        i["subcat"] = i["subcat"] or vl
                    elif "fxcategoryid" in dc or "catid" in dc:
                        i["cateid"] = i["cateid"] or vl
                    if "soundeffectslibrary" in dc:
                        i["library"] = i["library"] or vl
            elif hasattr(t, "keys"):
                i["title"] = i["title"] or str(t.get("title", [""])[0])
                i["artist"] = i["artist"] or str(t.get("artist", [""])[0])
                # ★ 不从 Vorbis/FLAC description 读取 descr
                for key in t.keys():
                    kl = key.lower().replace(" ", "").replace("_", "")
                    val = str(t[key][0]) if t[key] else ""
                    if not val:
                        continue
                    if "fxcategory" in kl and "sub" not in kl and "id" not in kl:
                        i["cat"] = i["cat"] or val
                    elif "fxsubcategor" in kl:
                        i["subcat"] = i["subcat"] or val
                    elif "fxcategoryid" in kl or "catid" in kl:
                        i["cateid"] = i["cateid"] or val
                    elif kl == "genre" and not i["cat"]:
                        i["cat"] = val
                    if "soundeffectslibrary" in kl:
                        i["library"] = i["library"] or val
            if hasattr(mf, "pictures") and mf.pictures:
                i["art"] = 1
        except Exception:
            pass

    def cancel(self, *, shutdown=False):
        self._shutdown_requested |= shutdown
        self._stop = True
        if shutdown:
            self._reads.stop()


@dataclass(slots=True)
class _AnalysisResult:
    job: tuple[str, int, int]
    features: AudioFeatureVector | None = None
    error: str = ""
    bytes_read: int = 0
    read_seconds: float = 0.0
    read_share_seconds: float = 0.0
    pause_seconds: float = 0.0
    open_seconds: float = 0.0
    waveform_data: str | None = None
    head: np.ndarray | None = None
    sample_rate: int = 0
    channel_mask: int = 0
    fast: np.ndarray | None = None
    detail: tuple | np.ndarray | None = None
    colors: list | None = None
    regions: list | None = None
    gpu_candidate: bool = False
    gpu_submitted: bool = False
    gpu_peak: bool = False
    gpu_transforms: bool = False
    short_clip: bool = False
    process_clip: bool = False

    def record_layout(self, mask):
        self.channel_mask = mask

    def record_open(self, seconds):
        self.open_seconds = seconds


@dataclass(slots=True)
class _AnalysisRates:
    decoded: int = 0
    reader_seconds: float = 0.0
    active_seconds: float = 0.0
    open_seconds: float = 0.0
    paused: float = 0.0

    def add(self, result):
        self.decoded += result.bytes_read
        self.reader_seconds += result.read_seconds
        self.active_seconds += result.read_share_seconds
        self.open_seconds += result.open_seconds
        self.paused += result.pause_seconds

    def metrics(self, elapsed, succeeded):
        # Decoded float32 bytes, including concurrent readers. These are
        # application rates, not estimates of physical disk/network traffic.
        mib = self.decoded / (1024 * 1024)
        reader = round(mib / self.reader_seconds, 2) if self.reader_seconds > 0 else 0.0
        return dict(
            decoded_mib=round(mib, 3),
            read_seconds=round(self.reader_seconds, 3),
            read_active_seconds=round(self.active_seconds, 3),
            reader_pause_seconds=round(self.paused, 3),
            open_seconds=round(self.open_seconds, 3),
            throughput_mib_s=reader,  # Historical per-reader field.
            reader_mib_s=reader,
            active_read_mib_s=round(mib / self.active_seconds, 2) if self.active_seconds > 0 else 0.0,
            effective_mib_s=round(mib / elapsed, 2) if elapsed > 0 else 0.0,
            succeeded_per_s=round(succeeded / elapsed, 3) if elapsed > 0 else 0.0,
            elapsed_seconds=round(elapsed, 3),
        )


_OVERLAP_BYTES = 16 * 1024 * 1024
_ANALYSIS_PAGE = 512
_PROCESS_QUEUE = 2048


@dataclass(slots=True)
class _ClosedClip:
    job: tuple[str, int, int]


class _ClipPool:
    """Run CPU-only work on small decoded buffers. Only the parent opens media."""

    def __init__(self, workers):
        self.failed = False
        self.executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")
        )

    def analyze(self, result, data, sample_rate):
        # Each caller already owns a bounded analysis slot. No independent
        # queue of decoded samples or source paths is sent to the child.
        if not self.failed:
            try:
                task = self.executor.submit(analyze_short_clip, data, sample_rate, result.channel_mask)
                result.waveform_data, result.fast, result.features = task.result()
                result.fast.setflags(write=False)
                result.process_clip = True
                return
            except Exception as error:
                self.failed = True
                logging.getLogger("soundexplorer.analysis").warning(
                    "Short clip worker unavailable, using local CPU (%s)", error_code(error)
                )
        result.waveform_data, result.fast, result.features = analyze_short_clip(data, sample_rate, result.channel_mask)

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)


def _memory_headroom():
    """Return the smaller of physical and commit headroom in bytes."""
    if os.name != "nt":
        return 0
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
            ("total_physical", ctypes.c_uint64), ("available_physical", ctypes.c_uint64),
            ("total_commit", ctypes.c_uint64), ("available_commit", ctypes.c_uint64),
            ("virtual", ctypes.c_uint64 * 3),
        ]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return 0
    return min(status.available_physical, status.available_commit)


def _analysis_memory_available():
    return _memory_headroom() >= 2 * 1024**3


def _analysis_budget():
    # Allow at least one job even when its 300 s prefix exceeds the budget.
    # Leave room for the OS, the foreground player and decoder/FFT scratch.
    return max(256 * 1024**2, min(2 * 1024**3, _memory_headroom() // 3))


class _ReadWindow:
    """Adapt source concurrency separately from CPU work on closed files."""

    def __init__(self, network, *, large_queue=False):
        self.network = network
        self.large_queue = large_queue
        self.sample_limit = NETWORK_BUFFER_BYTES if network and large_queue else SMALL_CLIP_BYTES
        self.parallel = False
        self.throughputs = deque(maxlen=4)
        self.bulk_rates = deque(maxlen=4)
        self.bulk_levels = []  # Aggregate speed before each additional reader.
        self.bulk_cooldown = 0
        self.seek_sensitive = False
        self.local_hold = 0
        self.fast_windows = 0
        self.small_windows = 0
        self.open_windows = 0
        self.serial_seconds = 0.0
        self.buffer_small = False
        self._reset_sample()

    @property
    def clip_limit(self):
        # A medium clip only qualifies for extra readers after the share
        # demonstrated open-bound I/O. Fast bulk transfer alone is insufficient.
        return self.sample_limit if self.buffer_small else SMALL_CLIP_BYTES

    @property
    def limit(self):
        if self.bulk_levels:
            return len(self.bulk_levels) + 1
        if not self.parallel:
            return 1
        if self.small_windows >= 4 and self.open_windows >= 8:
            return 8 if self.open_windows >= 12 else 6
        return 4 if self.small_windows >= 4 else 2

    def can_start(self, drive, reading, small):
        if not self.parallel and any(source == drive for source, _ in reading.values()):
            return False
        if len(reading) < 2:
            return True
        if self.bulk_levels:
            # Extra slots only apply to the drive that earned them.
            return len(reading) < self.limit and all(source == drive for source, _ in reading.values())
        # Beyond two slots require a single share and small indexed clips
        # throughout. A change of drive or a large file drains the extra slots.
        return self.limit > len(reading) and small and all(item == (drive, True) for item in reading.values())

    def buffer_size(self, job, small):
        path, size, _ = job
        if self.buffer_small and small and 0 < (size or 0) <= self.clip_limit and path.lower().endswith(".wav"):
            return size
        return 0

    def _reset_sample(self):
        self.files = 0
        self.size = 0
        self.seconds = 0.0
        self.share = 0.0
        self.largest = 0
        self.slowest = 0.0
        self.open_limited = True

    def _record_bulk(self, rate, overlap):
        # Compare aggregate throughput with the preceding level. CPU work
        # or a foreground limit can leave nominal reader slots unused.
        depth = 1 + len(self.bulk_levels)
        combined = rate * min(depth, overlap or 1.0)
        if rate < 1:
            self.bulk_levels.clear()
            self.bulk_rates.clear()
            self.bulk_cooldown = 16
            return
        if self.bulk_levels:
            previous = self.bulk_levels[-1]
            if rate < 0.70 * previous / (depth - 1) or (
                overlap >= depth - 0.5 and combined < 1.10 * previous
            ):
                self.bulk_levels.pop()
                self.bulk_rates.clear()
                self.bulk_cooldown = 16
                return
            if overlap < depth - 0.5:
                self.bulk_rates.clear()
                return
        if self.bulk_cooldown:
            self.bulk_cooldown -= 1
            return
        if depth >= 4:
            return
        self.bulk_rates.append(combined)
        if len(self.bulk_rates) < 4:
            return
        steady = min(self.bulk_rates) >= 0.8 * max(self.bulk_rates)
        # Preserve the two-reader path for fast drives with uneven cache hits.
        if steady or (depth == 1 and min(self.bulk_rates) >= 64):
            self.bulk_levels.append(float(np.median(self.bulk_rates)))
            self.bulk_rates.clear()

    def record(self, result, *, single_drive=True):
        if result.pause_seconds and not result.error:
            return
        # A stalled tiny clip or a bad open immediately drains extra slots.
        # A steady transfer of a 0.5–2 MiB file can legitimately take >100 ms
        # on a slow share. Let serial samples establish a baseline there.
        stalled_clip = (
            self.large_queue and result.read_seconds >= 0.100 and result.bytes_read <= self.sample_limit
            and (result.bytes_read <= SMALL_CLIP_BYTES or (self.parallel and not self.bulk_levels))
        )
        # Judge a long transfer by its rate. A 100 MiB clip on a 4 MiB/s
        # share takes 25 s even when healthy. A stalled open is different.
        if result.error or stalled_clip or result.open_seconds >= 1.0:
            if self.network or self.large_queue:
                self.bulk_rates.clear()
                self.bulk_levels.clear()
                self.bulk_cooldown = 16
                self.parallel = False
                self.fast_windows = 0
                self.small_windows = 0
                self.open_windows = 0
                self.serial_seconds = 0.0
                self.buffer_small = False
                self._reset_sample()
            return
        if result.read_seconds <= 0 or not result.bytes_read:
            return
        self.files += 1
        self.size += result.bytes_read
        self.largest = max(self.largest, result.bytes_read)
        self.seconds += result.read_seconds
        # Job-wide overlap cannot prove concurrency on one particular drive.
        if single_drive:
            self.share += result.read_share_seconds
        self.slowest = max(self.slowest, result.read_seconds)
        # Require every file in the sample to spend most of its time opening.
        # A slow transfer, a playback pause or a single stalled open is not
        # sufficient evidence to increase traffic on a share.
        self.open_limited &= result.open_seconds >= max(0.004, 0.75 * result.read_seconds)
        small_batch = self.largest <= self.sample_limit
        medium = self.largest > SMALL_CLIP_BYTES
        open_limited = small_batch and self.open_limited
        sample_files = 4 if open_limited else 8
        if self.size < 8 * 1024 * 1024 and not (self.network and self.files >= sample_files):
            return

        latency = self.seconds / self.files
        steady_opens = open_limited and self.slowest <= min(0.100, latency * 1.25)
        mib_per_second = self.size / self.seconds / (1024 * 1024)
        files_per_second = self.files / self.seconds
        overlap = self.seconds / self.share if self.share > 0 else 0.0
        self._reset_sample()
        slow_payload = medium and not steady_opens and latency >= 0.040
        if self.large_queue and (not small_batch or slow_payload):
            self.fast_windows = self.small_windows = self.open_windows = 0
            self.buffer_small = False
            if not self.seek_sensitive:
                self._record_bulk(mib_per_second, overlap)
            self.parallel = bool(self.bulk_levels)
            return
        if self.bulk_levels:
            self.parallel = False
        self.bulk_rates.clear()
        self.bulk_levels.clear()
        if self.network:
            # A share serving tiny clips can be limited by round trips alone.
            # Try two requests after two stable samples. Only try four when
            # two more samples show little added contention on that share.
            if small_batch and not self.parallel and not self.small_windows:
                self.serial_seconds = latency
            congested = small_batch and self.serial_seconds > 0 and latency > max(0.010, self.serial_seconds * 1.75)
            self.buffer_small = steady_opens and not congested
            if congested or (not steady_opens and mib_per_second < 32 and files_per_second < 25):
                self.fast_windows = self.small_windows = 0
                self.open_windows = 0
                self.parallel = False
                return
            stable = (
                small_batch and (not medium or steady_opens) and self.serial_seconds > 0
                and (latency <= 0.035 or steady_opens)
                and latency <= max(0.006, self.serial_seconds * 1.3)
            )
            self.small_windows = self.small_windows + 1 if stable else 0
            # Sustained open latency on a single share can justify more
            # requests. Stop expanding immediately if transfers take over.
            self.open_windows = self.open_windows + 1 if self.large_queue and stable and steady_opens else 0
            fast = mib_per_second >= 64 or files_per_second >= 50 or stable
            self.fast_windows = self.fast_windows + 1 if fast else 0
            if self.fast_windows >= 2:
                self.parallel = True
        else:
            self.throughputs.append(mib_per_second)
            median = float(np.median(self.throughputs))
            if self.local_hold:
                self.local_hold -= 1
            if self.parallel and median < 32:
                self.parallel = False
                self.local_hold = 8
                self.fast_windows = 0
            elif not self.parallel:
                self.fast_windows = self.fast_windows + 1 if median >= 64 and mib_per_second >= 64 else 0
                if not self.local_hold and self.fast_windows >= 3:
                    self.parallel = True


class AnalysisCoordinator(QThread):
    progress = Signal(int, int)
    rowUpdated = Signal(str)
    headReady = Signal(str, object, int, object)
    fastReady = Signal(str, object, object)
    detailReady = Signal(str, object, object)
    colorsReady = Signal(str, list, object)
    regionsReady = Signal(str, object, object)
    done = Signal(int)
    failed = Signal(str)

    def __init__(self, db_path, pause_event=None, settings=None, parent=None, *, gpu=None, progress_interval=0.0):
        super().__init__(parent)
        self.db_path = db_path
        self.pause_event = pause_event or threading.Event()
        self._stop = False
        self._shutdown_requested = False
        self._task_id = f"{time.time_ns():x}"
        self._interactive_until = 0.0
        self._progress_interval = progress_interval
        self._last_ui_tick = None
        self._ui_max_gap_ms = None
        self._ui_gaps_over_200ms = 0
        self.failures = Counter()
        self._manual_stop = False
        self.preserve_complete = False
        self.draining = False
        self.parallel_jobs = 1
        self._read_activity = ReadActivity()
        self.foreground = True
        self.shutdown_failed = False
        self._reads = AnalysisReads()
        self._settings = dict(settings or {})
        self._owns_gpu = gpu is None
        self._gpu = gpu if gpu is not None else GpuAnalysis(self._settings.get("enable_gpu_analysis", True))
        self._allow_gpu_start = False
        self._large_queue = False
        self.gpu_candidates = 0
        self.gpu_submitted = 0
        self.gpu_peaks = 0
        self.gpu_transforms = 0
        self.process_clips = 0
        self.seek_windows = 0
        self.position_probes = 0
        self._priority = deque()
        self._priority_lock = threading.Lock()
        self._lookups = {}
        self._more_rows = True
        self._preview_paths = set()
        self._pending_paths = {}
        self._network_drives = {}
        self.disk_order = None
        self._read_windows = {}
        self._active_previews = {}
        self._working_bytes = {}
        self._memory_budget = _analysis_budget()
        self._events = queue.SimpleQueue()
        self._jobs_loaded = False
        self.current_path = ""

    def prioritize(self, paths):
        requests = {normalize_path(path): os.path.abspath(path) for path in paths if path}
        with self._priority_lock:
            normalized = [
                key for key in requests
                if key not in self._active_previews and (self._more_rows or key in self._pending_paths)
            ]
            if not normalized:
                return
            if self._more_rows:
                self._lookups.update((key, requests[key]) for key in normalized if key not in self._pending_paths)
            promoted = set(normalized)
            existing = [path for path in self._priority if path not in promoted]
            self._priority = deque(normalized + existing)
            self._preview_paths.update(normalized)
            if self._jobs_loaded:
                self._events.put(None)

    def record_ui_tick(self):
        """Called by the GUI's existing 90 ms animation timer, never by a decoder."""
        now = time.monotonic()
        if self._last_ui_tick is not None:
            gap = round((now - self._last_ui_tick) * 1000)
            self._ui_max_gap_ms = max(gap, self._ui_max_gap_ms or 0)
            self._ui_gaps_over_200ms += int(gap > 200)
        self._last_ui_tick = now

    def yield_to_input(self):
        # Do not interrupt reads or delay the GUI with a worker lock. A short
        # renewable deadline also works if a delayed frame misses a timer tick.
        self._interactive_until = time.monotonic() + 0.180

    def provides_preview(self, path):
        if self._stop:
            return False
        key = normalize_path(path)
        with self._priority_lock:
            if key in self._active_previews:
                return self._active_previews[key]
            return self._jobs_loaded and key in self._pending_paths and key in self._preview_paths

    def _take_job(self, pending, reading):
        with self._priority_lock:
            while self._priority and self._priority[0] not in pending:
                # A new selection may have arrived during a page read.
                if self._priority[0] in self._lookups:
                    return None
                self._preview_paths.discard(self._priority.popleft())
            key = self._priority[0] if self._priority else next(iter(pending))
            drive = os.path.splitdrive(key)[0]
            window = self._read_windows.get(drive)
            small = 0 < (pending[key][3] or 0) <= (window.clip_limit if window else SMALL_CLIP_BYTES)
            if window and not window.can_start(drive, reading, small):
                return None
            # Include the float32 prefix, float64 mono and sign buffers.
            # Keep the reservation through feature extraction, not just I/O.
            estimate = pending[key][4] or 0
            if (window and window.bulk_levels and len(reading) >= 2
                    and (not estimate or not all(self._working_bytes.values()))):
                return None
            if self._working_bytes and estimate + sum(self._working_bytes.values()) > self._memory_budget // self.parallel_jobs:
                return None
            self._working_bytes[key] = estimate
            if self._priority:
                self._priority.popleft()
            job = pending.pop(key)[:3]
            reading[job] = (drive, small)
            priority = key in self._preview_paths
            preview = priority and self._network_drives[drive]
            self._preview_paths.discard(key)
            self._active_previews[key] = preview
            return job, preview, priority

    def _finish_job(self, path):
        with self._priority_lock:
            key = normalize_path(path)
            self._active_previews.pop(key, None)
            self._working_bytes.pop(key, None)

    def _wait_for_io(self):
        while self.pause_event.is_set() and not self._stop:
            time.sleep(0.05)
        return not self._stop

    def _analyze(self, job, preview=False, *, buffer_bytes=0, clip_pool=None):
        path = job[0]
        network = self._network_drives[os.path.splitdrive(normalize_path(path))[0]]
        bins = DETAIL_WAVEFORM_BINS if preview else 0
        result = _AnalysisResult(job)
        ticket = None

        def wait():
            nonlocal ticket
            if not self.pause_event.is_set():
                return not self._stop
            resume = ticket is not None
            if resume:
                result.read_share_seconds += self._read_activity.leave(ticket)
                ticket = None
            before = time.perf_counter()
            allowed = self._wait_for_io()
            result.pause_seconds += time.perf_counter() - before
            if allowed and resume:
                ticket = self._read_activity.enter()
            return allowed

        try:
            detect = network and preview and self._settings.get("enable_region_detection", True)
            detector = RegionDetector(RegionSettings.from_config(self._settings)) if detect else None
            overview = [] if network and preview else None
            windows = SpectralWindows(bins) if preview and self._settings.get("enable_spectral_colors", True) else None
            if not wait():
                raise concurrent.futures.CancelledError
            initial_pause = result.pause_seconds
            started = time.perf_counter()
            ticket = self._read_activity.enter()
            try:
                stream_result = self._reads.call(
                    stream_waveform_and_prefix,
                    path,
                    bins if network else LIST_WAVEFORM_BINS,
                    on_block=detector.feed if detector else None,
                    on_long_block=windows.feed if windows else None,
                    on_open=result.record_open,
                    on_layout=result.record_layout,
                    buffer_bytes=buffer_bytes,
                    mono=not network,
                    defer_short_mono=clip_pool is not None,
                    list_peaks=overview,
                    prefix_seconds=300.0,
                    cancelled=lambda: self._stop,
                    wait_for_io=wait,
                )
            finally:
                if ticket is not None:
                    result.read_share_seconds += self._read_activity.leave(ticket)
            envelope, data, sample_rate, total_frames, result.bytes_read, result.read_seconds = stream_result
            if self._stop:
                raise concurrent.futures.CancelledError
            # A buffered read already includes open and close, excluding
            # virtual decoder callbacks that no longer touch the share.
            if not buffer_bytes:
                result.read_seconds = max(0.0, time.perf_counter() - started - (result.pause_seconds - initial_pause))
            if network:
                expected = total_frames if preview else min(total_frames, sample_rate * 300)
                if result.bytes_read < expected * data.shape[1] * data.itemsize:
                    raise OSError("Incomplete network audio read")
            elif len(data) == total_frames and short_cpu_clip(data, sample_rate):
                result.short_clip = True
                if clip_pool is not None:
                    self._events.put(_ClosedClip(job))
                    result.sample_rate = sample_rate
                    result.head = data[: max(1, round(sample_rate * 0.25))].copy()
                    clip_pool.analyze(result, data, sample_rate)
                    return result
            # A resumed queue may have no preceding scan. Start from eligible
            # decoded audio and keep processing on CPU until the device is ready.
            gpu_task = self._gpu.submit(
                data, lambda: self._stop, sample_rate=sample_rate, allow_start=self._allow_gpu_start
            )
            result.gpu_submitted = gpu_task is not None
            result.gpu_candidate = result.gpu_submitted or gpu_candidate(len(data), data.shape[1], sample_rate)
            if len(data):
                result.sample_rate = sample_rate
                result.head = data[: max(1, round(sample_rate * 0.25))].copy()
                # Only a complete clip can supply a signed mono list waveform.
                # Long remote files may have just the feature prefix in memory.
                if not network:
                    result.waveform_data = json.dumps(envelope[0])
                elif overview:
                    result.waveform_data = json.dumps(overview)
                elif len(data) == total_frames:
                    result.waveform_data = json.dumps(waveform_envelope(data, LIST_WAVEFORM_BINS))
                # The source is closed. Keep a slot reserved for large prefixes
                # until their working arrays are released.
                self._events.put((job, result.waveform_data, data.nbytes, preview))
                if (
                    not preview
                    and len(data) == total_frames
                    and total_frames <= sample_rate * 30
                    and data.nbytes <= 32 * 1024 * 1024
                ):
                    if not network and self._include_detail:
                        result.detail = packed_waveform_envelope(data, DETAIL_WAVEFORM_BINS)
                    else:
                        result.fast = packed_waveform_envelope(data, MAIN_FAST_WAVEFORM_BINS)
            if preview and len(data):
                result.detail = envelope
                if windows:
                    result.colors = _compute_spectral_colors(
                        windows.mono(data), sample_rate, len(envelope[0]) if envelope else DETAIL_WAVEFORM_BINS,
                        cancelled=lambda: self._stop,
                    )
                    del windows
                if detector and not self._stop:
                    result.regions = detector.regions()

            def verified_peak():
                value = self._gpu.result(gpu_task, data)
                result.gpu_peak = value is not None
                return value

            def transforms():
                value = self._gpu.transforms(gpu_task, data, sample_rate)
                result.gpu_transforms = value is not None
                return value

            result.features = compute_features_v2(
                data, sample_rate, cancelled=lambda: self._stop,
                channel_mask=result.channel_mask,
                peak_result=verified_peak if gpu_task else None,
                transform_result=transforms if gpu_task else None,
            )
        except concurrent.futures.CancelledError:
            result.error = "__cancelled__"
        except Exception as error:
            result.error = _media_error(error)
        return result

    def run(self):
        completed = 0
        try:
            db = AudioDatabase(self.db_path, worker=True)
            with closing(db.conn):
                completed = self._run_jobs(db)
                if not self._stop and not db.has_pending_analysis():
                    # LibraryWork restarts only if there is more work. A
                    # cancelled run leaves untouched versions for next startup.
                    with db.conn:
                        db.queue_outdated_analysis(8192)
        except concurrent.futures.CancelledError:
            # Shutdown won the race with a drive probe before any new claims.
            self._stop = True
        except Exception as error:
            self._stop = True
            self.shutdown_failed = self._shutdown_requested
            logging.getLogger("soundexplorer.analysis").error(
                "Background analysis failed (%s) library=%s task=%s", error_code(error), library_id(self.db_path), self._task_id
            )
            self.failed.emit(f"{error_code(error)}. {recovery_advice(error)}")
        finally:
            if self._owns_gpu:
                self._gpu.close()
            with self._priority_lock:
                self._jobs_loaded = False
                self._pending_paths = {}
                self._active_previews.clear()
                self._working_bytes.clear()
        self.done.emit(completed)

    def _wait_for_results(self, reading, computing, waiting_waveforms, completed, timeout=0.08):
        """A decode event can free a reader before the corresponding future completes."""
        ready = []
        try:
            event = self._events.get(timeout=timeout)
            while True:
                if event is None:  # New selection or cancellation.
                    return ready
                if isinstance(event, concurrent.futures.Future):
                    ready.append(event)
                elif isinstance(event, _ClosedClip):
                    reading.pop(event.job)
                    computing.add(event.job)
                else:
                    job, peaks, size, preview = event
                    # Let the first priority preview reach the UI before
                    # starting other CPU-intensive color/region passes.
                    bounded = size <= _OVERLAP_BYTES
                    # A large prefix no longer holds the source open. Overlap
                    # the next read only within the base worker count and the
                    # existing per-job reservation, which survives until finish.
                    if bounded:
                        overlap = preview or size >= 64 * 1024
                    else:
                        overlap = not preview and self._working_bytes.get(normalize_path(job[0]), 0) >= size
                    if overlap and (completed or not preview):
                        reading.pop(job)
                        if bounded and not preview and size > SMALL_CLIP_BYTES:
                            computing.add(job)
                    if peaks:
                        waiting_waveforms[job] = (time.perf_counter() + 0.08, peaks)
                event = self._events.get_nowait()
        except queue.Empty:
            return ready

    def _register_drive(self, drive, path):
        # Probe each drive once per run, outside the lock used by the UI.
        if drive not in self._network_drives:
            network = self._network_drives[drive] = self._reads.call(is_network_path, path)
            window = self._read_windows[drive] = _ReadWindow(network, large_queue=self._large_queue)
            if self._large_queue and not network:
                window.seek_sensitive = bool(self.disk_order and self.disk_order.drive == drive) or self._reads.call(
                    incurs_seek_penalty, drive
                )

    def _stage_rows(self, rows):
        staged = {}
        for row in rows:
            if self._stop:
                return
            job = tuple(row)[1:]
            key = normalize_path(job[0])
            drive = os.path.splitdrive(key)[0]
            self._register_drive(drive, job[0])
            staged[key] = job
        with self._priority_lock:
            self._pending_paths.update(staged)

    def _load_page(self, db, after_id, last_id):
        sweep = (
            after_id is not None and self.disk_order is not None and self.disk_order.needs_sweep
            and not self._lookups and not self.pause_event.is_set()
        )
        limit = SEEK_WINDOW if sweep else _ANALYSIS_PAGE
        rows = db.analysis_page(after_id, last_id, limit)
        if after_id is None and rows and self._large_queue:
            path = rows[0]["path"]
            drive = os.path.splitdrive(normalize_path(path))[0]
            self._register_drive(drive, path)
            if self._network_drives[drive]:
                self.disk_order = None
            elif self.disk_order is None or self.disk_order.drive != drive:
                self.disk_order = DiskOrder(drive) if self._read_windows[drive].seek_sensitive else None
            if self.disk_order:
                # No extent queries before the first result or priority lookup.
                limit = FIRST_READS
                rows = rows[:limit]
        # Advance by the original ID order, regardless of the final read order.
        ordered = rows
        if sweep:
            drive = self.disk_order.drive
            if all(os.path.splitdrive(row["path"])[0].lower() == drive for row in rows):
                probes = self.disk_order.probes
                ordered = self._reads.call(
                    self.disk_order.arrange,
                    rows, lambda row: row["path"],
                    lambda: self._stop or self.pause_event.is_set() or bool(self._lookups),
                )
                self.position_probes += self.disk_order.probes - probes
                if self._lookups or self.pause_event.is_set():
                    limit = _ANALYSIS_PAGE
                    ordered = rows = rows[:limit]
                elif ordered is not rows:
                    self.seek_windows += 1
            else:
                self.disk_order = None
                limit = _ANALYSIS_PAGE
                ordered = rows = rows[:limit]
        after_id = rows[-1]["id"] if rows else last_id
        self._stage_rows(ordered)
        with self._priority_lock:
            self._more_rows = len(rows) == limit and after_id < last_id
            if not self._more_rows:
                self._lookups.clear()
        return after_id

    def _resolve_priorities(self, db, after_id, last_id):
        with self._priority_lock:
            paths = {key: path for key, path in self._lookups.items() if key not in self._pending_paths}
            self._lookups.clear()
        if paths:
            rows = db.analysis_priorities(paths, after_id, last_id)
            self._stage_rows(rows)

    def _claim_batch(self, db, batch, reading, pending, in_flight, reserve):
        claims = [job for job in batch if job not in in_flight]
        if not claims:
            return 0
        if reserve and len(batch) == 1:
            first = claims[0]
            drive, small = reading[first]
            # Reserve neighbouring rows in the same transaction, without
            # starting their reads. They remain available for promotion.
            if small and not self._network_drives[drive] and not batch[first][1]:
                for key, row in pending.items():
                    if os.path.splitdrive(key)[0] != drive or not 0 < (row[3] or 0) <= SMALL_CLIP_BYTES:
                        break
                    if row[:3] in in_flight:
                        break
                    claims.append(row[:3])
                    if len(claims) == 8:
                        break
        in_flight.update(db.claim_analysis(claims))
        # An unsuccessful reservation is still pending locally. Recheck
        # ownership when that row reaches the front of the queue.
        return sum(job not in in_flight for job in batch)

    def _count_committed(self, result):
        if result.error:
            self.failures[result.error] += 1
        self.gpu_candidates += int(result.gpu_candidate)
        self.gpu_submitted += int(result.gpu_submitted)
        self.gpu_peaks += int(result.gpu_peak)
        self.gpu_transforms += int(result.gpu_transforms)
        self.process_clips += int(result.process_clip)

    def _finish_claims(self, db, in_flight, finished, futures):
        """The pool has joined. Save complete shutdown results before returning partial work."""
        try:
            if not (self._shutdown_requested or self.preserve_complete):
                return 0
            # Results can still be in the 20 ms batch or queued behind the
            # stop event. Never turn an interrupted read into a failed file.
            for future in futures:
                if not future.cancelled() and future.exception() is None:
                    finished.append(future.result())
            saved = [item for item in finished if item.features is not None and not item.error]
            if not saved:
                return 0
            commits = db.update_analysis_batch((item.job, item.features, "", item.waveform_data) for item in saved)
            in_flight.difference_update(item.job for item in saved)
            for item, committed in zip(saved, commits, strict=True):
                if committed:
                    self._count_committed(item)
            return sum(commits)
        finally:
            if in_flight:
                db.restore_running_analysis(in_flight)

    def _run_jobs(self, db):
        started = time.perf_counter()
        total, last_id = db.analysis_queue_bounds()
        if not total or self._stop:
            return 0
        logging.getLogger("soundexplorer.analysis").info(
            "Analysis started library=%s task=%s total=%d", library_id(self.db_path), self._task_id, total
        )
        next_log = started + _PROGRESS_LOG_SECONDS
        self._large_queue = total > 250
        pending = OrderedDict()
        with self._priority_lock:
            self._pending_paths = pending
        after_id = self._load_page(db, None, last_id)
        if self._stop:
            return 0
        if not self._more_rows:
            total = len(pending)
        with self._priority_lock:
            self._jobs_loaded = True
        self._allow_gpu_start = total >= _GPU_WARMUP_FILES
        self._include_detail = total <= 250
        completed = 0
        constrained_mode = total > 250 or any(self._network_drives.values())
        if not constrained_mode:
            self._read_windows.clear()
        cpus = os.process_cpu_count() or 1
        base_workers = 4 if cpus >= (8 if constrained_mode else 16) else 2
        max_workers = max(base_workers, min(8, cpus // 4, total))
        pool_size = 8 if self._large_queue and cpus >= 16 else max_workers
        memory_check = 0.0
        memory_available = False
        allow_processes = os.name == "nt" and cpus >= 8 and total >= _PROCESS_QUEUE
        recent_clips = deque(maxlen=64)
        clip_pool = None
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="sound-analysis")
        futures = set()
        in_flight = set()
        reading = {}
        computing = set()
        waiting_waveforms = {}
        rates = _AnalysisRates()
        early_waveforms = set()
        finished = []
        flush_at = 0.0
        preview_completed = 0
        buffered_jobs = 0
        peak_workers = peak_readers = 0
        concurrency_changes = Counter()
        next_progress = 0.0

        try:
            # Overlap the one-time SciPy import with the first read and
            # spectral pass only when a large prefix is already queued.
            if any((row[3] if row[3] is not None else row[4] or 0) > MAX_TRANSFORM_SAMPLES * 4
                   for row in pending.values()):
                executor.submit(import_module, "scipy.signal")
            while (futures or pending or self._more_rows or finished) and not self._stop:
                if self.draining and not futures and not finished:
                    break
                if not self.draining and not pending and self._more_rows:
                    after_id = self._load_page(db, after_id, last_id)
                    if not self._more_rows:
                        # Other indexers can finish unseen rows between pages.
                        total = completed + len(pending) + len(in_flight)
                if self._lookups and not self._stop and not self.draining:
                    self._resolve_priorities(db, after_id, last_id)
                # Extra CPU slots require closed, bounded buffers. Each
                # source also enforces its own measured reader limit.
                limit = base_workers
                read_limit = base_workers
                if self._large_queue and reading:
                    drive, _ = next(iter(reading.values()))
                    read_limit = min(pool_size, self._read_windows[drive].limit)
                # Sample the actual decodes before paying Windows spawn cost.
                # Keep the first results, priority work and GPU jobs in-process.
                use_processes = self.parallel_jobs == 1 and allow_processes and (
                    clip_pool is not None or sum(recent_clips) >= 32
                )
                now = time.monotonic()
                if (now < self._interactive_until or self.pause_event.is_set()
                        or (self._last_ui_tick is not None and now - self._last_ui_tick > 0.150)):
                    # Keep one job moving per library while the user scrolls or
                    # types. Let outstanding work drain and defer pool startup.
                    limit = 1
                elif completed and (use_processes or read_limit > base_workers or (computing and max_workers > base_workers)):
                    if now >= memory_check:
                        memory_available = _analysis_memory_available()
                        memory_check = now + 1.0
                    if memory_available:
                        limit = max(read_limit, min(max_workers, base_workers + len(computing)))
                        if use_processes and clip_pool is None and total - completed >= _PROCESS_QUEUE // 2:
                            try:
                                clip_pool = _ClipPool(min(4, cpus // 4))
                            except Exception as error:
                                allow_processes = False
                                logging.getLogger("soundexplorer.analysis").warning(
                                    "Short clip pool unavailable (%s)", error_code(error)
                                )
                # A single library keeps the normal adaptive window. When disks
                # overlap in time, reserve CPU for playback and the selected tab.
                if self.parallel_jobs > 1:
                    share = max(1, (cpus // 2) // self.parallel_jobs)
                    limit = min(limit, max(2, share) if self.foreground else min(2, share))
                batch = {}
                while pending and not self._stop and not self.draining and len(futures) + len(batch) < limit:
                    candidate = self._take_job(pending, reading)
                    if candidate is None:
                        break
                    job, preview, priority = candidate
                    batch[job] = preview, priority
                if batch and not self._stop:
                    # Claim before starting I/O. Another indexer may have already
                    # finished a file, or a scan may have replaced its version.
                    offload = use_processes and clip_pool is not None and memory_available and not clip_pool.failed
                    total -= self._claim_batch(db, batch, reading, pending, in_flight, offload)
                    for job, (preview, priority) in batch.items():
                        if job not in in_flight:
                            reading.pop(job)
                            self._finish_job(job[0])
                        elif not self._stop:
                            drive, small = reading[job]
                            window = self._read_windows.get(drive)
                            buffer_bytes = window.buffer_size(job, small) if window else 0
                            if buffer_bytes:
                                buffered_jobs += 1
                                future = executor.submit(self._analyze, job, preview, buffer_bytes=buffer_bytes)
                            elif offload and not priority and small and not self._network_drives[drive]:
                                future = executor.submit(self._analyze, job, preview, clip_pool=clip_pool)
                            else:
                                future = executor.submit(self._analyze, job, preview)
                            futures.add(future)
                            future.add_done_callback(self._events.put)
                    peak_workers = max(peak_workers, len(futures))
                    peak_readers = max(peak_readers, len(reading))
                timeout = max(0, flush_at - time.perf_counter()) if finished else 0.08
                ready = self._wait_for_results(
                    reading, computing, waiting_waveforms, completed, timeout
                ) if futures else ()
                for future in ready:
                    if self._stop:
                        break
                    futures.remove(future)
                    result = future.result()
                    reading.pop(result.job, None)
                    computing.discard(result.job)
                    waiting_waveforms.pop(result.job, None)
                    path = result.job[0]
                    self.current_path = path
                    self._finish_job(path)
                    rates.add(result)
                    if result.error == "__cancelled__":
                        continue
                    # Coalesce ordinary results in memory only. Never wait
                    # for a read or a Qt signal with a SQLite writer lock.
                    if not finished:
                        flush_at = time.perf_counter() + 0.020
                    finished.append(result)
                    if not self._large_queue or not completed or result.detail is not None or result.error:
                        flush_at = 0.0
                if self._stop:
                    break
                publishing = []
                if finished and (self.draining or len(finished) >= 8 or (not futures and not pending)
                                 or time.perf_counter() >= flush_at):
                    finished, publishing = [], finished
                commits = db.update_analysis_batch(
                    (item.job, item.features, item.error, None if item.job in early_waveforms else item.waveform_data)
                    for item in publishing
                ) if publishing else ()
                in_flight.difference_update(item.job for item in publishing)
                for result, updated in zip(publishing, commits, strict=True):
                    path = result.job[0]
                    early_waveforms.discard(result.job)
                    if not updated:
                        total -= 1
                        continue
                    completed += 1
                    self._count_committed(result)
                    if allow_processes and clip_pool is None:
                        recent_clips.append(result.short_clip)
                    if self._stop:
                        continue
                    self.rowUpdated.emit(path)
                    # Coalesce before crossing threads. Row notifications still
                    # cover every commit, including early waveform updates.
                    now = time.monotonic()
                    if now >= next_progress or completed == total:
                        self.progress.emit(completed, total)
                        next_progress = now + self._progress_interval
                    self._allow_gpu_start = True
                    if constrained_mode:
                        drive = os.path.splitdrive(normalize_path(path))[0]
                        window = self._read_windows[drive]
                        if self.disk_order and self.disk_order.drive == drive and not result.error:
                            self.disk_order.record_read(result.read_seconds)
                        previous = window.limit
                        window.record(result, single_drive=len(self._read_windows) == 1)
                        if window.limit != previous:
                            concurrency_changes[f"{previous}->{window.limit}"] += 1
                    if result.error:
                        continue
                    # The committed job already ends in SourceIdentity field
                    # order. Keep this hot Qt payload as the original tuple.
                    source = result.job[1:]
                    if result.head is not None:
                        self.headReady.emit(path, result.head, result.sample_rate, source)
                    if result.fast is not None:
                        self.fastReady.emit(path, result.fast, source)
                    if result.detail is not None:
                        self.detailReady.emit(path, result.detail, source)
                        preview_completed += 1
                    if result.colors is not None:
                        self.colorsReady.emit(path, result.colors, source)
                    if result.regions is not None:
                        self.regionsReady.emit(path, result.regions, source)
                # For short clips the final write already includes the waveform.
                # Publish it separately only while expensive feature work is still running.
                now = time.perf_counter()
                if now >= next_log:
                    speeds = rates.metrics(now - started, completed - self.failures.total())
                    logging.getLogger("soundexplorer.analysis").info(
                        "Analysis progress library=%s task=%s total=%d completed=%d failed=%d readers=%d "
                        "gpu_peaks=%d gpu_transforms=%d %s",
                        library_id(self.db_path), self._task_id, total, completed, self.failures.total(),
                        len(reading), self.gpu_peaks, self.gpu_transforms,
                        " ".join(f"{key}={value}" for key, value in speeds.items()),
                    )
                    next_log = now + _PROGRESS_LOG_SECONDS
                for job, (deadline, peaks) in tuple(waiting_waveforms.items()):
                    if self._stop or now < deadline:
                        break
                    waiting_waveforms.pop(job)
                    if db.publish_waveform(*job, peaks):
                        early_waveforms.add(job)
                        self.rowUpdated.emit(job[0])
        except Exception:
            self._stop = True
            raise
        finally:
            # Only this coordinator thread waits. Its finished signal must mean
            # the last reader has really released the file.
            executor.shutdown(wait=True, cancel_futures=True)
            try:
                # Include reads which finished during cancellation/shutdown.
                # Futures already accounted for were removed in the main loop.
                for future in futures:
                    if not future.cancelled() and future.exception() is None:
                        rates.add(future.result())
                completed += self._finish_claims(db, in_flight, finished, futures)
            finally:
                if clip_pool is not None:
                    clip_pool.close()
        status = ("completed" if not self._stop else "stopped" if self._manual_stop else
                  "shutdown" if self._shutdown_requested else "preempted" if self.preserve_complete else "cancelled")
        if self.draining and not self._stop and completed < total:
            status = "yielded"
        device = getattr(self._gpu, "device_name", None)
        logging.getLogger("soundexplorer.analysis").log(
            logging.WARNING if self.failures else logging.INFO, "Analysis metrics %s",
            json.dumps(
                dict(
                    network=any(self._network_drives.values()),
                    constrained=constrained_mode,
                    total=total,
                    completed=completed,
                    succeeded=completed - self.failures.total(),
                    failed=self.failures.total(),
                    reasons=dict(self.failures),
                    library=library_id(self.db_path),
                    task=self._task_id,
                    status=status,
                    gpu_device=device if isinstance(device, str) else None,
                    concurrency_changes=dict(concurrency_changes),
                    preview_jobs=preview_completed,
                    gpu_candidates=self.gpu_candidates,
                    gpu_submitted=self.gpu_submitted,
                    gpu_peaks=self.gpu_peaks,
                    gpu_transforms=self.gpu_transforms,
                    process_clips=self.process_clips,
                    positions_reused=self.disk_order.reused if self.disk_order else 0,
                    seek_windows=self.seek_windows,
                    position_probes=self.position_probes,
                    buffered_jobs=buffered_jobs,
                    **rates.metrics(time.perf_counter() - started, completed - self.failures.total()),
                    ui_tick_max_ms=self._ui_max_gap_ms,
                    ui_ticks_over_200ms=self._ui_gaps_over_200ms,
                    peak_readers=peak_readers,
                    peak_active_readers=self._read_activity.peak,
                    peak_workers=peak_workers,
                ),
                sort_keys=True,
            ),
        )
        return completed

    def stop_by_user(self):
        self._manual_stop = True
        self.cancel()

    def cancel(self, *, shutdown=False):
        if shutdown:
            self._shutdown_requested = True
        self._stop = True
        self._events.put(None)
        if shutdown:
            self._reads.stop()
