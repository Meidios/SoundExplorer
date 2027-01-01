"""Serialize cache writes and reuse committed source identities from analysis."""

import logging
import os
import threading
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from soundexplorer_core.analysis import WAVEFORM_CACHE_VERSION
from soundexplorer_core.cache import (
    AnalysisCache,
    WaveformCache,
    analysis_cache_identity,
    indexed_cache_key,
)
from soundexplorer_core.safety import error_code
from soundexplorer_core.source_identity import SourceIdentity


class AudioCache:
    """LRU cache for loaded audio float32 arrays."""

    def __init__(self, max_items=30, max_bytes=500 * 1024 * 1024):
        self._cache = OrderedDict()
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._total = 0

    def get(self, path, *, source=None):
        key = os.path.normpath(path)
        if key in self._cache:
            data, sr, version = self._cache[key]
            if source != version:
                self.discard(key)
                return None
            self._cache.move_to_end(key)
            return data, sr
        return None

    def discard(self, path):
        key = os.path.normpath(path)
        if key in self._cache:
            self._total -= self._cache.pop(key)[0].nbytes

    def put(self, path, data, sr, *, source=None):
        key = os.path.normpath(path)
        nb = data.nbytes
        self.discard(key)
        if nb > self._max_bytes or self._max_items <= 0:
            return
        while (self._total + nb > self._max_bytes or len(self._cache) >= self._max_items) and self._cache:
            _, (od, _, _) = self._cache.popitem(last=False)
            self._total -= od.nbytes
        self._cache[key] = (data, sr, source)
        self._total += nb

    def clear(self):
        self._cache.clear()
        self._total = 0


class PreviewMemory(OrderedDict):
    """GUI-owned analysis entries. Never merge two versions of a path."""

    def __init__(self, max_items=128):
        super().__init__()
        self.max_items = max_items

    def _store(self, path, entry):
        self[path] = entry
        self.move_to_end(path)
        while len(self) > self.max_items:
            self.popitem(last=False)
        return entry

    def install(self, path, source, prepared):
        # Newer work on the same contents can arrive while the preview loads.
        current = self.get(path)
        if current is not None and current.get("_source") == source:
            prepared.update(current)
        prepared["_source"] = source
        return self._store(path, prepared)

    def for_result(self, path, source, loaded_path, loaded_source):
        if path == loaded_path and source != loaded_source:
            return None
        entry = self.get(path)
        if entry is None or entry.get("_source") != source:
            entry = {"_source": source}
        return self._store(path, entry)


class WaveformStore:
    def __init__(self, root):
        self.take_cache = root / "takes.sqlite3"
        self.analysis = AnalysisCache(root / "analysis", max_items=2000, max_bytes=256 * 1024 * 1024)
        self.waveforms = WaveformCache(root / "waveforms", max_items=4000, max_bytes=256 * 1024 * 1024)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waveform-cache")
        self._lock = threading.Lock()
        self._pending = OrderedDict()
        self._write_failures = Counter()
        self._pending_bytes = 0
        self._draining = False
        self.closed = False

    def uncached_source(self, signature):
        """Return the existing cache probe's identity for a local prefetch miss."""
        def probe(path):
            try:
                key, stat = analysis_cache_identity(path, WAVEFORM_CACHE_VERSION, signature)
                if self.waveforms.contains(key, "detail") or self.waveforms.contains(key, "fast"):
                    return None
                source = SourceIdentity.from_stat(stat)
                indexed = indexed_cache_key(path, *source, WAVEFORM_CACHE_VERSION, signature)
                if indexed != key and self.waveforms.contains(indexed, "fast"):
                    return None
                return source
            except OSError:
                return None

        return probe

    def cached(self, signature):
        probe = self.uncached_source(signature)
        return lambda path: probe(path) is None

    def _write_failed(self, kind, stage, error):
        # Both write paths run on the same one-thread executor.
        if "cache_replace" in getattr(error, "__notes__", ()):
            stage = "replace"
        key = kind, stage, error_code(error)
        self._write_failures[key] += 1
        count = self._write_failures[key]
        if count & (count - 1) == 0:
            logging.getLogger("soundexplorer.cache").warning(
                "Cache write failed kind=%s stage=%s reason=%s count=%d", *key, count
            )

    def _write(self, path, signature, put, *args, source=None):
        stage = "source"
        try:
            key, stat = analysis_cache_identity(path, WAVEFORM_CACHE_VERSION, signature)
            if source is not None and source != SourceIdentity.from_stat(stat):
                return
            stage = "write"
            put(key, *args)
        except Exception as error:
            self._write_failed(args[0] if len(args) > 1 else "analysis", stage, error)

    def save_waveform(self, path, signature, quality, envelope, *, source=None):
        if self.closed:
            return
        if quality != "fast" or source is None or None in source or not isinstance(envelope, np.ndarray):
            self._pool.submit(self._write, path, signature, self.waveforms.put, quality, envelope, source=source)
            return
        key = indexed_cache_key(path, *source, WAVEFORM_CACHE_VERSION, signature)
        # An offline or slow cache drive must not retain a whole library's
        # envelopes in an unbounded executor queue. Keep the newest entries.
        with self._lock:
            if self.closed:
                return
            previous = self._pending.pop(key, None)
            if previous is not None:
                self._pending_bytes -= previous.nbytes
            self._pending[key] = envelope
            self._pending_bytes += envelope.nbytes
            while len(self._pending) > self.waveforms.max_items or self._pending_bytes > self.waveforms.max_bytes:
                self._pending_bytes -= self._pending.popitem(last=False)[1].nbytes
            if not self._draining:
                self._draining = True
                self._pool.submit(self._drain_fast)

    def _drain_fast(self):
        # Yield to detail and region saves between batches.
        for _ in range(32):
            with self._lock:
                if not self._pending:
                    self._draining = False
                    return
                key, envelope = self._pending.popitem(last=False)
                self._pending_bytes -= envelope.nbytes
            try:
                self.waveforms.put(key, "fast", envelope)
            except Exception as error:
                self._write_failed("fast", "write", error)
        with self._lock:
            if self._pending and not self.closed:
                self._pool.submit(self._drain_fast)
            else:
                self._draining = False

    def save_analysis(self, path, signature, analysis):
        if self.closed:
            return
        values = {k: v for k, v in analysis.items() if k not in ("waveform", "fast_waveform", "_source")}
        self._pool.submit(self._write, path, signature, self.analysis.put, values, source=analysis.get("_source"))

    def prune(self):
        if not self.closed:
            self._pool.submit(self.waveforms.prune_disk)

    def close(self, shutdown=None):
        with self._lock:
            self.closed = True
            self._pending.clear()
            self._pending_bytes = 0
        if shutdown is None:
            self._pool.shutdown(wait=True, cancel_futures=True)
        else:
            shutdown.stop_pool(self._pool)
