from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Callable, Iterable, Mapping, Sequence

from .analysis import (
    ANALYSIS_VERSION,
    PREVIEW_VERSION,
    RobustStatistics,
    feature_vector_from_mapping,
    robust_statistics,
)
from .safety import error_code
from .schema import (
    _COMPAT_COLUMNS,
    SCHEMA_VERSION,
    _open_database,
    connect,
    migrate_library_database,
    migrate_shared_database,
)
from .schema import (
    configure_connection as configure_connection,
)
from .search_language import SYNONYMS, alternatives, fuzzy_match, resolved_terms
from .source_identity import SourceIdentity, normalize_path

# Version 2 has complete audio properties. Version 3 can refill UCS from iXML alone.
MIN_FULL_SCAN_VERSION = 2
# Version 4 also indexes Keywords for WAVs with complete UCS fields.
METADATA_VERSION = 4
_PENDING_UCS = """is_missing=0 AND fmt='WAV' COLLATE NOCASE AND rate>0
    AND COALESCE(metadata_version,0)<?"""


@dataclass(frozen=True, slots=True)
class SearchQuery:
    fts_expression: str = ""
    excluded_terms: tuple[str, ...] = ()
    folder: str = ""
    collection_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ScanRequest:
    root: str
    scan_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class ScanProgress:
    scan_id: str
    discovered: int
    skipped: int
    updated: int
    failed: int


@dataclass(frozen=True, slots=True)
class ScanFailure:
    path: str
    stage: str
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class ScanSummary:
    scan_id: str
    root: str
    discovered: int
    skipped: int
    updated: int
    missing: int
    completed: bool
    failures: tuple[ScanFailure, ...] = ()


def _folder_pattern(root: str | Path) -> str:
    return _literal_prefix(os.path.normpath(root).rstrip(os.sep) + os.sep)


def _literal_prefix(prefix: str) -> str:
    return prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def is_network_path(path: str | Path) -> bool:
    """Return whether a path is backed by a Windows remote drive or UNC share."""
    raw = os.fspath(path)
    if raw.startswith(("\\\\", "//")):
        return True
    if os.name != "nt":
        return False
    drive, _tail = os.path.splitdrive(os.path.abspath(raw))
    if not drive:
        return False
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")) == 4
    except (AttributeError, OSError):
        return False


def parse_search_query(query: str, folder: str = "", collection_paths: Sequence[str] = ()) -> SearchQuery:
    quoted = re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', query)
    remaining = re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"', " ", query)
    excluded = tuple(token[1:] for token in remaining.split() if token.startswith("-") and len(token) > 1)
    groups: list[list[str]] = []
    for raw_group in remaining.split("|"):
        positives = [token for token in raw_group.split() if token and not token.startswith("-")]
        if positives:
            groups.append(positives)

    def quoted_term(value: str) -> str:
        return f'"{value.replace(chr(34), chr(34) * 2)}"'

    phrases = [quoted_term(value) for value in quoted if value]
    group_expressions = [" AND ".join(quoted_term(term) for term in group) for group in groups]
    expression = " OR ".join(f"({item})" for item in group_expressions)
    if phrases:
        phrase_expression = " AND ".join(phrases)
        expression = f"({phrase_expression}) AND ({expression})" if expression else phrase_expression
    return SearchQuery(
        fts_expression=expression,
        excluded_terms=excluded,
        folder=normalize_path(folder) if folder else "",
        collection_paths=tuple(normalize_path(path) for path in collection_paths),
    )


def feature_statistics_signature(connection: sqlite3.Connection, analysis_version: int) -> str:
    row = connection.execute(
        """SELECT COUNT(*),COALESCE(SUM(mtime_ns % 2147483647),0),COALESCE(SUM(source_size),0),COALESCE(MAX(id),0)
           FROM files WHERE is_missing=0 AND analysis_state='ready' AND analysis_version=?""",
        (analysis_version,),
    ).fetchone()
    return f"{analysis_version}:{int(row[0])}:{int(row[1])}:{int(row[2])}:{int(row[3])}"


def load_feature_statistics(
    connection: sqlite3.Connection, analysis_version: int, source_signature: str
) -> tuple[dict[str, float], dict[str, float]] | None:
    row = connection.execute(
        "SELECT median_json,iqr_json FROM library_feature_stats WHERE analysis_version=? AND source_signature=?",
        (analysis_version, source_signature),
    ).fetchone()
    if row is None:
        return None
    try:
        median = {str(key): float(value) for key, value in json.loads(row[0]).items()}
        iqr = {str(key): float(value) for key, value in json.loads(row[1]).items()}
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return median, iqr


def save_feature_statistics(
    connection: sqlite3.Connection,
    analysis_version: int,
    source_signature: str,
    median: Mapping[str, float],
    iqr: Mapping[str, float],
) -> None:
    connection.execute(
        """INSERT INTO library_feature_stats(analysis_version,source_signature,median_json,iqr_json,updated_at)
           VALUES(?,?,?,?,CURRENT_TIMESTAMP)
           ON CONFLICT(analysis_version) DO UPDATE SET source_signature=excluded.source_signature,
           median_json=excluded.median_json,iqr_json=excluded.iqr_json,updated_at=CURRENT_TIMESTAMP""",
        (
            analysis_version,
            source_signature,
            json.dumps(dict(median), separators=(",", ":"), sort_keys=True),
            json.dumps(dict(iqr), separators=(",", ":"), sort_keys=True),
        ),
    )
    connection.commit()


class AudioRepository:
    UPSERT_COLUMNS = (
        "path", "name", "size", "fmt", "duration", "rate", "channels", "bits", "title", "artist", "descr",
        "category", "subcategory", "cateid", "library", "artwork", "waveform_data", "loudness_rms",
        "loudness_peak", "brightness", "harmonicity", "noisiness", "metadata_json", "mtime_ns", "source_size",
        "analysis_version", "metadata_version", "last_seen_scan", "is_missing", "integrated_lufs", "true_peak",
        "crest_factor", "spectral_rolloff", "spectral_flatness", "zero_crossing_rate", "transient_density", "log_duration",
        "preview_version", "analysis_state", "analysis_error",
    )

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.connection = connect(self.path)
        migrate_library_database(self.connection, self.path)

    def needs_scan(self, path: str | Path, size: int, mtime_ns: int, preview_version: int) -> bool:
        row = self.connection.execute(
            "SELECT source_size,mtime_ns,preview_version FROM files WHERE path=?", (normalize_path(path),)
        ).fetchone()
        return row is None or int(row[0] or 0) != size or int(row[1] or 0) != mtime_ns or int(row[2] or 0) != preview_version

    def touch_unchanged(self, path: str | Path, scan_id: str) -> None:
        self.connection.execute(
            "UPDATE files SET last_seen_scan=?,is_missing=0 WHERE path=?", (scan_id, normalize_path(path))
        )

    def upsert_many(self, items: Iterable[Mapping[str, object]], commit: bool = True) -> int:
        rows = []
        for item in items:
            rows.append(
                tuple(normalize_path(str(item.get(column))) if column == "path" else item.get(column) for column in self.UPSERT_COLUMNS)
            )
        if not rows:
            return 0
        placeholders = ",".join("?" for _ in self.UPSERT_COLUMNS)
        updates = ",".join(f'"{column}"=excluded."{column}"' for column in self.UPSERT_COLUMNS if column != "path")
        columns = ",".join(f'"{column}"' for column in self.UPSERT_COLUMNS)
        self.connection.executemany(
            f"INSERT INTO files ({columns}) VALUES ({placeholders}) ON CONFLICT(path) DO UPDATE SET {updates}", rows
        )
        if commit:
            self.connection.commit()
        return len(rows)

    def finish_scan(self, root: str | Path, scan_id: str) -> int:
        prefix = _folder_pattern(normalize_path(root))
        cursor = self.connection.execute(
            "UPDATE files SET is_missing=1 WHERE path LIKE ? ESCAPE '!' AND last_seen_scan<>? AND is_missing=0", (prefix, scan_id)
        )
        self.connection.commit()
        return max(cursor.rowcount, 0)

    def search(self, query: SearchQuery, limit: int = 500, offset: int = 0) -> list[sqlite3.Row]:
        where = ["f.is_missing=0"]
        parameters: list[object] = []
        join = ""
        if query.fts_expression:
            join = " JOIN files_fts ON files_fts.rowid=f.id"
            where.append("files_fts MATCH ?")
            parameters.append(query.fts_expression)
        if query.folder:
            where.append("f.path LIKE ? ESCAPE '!'")
            parameters.append(_folder_pattern(query.folder))
        if query.collection_paths:
            placeholders = ",".join("?" for _ in query.collection_paths)
            where.append(f"f.path IN ({placeholders})")
            parameters.extend(query.collection_paths)
        searchable = "COALESCE(f.name,'')||' '||COALESCE(f.path,'')||' '||COALESCE(f.title,'')||' '||COALESCE(f.artist,'')||' '||COALESCE(f.descr,'')||' '||COALESCE(f.category,'')||' '||COALESCE(f.subcategory,'')||' '||COALESCE(f.cateid,'')||' '||COALESCE(f.library,'')||' '||COALESCE(f.metadata_json,'')"
        for term in query.excluded_terms:
            where.append(f"LOWER({searchable}) NOT LIKE ?")
            parameters.append(f"%{term.casefold()}%")
        parameters.extend((limit, offset))
        return self.connection.execute(
            f"SELECT f.* FROM files f{join} WHERE {' AND '.join(where)} ORDER BY f.name LIMIT ? OFFSET ?", parameters
        ).fetchall()


