"""Cancellation-aware library queries. Only plain request/result data crosses threads."""

import json
import logging
import os
import re
import sqlite3
import string
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf
from PySide6.QtCore import QObject, Signal

from soundexplorer_core.analysis import (
    FEATURE_WEIGHTS,
    compute_features,
    feature_vector_from_mapping,
    wave_channel_mask,
)
from soundexplorer_core.events import DEFAULT_REGIONS, RegionSettings
from soundexplorer_core.maintenance import changed_roots
from soundexplorer_core.safety import error_code, recovery_advice
from soundexplorer_core.search_language import alternatives, extract_fields, fuzzy_match, phrase_pattern, resolved_terms
from soundexplorer_core.source_identity import result_path_key as _result_path_key
from soundexplorer_core.storage import (
    KEYWORDS_SQL,
    RESULT_FIELDS,
    AudioFilters,
    LibraryQueries,
    is_network_path,
    normalize_path,
)
from soundexplorer_core.take_query import split_take_query

from .analysis_io import AnalysisReads
from .search_results import (
    _STRIDE,
    PAGE_SIZE,
    CompactRows,
    FolderIndex,
    SearchResult,
    SingleLibrarySources,
    _PagedRecords,
)
from .search_results import (
    RELEASE_BATCH_SIZE as RELEASE_BATCH_SIZE,
)
from .segment_search import similar_segments
from .take_index import filter_takes

_AUDIO_START = RESULT_FIELDS.index("rate")
_TEXT_START = RESULT_FIELDS.index("artist")


@dataclass(frozen=True)
class SearchRequest:
    databases: tuple[str, ...]
    text: str = ""
    folder: str = ""
    collection: tuple[str, ...] | None = None
    favorites: frozenset[str] | None = None
    sort_field: str = "name"
    descending: bool = False
    reference: str | None = None
    filters: AudioFilters = AudioFilters()
    reference_bounds: tuple[int, int] | None = None
    external_reference: bool = False
    weights: Mapping[str, float] | None = None
    workspace: str | None = None
    region_settings: RegionSettings = DEFAULT_REGIONS
    take_cache: Path | None = None
    reads: AnalysisReads | None = None
    segment: bool = False
    segment_cache: Path | None = None
    segment_deduplicate: bool = True
    loop_index_dir: str | None = None


def connect(path, cancel, *, statistics=False):
    # The persisted statistics cache is the only write performed by similarity search.
    mode = "rw" if statistics else "ro"
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.set_progress_handler(lambda: int(cancel.is_set()), 1000)
    return db


def _map_local_snapshot(db, path):
    # Startup search and recovery read the same wide rows concurrently.
    # Keep file-backed views local to each read-only connection.
    if sys.maxsize <= 2**32 or is_network_path(path):
        return False
    db.execute("PRAGMA mmap_size=536870912")  # up to 512 MiB of file-backed pages
    return True


def _result_cursor(cursor):
    # SQLite values are scalars. CPython can leave these mappings out of its
    # cyclic garbage collector, unlike 100k live sqlite3.Row wrappers.
    # Older databases may preserve uppercase identifiers. Keep lookup by
    # the lower-case result field names used by the model.
    columns = tuple(field[0].lower() for field in cursor.description)
    cursor.row_factory = lambda _, values: dict(zip(columns, values))
    return cursor


def _reference_features(request, cancel):
    with sf.SoundFile(request.reference) as reader:
        start, end = request.reference_bounds or (0, reader.frames)
        if not 0 <= start < end <= reader.frames:
            raise ValueError("The reference range is no longer available.")
        reader.seek(start)
        # Use the same analysis horizon as the library index.
        frames = min(end - start, 300 * reader.samplerate)
        audio = reader.read(frames, dtype="float32", always_2d=True)
        if len(audio) != frames:
            raise ValueError("Could not read the entire reference range.")
        return compute_features(
            audio, reader.samplerate, channel_mask=wave_channel_mask(reader), cancelled=cancel.is_set,
        )


