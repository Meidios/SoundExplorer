"""Read-only acoustic maps. Only the active library scope is retained in memory."""

import sqlite3
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from threading import Event

import numpy as np
from PySide6.QtCore import QObject, Signal

from soundexplorer_core.analysis import ANALYSIS_VERSION, FEATURE_WEIGHTS, RobustStatistics
from soundexplorer_core.events import DEFAULT_REGIONS, TakeSettings
from soundexplorer_core.safety import recovery_advice
from soundexplorer_core.storage import is_network_path

from .search import _result_path_key, connect, similarity_distances
from .segment_search import build_segments

# Bound the nonlinear layout even for libraries with millions of recordings.
LANDMARKS = 2304
TIMBRES = ("Deep", "Dark", "Tonal", "Short", "Crisp", "Long", "Bright")


def _landmarks(features, rng, cancel):
    from scipy.spatial import cKDTree

    # Initialize from weighted principal components, then optimize local neighborhoods.
    n = len(features)
    if n == 1:
        return np.full((1, 2), 0.5)
    points = rng.normal(0, 0.04, size=(n, 2))
    points += features @ np.linalg.svd(features, full_matrices=False)[2][:2].T
    points = points / points.std(axis=0) * 4
    distance, near = cKDTree(features).query(features, k=min(n, 24))
    weights = np.exp(-3 * (distance[:, 1:] / np.maximum(distance[:, -1:], 1e-7)) ** 2)
    cumulative = np.cumsum(weights, axis=1)
    cumulative /= cumulative[:, -1:]
    ids = np.arange(n)
    cumulative[:, -1] = 1
    steps = 240
    for step in range(steps):
        if step % 8 == 0 and cancel.is_set():
            raise CancelledError
        neighbor = (cumulative < rng.random((n, 1))).sum(axis=1)
        diff = points[near[ids, neighbor + 1]] - points
        force = diff / (1 + (diff**2).sum(axis=1, keepdims=True))
        away = points[:, None] - points[rng.integers(n, size=(n, 8))]
        squared = (away**2).sum(axis=2, keepdims=True)
        repel = (away / ((0.06 + squared) * (1 + squared))).sum(axis=1)
        points += (1 - step / (steps + 5)) * np.clip(force * 0.92 + repel * 1.5, -1, 1)
    points -= points.mean(axis=0)
    points = points @ np.linalg.svd(points, full_matrices=False)[2].T
    points *= np.where(points.T @ features[:, 0] < 0, -1, 1)
    # Spread visually coincident samples without changing the similarity rankings.
    points = (points - points.min(axis=0)) / np.maximum(np.ptp(points, axis=0), 1e-8) * [1000, 450]
    radius = rng.uniform(2.0, 3.9, size=len(points))
    for _ in range(6):
        a, b = cKDTree(points).query_pairs(7.8, output_type="ndarray").T
        diff = points[a] - points[b]
        length = np.maximum(np.linalg.norm(diff, axis=1, keepdims=True), 0.001)
        gap = (radius[a] + radius[b])[:, None] - length
        shift = 0.24 * diff * np.maximum(0, gap) / length
        np.add.at(points, a, shift)
        np.add.at(points, b, -shift)
    return (points - points.min(axis=0)) / np.maximum(np.ptp(points, axis=0), 1e-8)


def project(features, cancel):
    from scipy.spatial import cKDTree

    rng = np.random.default_rng(24)
    count = len(features)
    if count <= LANDMARKS:
        return _landmarks(features, rng, cancel)

    anchors = rng.choice(count, LANDMARKS, replace=False)
    sample = features[anchors]
    layout = _landmarks(sample, rng, cancel)
    tree = cKDTree(sample)
    coords = np.empty((count, 2))
    # Interpolate locally. Give repeated takes distinct, reproducible hit targets.
    for start in range(0, count, 4096):
        if cancel.is_set():
            raise CancelledError
        block = features[start : start + 4096]
        distances, neighbors = tree.query(block, k=4, eps=0.15)
        weights = 1 / np.maximum(distances, 1e-6) ** 2
        weights /= weights.sum(axis=1, keepdims=True)
        xy = np.einsum("ij,ijk->ik", weights, layout[neighbors])
        coords[start : start + len(block)] = xy + rng.normal(0, [0.009, 0.018], xy.shape)
    coords[anchors] = layout
    return (coords - coords.min(axis=0)) / np.maximum(np.ptp(coords, axis=0), 1e-8)


def _timbres(values):
    # Relative to this scope's medians, in IQR units. Labels stay meaningful
    # even when the scope contains only one instrument or one UCS category.
    columns = dict(zip(FEATURE_WEIGHTS, values.T, strict=True))
    brightness = (columns["brightness"] + columns["spectral_rolloff"]) / 2
    tonal = (columns["harmonicity"] - columns["noisiness"]) / 2
    duration = columns["log_duration"]
    scores = np.column_stack(
        (
            -brightness + 0.4 * tonal,
            -brightness - 0.35 * tonal,
            tonal,
            -duration - 0.25 * columns["transient_density"],
            0.32 + 0.38 * columns["crest_factor_db"],
            duration,
            brightness,
        )
    )
    return scores.argmax(axis=1).astype(np.uint8)