class FavoritesRepository:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def all(self) -> set[str]:
        return {str(row[0]) for row in self.connection.execute("SELECT path FROM favorites")}

    def set(self, path: str | Path, favorite: bool) -> None:
        normalized = normalize_path(path)
        if favorite:
            self.connection.execute("INSERT OR IGNORE INTO favorites(path) VALUES(?)", (normalized,))
        else:
            self.connection.execute("DELETE FROM favorites WHERE path=?", (normalized,))
        self.connection.commit()


class CollectionsDB:
    """Application-facing collections and favorites repository."""

    def __init__(self, db_dir):
        os.makedirs(db_dir, exist_ok=True)
        db_path = os.path.join(db_dir, "collections.db")
        self.path = db_path
        self.conn = _open_database(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS collections (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "name TEXT UNIQUE NOT NULL,created TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS collection_items (collection_id INTEGER NOT NULL,"
            "file_path TEXT NOT NULL,added TEXT DEFAULT CURRENT_TIMESTAMP,"
            "PRIMARY KEY(collection_id,file_path),"
            "FOREIGN KEY(collection_id) REFERENCES collections(id) ON DELETE CASCADE)"
        )
        self.conn.commit()
        migrate_shared_database(self.conn, db_path)
        self.favorites = FavoritesRepository(self.conn)

    def list_collections(self):
        return self.conn.execute("SELECT id,name FROM collections ORDER BY name").fetchall()

    def create_collection(self, name: str) -> tuple[int, bool]:
        with self.conn:
            inserted = self.conn.execute("INSERT OR IGNORE INTO collections(name) VALUES(?)", (name,))
            collection_id = self.conn.execute("SELECT id FROM collections WHERE name=?", (name,)).fetchone()[0]
        return collection_id, inserted.rowcount == 1

    def rename_collection(self, collection_id, new_name):
        self.conn.execute("UPDATE collections SET name=? WHERE id=?", (new_name, collection_id))
        self.conn.commit()

    def delete_collection(self, collection_id):
        self.conn.execute("DELETE FROM collection_items WHERE collection_id=?", (collection_id,))
        self.conn.execute("DELETE FROM collections WHERE id=?", (collection_id,))
        self.conn.commit()

    def add_to_collection(self, collection_id, file_paths) -> int:
        with self.conn:
            inserted = self.conn.executemany(
                "INSERT OR IGNORE INTO collection_items(collection_id,file_path) VALUES(?,?)",
                [(collection_id, os.path.normpath(path)) for path in file_paths],
            )
        return inserted.rowcount

    def add_indexed_files(
        self, source: str, folder: str, collection_id: int | None, new_name: str | None,
        check: Callable[[], None],
    ) -> tuple[int, int] | None:
        source_uri = Path(source).absolute().as_uri() + "?mode=ro"
        target_uri = Path(self.path).absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(source_uri, uri=True)) as library, \
                closing(sqlite3.connect(target_uri, uri=True)) as target, target:
            cursor = library.execute(
                "SELECT path FROM files WHERE is_missing=0 AND path LIKE ? ESCAPE '!'",
                (_folder_pattern(folder),),
            ) if folder else library.execute("SELECT path FROM files WHERE is_missing=0")
            batch = cursor.fetchmany(1024)
            check()
            if not batch:
                return None
            target.execute("BEGIN IMMEDIATE")
            if new_name:
                target.execute("INSERT OR IGNORE INTO collections(name) VALUES(?)", (new_name,))
                collection_id = target.execute("SELECT id FROM collections WHERE name=?", (new_name,)).fetchone()[0]
            if collection_id is None or not target.execute(
                "SELECT 1 FROM collections WHERE id=?", (collection_id,)
            ).fetchone():
                raise sqlite3.IntegrityError("Collection unavailable")
            added = 0
            while batch:
                check()
                added += target.executemany(
                    "INSERT OR IGNORE INTO collection_items(collection_id,file_path) VALUES(?,?)",
                    ((collection_id, os.path.normpath(path)) for (path,) in batch),
                ).rowcount
                batch = cursor.fetchmany(1024)
            check()
            return collection_id, added

    def remove_from_collection(self, collection_id, file_paths):
        self.conn.executemany(
            "DELETE FROM collection_items WHERE collection_id=? AND file_path=?",
            [(collection_id, os.path.normpath(path)) for path in file_paths],
        )
        self.conn.commit()

    def get_collection_paths(self, collection_id):
        rows = self.conn.execute(
            "SELECT file_path FROM collection_items WHERE collection_id=? ORDER BY file_path", (collection_id,)
        ).fetchall()
        return [row[0] for row in rows]

    def get_collection_count(self, collection_id):
        row = self.conn.execute(
            "SELECT COUNT(*) FROM collection_items WHERE collection_id=?", (collection_id,)
        ).fetchone()
        return row[0] if row else 0

    def get_favorites(self):
        return self.favorites.all()

    def set_favorite(self, path, value):
        self.favorites.set(path, value)


@dataclass(frozen=True, slots=True)
class AudioFilters:
    category: str = ""
    min_seconds: float = 0.0
    max_seconds: float = 0.0
    channels: int = 0
    fmt: str = ""
    library: str = ""
    subcategory: str = ""
    cateid: str = ""
    keywords: str = ""
    exclude: str = ""
    match: str = "prefix"
    any_term: bool = False
    natural: bool = False
    translate: bool = False
    relevance: bool = False
    synonyms: bool = False
    lexicon: tuple[str, ...] = SYNONYMS
    rate: tuple[float, float] = (0, 768000)
    integrated_lufs: tuple[float, float] = (-120, 24)
    true_peak: tuple[float, float] = (-120, 24)
    transient_density: tuple[float, float] = (0, 1000)
    crest_factor: tuple[float, float] = (0, 160)
    spectral_rolloff: tuple[float, float] = (0, 384000)
    spectral_flatness: tuple[float, float] = (0, 1)
    zero_crossing_rate: tuple[float, float] = (0, 1)
    rms: tuple[float, float] = (-120, 6)
    brightness: tuple[float, float] = (0, 100)
    harmonicity: tuple[float, float] = (0, 100)
    noisiness: tuple[float, float] = (0, 100)
    ucs_codes: tuple[str, ...] = ()
    folder_only: bool = False

    @classmethod
    def restore(cls, data):
        if not isinstance(data, dict):
            return cls()
        try:
            lower, upper = float(data.get("min_seconds", 0)), float(data.get("max_seconds", 0))
            count = int(data.get("channels", 0))
            if not (0 <= lower <= 86400 and 0 <= upper <= 86400 and 0 <= count <= 256):
                return cls()
            if upper and upper < lower:
                return cls()
            fields: dict[str, Any] = {key: str(data.get(key) or "").strip() for key in
                      ("category", "fmt", "library", "subcategory", "cateid", "keywords", "exclude")}
            flags: dict[str, Any] = {key: data.get(key) is True for key in (
                "any_term", "natural", "translate", "synonyms", "relevance", "folder_only"
            )}
            if isinstance(data.get("lexicon"), (list, tuple)):
                fields["lexicon"] = tuple(line for line in data["lexicon"] if isinstance(line, str))
            ranges: dict[str, Any] = {}
            for key, (minimum, maximum) in AUDIO_RANGES.items():
                low, high = map(float, data.get(key, (minimum, maximum)))
                if minimum <= low <= high <= maximum:
                    ranges[key] = (low, high)
            mode = data.get("match")
            codes = data.get("ucs_codes")
            if fields["category"] and isinstance(codes, (tuple, list)):
                fields["ucs_codes"] = tuple(value for value in codes if isinstance(value, str) and value)
            return cls(min_seconds=lower, max_seconds=upper, channels=count,
                       match=mode if mode in ("prefix", "exact", "fuzzy") else "prefix",
                       **fields, **flags, **ranges)
        except (TypeError, ValueError, OverflowError):
            return cls()


AUDIO_RANGES = {key: getattr(AudioFilters(), key) for key in (
    "rms", "brightness", "harmonicity", "noisiness", "rate", "integrated_lufs", "true_peak",
    "transient_density", "crest_factor", "spectral_rolloff", "spectral_flatness", "zero_crossing_rate",
)}


