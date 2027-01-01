"""User-initiated maintenance for library indexes and shared records."""
import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import soundfile as sf  # type: ignore[import-untyped]

from .migration import _copy_database
from .source_identity import SourceIdentity, normalize_path


def snapshot(source, destination, job):
    """Copy a complete profile to a new folder. A partial copy never becomes selectable."""
    source = Path(source)
    destination = Path(destination)
    staging = destination.with_name(destination.name + ".incomplete")
    if destination.exists() or source.resolve() == destination.resolve():
        raise FileExistsError("Choose an unused folder.")
    with closing(sqlite3.connect((source / "meta.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        names = [r[0] for r in db.execute("SELECT db_file FROM libraries")]
    if not names or any(Path(n).name != n or not n.lower().endswith(".db") for n in names):
        raise ValueError("Invalid library catalog.")
    names.extend(["collections.db", "search_history.db", "meta.db"])
    staging.mkdir()
    for i, name in enumerate(names):
        job.check()
        job.progress.emit(i, len(names), name)
        if not _copy_database(source / name, staging / name):
            raise ValueError("Unexpected file in backup folder.")
    job.check()
    staging.rename(destination)
    return str(destination)


def remap(path, old, new):
    if not path:
        return path
    try:
        relative = Path(path).relative_to(old)
    except ValueError:
        return path
    return str(Path(new) / relative)


def relocate(database, workspace, old, new, job):
    """Change index paths, never media. Reject stale destinations and path conflicts."""
    old, new = Path(old), Path(new)
    directory = new.is_dir()
    if not old.is_absolute() or not new.is_absolute() or old == new or (not directory and not new.is_file()):
        raise ValueError("Select an existing replacement folder or file.")
    if new.is_relative_to(old) or old.is_relative_to(new):
        raise ValueError("Choose a separate destination.")
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS shared", (Path(workspace).resolve().as_uri() + "?mode=rw",))
        history = Path(workspace).with_name("search_history.db")
        db.execute("ATTACH DATABASE ? AS searches", (history.resolve().as_uri() + "?mode=rw",))
        pending = []
        occupied = set()
        db.execute("BEGIN IMMEDIATE")
        for key, path, rate, channels, duration in db.execute("SELECT id,path,rate,channels,duration FROM files"):
            job.check()
            target = remap(path, old, new)
            if target != path:
                pending.append((key, path, target, rate, channels, duration))
            occupied.add(normalize_path(path))
        if not pending:
            raise ValueError("No indexed files match this path.")
        for i, (key, path, target, rate, channels, duration) in enumerate(pending):
            job.check()
            job.progress.emit(i, len(pending), target)
            if normalize_path(target) in occupied:
                raise ValueError(f"Already indexed · {target}")
            occupied.add(normalize_path(target))
            info = sf.info(target)
            if (rate and rate != info.samplerate or channels and channels != info.channels
                    or duration and abs(info.duration - duration) > 0.01):
                raise ValueError(f"Audio format or length changed · {target}")
            db.execute("UPDATE files SET path=?,name=?,is_missing=0,mtime_ns=0 WHERE id=?",
                       (target, os.path.basename(target), key))
        tables = [("shared.favorites", "path"), ("shared.collection_items", "file_path"),
                  ("shared.picks", "path"), ("shared.notes", "path"), ("shared.usage_log", "path")]
        if directory:
            tables.extend([("scan_roots", "path"), ("scan_sessions", "root"), ("searches.history", "folder_filter")])
        for table, column in tables:
            updates = []
            for rowid, path in db.execute(f"SELECT rowid,{column} FROM {table}"):
                job.check()
                target = remap(path, old, new)
                if target != path:
                    if table in ("shared.favorites", "shared.notes", "shared.usage_log"):
                        target = normalize_path(target)
                    updates.append((target, rowid))
            db.executemany(f"UPDATE {table} SET {column}=? WHERE rowid=?", updates)
        for name, raw in db.execute("SELECT name,data FROM shared.smart_queries").fetchall():
            state = json.loads(raw)
            for field in ("folder_filter", "reference"):
                state[field] = remap(state.get(field), old, new)
            db.execute("UPDATE shared.smart_queries SET data=? WHERE name=?", (json.dumps(state), name))
        job.check()
        db.commit()
        return len(pending)


def fingerprint(path, pcm, job):
    digest = hashlib.sha256()
    if pcm:
        with sf.SoundFile(path) as audio:
            digest.update(f"{audio.samplerate}/{audio.channels}/{audio.frames}".encode())
            for block in audio.blocks(blocksize=65536, dtype="float64"):
                job.check()
                digest.update(block.tobytes())
    else:
        with open(path, "rb") as stream:
            while block_bytes := stream.read(1024 * 1024):
                job.check()
                digest.update(block_bytes)
    return digest.digest()


def duplicate_groups(databases, mode, job):
    """Pre-group by indexed sizes or format to avoid reading unique recordings."""
    buckets = defaultdict(list)
    seen = set()
    errors: list[tuple[str, str]] = []
    group: tuple
    for database in databases:
        with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for path, size, rate, channels, seconds, brightness, noise, harmonic, rms in db.execute(
                "SELECT path,source_size,rate,channels,duration,brightness,noisiness,harmonicity,loudness_rms "
                "FROM files WHERE is_missing=0 ORDER BY path"
            ):
                job.check()
                key = normalize_path(path)
                if key in seen:
                    continue
                seen.add(key)
                if mode == "Similar":
                    if any(v is None or v < 0 for v in (brightness, noise, harmonic)) or not seconds or rms <= -900:
                        continue
                    group = (round(seconds, 1), round(brightness / 5), round(noise / 5),
                             round(harmonic / 5), round(rms / 3))
                elif mode == "PCM":
                    group = (rate, channels, round(rate * seconds))
                else:
                    group = (size,)
                buckets[group].append(path)
    candidates = [items for items in buckets.values() if len(items) > 1]
    if mode == "Similar":
        return candidates, errors
    total = sum(map(len, candidates))
    done = 0
    hashes = defaultdict(list)
    for items in candidates:
        for path in items:
            job.check()
            job.progress.emit(done, total, os.path.basename(path))
            try:
                hashes[fingerprint(path, mode == "PCM", job)].append(path)
            except InterruptedError:
                raise
            except (OSError, RuntimeError) as error:
                errors.append((path, str(error)))
            done += 1
    return [items for items in hashes.values() if len(items) > 1], errors


def changed_roots(db, extensions, cancel):
    """Compare size and nanosecond timestamps without opening audio streams."""
    result = []
    for (root,) in db.execute("SELECT path FROM scan_roots"):
        if cancel.is_set():
            return []
        if not os.path.isdir(root):
            continue
        prefix = os.path.join(root, "")
        indexed = {normalize_path(path): SourceIdentity(size, stamp) for path, size, stamp in db.execute(
            "SELECT path,source_size,mtime_ns FROM files WHERE is_missing=0 AND substr(path,1,?)=? COLLATE NOCASE",
            (len(prefix), prefix)
        )}
        changed = False
        directories = [root]
        try:
            while directories and not changed:
                if cancel.is_set():
                    return []
                with os.scandir(directories.pop()) as entries:
                    for entry in entries:
                        if cancel.is_set():
                            return []
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(entry.path)
                        elif (os.path.splitext(entry.name)[1].lower() in extensions
                              and entry.is_file(follow_symlinks=False)):
                            stat = entry.stat(follow_symlinks=False)
                            identity = SourceIdentity.from_stat(stat)
                            if indexed.pop(normalize_path(entry.path), None) != identity:
                                changed = True
                                break
        except OSError:
            # An incomplete listing is not evidence that files have disappeared.
            continue
        if changed or indexed:
            result.append(root)
    return result


def audit(database, job):
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.set_progress_handler(lambda: int(job.isInterruptionRequested()), 1000)
        check = db.execute("PRAGMA quick_check").fetchone()[0]
        issues = []
        total, size, duration = db.execute("SELECT count(*),sum(source_size),sum(duration) FROM files").fetchone()
        for i, (path, missing, error, state) in enumerate(db.execute(
            "SELECT path,is_missing,analysis_error,analysis_state FROM files"
        )):
            job.check()
            if i % 100 == 0:
                job.progress.emit(i, total, os.path.basename(path))
            if not os.path.isfile(path):
                issues.append(("Offline", path, error or "File unavailable"))
            elif missing:
                issues.append(("Reconnected", path, "Rescan this folder"))
            elif error or state == "failed":
                issues.append(("Analysis", path, error or "Failed"))
        for root, status, error in db.execute("SELECT root,status,error FROM scan_sessions WHERE failed>0 OR error<>''"):
            issues.append(("Scan", root, error or status))
        summary = f"{total:,} files  ·  {(size or 0) / 2**30:.2f} GiB  ·  {(duration or 0) / 3600:.1f} hours  ·  SQLite {check}"
        return summary, issues