def _taxonomy(categories, subcategories):
    # Use the more specific name in single-category libraries.
    names = categories
    if len(set(categories) - {""}) <= 1 and any(subcategories):
        names = subcategories
    counts = Counter(name or "Unclassified" for name in names)
    labels = [name for name, _ in counts.most_common(7)]
    if len(counts) > 7:
        labels[-1] = "Other"
    codes = {name: i for i, name in enumerate(labels)}
    groups = np.fromiter((codes.get(name or "Unclassified", 6) for name in names), dtype=np.uint8)
    return tuple(name.title() if name.isupper() else name for name in labels), groups


def _records(database, cancel, paths):
    with closing(connect(database, cancel)) as db:
        db.row_factory = None
        if not is_network_path(database):
            db.execute("PRAGMA mmap_size=536870912")
        # Never load waveform_data, embedded artwork or raw metadata for the map.
        sql = """SELECT path, category, subcategory, analysis_version, rate,
                 brightness, noisiness, spectral_rolloff, spectral_flatness, zero_crossing_rate,
                 transient_density, harmonicity, integrated_lufs, crest_factor, log_duration
                 FROM files WHERE is_missing=0 AND analysis_state!='failed'"""
        if paths is None:
            yield from db.execute(sql + " ORDER BY id")
        else:
            for start in range(0, len(paths), 400):
                batch = paths[start : start + 400]
                marks = ",".join("?" for _ in batch)
                yield from db.execute(sql + f" AND path IN ({marks}) ORDER BY id", batch)


@dataclass
class SpaceIndex:
    keys: dict[str, int]
    coords: np.ndarray
    features: np.ndarray
    statistics: RobustStatistics
    timbre: np.ndarray
    ucs_names: tuple[str, ...]
    ucs: np.ndarray
    records: tuple[dict, ...] | None = None

    def nearest(self, source, active, weights, cancel):
        distances = similarity_distances(self.features, self.features[source], weights, self.statistics, cancel)
        if distances is None:
            raise CancelledError
        distances[~active] = np.inf
        distances[source] = np.inf
        count = min(12, np.isfinite(distances).sum())
        if not count:
            return [source]
        # Include ties deterministically without sorting the entire scope.
        limit = np.partition(distances, count - 1)[count - 1]
        closer = np.flatnonzero(distances < limit)
        ordered = closer[np.argsort(distances[closer], kind="stable")]
        tied = np.flatnonzero(distances == limit)[: count - len(ordered)]
        return [source, *ordered.tolist(), *tied.tolist()]


def build_index(databases, cancel, restricted=None):
    keys = {}
    categories, subcategories, chunks = [], [], []
    names = {}
    for database in databases:
        paths = None if restricted is None else restricted.get(database, ())
        try:
            block = []
            for path, category, sub, version, rate, *values in _records(database, cancel, paths):
                if cancel.is_set():
                    raise CancelledError
                for column in (0, 1, 6):
                    if values[column] is not None and values[column] < 0:
                        values[column] = None
                if version == 3 and values[0] is not None and rate:
                    values[0] = min(100, values[0] * rate / 48000)
                if version != ANALYSIS_VERSION:
                    # Retain timbre coordinates while the level features are being refreshed.
                    values[7:9] = [None, None]
                if values.count(None) > len(FEATURE_WEIGHTS) - 5:
                    continue
                key = _result_path_key(path)
                if key in keys:
                    continue
                keys[key] = len(keys)
                categories.append(names.setdefault(category or "", category or ""))
                subcategories.append(names.setdefault(sub or "", sub or ""))
                block.append(values)
                if len(block) == 2048:
                    chunks.append(np.asarray(block, dtype=float))
                    block.clear()
            if block:
                chunks.append(np.asarray(block, dtype=float))
        except sqlite3.OperationalError as error:
            if cancel.is_set():
                raise CancelledError from error
            if len(databases) == 1 or getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_CANTOPEN:
                raise
    if not keys:
        return None
    matrix = np.concatenate(chunks)
    chunks.clear()
    matrix[~np.isfinite(matrix)] = np.nan
    valid = np.isfinite(matrix).any(axis=0)
    percentiles = np.zeros((3, matrix.shape[1]))
    percentiles[:, valid] = np.nanpercentile(matrix[:, valid], [25, 50, 75], axis=0)
    low, median, high = percentiles
    scale = np.where(high - low > 1e-9, high - low, 1.0)
    stats = RobustStatistics(dict(zip(FEATURE_WEIGHTS, median)), dict(zip(FEATURE_WEIGHTS, scale)))
    values = matrix - median
    values /= scale
    np.nan_to_num(values, copy=False)
    np.clip(values, -5, 5, out=values)
    timbre = _timbres(values)
    values *= np.sqrt(list(FEATURE_WEIGHTS.values()))
    ucs_names, ucs = _taxonomy(categories, subcategories)
    del categories, subcategories, names
    coords = project(values, cancel)
    return SpaceIndex(keys, coords, matrix, stats, timbre, ucs_names, ucs)