class SearchHistoryDB:
    def __init__(self, db_dir):
        os.makedirs(db_dir, exist_ok=True)
        self.conn = _open_database(os.path.join(db_dir, "search_history.db"))
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT,query TEXT NOT NULL,"
            "lib_name TEXT DEFAULT '',folder_filter TEXT DEFAULT '',collection_id INTEGER DEFAULT NULL,"
            "result_count INTEGER DEFAULT 0,ts REAL NOT NULL)"
        )
        if "filters" not in {row[1] for row in self.conn.execute("PRAGMA table_info(history)")}:
            self.conn.execute("ALTER TABLE history ADD COLUMN filters TEXT DEFAULT '{}'")
        self.conn.commit()

    def add(self, query, lib_name, folder_filter, collection_id, result_count, filters=None):
        if not query.strip():
            return
        self.conn.execute(
            "INSERT INTO history(query,lib_name,folder_filter,collection_id,result_count,ts,filters) VALUES(?,?,?,?,?,?,?)",
            (query.strip(), lib_name, folder_filter or "", collection_id, result_count, time.time(), json.dumps(filters or {})),
        )
        self.conn.commit()
        self.conn.execute("DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY ts DESC LIMIT 20)")
        self.conn.commit()

    def recent(self, count=5, *, with_filters=False):
        extra = ",filters" if with_filters else ""
        return self.conn.execute(
            f"SELECT query,lib_name,folder_filter,collection_id,result_count,ts{extra} "
            "FROM history ORDER BY ts DESC LIMIT ?",
            (count,),
        ).fetchall()

    def clear(self):
        self.conn.execute("DELETE FROM history")
        self.conn.commit()


def _paths_are_canonical(connection: sqlite3.Connection) -> bool:
    """Only a unique path index plus a clean normalization check can skip repair."""
    if os.name == "nt" and connection.execute(
        """SELECT 1 FROM pragma_index_list('files') i
           WHERE i."unique"=1 AND i.partial=0
           AND (SELECT COUNT(*) FROM pragma_index_info(i.name))=1
           AND (SELECT name FROM pragma_index_info(i.name))='path' LIMIT 1"""
    ).fetchone():
        candidates = connection.execute(
            r"""SELECT path FROM files WHERE instr(path,'/') OR instr(path,'\.')
                OR substr(path,-1)='\' OR instr(substr(path,2),'\\')
                OR (substr(path,2,2)<>':\' AND substr(path,1,2)<>'\\')"""
        )
        return all(os.path.normpath(path) == path for (path,) in candidates)
    return False


def _check_inactive_paths(uri: str, cancelled: Event) -> bool:
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as reader:
            # Frequent callbacks contend for the GIL while Qt creates widgets.
            reader.set_progress_handler(cancelled.is_set, 500_000)
            return not cancelled.is_set() and _paths_are_canonical(reader)
    except sqlite3.Error:
        # A busy database or interrupted read just requires the normal owner check.
        return False


@dataclass
class _PathCheck:
    guard: sqlite3.Connection
    version: int
    cancelled: Event
    result: Future[bool]

    def cancel(self):
        self.cancelled.set()
        self.result.cancel()
        self.guard.close()

    def verified(self, *, wait: bool) -> bool:
        try:
            if not wait and not self.result.done():
                return False
            return self.result.result() and self.guard.execute("PRAGMA data_version").fetchone()[0] == self.version
        except sqlite3.Error:
            return False
        finally:
            self.cancel()


class DBManager:
    # Bound idle handles and avoid speculative I/O on remote libraries.
    PREFLIGHT_MIN_ROWS = 20_000
    PREFLIGHT_LIMIT = 4

    def __init__(self, db_dir):
        self._dir = db_dir
        self._initialized: set[str] = set()
        self._path_checks: dict[str, _PathCheck] = {}
        self._preflight = ThreadPoolExecutor(max_workers=1, thread_name_prefix="library-paths")
        self._closer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="library-close")
        self._retiring: tuple[str, Future[None]] | None = None
        os.makedirs(self._dir, exist_ok=True)
        meta = Path(self._dir) / "meta.db"
        if not meta.exists() and any(
            p.name.lower().startswith("lib_") and p.suffix.lower() == ".db" for p in meta.parent.iterdir()
        ):
            raise sqlite3.DatabaseError("Missing library catalog")
        self._meta = _open_database(meta)
        try:
            self._meta.execute("CREATE TABLE IF NOT EXISTS libraries (name TEXT PRIMARY KEY,db_file TEXT NOT NULL)")
            self._meta.commit()
            if not self.list_libs():
                self.create("Default DB").conn.close()
            else:
                self.library_paths()  # Reject invalid catalog entries before opening any library.
        except Exception:
            self._meta.close()
            raise

    def list_libs(self):
        return [row[0] for row in self._meta.execute("SELECT name FROM libraries ORDER BY name").fetchall()]

    def library_path(self, name):
        """Return the catalogued database path for a library name."""
        return self._library_path(name)

    def create(self, name):
        if self._library_path(name):
            return self.open(name)
        safe = "".join(character if character.isalnum() or character in "_ -" else "_" for character in name)
        registered = {os.path.normcase(p) for p in self.library_paths()}
        filename = f"lib_{safe}.db"
        path = os.path.join(self._dir, filename)
        suffix = 1
        # A renamed library retains its database filename.
        while os.path.normcase(path) in registered or os.path.exists(path):
            suffix += 1
            filename = f"lib_{safe}_{suffix}.db"
            path = os.path.join(self._dir, filename)
        db = AudioDatabase(path)
        try:
            with self._meta:
                self._meta.execute("INSERT INTO libraries(name,db_file) VALUES(?,?)", (name, filename))
        except Exception:
            db.conn.close()
            raise
        self._initialized.add(path)
        return db

    def _catalog_path(self, filename: str) -> str:
        if (
            not isinstance(filename, str)
            or Path(filename).name != filename
            or Path(filename).suffix.lower() != ".db"
            or filename.lower() in {"collections.db", "meta.db", "search_history.db"}
        ):
            raise sqlite3.DatabaseError("Invalid library file in catalog")
        return os.path.join(self._dir, filename)

    def library_paths(self) -> tuple[str, ...]:
        rows = self._meta.execute("SELECT db_file FROM libraries ORDER BY name")
        return tuple(self._catalog_path(row[0]) for row in rows)

    def _library_path(self, name):
        row = self._meta.execute("SELECT db_file FROM libraries WHERE name=?", (name,)).fetchone()
        return self._catalog_path(row[0]) if row else None

    def prepare_open(self, name):
        """Overlap the initial path check with building widgets, before any search."""
        path = self._library_path(name)
        if path:
            self._prepare_paths(path)

    def _prepare_paths(self, path):
        if (
            os.name != "nt"
            or path in self._initialized
            or path in self._path_checks
            or len(self._path_checks) >= self.PREFLIGHT_LIMIT
            or is_network_path(path)
        ):
            return
        uri = Path(path).absolute().as_uri() + "?mode=ro"
        try:
            with ExitStack() as stack:
                guard = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0)))
                if guard.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    return
                # Compare data_version on the same idle connection before and
                # after the worker's independent read. Keep no snapshot open.
                version = guard.execute("PRAGMA data_version").fetchone()[0]
                cancel = Event()
                result = self._preflight.submit(_check_inactive_paths, uri, cancel)
                self._path_checks[path] = _PathCheck(guard, version, cancel, result)
                stack.pop_all()  # _PathCheck owns the guard until activation or shutdown.
        except sqlite3.Error:
            return  # Missing, locked and legacy databases use the normal owner path.

    def library_count(self, name, *, prepare=False):
        """Read an inactive current library without opening a second owner."""
        path = self._library_path(name)
        if not path:
            return 0
        if os.path.isfile(path):
            uri = Path(path).absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                    count = LibraryQueries(connection).live_count()
                    if prepare and count >= self.PREFLIGHT_MIN_ROWS:
                        self._prepare_paths(path)
                    return count
        # Collections may span libraries before the user first activates them.
        # Keep the existing migration and backup path for old schemas.
        db = self.open(name)
        if not db:
            return 0
        with closing(db.conn):
            return db.live_count()

    def open(self, name, *, startup=False):
        path = self._library_path(name)
        if not path:
            return None
        # Only an explicit create may initialize a new file. A missing
        # registered library usually means a disconnected or incomplete copy.
        if not os.path.isfile(path):
            raise FileNotFoundError("Registered library is unavailable")
        check = self._path_checks.pop(path, None)
        verified = check.verified(wait=startup) if check is not None else False
        db = AudioDatabase(path, worker=path in self._initialized, paths_verified=verified)
        self._initialized.add(path)
        return db

    def path_check_pending(self, name: str) -> bool:
        if not self._path_checks:
            return False
        path = self._library_path(name)
        check = self._path_checks.get(path)
        return check is not None and not check.result.done()

    def retire(self, db: AudioDatabase) -> None:
        """Take exclusive ownership of the detached UI connection after a successful switch."""
        # The last close can flush the WAL after a scan. Keep only one detached
        # connection outstanding, and never defer the rollback of an open transaction.
        if db.conn.in_transaction or (self._retiring and not self._retiring[1].done()):
            db.conn.close()
            return
        self._retiring = (db.path, self._closer.submit(self._close_detached, db.conn))

    @staticmethod
    def _close_detached(connection: sqlite3.Connection) -> None:
        try:
            connection.close()
        except sqlite3.Error as error:
            logging.getLogger("soundexplorer.storage").error("Library close failed (%s)", error_code(error))
            raise

    def close_path_checks(self, *, stop_pool=None):
        # SQLite guards belong to the caller. The executor owns independent
        # readers and may need to wait for a blocked filesystem call.
        for check in self._path_checks.values():
            check.cancel()
        self._path_checks.clear()
        if stop_pool is None:
            self._preflight.shutdown(wait=True, cancel_futures=True)
            self._closer.shutdown(wait=True)
        else:
            stop_pool(self._preflight)
            stop_pool(self._closer, cancel_futures=False)

    def delete(self, name):
        path = self._library_path(name)
        if not path:
            return
        if self._retiring and self._retiring[0] == path:
            self._retiring[1].result()
            self._retiring = None
        check = self._path_checks.pop(path, None)
        if check is not None:
            check.cancel()
            if not check.result.cancelled():
                # Release the reader before removing a file on Windows.
                check.result.result()
        with self._meta:
            self._meta.execute("DELETE FROM libraries WHERE name=?", (name,))
            if not any(os.path.normcase(p) == os.path.normcase(path) for p in self.library_paths()):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                self._initialized.discard(path)

    def rename(self, old_name, new_name):
        with self._meta:
            self._meta.execute("UPDATE libraries SET name=? WHERE name=?", (new_name, old_name))


