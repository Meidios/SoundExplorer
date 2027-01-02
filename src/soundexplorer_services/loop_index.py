"""Resumable, optional take analysis. Independent of library and user tags."""

import hashlib
import heapq
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from itertools import batched, chain, islice
from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf

from soundexplorer_core.analysis import FEATURE_WEIGHTS, robust_statistics
from soundexplorer_core.events import RegionSettings, TakeSettings, detect_takes
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.source_identity import SourceIdentity, normalize_path, result_path_key

from . import take_index
from .search import connect, similarity_distances
from .segment_search import _read_vector, _settings_key, _vector, _vector_data

LOOP = re.compile(r"loop|循环|节奏型|(?:^|\D)\d{2,3}[\s_-]*bpm", re.I)
TAGS = {"short": "短音", "medium": "中等时长", "long": "长音", "dark": "偏暗", "bright": "明亮",
        "noise": "噪声感", "tonal": "音高明显"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY, task TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources(
 path TEXT PRIMARY KEY, size INTEGER, stamp INTEGER, signature TEXT, rate INTEGER,
 frames INTEGER, channels INTEGER, count INTEGER);
CREATE TABLE IF NOT EXISTS slices(
 path TEXT, start INTEGER, end INTEGER, anchor INTEGER, tags TEXT, vector TEXT,
 PRIMARY KEY(path,start,end)) WITHOUT ROWID;
"""


def root(cfg):
    chosen = cfg.get("loop_index_dir")
    if chosen:
        result = Path(chosen)
    elif os.name == "nt" and not os.environ.get("SOUNDEXPLORER_DATA_HOME"):
        result = Path("D:/SoundExplorerData/Indexes")
    else:
        result = RuntimePaths.discover().cache / "LoopIndex"
    if not result.is_absolute() or (os.name == "nt" and (
            result.drive.upper() == "C:" or result.resolve().drive.upper() == "C:")):
        raise ValueError("Choose an absolute index directory outside C:")
    return result


def index_path(database, cfg):
    name = hashlib.sha256(os.fsencode(normalize_path(database))).hexdigest()[:32]
    path = root(cfg) / ("loops-v1-" + name + ".sqlite3")
    if path.is_symlink():
        raise ValueError("Invalid index location.")
    return path


def settings(cfg):
    region, takes = RegionSettings.from_config(cfg), TakeSettings.from_config(cfg)
    return region, takes, take_index.signature(region) + _settings_key(region, takes)


def status(database, cfg):
    path = index_path(database, cfg)
    if not path.is_file():
        return {}
    with closing(connect(path, Event())) as db:
        row = db.execute("SELECT task FROM state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {}


def cancel_paused(database, cfg):
    path = index_path(database, cfg)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("UPDATE state SET task=json_set(task,'$.state','cancelled') WHERE id=1")
        db.commit()


def labels(vector, seconds):
    tags = ["short" if seconds < .35 else "medium" if seconds < 1.5 else "long"]
    if vector.brightness is not None:
        if vector.brightness < 5:
            tags.append("dark")
        elif vector.brightness >= 15:
            tags.append("bright")
    if vector.noisiness is not None and vector.noisiness >= 80:
        tags.append("noise")
    if vector.harmonicity is not None and vector.harmonicity >= 70:
        tags.append("tonal")
    return " ".join(tags + [TAGS[tag] for tag in tags])


def current(path, size, stamp):
    try:
        return not SourceIdentity.from_stat(os.stat(path)).conflicts_with(SourceIdentity(size, stamp))
    except OSError:
        return False


def _extract(path, region, takes, check, cancelled):
    rate, events = detect_takes(path, region, check)
    with sf.SoundFile(path) as reader:
        frames, channels = reader.frames, reader.channels
    records = []
    for event in events:
        check()
        start, end, anchor = takes.bounds(event, rate, 0, frames)
        if 0 <= start < end <= frames:
            _, _, vec = _read_vector(path, start, end, cancelled)
            check()
            tags = labels(vec, (end-start) / rate)
            records.append((path, start, end, anchor, tags, json.dumps(_vector_data(vec), separators=(",", ":"))))
    return rate, frames, channels, records, events


def analyze(database, cfg, folder, loops_only, stop, paused, report):
    """Checkpoint completed files atomically. On restart re-enumerate live library membership."""
    path = index_path(database, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    region, takes, signature = settings(cfg)
    state = dict(folder=folder, loops_only=loops_only, state="running", total=0, done=0,
                 reused=0, failed=0, slices=0)
    last = 0.0

    def save(force=False):
        nonlocal last
        now = time.monotonic()
        if force or now-last > .25:
            db.execute("INSERT OR REPLACE INTO state VALUES(1,?)", (json.dumps(state),))
            db.commit()
            report(state.copy())
            last = now

    def check():
        while paused.is_set() and not stop.wait(.08):
            pass
        if stop.is_set():
            raise InterruptedError

    def cancelled():
        check()
        return False

    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(SCHEMA)
        db.execute(take_index.EVENT_SCHEMA)
        save(True)
        try:
            prefix = os.path.normcase(os.path.join(normalize_path(folder), "")) if folder else ""
            pending = []
            with closing(connect(database, stop)) as source:
                for row in source.execute("SELECT path,source_size,mtime_ns,descr,title,category,subcategory "
                                          "FROM files WHERE is_missing=0 ORDER BY path"):
                    check()
                    file = row[0]
                    if prefix and not os.path.normcase(file).startswith(prefix):
                        continue
                    # A library may keep one-shots under a parent named "Loops".
                    if loops_only and not (LOOP.search(os.path.basename(file)) or
                                           any(LOOP.search(s or "") for s in row[3:])):
                        continue
                    pending.append(row[:3])
            state["total"] = len(pending)
            save(True)
            check()
            for file, size, stamp in pending:
                check()
                try:
                    st = os.stat(file)
                    if SourceIdentity.from_stat(st).conflicts_with(SourceIdentity(size, stamp)):
                        raise ValueError("Stale source")
                    version = (file, st.st_size, st.st_mtime_ns, signature)
                    old = db.execute("SELECT count FROM sources WHERE path=? AND size=? AND stamp=? AND signature=?",
                                     version).fetchone()
                    if old:
                        count = old[0]
                        state["reused"] += 1
                    else:
                        rate, frames, channels, rows, events = _extract(file, region, takes, check, cancelled)
                        check()
                        if not current(*version[:3]):
                            raise ValueError("Changed during processing")
                        count = len(rows)
                        with db:
                            db.execute("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?)",
                                       (result_path_key(file), *version[1:3], take_index.signature(region),
                                        rate, json.dumps(events, separators=(",", ":"))))
                            db.execute("DELETE FROM slices WHERE path=?", (file,))
                            db.executemany("INSERT OR REPLACE INTO slices VALUES(?,?,?,?,?,?)", rows)
                            db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?,?,?)",
                                       (*version, rate, frames, channels, count))
                    state["slices"] += count
                except InterruptedError:
                    raise
                except (OSError, sf.SoundFileError, ValueError, RuntimeError, OverflowError):
                    check()
                    state["failed"] += 1
                state["done"] += 1
                save()
            state["state"] = "complete"
        except (InterruptedError, sqlite3.OperationalError):
            if not stop.is_set():
                raise
            state["state"] = "cancelled" if getattr(stop, "discard", False) else "paused"
        save(True)
    return state


def _candidates(databases, cfg, text, cancel, folder=""):
    _, _, sig = settings(cfg)
    tokens = text.casefold().split()
    prefix = os.path.normcase(os.path.join(normalize_path(folder), "")) if folder else ""
    for database in databases:
        index = index_path(database, cfg)
        if not index.is_file():
            continue
        with closing(connect(database, cancel)) as db:
            db.execute("ATTACH DATABASE ? AS li", (index.resolve().as_uri() + "?mode=ro",))
            db.execute("PRAGMA query_only=ON")
            sql = """SELECT s.path,s.size,s.stamp,s.rate,s.frames,s.channels,
                    t.start,t.end,t.anchor,t.tags,t.vector
                    FROM li.slices t CROSS JOIN li.sources s ON s.path=t.path CROSS JOIN main.files f ON f.path=s.path
                    WHERE s.signature=? AND f.is_missing=0 AND s.rate>0 AND t.start>=0 AND t.start<t.end AND t.end<=s.frames AND (coalesce(f.source_size,0)=0 OR f.source_size=s.size)
                    AND (coalesce(f.mtime_ns,0)=0 OR f.mtime_ns=s.stamp) ORDER BY t.path,t.start,t.end"""
            for row in db.execute(sql, (sig,)):
                if cancel.is_set():
                    raise InterruptedError
                if prefix and not os.path.normcase(row[0]).startswith(prefix):
                    continue
                if tokens:
                    searchable = (os.path.basename(row[0]) + " " + row["tags"]).casefold()
                    if not all(t in searchable for t in tokens):
                        continue
                yield dict(row, database=database)


def search(databases, cfg, text, cancel, *, target=None, limit=100, folder=""):
    """Bounded batches even for millions of takes. Only open existing, authorized indexes."""
    def ranked(stream):
        sample = list(islice(stream, 1024))
        stats = robust_statistics([target] + [_vector(json.loads(x["vector"])) for x in sample])
        ref = np.asarray([getattr(target, k) for k in FEATURE_WEIGHTS], dtype=float)
        for batch in batched(chain(sample, stream), 1024):
            features = [json.loads(x["vector"]) for x in batch]
            matrix = np.asarray([[v.get(k) for k in FEATURE_WEIGHTS] for v in features], dtype=float)
            distances = similarity_distances(matrix, ref, None, stats, cancel, supplied=True)
            if distances is None:
                raise InterruptedError
            for i in np.flatnonzero(np.isfinite(distances)):
                yield dict(batch[i], distance=float(distances[i]))

    with closing(_candidates(databases, cfg, text, cancel, folder)) as items:
        if target is None:
            best = list(islice(items, limit))
        else:
            best = heapq.nsmallest(limit, ranked(items), key=lambda x: x["distance"])
    checked = {}
    for x in best:
        key = x["path"], x["size"], x["stamp"]
        if cancel.is_set():
            raise InterruptedError
        if key not in checked:
            checked[key] = current(*key)
    return [x for x in best if checked[x["path"], x["size"], x["stamp"]]]
