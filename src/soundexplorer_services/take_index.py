"""On-demand Take search. Do not hold a library read transaction while opening audio."""
import json
import os
import sqlite3
import time
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing, contextmanager
from dataclasses import astuple
from threading import Lock

import soundfile as sf

from soundexplorer_core.events import AUTO_REGION_VERSION, Take, detect_takes
from soundexplorer_core.source_identity import SourceIdentity, result_path_key, same_file_version

from .analysis_io import AnalysisReads
from .search_results import PAGE_SIZE, CompactRows, SearchResult, SingleLibrarySources

# Keep facet counts, incremental refreshes and overlapping searches from saturating the media drive.
_media = Lock()
EVENT_SCHEMA = """CREATE TABLE IF NOT EXISTS events (
    path TEXT PRIMARY KEY, size INTEGER, stamp INTEGER, settings TEXT, rate INTEGER, data TEXT
) WITHOUT ROWID"""
_GET = "SELECT rate,data FROM events WHERE path=? AND size=? AND stamp=? AND settings=?"


def signature(settings):
    version = AUTO_REGION_VERSION if settings.mode == "auto" else 1
    return json.dumps((version, *astuple(settings)))


def _read(db, key):
    row = db.execute(_GET, key).fetchone()
    if row:
        try:
            rate, data = row
            events = [Take(*fields) for fields in json.loads(data)]
            if isinstance(rate, int) and rate > 0 and all(all(type(n) is int for n in e)
                                and 0 <= e.start <= min(e.onset, e.peak, e.rms_peak)
                                <= max(e.onset, e.peak, e.rms_peak) < e.end for e in events):
                return rate, events
        except (ValueError, TypeError, RecursionError):
            pass
    return None


def cached_preview(cache, path, source, settings):
    try:
        with closing(sqlite3.connect(cache.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
            return _read(db, (result_path_key(path), *source, signature(settings)))
    except (sqlite3.Error, OSError, ValueError):
        return None


@contextmanager
def _cache(path):
    db = None
    try:
        if path:
            try:
                db = sqlite3.connect(path, timeout=.2)
                db.execute(EVENT_SCHEMA)
            except sqlite3.Error:
                if db:
                    db.close()
                db = None
        yield db
    finally:
        if db:
            db.close()


class _TakeReader:
    def __init__(self, request, cancel, db):
        self.reads = request.reads or AnalysisReads()
        self.settings = request.region_settings
        self.signature = signature(self.settings)
        self.cancel = cancel
        self.db = db
        self.pending = []
        self.loop_indexes = []

    def check(self):
        if self.cancel.is_set():
            raise CancelledError

    def flush(self):
        if self.db and self.pending:
            try:
                # Keep write locks off the media path. A restricted or full cache
                # drive does not prevent audition or filtering.
                with self.db:
                    self.db.executemany("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?)", self.pending)
            except sqlite3.Error:
                self.db = None
        self.pending.clear()

    def load(self, path, name):
        before = self.reads.call(os.stat, path)
        key = name, *SourceIdentity.from_stat(before), self.signature
        if self.db:
            try:
                if found := _read(self.db, key):
                    return found
            except sqlite3.Error:
                self.db = None
        for index in self.loop_indexes:
            try:
                if found := _read(index, key):
                    return found
            except sqlite3.Error:
                continue
        rate, events = self.reads.call(detect_takes, path, self.settings, self.check)
        if not same_file_version(before, self.reads.call(os.stat, path)):
            raise ValueError("Source changed during detection.")
        if self.db:
            self.pending.append((*key, rate, json.dumps(events, separators=(",", ":"))))
            if len(self.pending) >= 32 or len(events) >= 4096:
                self.flush()
        return rate, events


@contextmanager
def take_reader(request, cancel):
    while not _media.acquire(timeout=.05):
        if cancel.is_set():
            raise CancelledError
    try:
        with _cache(request.take_cache) as db, ExitStack() as stack:
            reader = _TakeReader(request, cancel, db)
            if getattr(request, "loop_index_dir", None):
                from .loop_index import index_path

                for library in request.databases:
                    try:
                        path = index_path(library, {"loop_index_dir": request.loop_index_dir})
                        if path.is_file():
                            index = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.05)
                            reader.loop_indexes.append(stack.enter_context(closing(index)))
                    except (OSError, ValueError, sqlite3.Error):
                        continue
            try:
                yield reader
            finally:
                reader.flush()
    finally:
        _media.release()


def filter_takes(result, request, filters, cancel, first_page, progress):
    positions, keep = {}, []
    skipped = 0
    last_report = time.monotonic()

    def subset():
        if isinstance(result.rows, CompactRows) and len(keep) > PAGE_SIZE:
            rows = result.rows.subset(keep)
        else:
            rows = [result.rows[i] for i in keep]
        mapping = positions.copy() if first_page else positions
        if isinstance(result.sources, SingleLibrarySources):
            sources = SingleLibrarySources(mapping, result.sources.library)
        else:
            sources = {key: result.sources[key] for key in mapping}
        return SearchResult(rows, mapping, sources, result.unavailable, result.notes, filters, skipped)

    try:
        with take_reader(request, cancel) as reader:
            for i, row in enumerate(result.rows):
                reader.check()
                if progress and time.monotonic() - last_report >= .3:
                    progress(i, len(result.rows))
                    last_report = time.monotonic()
                path = row["path"]
                name = result_path_key(path)
                try:
                    rate, events = reader.load(path, name)
                except (OSError, sf.SoundFileError, ValueError):
                    skipped += 1
                    continue
                if filters.matches(events, rate):
                    positions[name] = len(keep)
                    keep.append(i)
                    if first_page and len(keep) == 20:
                        reader.flush()
                        first_page(subset())
                        first_page = None
            reader.check()
        return subset()
    except CancelledError:
        return None