def similarity_distances(matrix, target, weights_by_name, stats, cancel, *, supplied=False):
    # Normalize each feature across unique candidates. Keep only one column of
    # scratch space and check for cancellation between percentile calculations.
    energy = np.zeros(len(matrix))
    weights = np.zeros(len(matrix))
    common = np.zeros(len(matrix), dtype=np.int32)
    for j, name in enumerate(FEATURE_WEIGHTS):
        if cancel.is_set():
            return None
        value = target[j]
        if not np.isfinite(value) or stats and stats.median and name not in stats.median:
            continue
        column = matrix[:, j]
        valid = np.isfinite(column)
        if not valid.any():
            continue
        if stats and stats.median:
            spread = stats.iqr.get(name, 1.0)
        else:
            low, high = np.percentile(column[valid], [25, 75])
            spread = high - low if high - low > 1e-9 else 1.0
        weight = (weights_by_name or FEATURE_WEIGHTS).get(name, FEATURE_WEIGHTS[name])
        if supplied:
            # A little dither in quiet gaps can add thousands of zero crossings
            # and false transients. Bound each feature's influence on this match.
            if name == "integrated_lufs":
                spread = max(spread, 12.0)
                weight *= .1
            if name in ("zero_crossing_rate", "transient_density"):
                weight *= .5
        delta = (column[valid] - value) / spread
        if supplied:
            delta = delta / np.hypot(1., delta / 2.)
        common += valid
        weights[valid] += weight
        energy[valid] += weight * delta ** 2
    distances = np.full(len(matrix), np.inf)
    valid = (common >= 5) & (weights > 0)
    distances[valid] = np.sqrt(energy[valid] / weights[valid])
    return distances


def _similarity_order(rows, request, cancel):
    if not request.external_reference and len(rows) < 2:
        raise ValueError("At least two files are required for similarity search.")
    if not rows:
        raise ValueError("There are no files to compare in this scope.")
    selected = None
    key = normalize_path(request.reference)
    columns = tuple(FEATURE_WEIGHTS)
    matrix = np.empty((len(rows), len(columns)), dtype=np.float64)
    for i, row in enumerate(rows):
        if cancel.is_set():
            return []
        # Older brightness values were normalized to the source Nyquist frequency.
        if row.get("analysis_version") == 3 and row["brightness"] is not None and row["brightness"] >= 0:
            row["brightness"] = min(100, row["brightness"] * row["rate"] / 48000)
        vector = feature_vector_from_mapping(row)
        matrix[i] = [getattr(vector, name) for name in columns]
        if not request.external_reference and _result_path_key(row["path"]) == key:
            selected = i
    if request.external_reference or request.reference_bounds:
        target = _reference_features(request, cancel)
    elif selected is not None:
        target = feature_vector_from_mapping(rows[selected])
    else:
        raise ValueError("Reference file is outside the search scope.")
    if len(target.valid_values()) < 5:
        raise ValueError("The selected file has too few valid features for similarity search.")
    stats = None
    if request.collection is None and len(request.databases) == 1:
        with closing(connect(request.databases[0], cancel, statistics=True)) as db:
            stats = LibraryQueries(db).feature_statistics()
    values = np.array([getattr(target, name) for name in columns], dtype=float)
    distances = similarity_distances(matrix, values, request.weights, stats, cancel)
    if distances is None:
        return []
    valid = np.isfinite(distances)
    scores = []
    for i, row in enumerate(rows):
        if cancel.is_set():
            return []
        distance = float(distances[i])
        if not valid[i] and feature_vector_from_mapping(row) == target:
            distance = 0.0
        row["distance"] = distance
        scores.append((i != selected, distance, row["path"].casefold(), i))
    return [rows[i] for *_, i in sorted(scores)]


def _rank_matches(rows, request, cancel, notes):
    groups, _, _, _ = resolved_terms(request.text, request.filters)
    terms = {term.lower(): 1.0 for group in groups for term, _ in group}
    for term in list(terms):
        for alias in alternatives(term, request.filters):
            terms.setdefault(alias.lower(), 0.6)
    # Use the same field weights for every library, even if their sizes differ.
    weights = {"name": 10, "descr": 8, "keywords": 7, "category": 5, "subcategory": 5, "cateid": 5,
               "library": 3, "artist": 2, "path": 0.3}
    for row in rows:
        if cancel.is_set():
            return
        score = 0.0
        for column, weight in weights.items():
            value = (row[column] or "").lower()
            if value:
                score += weight * sum(factor for word, factor in terms.items() if word in value)
        if notes:
            tags = notes.get(_result_path_key(row["path"]), EMPTY_NOTE)[2].casefold()
            score += 11 * sum(factor for word, factor in terms.items() if word in tags)
        row["relevance"] = score
    rows.sort(key=lambda r: (-r["relevance"], r["name"].casefold(), r["path"].casefold()))


EMPTY_NOTE = (0, "", "", False)
NOTE_FIELDS = {"rating": 0, "color": 1, "personal": 2}


def _tag_matcher(notes, cancel):
    tagged = [(p, tags.casefold()) for p, (_, _, tags, _) in notes.items() if tags]
    if not tagged:
        return None
    cache = {}

    def matches(terms, phrase, mode):
        key = (terms, phrase, mode)
        if key not in cache:
            if phrase:
                expr = re.compile(phrase_pattern(terms[0].casefold()))
            else:
                suffix = r"(?![^\W_])" if mode == "exact" else ""
                words = "|".join(re.escape(term.casefold()) for term in terms)
                expr = re.compile(r"(?<![^\W_])(?:" + words + ")" + suffix)
            cache[key] = [path for path, tags in tagged if not cancel.is_set() and expr.search(tags)]
        return cache[key]

    return matches


