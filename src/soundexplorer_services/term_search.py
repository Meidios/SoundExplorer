"""Scoped bilingual text lookup and unclassified-file review."""

import os
import queue
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from threading import Event

from soundexplorer_core.local_ucs import unclassified
from soundexplorer_core.source_identity import result_path_key
from soundexplorer_core.storage import METADATA_VERSION
from soundexplorer_core.terms import interpret, lexical

from .search import connect, run_search


@dataclass(frozen=True)
class Asset:
    library: str
    path: str
    name: str = ""
    tags: str = ""


def revision(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True)
class Entry:
    asset: Asset
    stamp: tuple
    name_score: int = 0
    tag_score: int = 0
    penalty: int = 0

    def current(self, recorded=None):
        try:
            return (recorded is None or self.stamp[2:4] == recorded) and revision(self.asset.path) == self.stamp
        except OSError:
            return False


def assets_for(request, cancel, check, blank):
    if request.collection == () or request.favorites == frozenset():
        return []
    snapshot = run_search(request, cancel)
    check()
    if snapshot is None:
        return []
    result = []
    for n, row in enumerate(snapshot.rows):
        if n % 256 == 0:
            check()
        if blank and any(row.get(k) for k in ("category", "subcategory", "cateid")):
            continue
        path = row["path"]
        key = result_path_key(path)
        source = snapshot.sources.get(key)
        if source not in request.databases:
            continue
        if blank:
            result.append(Asset(source, path))
            continue
        tags = " ".join(str(row.get(k) or "") for k in ("descr", "category", "subcategory", "keywords"))
        if key in snapshot.notes:
            tags += " " + str(snapshot.notes[key][2])
        result.append(Asset(source, path, row.get("name") or os.path.basename(path), tags))
    return result


def keywords(assets, prompt, check, limit=200):
    avoid = interpret(prompt.negative) if prompt.negative else None
    scored = []
    for seq, asset in enumerate(assets):
        if seq % 128 == 0:
            check()
        name = lexical(prompt, asset.name)
        tags = lexical(prompt, "", asset.tags)
        if name or tags:
            penalty = lexical(avoid, asset.name, asset.tags) if avoid else 0
            scored.append((penalty - name - tags, seq, asset, name, tags, penalty))
    result = []
    for _, _, asset, name, tags, penalty in sorted(scored):
        check()
        try:
            result.append(Entry(asset, revision(asset.path), name, tags, penalty))
        except OSError:
            continue
        if len(result) == limit:
            break
    return result


class Session:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="LibraryReview")
        self.events = queue.SimpleQueue()
        self.cancel = Event()
        self.serial = 0

    def stop(self):
        self.serial += 1
        self.cancel.set()

    def close(self):
        self.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def submit(self, request, *, prompt=None, remaining=None):
        self.stop()
        self.cancel = Event()
        self.pool.submit(self._work, self.serial, self.cancel, request, prompt, remaining)

    def _work(self, serial, cancel, request, prompt, remaining):
        def check():
            if cancel.is_set():
                raise CancelledError

        try:
            check()
            if remaining is None:
                remaining = assets_for(request, cancel, check, prompt is None)
            if prompt is not None:
                hits = keywords(remaining, prompt, check)
                self.events.put((serial, "hits", (hits, len(remaining))))
                return
            batch = remaining[:100]
            items = []
            if batch:
                with closing(connect(batch[0].library, cancel)) as db:
                    for asset in batch:
                        check()
                        row = unclassified(db, asset.path, METADATA_VERSION)
                        if row:
                            try:
                                item = Entry(asset, revision(asset.path))
                            except OSError:
                                continue
                            if item.stamp[2:4] == (row["source_size"], row["mtime_ns"]):
                                items.append(item)
            self.events.put((serial, "ucs", (items, len(batch), remaining[100:])))
        except CancelledError:
            pass
        except Exception:
            self.events.put((serial, "error", None))
