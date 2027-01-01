"""Load preview inputs off the GUI thread. Only the newest intent may start playback."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Event

import soundfile as sf
from mutagen import File as MutagenFile
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Signal

from soundexplorer_core.analysis import WAVEFORM_CACHE_VERSION
from soundexplorer_core.cache import analysis_cache_identity, indexed_cache_key
from soundexplorer_core.events import DetectedRegions
from soundexplorer_core.metadata import WaveInfo
from soundexplorer_core.safety import recovery_advice
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.storage import MIN_FULL_SCAN_VERSION, LibraryQueries, is_network_path

from .layer_automation import warm_filters
from .layer_mix import MixHeads
from .search import connect
from .take_index import cached_preview


@dataclass
class Preview:
    path: str
    info: object
    size: int
    row: object
    analysis: dict
    peaks: list
    migrate: bool = False
    source: SourceIdentity | None = None
    stale_index: bool = False
    database: str | None = None


class _PreviewReady(QEvent):
    TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, generation, preview):
        super().__init__(self.TYPE)
        self.generation = generation
        self.preview = preview


@lru_cache(maxsize=12)
def _cover_bytes(path, stamp):
    if path.stat().st_size <= 12 * 1024 * 1024:
        return path.read_bytes()
    return None


@lru_cache(maxsize=128)
def _folder_cover(directory, stamp):
    for stem in ("cover", "folder", "front", "artwork", directory.name):
        for ext in (".jpg", ".png", ".jpeg", ".webp"):
            path = directory / (stem + ext)
            if path.is_file():
                return path
    return None


def read_artwork(path):
    try:
        file = MutagenFile(path)
    except Exception:
        file = None
    if file and file.tags and hasattr(file.tags, "getall"):
        images = file.tags.getall("APIC")
        if images:
            return images[0].data
    if file and getattr(file, "pictures", None):
        return file.pictures[0].data
    return _directory_artwork(path)


def _directory_artwork(path):
    for directory in Path(path).parents[:3]:
        if directory == directory.parent:
            break
        try:
            cover = _folder_cover(directory, directory.stat().st_mtime_ns)
            if cover:
                return _cover_bytes(cover, cover.stat().st_mtime_ns)
        except OSError:
            continue
    return None


def _indexed_wave_info(path, row, stat):
    if (not row or row["is_missing"] or row["fmt"] != "WAV"
            or (row["metadata_version"] or 0) < MIN_FULL_SCAN_VERSION
            or not SourceIdentity.matches_row(row, stat.st_size, stat.st_mtime_ns)
            or not (row["duration"] and row["rate"] and row["channels"] and row["bits"])
            or not is_network_path(path)):
        return None
    return WaveInfo(round(row["duration"] * row["rate"]), row["rate"], row["channels"], row["bits"])


class PreviewController(QObject):
    ready = Signal(int, object)
    artwork = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, parent, analysis_cache, waveform_cache):
        super().__init__(parent)
        self._analysis = analysis_cache
        self._waveform = waveform_cache
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="preview")
        self.mixes = MixHeads(self._pool)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._dispatch)
        self._args = None
        self._future = None
        self._last = 0.0
        self._dsp_requested = False
        self._cancel = Event()
        self.generation = 0
        self.pending = False
        self.autoplay = False
        self.closed = False

    def invalidate(self):
        self.generation += 1
        self._cancel.set()
        self.pending = False
        self._timer.stop()
        self._args = None
        if self._future is not None:
            self._future.cancel()
            self._future = None

    def request(self, path, database, signature, memory, autoplay, delay, *, immediate=False, take_cache=None):
        if self.closed:
            return
        self.invalidate()
        self._cancel = Event()
        self.autoplay = autoplay
        self.pending = True
        self._args = (self.generation, self._cancel, path, database, signature, dict(memory), delay)
        if take_cache:
            self._args += (take_cache,)
        remaining = 0.035 - (time.monotonic() - self._last)
        if delay and not immediate and remaining > 0:
            self._timer.start(max(1, int(remaining * 1000)))
        else:
            self._dispatch()

    def _dispatch(self):
        if self.closed or self._args is None:
            return
        self._last = time.monotonic()
        args, self._args = self._args, None
        self._future = self._pool.submit(self._prepare, *args)

    def _post_ready(self, generation, preview):
        # Dispatch ahead of queued scan updates. Playback and all widget
        # changes remain on the GUI thread, with a fresh intent check there.
        QCoreApplication.postEvent(self, _PreviewReady(generation, preview), Qt.HighEventPriority.value)

    def customEvent(self, event):
        if event.type() != _PreviewReady.TYPE:
            return super().customEvent(event)
        if not self.closed and event.generation == self.generation:
            self.ready.emit(event.generation, event.preview)
            self.warm_dsp()

    def warm_dsp(self):
        if not self.closed and not self._dsp_requested:
            self._dsp_requested = True
            self._pool.submit(warm_filters)

    def _prepare(self, generation, cancel, path, database, signature, analysis, delay, take_cache=None):
        if cancel.is_set():
            return
        try:
            key, stat = analysis_cache_identity(path, WAVEFORM_CACHE_VERSION, signature)
            if cancel.is_set():
                return
            with closing(connect(database, cancel)) as db:
                row = LibraryQueries(db).get_by_path(path)
            cached = _indexed_wave_info(path, row, stat)
            info = cached or sf.info(path)
            if cancel.is_set():
                return
            source = SourceIdentity.from_stat(stat)
            size = source.size
            stale = bool(row and source.stale_index(SourceIdentity.from_row(row)))
            if analysis.get("_source") != source:
                analysis = {}
            if not analysis:
                analysis = dict(self._analysis.get(key) or {})
            if take_cache and "takes" not in analysis and not cancel.is_set():
                cache, settings = take_cache
                found = cached_preview(cache, path, source, settings)
                if found and found[0] == info.samplerate:
                    analysis["takes"] = found[1]
                    analysis["regions"] = DetectedRegions(found[1], info.frames)
            # Old long-file colors stretched a five-minute prefix over the timeline.
            if info.frames > 300 * info.samplerate and not analysis.get("full_length_colors"):
                analysis.pop("colors", None)
            migrate = analysis.get("waveform") is not None and not self._waveform.contains(key, "detail")
            if analysis.get("waveform") is None:
                detail = self._waveform.get(key, "detail")
                if detail is not None:
                    analysis["waveform"] = detail
                    analysis.pop("fast_waveform", None)
                elif analysis.get("fast_waveform") is None:
                    fast = self._waveform.get(key, "fast")
                    if fast is None:
                        # Mapped drives and junctions can have a different
                        # canonical name. Always use the live size and stamp.
                        indexed = indexed_cache_key(path, *source, WAVEFORM_CACHE_VERSION, signature)
                        if indexed != key:
                            fast = self._waveform.get(indexed, "fast")
                    if fast is not None:
                        analysis["fast_waveform"] = fast
            if cancel.is_set():
                return
            try:
                peaks = json.loads(row["waveform_data"] or "[]") if row and not stale else []
            except (TypeError, ValueError):
                peaks = []
            if cancel.is_set():
                return
            self._post_ready(generation, Preview(path, info, size, row, analysis, peaks, migrate, source, stale, database))
        except Exception as error:
            if not cancel.is_set():
                self.failed.emit(generation, "Cannot preview audio. " + recovery_advice(error))
            return
        if cancel.wait(delay / 1000):
            return
        try:
            art = _directory_artwork(path) if cached and not row["artwork"] else read_artwork(path)
        except Exception:
            art = None
        if not cancel.is_set():
            self.artwork.emit(generation, art)

    def close(self, shutdown=None):
        self.closed = True
        self.mixes.prepare([])
        self.invalidate()
        if shutdown is None:
            self._pool.shutdown(wait=True, cancel_futures=True)
        else:
            shutdown.stop_pool(self._pool)