def _personal_filter(request, cancel, notes):
    fields = extract_fields(request.text)[1]
    keys = {"rating", "color", "personal", "hidden", "used", "heard"}
    conditions = [(neg, k, v.casefold()) for neg, k, v in fields if k in keys]
    if not request.workspace:
        if conditions:
            raise ValueError("Personal filters require a workspace.")
        return None, None
    with closing(connect(request.workspace, cancel)) as db:
        db.execute("BEGIN")
        notes.update((row[0], row[1:]) for row in db.execute("SELECT path,rating,color,tags,hidden FROM notes"))
        if not conditions:
            hidden = {path for path, note in notes.items() if note[3]}
            return ((lambda path: _result_path_key(path) not in hidden) if hidden else None), None
        history = {}
        for neg, key, value in conditions:
            if key in ("used", "heard", "hidden") and value not in ("yes", "no", "all"):
                raise ValueError(f"Use {key}:yes or {key}:no.")
            if key in ("used", "heard"):
                comparison = "=" if key == "heard" else "<>"
                history[key] = {r[0] for r in db.execute(
                    f"SELECT DISTINCT path FROM usage_log WHERE action{comparison}'Audition'"
                )}
            if key == "rating" and not re.fullmatch(r"(?:[<>]=?|=)?[0-5]", value):
                raise ValueError("Use rating:>=4 or a rating from 0 to 5.")
    if not any(k == "hidden" for _, k, _ in conditions):
        conditions.append((False, "hidden", "no"))

    colors = {value for neg, key, value in conditions if key == "color" and not neg}

    def matches(path):
        rating, color, tags, hidden = notes.get(path, EMPTY_NOTE)
        for neg, key, value in conditions:
            if key == "rating":
                n = int(value[-1])
                match = {"": rating == n, "=": rating == n, ">": rating > n, "<": rating < n,
                         ">=": rating >= n, "<=": rating <= n}[value[:-1]]
            elif key == "personal":
                match = value in tags.casefold()
            elif key == "color":
                match = color.casefold() == value if neg else color.casefold() in colors
            else:
                flag = bool(hidden) if key == "hidden" else path in history[key]
                match = value == "all" or flag == (value == "yes")
            if match == neg:
                return False
        return True

    # Positive filters usually target a small set of annotated sounds. Look
    # those up by index instead of calling Python once per file in the library.
    if not history and not matches(None):
        return None, [path for path in notes if not cancel.is_set() and matches(path)]
    return (lambda path: matches(_result_path_key(path))), None


def run_search(request, cancel, first_page=None, *, progress=None):
    if request.segment:
        return _search_segments(request, cancel)
    text, takes = split_take_query(request.text)
    if takes is None:
        return _search_files(request, cancel, first_page)
    # Reuse the compact file snapshot but never publish unfiltered rows.
    result = _search_files(replace(request, text=text), cancel, lambda page: None)
    if result is None or cancel.is_set():
        return None
    return filter_takes(result, request, takes, cancel, first_page, progress)


def _search_segments(request, cancel):
    """Run the normal file scope first, then expand each file into Takes.

    Segment search deliberately publishes one complete snapshot.  A segment
    row is still backed by its original file path, so the existing preview and
    authorization checks remain the source of truth.
    """

    if not request.reference:
        raise ValueError("Choose a reference file or Clip range for segment search.")
    scope_request = replace(
        request,
        reference=None,
        reference_bounds=None,
        external_reference=False,
        segment=False,
        segment_cache=None,
    )
    files = _search_files(scope_request, cancel, None)
    if files is None or cancel.is_set():
        return None
    rows = list(files.rows)
    if not rows:
        return SearchResult([], {}, {}, files.unavailable, files.notes)
    bounds = request.reference_bounds
    if bounds is None:
        try:
            with sf.SoundFile(request.reference) as reader:
                bounds = (0, reader.frames)
        except (OSError, sf.SoundFileError) as exc:
            raise ValueError("The reference range is no longer available.") from exc
    candidates = similar_segments(
        (request.reference, bounds[0], bounds[1]),
        rows,
        region_settings=request.region_settings,
        cache=request.segment_cache or request.take_cache,
        weights=request.weights,
        cancel=cancel,
        deduplicate=request.segment_deduplicate,
    )
    positions = {row["segment_id"]: i for i, row in enumerate(candidates)}
    sources = {}
    for row in candidates:
        key = _result_path_key(row["path"])
        if isinstance(files.sources, SingleLibrarySources):
            source = files.sources.library
        else:
            source = files.sources.get(key, "")
            if not source:
                source = request.databases[0] if len(request.databases) == 1 else ""
        sources[row["segment_id"]] = source
    return SearchResult(candidates, positions, sources, files.unavailable, files.notes)


