"""Segment-level acoustic search built on the existing feature pipeline.

The library index remains file based.  This module adds a bounded, on-demand
index for detected Takes so a Clip or a Take can be used as the reference
without decoding every recording in the library at search time.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf

from soundexplorer_core.analysis import (
    AudioFeatureVector,
    compute_features,
    robust_statistics,
    similarity_distance,
)
from soundexplorer_core.events import DEFAULT_REGIONS, RegionSettings, Take, TakeSettings, detect_takes
from soundexplorer_core.source_identity import normalize_path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS segment_features (
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    stamp INTEGER NOT NULL,
    settings TEXT NOT NULL,
    start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL,
    rate INTEGER NOT NULL,
    channels INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY(path, size, stamp, settings, start_frame, end_frame)
) WITHOUT ROWID
"""
_GET = """SELECT rate, channels, data FROM segment_features
          WHERE path=? AND size=? AND stamp=? AND settings=? AND start_frame=? AND end_frame=?"""


def segment_id(path: str | Path, start_frame: int, end_frame: int) -> str:
    """Return a stable handle for one half-open source range."""

    return f"segment:{normalize_path(path)}:{int(start_frame)}:{int(end_frame)}"


def _settings_key(region: RegionSettings, takes: TakeSettings) -> str:
    return json.dumps(
        {
            "feature_revision": 2,
            "region": asdict(region),
            "takes": asdict(takes),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _vector_data(vector: AudioFeatureVector) -> dict[str, float | None]:
    return asdict(vector)


def _vector(data: Mapping[str, object]) -> AudioFeatureVector:
    values = {name: data.get(name) for name in AudioFeatureVector.__dataclass_fields__}
    values["analysis_version"] = int(values.get("analysis_version") or 0)
    return AudioFeatureVector(**values)


def _open_cache(path: str | Path | None):
    if path is None:
        return None
    try:
        db = sqlite3.connect(Path(path), timeout=0.2)
        db.execute(_SCHEMA)
        return db
    except sqlite3.Error:
        return None


def _read_cached(db, key):
    if db is None:
        return None
    try:
        row = db.execute(_GET, key).fetchone()
        if row:
            rate, channels, data = row
            vector = _vector(json.loads(data))
            if rate > 0 and channels > 0 and len(vector.valid_values()) >= 5:
                return rate, channels, vector
    except (sqlite3.Error, TypeError, ValueError, RecursionError):
        return None
    return None


def _read_vector(path: str, start: int, end: int, cancel: Callable[[], bool]) -> tuple[int, int, AudioFeatureVector]:
    with sf.SoundFile(path) as reader:
        if not 0 <= start < end <= reader.frames:
            raise ValueError("Invalid segment range.")
        if cancel():
            raise InterruptedError
        reader.seek(start)
        count = min(end - start, 300 * reader.samplerate)
        audio = np.empty((count, reader.channels), dtype=np.float32)
        chunk = max(1, 262144 // reader.channels)
        for offset in range(0, count, chunk):
            if cancel():
                raise InterruptedError
            block = audio[offset:offset+chunk]
            if len(reader.read(len(block), out=block)) != len(block) or not np.isfinite(block).all():
                raise ValueError("Invalid or truncated segment.")
        vector = compute_features(audio, reader.samplerate, cancelled=cancel)
        return reader.samplerate, reader.channels, vector


def _cached_vector(db, path: str, start: int, end: int, settings: str, cancel: Callable[[], bool]):
    stat = os.stat(path)
    key = (normalize_path(path), stat.st_size, stat.st_mtime_ns, settings, start, end)
    cached = _read_cached(db, key)
    if cached:
        return key, cached
    result = _read_vector(path, start, end, cancel)
    if db is not None:
        try:
            db.execute(
                "INSERT OR REPLACE INTO segment_features VALUES (?,?,?,?,?,?,?,?,?)",
                (*key[:4], start, end, result[0], result[1], json.dumps(_vector_data(result[2]), separators=(",", ":"))),
            )
        except sqlite3.Error:
            pass
    return key, result


def _events(path: str, region: RegionSettings, cancel: Callable[[], bool]) -> tuple[int, list[Take]]:
    return detect_takes(path, region, lambda: (_ for _ in ()).throw(InterruptedError) if cancel() else None)


def _segment_row(row: Mapping[str, object], event: Take, rate: int, bounds: tuple[int, int, int], index: int, vector):
    start, end, anchor = bounds
    result = dict(row)
    path = str(row["path"])
    result.update(
        segment_id=segment_id(path, start, end),
        start_frame=start,
        end_frame=end,
        anchor_frame=anchor,
        segment_duration=(end - start) / rate,
        duration=(end - start) / rate,
        segment_index=index,
        segment_event=(event.start, event.end, event.onset, event.peak, event.rms_peak),
        segment_features=_vector_data(vector),
        name=f"{Path(str(row.get('name') or path)).stem} · {start}-{end}",
    )
    return result


def build_segments(
    rows: Iterable[Mapping[str, object]],
    *,
    region_settings: RegionSettings = DEFAULT_REGIONS,
    take_settings: TakeSettings = TakeSettings(),
    cache: str | Path | None = None,
    cancel: Event | Callable[[], bool] | None = None,
) -> list[dict]:
    """Build or load detected segment features in bounded batches.

    ``rows`` are ordinary library result rows.  The returned dictionaries keep
    the original metadata and add source-frame fields used by the table, Space
    and MCP layers.
    """

    cancelled = cancel.is_set if isinstance(cancel, Event) else (cancel or (lambda: False))
    settings = _settings_key(region_settings, take_settings)
    db = _open_cache(cache)
    result: list[dict] = []
    pending = 0
    try:
        for row in rows:
            if cancelled():
                raise InterruptedError
            path = str(row["path"])
            try:
                rate, events = _events(path, region_settings, cancelled)
                with sf.SoundFile(path) as reader:
                    frames = reader.frames
                for index, event in enumerate(events):
                    if cancelled():
                        raise InterruptedError
                    start, end, anchor = take_settings.bounds(event, rate, 0, frames)
                    if not 0 <= start < end <= frames:
                        continue
                    _, (_, channels, vector) = _cached_vector(db, path, start, end, settings, cancelled)
                    result.append(_segment_row(row, event, rate, (start, end, anchor), index, vector))
                    pending += 1
                    if db is not None and pending >= 32:
                        db.commit()
                        pending = 0
            except (OSError, sf.SoundFileError, ValueError):
                continue
        if db is not None:
            db.commit()
    finally:
        if db is not None:
            db.close()
    return result


def _reference_vector(reference, cancel: Callable[[], bool]):
    if isinstance(reference, Mapping):
        path = str(reference["path"])
        start = int(reference.get("start_frame", 0))
        end = int(reference.get("end_frame", 0))
    else:
        path, start, end = reference
        path, start, end = str(path), int(start), int(end)
    _, _, vector = _read_vector(path, start, end, cancel)
    return path, start, end, vector


def rank_segments(
    reference,
    candidates: Iterable[Mapping[str, object]],
    *,
    weights: Mapping[str, float] | None = None,
    cancel: Event | Callable[[], bool] | None = None,
    limit: int | None = None,
    deduplicate: bool = True,
) -> list[dict]:
    """Rank segment candidates against one Clip/Take reference."""

    cancelled = cancel.is_set if isinstance(cancel, Event) else (cancel or (lambda: False))
    reference_path, reference_start, reference_end, target = _reference_vector(reference, cancelled)
    reference_key = (normalize_path(reference_path), reference_start, reference_end)
    rows = []
    vectors = [target]
    seen = set()
    for candidate in candidates:
        if cancelled():
            raise InterruptedError
        key = (normalize_path(str(candidate["path"])), int(candidate["start_frame"]), int(candidate["end_frame"]))
        if key == reference_key:
            continue
        if deduplicate and key in seen:
            continue
        seen.add(key)
        vector = _vector(candidate["segment_features"])
        if len(vector.valid_values()) < 5:
            continue
        rows.append((dict(candidate), vector, key))
        vectors.append(vector)
    if not rows:
        return []
    stats = robust_statistics(vectors)
    for row, vector, key in rows:
        distance = similarity_distance(target, vector, stats, weights)
        row["distance"] = float(distance)
        row["reference"] = dict(path=reference_path, start_frame=reference_start, end_frame=reference_end)
        row["segment_key"] = f"{key[0]}:{key[1]}:{key[2]}"
    rows.sort(key=lambda item: (item[0]["distance"], str(item[0]["path"]).casefold(), item[0]["start_frame"]))
    result = [row for row, _, _ in rows]
    if limit is not None:
        result = result[:limit]
    return result


def similar_segments(
    reference,
    rows: Iterable[Mapping[str, object]],
    *,
    region_settings: RegionSettings = DEFAULT_REGIONS,
    take_settings: TakeSettings = TakeSettings(),
    cache: str | Path | None = None,
    weights: Mapping[str, float] | None = None,
    cancel: Event | Callable[[], bool] | None = None,
    limit: int | None = None,
    deduplicate: bool = True,
) -> list[dict]:
    candidates = build_segments(
        rows,
        region_settings=region_settings,
        take_settings=take_settings,
        cache=cache,
        cancel=cancel,
    )
    return rank_segments(
        reference,
        candidates,
        weights=weights,
        cancel=cancel,
        limit=limit,
        deduplicate=deduplicate,
    )


__all__ = ["build_segments", "rank_segments", "segment_id", "similar_segments"]