def build_segment_index(rows, cancel, *, cache=None, region_settings=DEFAULT_REGIONS, take_settings=TakeSettings()):
    """Build a Space map from detected Takes in the current file snapshot."""

    segments = build_segments(
        rows, region_settings=region_settings, take_settings=take_settings, cache=cache, cancel=cancel,
    )
    if not segments:
        return None
    matrix = np.asarray(
        [[segment["segment_features"].get(name) for name in FEATURE_WEIGHTS] for segment in segments], dtype=float
    )
    matrix[~np.isfinite(matrix)] = np.nan
    valid = np.isfinite(matrix).any(axis=0)
    percentiles = np.zeros((3, matrix.shape[1]))
    percentiles[:, valid] = np.nanpercentile(matrix[:, valid], [25, 50, 75], axis=0)
    low, median, high = percentiles
    scale = np.where(high - low > 1e-9, high - low, 1.0)
    stats = RobustStatistics(dict(zip(FEATURE_WEIGHTS, median)), dict(zip(FEATURE_WEIGHTS, scale)))
    values = np.nan_to_num((matrix - median) / scale, nan=0.0)
    np.clip(values, -5, 5, out=values)
    timbre = _timbres(values)
    values *= np.sqrt(list(FEATURE_WEIGHTS.values()))
    categories = [str(segment.get("category") or "") for segment in segments]
    subcategories = [str(segment.get("subcategory") or "") for segment in segments]
    ucs_names, ucs = _taxonomy(categories, subcategories)
    coords = project(values, cancel)
    keys = {segment["segment_id"]: i for i, segment in enumerate(segments)}
    return SpaceIndex(keys, coords, matrix, stats, timbre, ucs_names, ucs, tuple(segments))


class SpaceController(QObject):
    ready = Signal(object, object, object)
    ranked = Signal(object, object)
    failed = Signal(object, str)
    compare_failed = Signal(object, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="space")
        self.build = Event()
        self.filter = Event()
        self.rank = Event()
        self.scope = None
        self._cached = (None, None)

    @property
    def cached(self):
        return self._cached[0] is self.build

    def invalidate(self):
        self.build.set()
        self.filter.set()
        self.rank.set()
        self.scope = None
        self._cached = (None, None)

    def request(self, scope, positions, restricted, *, segment_rows=None, segment_mode=False, segment_cache=None,
                region_settings=DEFAULT_REGIONS):
        if scope != self.scope:
            self.invalidate()
            self.scope = scope
            self.build = Event()
        self.rank.set()
        self.filter.set()
        self.filter = Event()
        self.pool.submit(
            self._prepare, scope, positions, restricted, self.build, self.filter,
            segment_rows, segment_mode, segment_cache, region_settings,
        )

    def _prepare(self, scope, positions, restricted, build, query, segment_rows, segment_mode, segment_cache, region_settings):
        if query.is_set():
            return
        try:
            previous, index = self._cached
            if build is not previous:
                index = (
                    build_segment_index(segment_rows or (), build, cache=segment_cache, region_settings=region_settings)
                    if segment_mode else build_index(scope[0], build, restricted)
                )
                if build.is_set():
                    return
                self._cached = (build, index)
            if query.is_set():
                return
            matches = None
            if index is not None and not segment_mode:
                matches = np.fromiter(
                    (positions.get(key, -1) for key in index.keys), dtype=np.int32, count=len(index.keys)
                )
            elif index is not None:
                matches = np.arange(len(index.keys), dtype=np.int32)
            if not query.is_set():
                self.ready.emit(query, index, matches)
        except CancelledError:
            return
        except Exception as error:
            if not query.is_set():
                self.failed.emit(query, recovery_advice(error))

    def compare(self, index, source, active, weights):
        self.rank.set()
        self.rank = Event()
        self.pool.submit(self._compare, index, source, active, weights, self.rank)

    def _compare(self, index, source, active, weights, token):
        if token.is_set():
            return
        try:
            results = index.nearest(source, active, weights, token)
            if not token.is_set():
                self.ranked.emit(token, results)
        except CancelledError:
            return
        except Exception as error:
            if not token.is_set():
                self.compare_failed.emit(token, recovery_advice(error))

    def close(self, shutdown):
        self.invalidate()
        shutdown.stop_pool(self.pool)