def _search_files(request, cancel, first_page):
    notes = {}
    personal, personal_paths = _personal_filter(request, cancel, notes)
    tag_matches = _tag_matcher(notes, cancel) if request.text or request.filters.exclude else None
    sort_index = NOTE_FIELDS.get(request.sort_field)

    def note_value(path, index):
        return notes.get(_result_path_key(path), EMPTY_NOTE)[index]

    rank = request.filters.relevance and bool(request.text)
    # Preserve the complete-snapshot contract for favorites and globally sorted results.
    if (
        request.collection is not None
        or request.reference
        or request.favorites is not None
        or rank
        or len(request.databases) != 1
    ):
        first_page = None
    rows = []
    positions = {}
    sources = {}
    unavailable = []
    single = len(request.databases) == 1
    lazy_rows = False
    pages = []
    page_values = []
    collection = request.collection
    if request.favorites is not None:
        # Workspace keys are normalized, while collection paths keep their indexed spelling.
        if collection is not None:
            collection = tuple(p for p in collection if normalize_path(p) in request.favorites)
        elif personal_paths is not None:
            personal_paths = [p for p in personal_paths if p in request.favorites]
        else:
            personal_paths = list(request.favorites)
    reference = request.reference

    def collect(batch):
        previous_audio = None
        shared_text = {}
        for row in batch:
            key = _result_path_key(row[0]) if lazy_rows else normalize_path(row["path"])
            position = len(rows)
            if positions.setdefault(key, position) == position:
                if not single:
                    sources[key] = path
                if lazy_rows:
                    # Repeated takes can be interleaved with unique descriptions.
                    # Bound the text pool to one fetch and audio to one neighbour.
                    text = row[_TEXT_START:]
                    audio = row[_AUDIO_START:_TEXT_START]
                    if audio != previous_audio:
                        previous_audio = audio
                    # Retaining a Python tuple for every hit triggers full collections
                    # during scrolling. Only the current fetch needs per-row tuples.
                    page_values.extend(row[:_AUDIO_START])
                    page_values.extend(previous_audio)
                    page_values.extend(shared_text.setdefault(text, text))
                    if len(page_values) == PAGE_SIZE * _STRIDE:
                        pages.append(tuple(page_values))
                        page_values.clear()
                    row = position
                rows.append(row)
            elif reference and not single:
                previous = rows[positions[key]]
                if (row.get("analysis_version") or 0) > (previous.get("analysis_version") or 0):
                    rows[positions[key]] = row
                    sources[key] = path

    for path in request.databases:
        if cancel.is_set():
            return None
        try:
            connection = connect(path, cancel)
        except sqlite3.OperationalError as exc:
            if single or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CANTOPEN:
                raise
            unavailable.append(path)
            continue
        with closing(connection) as db:
            if personal:
                db.create_function("personal_match", 1, personal)
            if sort_index is not None:
                db.create_function("personal_sort", 1, lambda p: note_value(p, sort_index))
            if tag_matches:
                db.create_function("personal_tags", 1, lambda p: note_value(p, 2))
            local_reader = first_page is not None and _map_local_snapshot(db, path)
            queries = LibraryQueries(db)
            groups = (
                (None,) if collection is None else (collection[i : i + 400] for i in range(0, len(collection), 400))
            )
            for group in groups:
                if cancel.is_set():
                    return None
                options = dict(
                    filters=request.filters,
                    interactive=True,
                    personal=bool(personal),
                    personal_paths=personal_paths,
                    tag_matches=tag_matches,
                    personal_sort=sort_index is not None,
                    compact=True,
                    features=bool(reference),
                    sort_field=request.sort_field,
                    descending=request.descending,
                )
                if first_page:
                    # A bounded sort paints sooner. Both reads share one WAL snapshot.
                    db.execute("BEGIN")
                    prefix = _result_cursor(
                        queries.iter_search(request.text, request.folder, group, limit=PAGE_SIZE + 1, **options)
                    ).fetchall()
                    if cancel.is_set():
                        return None
                    collect(prefix)
                    if len(prefix) <= PAGE_SIZE:
                        continue
                    keys = list(positions)[:PAGE_SIZE]
                    page = dict(zip(keys, range(len(keys))))
                    first_page(SearchResult(rows[:PAGE_SIZE], page, SingleLibrarySources(page, path), notes=notes))
                    if cancel.is_set():
                        return None
                    # SQLite can sort runs concurrently and merge them as we fetch.
                    # This limit belongs to the snapshot, never the writer or the UI.
                    if local_reader and (os.process_cpu_count() or 1) >= 4:
                        db.execute("PRAGMA threads=2")
                    options["local_snapshot"] = local_reader
                cursor = queries.iter_search(request.text, request.folder, group, **options)
                if first_page:
                    # Only the ordinary compact SELECT uses RESULT_FIELDS verbatim.
                    lazy_rows = True
                    first_packed = len(rows)
                    cursor.row_factory = None
                    # SQL OFFSET forces a large temporary B-tree for this ORDER BY.
                    cursor.fetchmany(len(prefix))
                else:
                    _result_cursor(cursor)
                while batch := cursor.fetchmany(PAGE_SIZE):
                    if cancel.is_set():
                        return None
                    collect(batch)
    if unavailable and len(unavailable) == len(request.databases):
        raise ValueError("The selected libraries are offline.")
    if reference:
        rows = _similarity_order(rows, request, cancel)
    elif rank:
        _rank_matches(rows, request, cancel, notes)
    elif collection is not None or not single:
        # A collection may span several databases and batches.
        def sort_key(row):
            value = note_value(row["path"], sort_index) if sort_index is not None else row[request.sort_field]
            return (value is None, value.casefold() if isinstance(value, str) else value)

        rows.sort(key=sort_key, reverse=request.descending)
    if cancel.is_set():
        return None
    if collection is not None or reference or not single or rank:
        positions = {normalize_path(row["path"]): i for i, row in enumerate(rows)}
    origins = SingleLibrarySources(positions, request.databases[0]) if single else sources
    if lazy_rows:
        if page_values:
            pages.append(tuple(page_values))
        rows = CompactRows(_PagedRecords(rows, first_packed, pages))
    return SearchResult(rows, positions, origins, tuple(unavailable), notes)