RESULT_FIELDS = (
    "path", "name", "fmt", "duration", "rate", "channels", "loudness_rms", "brightness",
    "harmonicity", "noisiness", "artist", "descr", "category", "subcategory", "cateid", "library", "keywords",
)


KEYWORDS_SQL = """CASE WHEN json_valid(f.metadata_json) THEN COALESCE(
    json_extract(f.metadata_json, '$.Keywords'), json_extract(f.metadata_json, '$.keywords'),
    json_extract(f.metadata_json, '$.KEYWORDS'), json_extract(f.metadata_json, '$."TXXX:Keywords"'), '')
    ELSE '' END"""


def _field_predicates(fields, where, parameters):
    texts = {"cat": "category", "catid": "cateid", "subcat": "subcategory", "library": "library",
             "path": "path", "name": "name", "artist": "artist", "fmt": "fmt", "tag": "keywords"}
    numbers = {"sr": "rate", "dur": "duration", "bits": "bits", "channels": "channels"}
    alternatives_by_column: dict[str, list[str]] = {}
    for negative, key, value in fields:
        if key == "missing":
            if value.lower() not in ("ucs", "description", "keywords"):
                raise ValueError("Use missing:ucs, missing:description or missing:keywords.")
            field = {"ucs": "f.cateid", "description": "f.descr", "keywords": KEYWORDS_SQL}[value.lower()]
            predicate = f"trim(COALESCE({field},''))=?"
            value = ""
        elif key == "added":
            days = value.lower().removesuffix("d")
            if not days.isdigit() or not 1 <= int(days) <= 36500:
                raise ValueError("Enter days, e.g. added:7d.")
            predicate = "f.added>=datetime('now',?)"
            value = f"-{days} days"
        elif key in texts:
            column = KEYWORDS_SQL if key == "tag" else f"f.{texts[key]}"
            if key in ("cat", "catid", "subcat", "fmt", "library"):
                predicate = f"COALESCE({column},'')=? COLLATE NOCASE"
            else:
                predicate = f"instr(lower(COALESCE({column},'')),lower(?))>0"
        elif key in numbers:
            if key == "channels":
                value = {"mono": "1", "stereo": "2"}.get(value.lower(), value)
            match = re.fullmatch(r"(<=|>=|=|<|>)?(\d+(?:\.\d+)?)(ms|s|khz|hz|k)?", value.lower())
            if not match:
                raise ValueError(f"Invalid {key} condition. Try dur:<2s or sr:>=96k.")
            op, magnitude, unit = match.groups()
            scale = {"ms": 0.001, "khz": 1000, "k": 1000}.get(unit, 1)
            value = float(magnitude) * scale
            predicate = f"CAST(f.{numbers[key]} AS REAL){op or '='}?"
        else:
            # Personal attributes live in the shared workspace, outside the asset index.
            continue
        if negative:
            where.append(f"NOT ({predicate})")
            parameters.append(value)
        elif key in texts or key in ("sr", "channels", "bits") and "=" in predicate and ">" not in predicate and "<" not in predicate:
            alternatives_by_column.setdefault(predicate, []).append(value)
        else:
            where.append(predicate)
            parameters.append(value)
    for predicate, values in alternatives_by_column.items():
        where.append("(" + " OR ".join([predicate] * len(values)) + ")")
        parameters.extend(values)