def search_clips(request, cancel):
    """Match clip labels across bins, then check the source files against the active search scope."""
    if split_take_query(request.text)[1]:
        return []
    groups, excluded, filters, fields = resolved_terms(request.text, request.filters)
    if not groups or not request.workspace:
        return []
    terms = [[(term.casefold(), phrase) for term, phrase in group] for group in groups]
    omitted = [re.compile(phrase_pattern(word.casefold()) if " " in word else re.escape(word.casefold()))
               for word in excluded]
    scope = None if request.collection is None else {normalize_path(p) for p in request.collection}
    candidates = []
    paths = set()

    def matches(label, term, phrase):
        if filters.match == "fuzzy" and not phrase:
            return fuzzy_match(label, term)
        if phrase:
            return re.search(phrase_pattern(term), label) is not None
        if filters.match == "exact":
            return re.search(r"(?<![^\W_])" + re.escape(term) + r"(?![^\W_])", label) is not None
        return term in label

    with closing(connect(request.workspace, cancel)) as db:
        for key, name, position, path, data in db.execute(
            "SELECT id,bin,position,path,data FROM picks ORDER BY bin,position,id"
        ):
            if cancel.is_set():
                return []
            take = json.loads(data)
            label = take["label"].casefold()
            if any(pattern.search(label) for pattern in omitted):
                continue
            if not any(all(matches(label, *term) for term in group) for group in terms):
                continue
            if scope is not None and normalize_path(path) not in scope:
                continue
            candidates.append(dict(take, id=key, bin=name, position=position, path=path))
            paths.add(path)
    if not candidates or cancel.is_set():
        return []
    # Apply the same library, folder, personal and audio filters without requiring
    # the custom name to appear in the source file's own metadata.
    predicates = " ".join(f'{"-" if neg else ""}{key}:"{value}"' for neg, key, value in fields)
    sources = run_search(replace(
        request, text=predicates, filters=filters, collection=tuple(paths), reference=None, sort_field="name"
    ), cancel)
    if sources is None:
        return []
    return [take for take in candidates if normalize_path(take["path"]) in sources.positions]


def completion_values(databases, prefix, cancel, *, text="", filters=AudioFilters(), folder="", paths=None):
    """Read a bounded sample through the existing full-text index."""
    fragment = prefix.casefold()
    scope = [normalize_path(p) for p in paths] if paths is not None else None
    values = {}
    for path in databases:
        if cancel.is_set():
            break
        with closing(connect(path, cancel)) as db:
            if paths is not None and not paths:
                continue
            rows = LibraryQueries(db).iter_search(text or prefix, folder, personal_paths=scope, filters=filters,
                                                   hints=True, limit=80, interactive=True)
            for row in rows:
                if cancel.is_set():
                    return []
                fields = list(row[:6])
                fields.extend(re.findall(r"[^\W_]+", row["name"] or ""))
                fields.extend(re.findall(r"[^\W_]+", row["descr"] or ""))
                if row["metadata_json"]:
                    try:
                        tags = json.loads(row["metadata_json"])
                    except (ValueError, TypeError):
                        tags = {}
                    if isinstance(tags, dict):
                        for key, value in tags.items():
                            if re.search(r"(tags?|keywords?|genre)$", key, re.I):
                                for item in value if isinstance(value, list) else [value]:
                                    fields.extend(re.split(r"[,;|]", str(item)))
                for field in fields:
                    word = (field or "").strip()
                    if len(word) <= 96 and word.casefold().startswith(fragment) and '"' not in word:
                        values.setdefault(word.casefold(), word)
                if len(values) >= 12:
                    break
    return list(values.values())


def library_ucs_counts(db, catalog):
    """Count live files using the same category/subcategory OR CatID rule as a UCS search."""
    # Match SQLite's built-in lower() and NOCASE, including non-English custom catalogs.
    fold = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
    names = defaultdict(set)
    codes = defaultdict(set)
    for category, entries in catalog.items():
        root = (category, "")
        key = category.translate(fold)
        names[key, ""].add(root)
        for sub, code in entries:
            child = (category, sub)
            names[key, sub.translate(fold)].add(child)
            if code:
                codes[code.translate(fold)].update((root, child))

    counts = Counter()
    rows = db.execute(
        "SELECT lower(category), lower(subcategory), lower(cateid), count(*) FROM files "
        "WHERE is_missing=0 AND (category<>'' OR cateid<>'') GROUP BY 1,2,3"
    )
    for category, sub, code, count in rows:
        # A file with both a matching name and CatID counts once per visible node.
        hits = set(names.get((category, ""), ()))
        hits.update(names.get((category, sub), ()))
        hits.update(codes.get(code, ()))
        for key in hits:
            counts[key] += count
    return counts