class LibraryQueries:
    """Query an initialized schema without migration, deduplication or scan recovery."""

    def __init__(self, connection: sqlite3.Connection):
        self.conn = connection

    @staticmethod
    def _searchable_sql(alias="f"):
        fields = ("name", "path", "title", "artist", "descr", "category", "subcategory", "cateid", "library", "metadata_json")
        return "||' '||".join(f"COALESCE({alias}.{field},'')" for field in fields)

    def _folder_clause(self, folder, column, params):
        # The Windows lookup key can fold É to é. SQLite LIKE only folds ASCII.
        # Keep an indexable prefix, then compare the remaining path with the
        # same normalization as the scanner. No schema changes on read-only DBs.
        key = normalize_path(folder)
        if os.name == "nt" and not key.isascii():
            for i, ch in enumerate(key):
                if not ch.isascii() and ch.lower() != ch.upper():
                    if not self.conn.execute("SELECT 1 FROM pragma_function_list WHERE name='se_path_key'").fetchone():
                        self.conn.create_function("se_path_key", 1, normalize_path, deterministic=True)
                    params.extend((_literal_prefix(key[:i]), _folder_pattern(key)))
                    return f"({column} LIKE ? ESCAPE '!' AND se_path_key({column}) LIKE ? ESCAPE '!')"
        params.append(_folder_pattern(folder))
        return f"{column} LIKE ? ESCAPE '!'"

    def live_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM files WHERE is_missing=0").fetchone()[0]

    def get_dir_counts(self, *, include_missing=False):
        counts: dict[str, int] = {}
        cursor = self.conn.execute("SELECT path FROM files" if include_missing else "SELECT path FROM files WHERE is_missing=0")
        cursor.row_factory = None
        windows = os.name == "nt"
        for (path,) in cursor:
            # Most Windows entries have already passed owner normalization.
            # Keep dirname's drive-root, UNC and mixed-separator semantics.
            if windows and path[1:3] == ":\\" and "/" not in path:
                directory = path.rpartition("\\")[0]
                if len(directory) <= 2 or directory.endswith("\\"):
                    directory = os.path.dirname(path)
            else:
                directory = os.path.dirname(path)
            counts[directory] = counts.get(directory, 0) + 1
        return counts

    def get_scan_roots(self, counts=None):
        rows = self.conn.execute("SELECT path FROM scan_roots ORDER BY path").fetchall()
        if rows:
            return [row[0] for row in rows]
        roots: list[str] = []
        directories = self.get_dir_counts() if counts is None else counts
        known = {os.path.normcase(os.path.normpath(path)) for path in directories}
        seen: set[str] = set()
        for directory in sorted(directories):
            key = os.path.normcase(os.path.normpath(directory))
            if key in seen:
                continue
            seen.add(key)
            parent = os.path.dirname(key)
            while parent != key and parent not in known:
                key, parent = parent, os.path.dirname(parent)
            if parent == key:
                roots.append(directory)
        return roots

    def incomplete_scan_candidates(self):
        """Return recovery candidates from SQLite without touching media storage."""
        roots = {
            normalize_path(row[0])
            for row in self.conn.execute(
                "SELECT root FROM scan_sessions WHERE status IN ('running','interrupted','cancelled','failed')"
            )
        }
        # Normal startup has no incomplete files. A single pass avoids one
        # broad prefix scan per registered folder on a large, healthy library.
        if not self.conn.execute(
            """SELECT 1 FROM files WHERE is_missing=0 AND (preview_version<>? OR metadata_version<?)
               AND analysis_state NOT IN ('deferred','unreadable') LIMIT 1""",
            (PREVIEW_VERSION, MIN_FULL_SCAN_VERSION),
        ).fetchone():
            return sorted(roots)
        for row in self.conn.execute("SELECT path FROM scan_roots ORDER BY path"):
            root = normalize_path(row[0])
            if root in roots:
                continue
            params: list[str] = []
            scope = self._folder_clause(row[0], "path", params)
            incomplete = self.conn.execute(
                f"""SELECT 1 FROM files WHERE {scope} AND is_missing=0
                   AND (preview_version<>? OR metadata_version<?)
                   AND analysis_state NOT IN ('deferred','unreadable') LIMIT 1""",
                (*params, PREVIEW_VERSION, MIN_FULL_SCAN_VERSION),
            ).fetchone()
            if incomplete:
                roots.add(root)
        return sorted(roots)

    def has_pending_ucs(self):
        return self.conn.execute(
            f"SELECT 1 FROM files WHERE {_PENDING_UCS} LIMIT 1", (METADATA_VERSION,)
        ).fetchone() is not None

    def _prefer_sequential_read(self) -> bool:
        # A name-ordered scan jumps between wide file rows. Beyond the local
        # mapping this can mean a separate disk read for almost every result.
        mapping = self.conn.execute("PRAGMA mmap_size").fetchone()
        if not mapping or not mapping[0]:
            return False
        pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
        if pages * self.conn.execute("PRAGMA page_size").fetchone()[0] <= mapping[0]:
            return False
        # Count on small indexes. Keep the partial index for mostly missing libraries.
        live_count = "SELECT COUNT(*) FROM files INDEXED BY idx_live_names WHERE is_missing=0"
        live = self.conn.execute(live_count).fetchone()[0]
        return live * 2 >= self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    def _matching_ids(self, paths):
        # Workspace keys use the platform's path casing. SQLite NOCASE handles
        # ASCII letters, including drive names in paths with CJK characters.
        column = "path"
        keys = "SELECT value FROM json_each(?)"
        if os.name == "nt":
            column = "path COLLATE NOCASE"
            if any(not c.isascii() and c.upper() != c.lower() for p in paths if not p.isascii() for c in p):
                self.conn.create_function("path_key", 1, normalize_path, deterministic=True)
                column = "path_key(path)"
            else:
                # Imported rows can still use forward slashes until the next open.
                # Expand only the lookup keys so both spellings use idx_paths_nocase.
                keys = ("WITH paths AS (SELECT value FROM json_each(?)) "
                        "SELECT value FROM paths UNION ALL SELECT replace(value,char(92),'/') FROM paths")
        return f"SELECT id FROM files WHERE {column} IN ({keys})"

    def iter_search(
        self,
        query_text="",
        folder="",
        paths=None,
        *,
        compact=False,
        features=False,
        sort_field="name",
        descending=False,
        filters=AudioFilters(),
        limit=None,
        automation=False,
        local_snapshot=False,
        interactive=False,
        hints=False,
        personal=False,
        personal_paths=None,
        tag_matches=None,
        personal_sort=False,
    ):
        fuzzy_groups = []
        enriched: list[list[tuple[str, list[str]]]] = []
        fields = []
        if interactive:
            groups, excluded, filters, fields = resolved_terms(query_text, filters)
            expression = ""
            if filters.match == "fuzzy":
                fuzzy_groups = groups
            else:
                expressions = []
                for group in groups:
                    parts = []
                    enriched.append([])
                    for term, phrase in group:
                        suffix = "*" if filters.match == "prefix" and not phrase else ""
                        terms = (term,) if phrase else alternatives(term, filters)
                        quoted = ['"' + word.replace('"', '""') + '"' + suffix for word in terms]
                        parts.append("(" + " OR ".join(quoted) + ")" if len(quoted) > 1 else quoted[0])
                        hits = tag_matches(terms, phrase, filters.match) if tag_matches else []
                        enriched[-1].append((parts[-1], hits))
                    expressions.append("(" + " AND ".join(parts) + ")")
                expression = " OR ".join(expressions)
            query = SearchQuery(expression, tuple(excluded), normalize_path(folder) if folder else "")
        else:
            query = parse_search_query(query_text, folder)
        where = ["f.is_missing=0"]
        if personal:
            where.append("personal_match(f.path)")
        parameters: list[Any] = []
        if personal_paths is not None:
            where.append("f.id IN (" + self._matching_ids(personal_paths) + ")")
            parameters.append(json.dumps(personal_paths))
        join = ""
        _field_predicates(fields, where, parameters)
        # For the default first page, walk names in display order and test FTS rowids.
        # Joining FTS directly here would rerun MATCH per index entry. A legacy
        # library can also be queried read-only before its owner creates the index.
        name_index = (
            (limit is not None or (local_snapshot and not query.fts_expression))
            and compact
            and sort_field == "name"
            and not descending
            and personal_paths is None
            and not (query.folder or query.excluded_terms or paths)
            and filters == AudioFilters()
            and self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_live_names' AND tbl_name='files'"
            ).fetchone()
            is not None
        )
        by_name = name_index and limit is not None
        # A rare term would walk the entire name index looking for a full page.
        # Probe at most one page of FTS rowids. Missing files can only reduce
        # the final hit count, and both plans still apply every predicate.
        if by_name and query.fts_expression and not automation and limit > 0:
            by_name = (
                self.conn.execute(
                    "SELECT 1 FROM files_fts WHERE files_fts MATCH ? LIMIT 1 OFFSET ?",
                    (query.fts_expression, limit - 1),
                ).fetchone()
                is not None
            )
        if by_name:
            join = " INDEXED BY idx_live_names"
        elif name_index and limit is None and self._prefer_sequential_read():
            join = " NOT INDEXED"
        if any(hits for group in enriched for _, hits in group):
            # Preserve AND/OR grouping even when only one of the words is a private tag.
            conditions = []
            for group in enriched:
                predicates = []
                for expression, hits in group:
                    sql_part = "SELECT rowid FROM files_fts WHERE files_fts MATCH ?"
                    parameters.append(expression)
                    if hits:
                        sql_part += " UNION " + self._matching_ids(hits)
                        parameters.append(json.dumps(hits))
                    predicates.append("f.id IN (" + sql_part + ")")
                conditions.append("(" + " AND ".join(predicates) + ")")
            where.append("(" + " OR ".join(conditions) + ")")
        elif query.fts_expression:
            if by_name:
                where.append("f.id IN (SELECT rowid FROM files_fts WHERE files_fts MATCH ?)")
            else:
                join = " JOIN files_fts ON files_fts.rowid=f.id"
                where.append("files_fts MATCH ?")
            parameters.append(query.fts_expression)
        if query.folder:
            where.append(self._folder_clause(query.folder, "f.path", parameters))
            if filters.folder_only:
                prefix = os.path.normpath(query.folder).rstrip(os.sep) + os.sep
                where.append("instr(substr(f.path, ?), ?) = 0")
                parameters.extend((len(prefix) + 1, os.sep))
        if filters.ucs_codes:
            # A browser selection also matches libraries tagged with CatID alone.
            category_clause = "f.category = ? COLLATE NOCASE"
            parameters.append(filters.category)
            if filters.subcategory:
                category_clause += " AND f.subcategory = ? COLLATE NOCASE"
                parameters.append(filters.subcategory)
            placeholders = ",".join("?" for _ in filters.ucs_codes)
            where.append(f"(({category_clause}) OR f.cateid COLLATE NOCASE IN ({placeholders}))")
            parameters.extend(filters.ucs_codes)
        elif filters.category:
            where.append("f.category = ? COLLATE NOCASE")
            parameters.append(filters.category)
        for key in (("fmt", "library") if filters.ucs_codes else ("fmt", "library", "subcategory", "cateid")):
            if value := getattr(filters, key):
                where.append(f"f.{key} = ? COLLATE NOCASE")
                parameters.append(value)
        tags = [s.strip() for s in re.split("[,;，；]", filters.keywords) if s.strip()]
        if tags:
            join_tags = " OR " if filters.any_term else " AND "
            where.append("(" + join_tags.join(f"instr(lower({KEYWORDS_SQL}),?) > 0" for _ in tags) + ")")
            parameters.extend(tag.lower() for tag in tags)
        if any(getattr(filters, key) != AUDIO_RANGES[key] for key in ("integrated_lufs", "true_peak", "crest_factor")):
            where.append("f.analysis_state='ready' AND f.analysis_version=?")
            parameters.append(ANALYSIS_VERSION)
        for key, bounds in AUDIO_RANGES.items():
            low, high = getattr(filters, key)
            if (low, high) != bounds:
                column = "loudness_rms" if key == "rms" else key
                where.append(f"f.{column} BETWEEN ? AND ?")
                parameters.extend((low, high))
        if filters.channels:
            where.append("f.channels = ?")
            parameters.append(filters.channels)
        if filters.min_seconds:
            where.append("f.duration >= ?")
            parameters.append(filters.min_seconds)
        if filters.max_seconds:
            where.append("f.duration <= ?")
            parameters.append(filters.max_seconds)
        if paths:
            path_values = tuple(os.path.normpath(path) for path in paths)
            where.append(f"f.path IN ({','.join('?' for _ in path_values)})")
            parameters.extend(path_values)
        searchable = self._searchable_sql()
        if tag_matches and (fuzzy_groups or query.excluded_terms or filters.exclude):
            searchable += "||' '||personal_tags(f.path)"
        if fuzzy_groups:
            self.conn.create_function("near_word", 2, fuzzy_match, deterministic=True)
            fuzzy = []
            for group in fuzzy_groups:
                clauses = []
                for term, phrase in group:
                    terms = (term,) if phrase else alternatives(term, filters)
                    clause = f"instr(lower({searchable}),?)" if phrase else f"near_word({searchable},?)"
                    clauses.append("(" + " OR ".join([clause] * len(terms)) + ")")
                    parameters.extend(word.casefold() for word in terms)
                fuzzy.append("(" + " AND ".join(clauses) + ")")
            where.append("(" + " OR ".join(fuzzy) + ")")
        omissions = list(re.split(r"[,;，；]+", filters.exclude))
        for term in query.excluded_terms:
            if interactive and " " in term:
                # Use the same tokenizer as a positive phrase, including for
                # Dark_Magic and Dark-Magic. Exclusions apply to every group.
                where.append("f.id NOT IN (SELECT rowid FROM files_fts WHERE files_fts MATCH ?)")
                parameters.append('"' + term.replace('"', '""') + '"')
                if tag_matches and (hits := tag_matches((term,), True, filters.match)):
                    where.append("f.id NOT IN (" + self._matching_ids(hits) + ")")
                    parameters.append(json.dumps(hits))
            else:
                omissions.append(term)
        for term in omissions:
            if not term.strip():
                continue
            if interactive:
                where.append(f"instr(lower({searchable}),?)=0")
                parameters.append(term.strip().casefold())
            else:
                where.append(f"LOWER({searchable}) NOT LIKE ?")
                parameters.append(f"%{term.casefold()}%")
        columns = "f.*"
        if hints:
            columns = "f.category,f.subcategory,f.cateid,f.library,f.artist,f.title,f.name,f.descr,f.metadata_json"
        if compact:
            columns = ",".join("f." + field for field in RESULT_FIELDS if field != "keywords")
            columns += f",{KEYWORDS_SQL} AS keywords"
            if features:
                columns += (",f.loudness_peak,f.integrated_lufs,f.true_peak,f.crest_factor,f.spectral_rolloff,"
                            "f.spectral_flatness,f.zero_crossing_rate,f.transient_density,f.log_duration,"
                            "f.analysis_version,f.analysis_state")
            if automation:
                if not features:
                    columns += ",f.analysis_state"
                columns += ",f.mtime_ns,f.source_size"
        if sort_field not in RESULT_FIELDS and not personal_sort:
            raise ValueError("Unknown result column")
        direction = "DESC" if descending else "ASC"
        order_by = KEYWORDS_SQL if sort_field == "keywords" else f"f.{sort_field}"
        if personal_sort:
            order_by = "personal_sort(f.path)"
        sql = f"SELECT {columns} FROM files f{join} WHERE {' AND '.join(where)}"
        if not hints:
            sql += f" ORDER BY {order_by} COLLATE NOCASE {direction}, f.name, f.id"
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        return self.conn.execute(sql, parameters)

    def _search_query(self, query_text="", folder="", paths=None):
        return self.iter_search(query_text, folder, paths).fetchall()

    def search(self, query_text="", folder=""):
        return self._search_query(query_text, folder)

    def search_by_paths(self, paths, query_text=""):
        normalized = list(dict.fromkeys(os.path.normpath(path) for path in paths))
        rows = []
        for start in range(0, len(normalized), 400):
            rows.extend(self._search_query(query_text, paths=normalized[start:start + 400]))
        return sorted(rows, key=lambda row: (str(row["name"] or "").casefold(), normalize_path(row["path"])))

    def get_by_path(self, path):
        return self.conn.execute("SELECT * FROM files WHERE path=?", (os.path.normpath(path),)).fetchone()

    def update_metadata(self, path, fields, *, source_stat=None, expected=None):
        allowed = {"title", "artist", "descr", "category", "subcategory", "cateid", "library", "metadata_json"}
        assignments, values = [], []
        for key, value in fields.items():
            if key in allowed:
                assignments.append(f"{key}=?")
                values.append(value)
        if source_stat is not None:
            assignments.extend(("size=?", "source_size=?", "mtime_ns=?"))
            current = SourceIdentity.from_stat(source_stat)
            values.extend((current.size, *current))
            if expected != current:
                # An in-flight result for the old identity can no longer commit.
                assignments.append("analysis_state=CASE WHEN analysis_state='running' THEN 'pending' ELSE analysis_state END")
        if assignments:
            condition = "path=?"
            values.append(os.path.normpath(path))
            if expected is not None:
                condition += " AND source_size IS ? AND mtime_ns IS ?"
                values.extend(expected)
            with self.conn:
                cursor = self.conn.execute(f"UPDATE files SET {','.join(assignments)} WHERE {condition}", values)
                if expected is not None and not cursor.rowcount:
                    raise ValueError("Library record changed during metadata writing.")

    def feature_statistics(self):
        signature = feature_statistics_signature(self.conn, ANALYSIS_VERSION)
        cached = load_feature_statistics(self.conn, ANALYSIS_VERSION, signature)
        if cached is not None:
            return RobustStatistics(*cached)
        rows = self.conn.execute(
            """SELECT loudness_rms,loudness_peak,brightness,harmonicity,noisiness,
            integrated_lufs,true_peak,crest_factor,spectral_rolloff,spectral_flatness,zero_crossing_rate,
            transient_density,log_duration FROM files
            WHERE is_missing=0 AND analysis_state='ready' AND analysis_version=?""",
            (ANALYSIS_VERSION,),
        ).fetchall()
        statistics = robust_statistics([feature_vector_from_mapping(row) for row in rows])
        save_feature_statistics(self.conn, ANALYSIS_VERSION, signature, statistics.median, statistics.iqr)
        return statistics