class SearchController(QObject):
    takeProgress = Signal(int, int, int)
    clipResults = Signal(object, object, str)
    watched = Signal(str, object)
    counts = Signal(int, object, str)
    suggestions = Signal(int, object)
    categories = Signal(int, object)
    ucsCounts = Signal(int, object)
    facets = Signal(int, object)
    folders = Signal(int, object, object)
    recovery = Signal(int, object, bool)
    firstPage = Signal(int, object)
    ready = Signal(int, object)
    failed = Signal(int, str)
    thumbnails = Signal(int, object)
    changed = Signal(int, object)
    _finished = Signal(int)

    def __init__(self, parent):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="library-search")
        self._thumbnail_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="library-thumbnails")
        self._cancel = Event()
        self._clip_cancel = Event()
        self._hints_cancel = Event()
        self._categories_cancel = Event()
        self._ucs_cancel = Event()
        self._folders_cancel = Event()
        self._recovery_cancel = Event()
        self._watch_cancel = Event()
        self._watch_task = None
        self.generation = 0
        self.closed = False
        self._request = None
        self._pending_paths = set()
        self._busy = False
        self._finished.connect(self._next_batch)

    def request_counts(self, token):
        if not self._request or self.closed:
            self.counts.emit(token, {}, "Select a live search first.")
            return
        request = replace(self._request, reference=None, filters=replace(self._request.filters, relevance=False))
        self._pool.submit(self._count_facets, request, token, self._cancel)

    def _count_facets(self, request, token, cancel):
        try:
            result = run_search(request, cancel)
            if not result:
                return
            counts = {key: Counter() for key in ("database", "library", "cat", "subcat", "tag", "fmt", "sr", "channels", "path")}
            for row in result.rows:
                if cancel.is_set():
                    return
                counts["database"][result.sources[normalize_path(row["path"])]] += 1
                counts["path"][os.path.dirname(row["path"])] += 1
                for key, column in (("cat", "category"), ("subcat", "subcategory"), ("library", "library"),
                                    ("fmt", "fmt"), ("sr", "rate"), ("channels", "channels")):
                    if row[column]:
                        counts[key][str(row[column])] += 1
                for tag in set(re.split(r"[,;，；|]", str(row["keywords"] or ""))):
                    if tag.strip():
                        counts["tag"][tag.strip()] += 1
            self.counts.emit(token, counts, "")
        except Exception as exc:
            if not cancel.is_set():
                self.counts.emit(token, {}, recovery_advice(exc))

    def suggest(self, databases, prefix, token, **scope):
        self._hints_cancel.set()
        self._hints_cancel = Event()
        if not self.closed:
            self._pool.submit(self._hints, databases, prefix, token, self._hints_cancel, scope)

    def _hints(self, databases, prefix, token, cancel, scope):
        try:
            values = completion_values(databases, prefix, cancel, **scope)
        except (OSError, sqlite3.Error):
            values = []
        if not cancel.is_set():
            self.suggestions.emit(token, values)

    def cancel_watch(self):
        self._watch_cancel.set()

    def watch(self, path, extensions):
        if self.closed or self._watch_task and not self._watch_task.done():
            return
        self._watch_cancel = Event()
        self._watch_task = self._pool.submit(self._check_roots, path, extensions, self._watch_cancel)

    def _check_roots(self, path, extensions, cancel):
        try:
            with closing(connect(path, cancel)) as db:
                roots = changed_roots(db, extensions, cancel)
            if roots and not cancel.is_set():
                self.watched.emit(path, roots)
        except (sqlite3.Error, OSError):
            return

    def cancel_recovery(self):
        self._recovery_cancel.set()

    def request_recovery(self, path, token):
        self.cancel_recovery()
        if not self.closed:
            self._recovery_cancel = Event()
            self._pool.submit(self._recovery, path, token, self._recovery_cancel)

    def _recovery(self, path, token, cancel):
        if cancel.is_set():
            return
        pending_ucs = False
        try:
            with closing(connect(path, cancel)) as db:
                _map_local_snapshot(db, path)
                db.execute("BEGIN")
                queries = LibraryQueries(db)
                roots = queries.incomplete_scan_candidates()
                pending_ucs = queries.has_pending_ucs()
        except (sqlite3.Error, OSError) as error:
            if cancel.is_set():
                return
            logging.getLogger("soundexplorer.recovery").error("Could not read scan sessions (%s)", error_code(error))
            roots = None
        if not cancel.is_set():
            self.recovery.emit(token, roots, pending_ucs)

    def request_folders(self, path, token):
        self._folders_cancel.set()
        self._folders_cancel = Event()
        if not self.closed:
            self._pool.submit(self._folders, path, token, self._folders_cancel)

    def _folders(self, path, token, cancel):
        if cancel.is_set():
            return
        try:
            with closing(connect(path, cancel)) as db:
                db.execute("BEGIN")
                queries = LibraryQueries(db)
                counts = queries.get_dir_counts()
                roots = queries.get_scan_roots(counts)
            index = FolderIndex.build(counts, roots, cancel)
        except (OSError, sqlite3.Error):
            index, roots = None, []
        if not cancel.is_set():
            self.folders.emit(token, index, roots)

    def request_ucs_counts(self, path, catalog, token):
        self._ucs_cancel.set()
        if not self.closed:
            self._ucs_cancel = Event()
            self._pool.submit(self._ucs_counts, path, catalog, token, self._ucs_cancel)

    def _ucs_counts(self, path, catalog, token, cancel):
        if cancel.is_set():
            return
        try:
            with closing(connect(path, cancel)) as db:
                counts = library_ucs_counts(db, catalog)
        except (OSError, sqlite3.Error):
            counts = None
        if not cancel.is_set():
            self.ucsCounts.emit(token, counts)

    def request_categories(self, databases, token):
        self._categories_cancel.set()
        self._categories_cancel = Event()
        if not self.closed:
            self._pool.submit(self._categories, databases, token, self._categories_cancel)

    def _categories(self, databases, token, cancel):
        names = set()
        tags = set()
        facets = {key: set() for key in ("library", "fmt")}
        taxonomy = set()
        for path in databases:
            if cancel.is_set():
                return
            try:
                with closing(connect(path, cancel)) as db:
                    for (keywords,) in db.execute(f"SELECT DISTINCT {KEYWORDS_SQL} FROM files f WHERE is_missing=0 AND metadata_json<>'' LIMIT 2000"):
                        tags.update(tag.strip() for tag in re.split("[,;，；|]", str(keywords)) if tag.strip())
                    for key, values in facets.items():
                        values.update(row[0] for row in db.execute(
                            f"SELECT DISTINCT {key} FROM files WHERE is_missing=0 AND {key}<>'' LIMIT 2000"
                        ))
                    for category, subcategory, cateid in db.execute(
                        "SELECT DISTINCT category,subcategory,cateid FROM files WHERE is_missing=0"
                    ):
                        if category:
                            names.add(category)
                        if subcategory or cateid:
                            taxonomy.add((category or "", subcategory or "", cateid or ""))
            except (OSError, sqlite3.Error):
                continue
        if not cancel.is_set():
            self.categories.emit(token, sorted(names, key=str.casefold))
            self.facets.emit(token, {**facets, "tags": tags, "taxonomy": sorted(taxonomy)})

    def invalidate(self):
        self._cancel.set()
        if self._request and self._request.reads:
            self._request.reads.stop()
        self._clip_cancel.set()
        self._request = None
        self.generation += 1
        self._busy = False
        self._pending_paths.clear()

    def display_snapshot(self):
        """Keep thumbnails available for a temporary result with no live query."""
        self.invalidate()
        self._cancel = Event()

    def submit(self, request):
        if self.closed:
            return
        self.invalidate()
        self._cancel = Event()
        if "take:" in request.text.lower() or "takes:" in request.text.lower():
            request = replace(request, reads=AnalysisReads())
        self._request = request
        self._busy = True
        self._pool.submit(self._execute, self.generation, request, self._cancel)

    def refresh_clips(self):
        self._clip_cancel.set()
        if self.closed or not self._request or not self._request.text:
            return
        self._clip_cancel = Event()
        self._pool.submit(self._load_clips, self._request, self._clip_cancel)

    def _load_clips(self, request, cancel):
        try:
            matches = search_clips(request, cancel)
        except (sqlite3.Error, OSError, ValueError) as error:
            if not cancel.is_set():
                self.clipResults.emit(cancel, [], str(error))
            return
        if not cancel.is_set():
            self.clipResults.emit(cancel, matches, "")

    def refresh_paths(self, paths):
        if self.closed or self._cancel.is_set() or not self._request:
            return
        self._pending_paths.update(paths)
        if not self._busy:
            self._next_batch(self.generation)

    def _next_batch(self, generation):
        if generation != self.generation:
            return
        self._busy = False
        if not self._pending_paths:
            return
        paths = self._pending_paths
        self._pending_paths = set()
        if self._request.collection is not None:
            paths.intersection_update(self._request.collection)
        if not paths:
            return
        self._busy = True
        request = replace(self._request, collection=tuple(paths), reference=None)
        self._pool.submit(self._execute, generation, request, self._cancel, True)

    def _execute(self, generation, request, cancel, incremental=False):
        if cancel.is_set():
            return

        def publish(page):
            if not cancel.is_set():
                self.firstPage.emit(generation, page)

        try:
            if request.reads and not incremental:
                result = run_search(request, cancel, publish,
                                    progress=lambda done, total: self.takeProgress.emit(generation, done, total))
            else:
                result = run_search(request, cancel, None if incremental else publish)
            if not cancel.is_set():
                (self.changed if incremental else self.ready).emit(generation, result)
        except Exception as error:
            if not cancel.is_set():
                message = recovery_advice(error) if isinstance(error, (OSError, sqlite3.Error)) else str(error)
                self.failed.emit(generation, message)

        finally:
            if not cancel.is_set():
                self._finished.emit(generation)

    def request_thumbnails(self, batches):
        if not self.closed and not self._cancel.is_set():
            self._thumbnail_pool.submit(self._load_thumbnails, self.generation, batches, self._cancel)

    def _load_thumbnails(self, generation, batches, cancel):
        output = {}
        for db_path, paths in batches.items():
            if cancel.is_set():
                return
            for path in paths:
                output.setdefault(normalize_path(path), [])
            try:
                with closing(connect(db_path, cancel)) as db:
                    for i in range(0, len(paths), 400):
                        subset = paths[i : i + 400]
                        marks = ",".join("?" for _ in subset)
                        for path, raw in db.execute(
                            f"SELECT path,waveform_data FROM files WHERE path IN ({marks})", subset
                        ):
                            if cancel.is_set():
                                return
                            try:
                                # Don't keep hundreds of Python lists per visible
                                # file alive in the thumbnail cache. Preserve the
                                # JSON precision for callers of the model's UserRole.
                                peaks = json.loads(raw or "[]")
                                if isinstance(peaks, list) and peaks:
                                    peaks = np.asarray(peaks, dtype=np.float64)
                                    peaks.setflags(write=False)
                                    output[normalize_path(path)] = peaks
                                elif isinstance(peaks, dict) and peaks:
                                    output[normalize_path(path)] = peaks
                            except (TypeError, ValueError, OverflowError, RecursionError):
                                continue
            except (sqlite3.Error, OSError):
                if cancel.is_set():
                    return
        if not cancel.is_set():
            self.thumbnails.emit(generation, output)

    def close(self, shutdown=None):
        self.closed = True
        self.cancel_watch()
        self.cancel_recovery()
        self._hints_cancel.set()
        self._categories_cancel.set()
        self._folders_cancel.set()
        self._ucs_cancel.set()
        self.invalidate()
        for pool in (self._pool, self._thumbnail_pool):
            if shutdown is None:
                pool.shutdown(wait=True, cancel_futures=True)
            else:
                shutdown.stop_pool(pool)