class AudioDatabase(LibraryQueries):
    """Stable application adapter around the versioned SQLite library schema."""

    def __init__(self, db_path, *, worker=False, paths_verified=False):
        self.path = db_path
        self.conn = connect(db_path)
        try:
            self._initialize_database(db_path, worker, paths_verified)
        except Exception:
            self.conn.close()
            raise

    def _initialize_database(self, db_path, worker, paths_verified):
        # The owning library already migrated and normalized paths before launching jobs.
        if worker and self.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return
        migrate_library_database(self.conn, db_path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS scan_roots (path TEXT PRIMARY KEY,added TEXT DEFAULT CURRENT_TIMESTAMP)")
        self.conn.commit()
        self._ensure_columns()
        if not paths_verified:
            self._deduplicate_paths()
        # Additive indexes for existing 2.x libraries. No data or format migration.
        if os.name == "nt":
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_paths_nocase ON files(path COLLATE NOCASE)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_live_names ON files(name COLLATE NOCASE, name) WHERE is_missing=0"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_analysis_jobs ON files(analysis_state, is_missing, id)"
        )
        self.conn.commit()

    def queue_outdated_analysis(self, limit: int) -> int:
        """Queue a bounded batch without clearing waveforms or compatible features."""
        return self.conn.execute(
            """UPDATE files SET analysis_state='pending',analysis_error=''
               WHERE id IN (
                   SELECT id FROM files INDEXED BY idx_files_analysis_version
                   WHERE (analysis_version < ? OR analysis_version > ?)
                     AND analysis_state IN ('ready','failed') AND is_missing=0
                   LIMIT ?
               )""",
            (ANALYSIS_VERSION, ANALYSIS_VERSION, limit),
        ).rowcount

    def recover_interrupted_work(self) -> dict[str, int]:
        """Recover process-owned states once during application startup."""
        running = self.conn.execute(
            "UPDATE files SET analysis_state='pending' WHERE analysis_state='running'"
        ).rowcount
        # The UI touches only the first batch. The analysis worker queues
        # the next one after draining the current work.
        stale = self.queue_outdated_analysis(256)
        sessions = self.conn.execute(
            "UPDATE scan_sessions SET status='interrupted',updated_at=CURRENT_TIMESTAMP WHERE status='running'"
        ).rowcount
        self.conn.commit()
        return {"analysis": max(running, 0), "stale": max(stale, 0), "scans": max(sessions, 0)}

    def preserve_scan_requests(self, roots):
        """Give pending update-time requests a recovery record before cancellation."""
        with self.conn:
            self.conn.executemany(
                """INSERT INTO scan_sessions(root,scan_id,status) VALUES(?, '', 'interrupted')
                   ON CONFLICT(root) DO UPDATE SET status='interrupted',updated_at=CURRENT_TIMESTAMP
                   WHERE scan_sessions.status NOT IN ('running','cancelled','interrupted')""",
                [(normalize_path(root),) for root in roots],
            )

    def begin_scan_sessions(self, roots, scan_id):
        rows = [(normalize_path(root), scan_id, "running") for root in roots]
        self.conn.executemany(
            """INSERT INTO scan_sessions(root,scan_id,status,discovered,processed,failed,error,updated_at)
               VALUES(?,?,?,0,0,0,'',CURRENT_TIMESTAMP)
               ON CONFLICT(root) DO UPDATE SET scan_id=excluded.scan_id,status=excluded.status,
               discovered=0,processed=0,failed=0,error='',updated_at=CURRENT_TIMESTAMP""",
            rows,
        )
        self.conn.commit()

    def finish_scan_sessions(self, roots, scan_id, status, discovered, processed, failed, error=""):
        # Retrying the same session id is safe. Release any pending write
        # before waiting, and keep the existing SQLite timeout as the budget.
        rows = [(status, int(discovered), int(processed), int(failed), str(error)[:2000], normalize_path(root), scan_id)
                for root in roots]
        started = time.monotonic()
        for attempt in range(3):
            try:
                with self.conn:
                    self.conn.executemany(
                        """UPDATE scan_sessions SET status=?,discovered=?,processed=?,failed=?,error=?,
                        updated_at=CURRENT_TIMESTAMP WHERE root=? AND scan_id=?""",
                        rows,
                    )
                return
            except sqlite3.OperationalError as exc:
                if (attempt == 2 or time.monotonic() - started >= 5
                        or getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY):
                    raise
                time.sleep(0.05 * (attempt + 1))

    def incomplete_scan_roots(self):
        return [root for root in self.incomplete_scan_candidates() if os.path.isdir(root) or os.path.isfile(root)]

    def scan_targets(self, roots):
        """Restore registered spellings for case-folded recovery keys and repeated drops."""
        targets: dict[str, str] = {}
        for path in roots:
            targets.setdefault(normalize_path(path), os.path.normpath(path))
        if targets and os.name == "nt":
            # If an older profile lists case variants, prefer the earliest registration.
            for (path,) in self.conn.execute("SELECT path FROM scan_roots ORDER BY rowid DESC"):
                key = normalize_path(path)
                if key in targets:
                    targets[key] = path
        return list(targets.values())

    def _ensure_columns(self):
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(files)").fetchall()}
        for column, declaration in _COMPAT_COLUMNS.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE files ADD COLUMN {column} {declaration}")
        self.conn.commit()

    def _deduplicate_paths(self):
        if _paths_are_canonical(self.conn):
            return

        seen = set()
        to_delete = []
        to_update = []
        for row_id, path in self.conn.execute("SELECT id,path FROM files ORDER BY id"):
            normalized = os.path.normpath(path)
            if normalized in seen:
                to_delete.append((row_id,))
            else:
                seen.add(normalized)
                if normalized != path:
                    to_update.append((normalized, row_id))
        if to_update or to_delete:
            # A later row can already own the canonical spelling. Keep the
            # original lowest-id rule without violating UNIQUE(path) halfway.
            with self.conn:
                self.conn.executemany("DELETE FROM files WHERE id=?", to_delete)
                self.conn.executemany("UPDATE files SET path=? WHERE id=?", to_update)

    def upsert(self, item):
        self.upsert_many([item])

    def upsert_many(self, items):
        statement = """INSERT INTO files (path,name,size,fmt,duration,rate,channels,bits,
            title,artist,descr,category,subcategory,cateid,library,artwork,
            waveform_data,loudness_rms,loudness_peak,brightness,harmonicity,noisiness,metadata_json,
            mtime_ns,source_size,analysis_version,metadata_version,last_seen_scan,is_missing,
            integrated_lufs,true_peak,crest_factor,spectral_rolloff,spectral_flatness,zero_crossing_rate,
            transient_density,log_duration,preview_version,analysis_state,analysis_error)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET name=excluded.name,size=excluded.size,fmt=excluded.fmt,
            duration=excluded.duration,rate=excluded.rate,channels=excluded.channels,bits=excluded.bits,
            title=excluded.title,artist=excluded.artist,descr=excluded.descr,
            category=excluded.category,subcategory=excluded.subcategory,cateid=excluded.cateid,
            library=excluded.library,artwork=excluded.artwork,
            waveform_data=excluded.waveform_data,loudness_rms=excluded.loudness_rms,
            loudness_peak=excluded.loudness_peak,brightness=excluded.brightness,
            harmonicity=excluded.harmonicity,noisiness=excluded.noisiness,
            metadata_json=excluded.metadata_json,mtime_ns=excluded.mtime_ns,source_size=excluded.source_size,
            analysis_version=excluded.analysis_version,metadata_version=excluded.metadata_version,
            last_seen_scan=excluded.last_seen_scan,is_missing=0,integrated_lufs=excluded.integrated_lufs,
            true_peak=excluded.true_peak,crest_factor=excluded.crest_factor,spectral_rolloff=excluded.spectral_rolloff,
            spectral_flatness=excluded.spectral_flatness,zero_crossing_rate=excluded.zero_crossing_rate,
            transient_density=excluded.transient_density,log_duration=excluded.log_duration,
            preview_version=excluded.preview_version,analysis_state=excluded.analysis_state,
            analysis_error=excluded.analysis_error"""
        rows = []
        for item in items:
            rows.append((
                item["path"], item["name"], item["size"], item["fmt"], item["dur"], item["rate"],
                item["ch"], item["bits"], item.get("title", ""), item.get("artist", ""),
                item.get("descr", ""), item.get("cat", ""), item.get("subcat", ""),
                item.get("cateid", ""), item.get("library", ""), item.get("art", 0),
                item.get("waveform", "[]"), item.get("loudness_rms", -999), item.get("loudness_peak", -999),
                item.get("brightness", -1), item.get("harmonicity", -1), item.get("noisiness", -1),
                item.get("metadata_json", ""), item.get("mtime_ns", 0), item.get("source_size", item["size"]),
                item.get("analysis_version", 0), item.get("metadata_version", 1),
                item.get("last_seen_scan", ""), 0, item.get("integrated_lufs"), item.get("true_peak"),
                item.get("crest_factor"), item.get("spectral_rolloff"), item.get("spectral_flatness"),
                item.get("zero_crossing_rate"), item.get("transient_density"), item.get("log_duration"),
                item.get("preview_version", 0), item.get("analysis_state", "pending"),
                item.get("analysis_error", ""),
            ))
        if rows:
            self.conn.executemany(statement, rows)
            self.conn.commit()

    def add_discovered(self, placeholder_rows, scan_id):
        # Incomplete headers must not enter the audio decoder after a stop or crash.
        with self.conn:
            self.conn.executemany(
                """INSERT INTO files(path,name,size,source_size,mtime_ns,fmt,last_seen_scan,
                   analysis_state,rate,duration,channels,bits,waveform_data)
                   VALUES(?,?,?,?,?,?,?,'indexing',0,0,0,'','[]') ON CONFLICT(path) DO NOTHING""",
                ((path, os.path.basename(path), size, size, stamp, os.path.splitext(path)[1][1:].upper(), scan_id)
                 for path, size, stamp in placeholder_rows),
            )

    def defer_discovery(self, scan_id):
        with self.conn:
            self.conn.execute(
                "UPDATE files SET analysis_state='deferred' WHERE last_seen_scan=? AND analysis_state='indexing'",
                (scan_id,),
            )

    def record_probe_errors(self, failures, scan_id):
        # Preserve existing indexed metadata if a replacement file was unreadable.
        with self.conn:
            self.conn.executemany(
                """UPDATE files SET last_seen_scan=?,is_missing=0,
                   analysis_error=?,analysis_state='unreadable'
                   WHERE path=?""",
                ((scan_id, reason, path) for path, stage, reason in failures if stage == "probe"),
            )

    def scan_state(self, path):
        return self.conn.execute(
            "SELECT source_size,mtime_ns,analysis_version,metadata_version,preview_version,analysis_state FROM files WHERE path=?",
            (os.path.normpath(path),),
        ).fetchone()

    def pending_ucs_batch(self, after_id, scan_id=None):
        # A recovery includes individually dropped files, even with no registered roots.
        sql = f"""SELECT id,path,source_size,mtime_ns,category,subcategory,cateid,library,metadata_json
                  FROM files WHERE id>? AND {_PENDING_UCS}"""
        params = [after_id, METADATA_VERSION]
        if scan_id is not None:
            sql += " AND last_seen_scan=?"
            params.append(scan_id)
        return self.conn.execute(sql + " ORDER BY id LIMIT 128", params).fetchall()

    def apply_ucs_batch(self, batch):
        changed = []
        with self.conn:
            for row, values in batch:
                previous = tuple(row[key] for key in ("category", "subcategory", "cateid", "library", "metadata_json"))
                # Skip the FTS trigger when only the reader version changed.
                assignments = "metadata_version=?"
                params = [METADATA_VERSION]
                if values != previous:
                    assignments += ",category=?,subcategory=?,cateid=?,library=?,metadata_json=?"
                    params.extend(values)
                updated = self.conn.execute(
                    f"""UPDATE files SET {assignments} WHERE id=? AND path=? AND {_PENDING_UCS}
                        AND source_size IS ? AND mtime_ns IS ?
                        AND category IS ? AND subcategory IS ? AND cateid IS ? AND library IS ? AND metadata_json IS ?""",
                    (*params, row["id"], row["path"], METADATA_VERSION, row["source_size"], row["mtime_ns"], *previous),
                )
                if updated.rowcount and values != previous:
                    changed.append(row["path"])
        return changed

    def scan_states(self, roots=None, *, cancelled=None, files_only=False):
        sql = """SELECT path,source_size,mtime_ns,analysis_version,metadata_version,preview_version,analysis_state,
                 is_missing,CASE WHEN analysis_state='unreadable' THEN analysis_error END AS probe_error FROM files"""
        params: list[str] = []
        if roots is not None:
            if not roots:
                return {}
            # Bound SQL complexity without loading unrelated folders into memory.
            if files_only:
                keys = [normalize_path(root) for root in roots]
                sql += " WHERE id IN (" + self._matching_ids(keys) + ")"
                params.append(json.dumps(keys))
            elif len(roots) > 16:
                result = {}
                for start in range(0, len(roots), 16):
                    if cancelled and cancelled():
                        break
                    result.update(self.scan_states(roots[start:start + 16], cancelled=cancelled))
                return result
            else:
                clauses = []
                for root in roots:
                    params.append(os.path.normpath(root))
                    scope = self._folder_clause(root, "path", params)
                    clauses.append("SELECT rowid FROM files WHERE path = ? COLLATE NOCASE")
                    clauses.append(f"SELECT rowid FROM files WHERE {scope}")
                # Match against the covering path index first. NOCASE and LIKE
                # would otherwise scan every wide row, including its waveform.
                sql += " WHERE rowid IN (" + " UNION ALL ".join(clauses) + ")"
        result = {}
        for row in self.conn.execute(sql, params):
            if cancelled and cancelled():
                break
            result[normalize_path(row["path"])] = row
        return result

    def finish_recovery(self, roots, unseen):
        """Only untouched paths under verified roots can become missing.

        A recovery already has the indexed snapshot. Avoid rewriting every
        unchanged row in a large library on every restart.
        """
        prefixes = tuple(normalize_path(root).rstrip(os.sep) + os.sep for root in roots if os.path.isdir(root))
        if not prefixes or not unseen:
            return 0
        with self.conn:
            count = self.conn.executemany(
                "UPDATE files SET is_missing=1 WHERE path=? AND source_size IS ? AND mtime_ns IS ? AND is_missing=0",
                ((row["path"], row["source_size"], row["mtime_ns"]) for key, row in unseen.items()
                 if not row["is_missing"] and key.startswith(prefixes)),
            ).rowcount
        return max(0, count)

    def touch_scan(self, path, scan_id):
        self.conn.execute(
            "UPDATE files SET last_seen_scan=?,is_missing=0 WHERE path=?", (scan_id, os.path.normpath(path))
        )

    def touch_scan_many(self, paths, scan_id, commit=False):
        self.conn.executemany(
            "UPDATE files SET last_seen_scan=?,is_missing=0 WHERE path=?",
            [(scan_id, os.path.normpath(path)) for path in paths],
        )
        if commit:
            self.conn.commit()

    def queue_analysis(self, path):
        self.conn.execute(
            "UPDATE files SET analysis_state='pending',analysis_error='' WHERE path=?", (os.path.normpath(path),)
        )

    def has_pending_analysis(self) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM files WHERE is_missing=0 AND analysis_state='pending' LIMIT 1"
        ).fetchone() is not None

    _ANALYSIS_COLUMNS = (
        "path,source_size,mtime_ns, "
        "CASE WHEN duration <= 300 THEN round(duration * rate) * channels * 4 END AS decoded_bytes, "
        "round(min(duration, 300) * rate) * (channels * 4 + 10) AS working_bytes"
    )

    def analysis_queue_bounds(self):
        # Both aggregates use the narrow analysis index. No open cursor or
        # read snapshot has to survive a decode or a playback pause.
        return self.conn.execute(
            "SELECT count(*), max(id) FROM files WHERE analysis_state='pending' AND is_missing=0"
        ).fetchone()

    def analysis_page(self, after_id, last_id, limit):
        start = "" if after_id is None else "AND id>?"
        args = (last_id, limit) if after_id is None else (after_id, last_id, limit)
        return self.conn.execute(
            f"SELECT id,{self._ANALYSIS_COLUMNS} FROM files WHERE analysis_state='pending' "
            f"AND is_missing=0 {start} AND id<=? ORDER BY id LIMIT ?",
            args,
        ).fetchall()

    def analysis_priorities(self, paths, after_id, last_id):
        # Resolve the UI's original spellings using the path index. Only a
        # Unicode case mismatch on Windows needs the normalized fallback.
        column = "path COLLATE NOCASE" if os.name == "nt" else "path"
        sql = f"SELECT id,{self._ANALYSIS_COLUMNS} FROM files WHERE id>? AND id<=? AND analysis_state='pending' AND is_missing=0"
        rows = self.conn.execute(
            sql + f" AND id IN (SELECT id FROM files WHERE {column} IN (SELECT value FROM json_each(?)))",
            (after_id, last_id, json.dumps(list(paths.values()))),
        ).fetchall()
        if os.name == "nt" and len(rows) < len(paths):
            found = {normalize_path(row["path"]) for row in rows}
            missing = [key for key in paths if key not in found and not key.isascii()]
            if missing:
                rows.extend(self.conn.execute(
                    sql + " AND id IN (" + self._matching_ids(missing) + ")",
                    (after_id, last_id, json.dumps(missing)),
                ))
        return rows

    def iter_pending_analysis(self, *, include_decode_size=False):
        columns = self._ANALYSIS_COLUMNS if include_decode_size else "path,source_size,mtime_ns"
        return self.conn.execute(
            f"SELECT {columns} FROM files "
            "WHERE is_missing=0 AND analysis_state='pending' ORDER BY id"
        )

    def pending_analysis(self):
        return self.iter_pending_analysis().fetchall()

    def claim_analysis(self, jobs):
        claimed = []
        with self.conn:
            for job in jobs:
                cursor = self.conn.execute(
                    "UPDATE files SET analysis_state='running',analysis_error='' "
                    "WHERE path=? AND source_size IS ? AND mtime_ns IS ? "
                    "AND is_missing=0 AND analysis_state='pending'",
                    job,
                )
                if cursor.rowcount:
                    claimed.append(job)
        return claimed

    def restore_running_analysis(self, jobs):
        with self.conn:
            self.conn.executemany(
                "UPDATE files SET analysis_state='pending' "
                "WHERE path=? AND source_size IS ? AND mtime_ns IS ? AND analysis_state='running'",
                jobs,
            )

    def publish_waveform(self, path, size, mtime_ns, waveform):
        with self.conn:
            return self.conn.execute(
                """UPDATE files SET waveform_data=? WHERE path=? AND source_size IS ? AND mtime_ns IS ?
                   AND is_missing=0 AND analysis_state='running'""",
                (waveform, path, size, mtime_ns),
            ).rowcount > 0

    def update_analysis(self, path, size, mtime_ns, features=None, error="", *, waveform_data=None):
        with self.conn:
            return self._write_analysis((path, size, mtime_ns), features, error, waveform_data)

    def update_analysis_batch(self, updates):
        """Commit completed claims together without holding a transaction over source I/O."""
        with self.conn:
            return [self._write_analysis(*update) for update in updates]

    def _write_analysis(self, identity, features, error, waveform_data):
        # Check the claim in the UPDATE itself. A newer scan can replace the
        # row while this worker is still reading the previous file.
        condition = " WHERE path=? AND source_size IS ? AND mtime_ns IS ? AND analysis_state='running'"
        if error:
            cursor = self.conn.execute(
                "UPDATE files SET analysis_state='failed',analysis_version=?,analysis_error=?" + condition,
                (ANALYSIS_VERSION, error[:2000], *identity),
            )
        else:
            cursor = self.conn.execute(
                """UPDATE files SET loudness_rms=?,loudness_peak=?,brightness=?,harmonicity=?,noisiness=?,
                integrated_lufs=?,true_peak=?,crest_factor=?,spectral_rolloff=?,spectral_flatness=?,
                zero_crossing_rate=?,transient_density=?,log_duration=?,analysis_version=?,
                waveform_data=COALESCE(?,waveform_data),analysis_state='ready',analysis_error=''"""
                + condition,
                (
                    features.rms_db,
                    features.peak_db,
                    features.brightness,
                    features.harmonicity,
                    features.noisiness,
                    features.integrated_lufs,
                    features.true_peak_db,
                    features.crest_factor_db,
                    features.spectral_rolloff,
                    features.spectral_flatness,
                    features.zero_crossing_rate,
                    features.transient_density,
                    features.log_duration,
                    ANALYSIS_VERSION,
                    waveform_data,
                    *identity,
                ),
            )
        return bool(cursor.rowcount)

    def finish_scan(self, roots, scan_id):
        missing = 0
        for root in roots:
            if os.path.isdir(root):
                params: list[str] = []
                scope = self._folder_clause(root, "path", params)
                cursor = self.conn.execute(
                    "UPDATE files SET is_missing=1 WHERE rowid IN "
                    f"(SELECT rowid FROM files WHERE {scope}) AND last_seen_scan<>? AND is_missing=0",
                    (*params, scan_id),
                )
                missing += max(cursor.rowcount, 0)
        self.conn.commit()
        return missing

    def total_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    def add_scan_root(self, path):
        self.conn.execute("INSERT OR IGNORE INTO scan_roots(path) VALUES(?)", (os.path.normpath(path),))
        self.conn.commit()

    def folder_file_count(self, path: str) -> int:
        # The removal prompt counts all index rows it will remove, including missing files.
        params: list[str] = []
        scope = self._folder_clause(path, "path", params)
        return self.conn.execute(f"SELECT COUNT(*) FROM files WHERE {scope}", params).fetchone()[0]

    def remove_scan_root(self, path):
        normalized = os.path.normpath(path)
        params: list[str] = []
        scope = self._folder_clause(normalized, "path", params)
        with self.conn:
            roots = [row[0] for row in self.conn.execute("SELECT path FROM scan_roots")
                     if normalize_path(row[0]) == normalize_path(normalized)]
            self.conn.executemany("DELETE FROM scan_roots WHERE path=?", [(root,) for root in roots])
            self.conn.execute(f"DELETE FROM scan_roots WHERE {scope}", params)
            self.conn.execute(
                "DELETE FROM scan_sessions WHERE root=? OR root LIKE ? ESCAPE '!'",
                (normalize_path(normalized), _folder_pattern(normalize_path(normalized))),
            )
            self.conn.execute(f"DELETE FROM files WHERE {scope}", params)

    def clear(self):
        self.conn.execute("DELETE FROM files")
        self.conn.execute("DELETE FROM scan_roots")
        self.conn.execute("DELETE FROM scan_sessions")
        self.conn.commit()
