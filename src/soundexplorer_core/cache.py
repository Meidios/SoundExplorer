from __future__ import annotations

import hashlib
import io
import json
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np

from .safety import temporary_sibling
from .source_identity import SourceIdentity, normalize_path


def _publish_cache(temporary: Path, target: Path) -> None:
    # Windows can briefly refuse replacement while a consumer has the old
    # file open. Keep the old file intact and retry only the atomic rename.
    for delay in (0.01, 0.03, 0.08, 0):
        try:
            temporary.replace(target)
            return
        except PermissionError as error:
            if not delay:
                error.add_note("cache_replace")
                raise
            time.sleep(delay)


def analysis_cache_key(path: str | Path, analysis_version: int, settings_signature: str) -> str:
    return analysis_cache_identity(path, analysis_version, settings_signature)[0]


def analysis_cache_identity(
    path: str | Path, analysis_version: int, settings_signature: str,
) -> tuple[str, os.stat_result]:
    source = Path(path).resolve()
    stat = source.stat()
    return indexed_cache_key(source, *SourceIdentity.from_stat(stat), analysis_version, settings_signature), stat


def indexed_cache_key(
    path: str | Path, size: int, mtime_ns: int, analysis_version: int, settings_signature: str,
) -> str:
    """Use a committed source identity without opening the source again."""
    normalized = normalize_path(path)
    value = f"{normalized}\0{size}\0{mtime_ns}\0{analysis_version}\0{settings_signature}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AnalysisCache:
    def __init__(self, directory: str | Path, max_items: int = 2_000, max_bytes: int = 256 * 1024 * 1024):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._memory: OrderedDict[str, tuple[dict[str, Any], int]] = OrderedDict()
        self._memory_bytes = 0
        self._writes_since_prune = 0
        self._lock = threading.RLock()

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            memory = self._memory.get(key)
            if memory is not None:
                self._memory.move_to_end(key)
                return memory[0]
        cache_file = self.directory / f"{key}.json"
        try:
            raw = cache_file.read_bytes()
            value = json.loads(raw)
            if not isinstance(value, dict):
                return None
            with self._lock:
                self._remember(key, value, len(raw))
            return value
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None

    def put(self, key: str, value: dict[str, Any]) -> None:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        target = self.directory / f"{key}.json"
        with temporary_sibling(target) as temporary:
            temporary.write_bytes(raw)
            _publish_cache(temporary, target)
        with self._lock:
            self._remember(key, value, len(raw))
            self._writes_since_prune += 1
            should_prune = self._writes_since_prune >= 32
            if should_prune:
                self._writes_since_prune = 0
        if should_prune:
            self.prune_disk()

    def _remember(self, key: str, value: dict[str, Any], size: int) -> None:
        previous = self._memory.pop(key, None)
        if previous:
            self._memory_bytes -= previous[1]
        self._memory[key] = (value, size)
        self._memory_bytes += size
        while self._memory and (len(self._memory) > self.max_items or self._memory_bytes > self.max_bytes):
            _old_key, (_old_value, old_size) = self._memory.popitem(last=False)
            self._memory_bytes -= old_size

    def prune_disk(self) -> None:
        files = []
        for item in self.directory.glob("*.json"):
            try:
                stat = item.stat()
                files.append((stat.st_mtime_ns, item, stat.st_size))
            except OSError:
                continue
        total = 0
        for index, (_, item, size) in enumerate(sorted(files, reverse=True)):
            try:
                total += size
                if index >= self.max_items or total > self.max_bytes:
                    item.unlink(missing_ok=True)
            except OSError:
                continue


class WaveformCache:
    """Atomic NumPy storage for bounded multichannel waveform envelopes."""

    QUALITIES = frozenset({"fast", "detail"})

    def __init__(self, directory: str | Path, max_items: int = 4_000, max_bytes: int = 256 * 1024 * 1024):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._writes_since_prune = 0
        self._lock = threading.RLock()

    def _path(self, key: str, quality: str) -> Path:
        if quality not in self.QUALITIES:
            raise ValueError(f"Unknown waveform quality: {quality}")
        return self.directory / f"{key}.{quality}.npy"

    def contains(self, key: str, quality: str) -> bool:
        return self._path(key, quality).is_file()

    def get(self, key: str, quality: str) -> np.ndarray | None:
        path = self._path(key, quality)
        try:
            with path.open("rb") as stream:
                value = np.load(stream, allow_pickle=False)
            if not isinstance(value, np.ndarray):
                value.close()  # An unexpected .npz archive.
                return None
            if value.ndim != 3 or value.shape[2] < 2 or not value.shape[0] or not value.shape[1]:
                return None
            return np.asarray(value[:, :, :2], dtype=np.float32)
        except (OSError, ValueError, EOFError, TypeError):
            return None

    def put(self, key: str, quality: str, envelope: Any) -> None:
        value = np.asarray(envelope, dtype=np.float32)
        if value.ndim != 3 or value.shape[2] < 2 or value.shape[1] == 0:
            return
        target = self._path(key, quality)
        with temporary_sibling(target) as temporary:
            if value.nbytes <= 256 * 1024:
                # A single small write avoids ndarray.tofile's descriptor
                # duplication, flush and seek on Windows.
                buffer = io.BytesIO()
                np.save(buffer, value[:, :, :2], allow_pickle=False)
                temporary.write_bytes(buffer.getbuffer())
            else:
                with temporary.open("wb") as stream:
                    np.save(stream, value[:, :, :2], allow_pickle=False)
            _publish_cache(temporary, target)
        with self._lock:
            self._writes_since_prune += 1
            should_prune = self._writes_since_prune >= 32
            if should_prune:
                self._writes_since_prune = 0
        if should_prune:
            self.prune_disk()

    def prune_disk(self) -> None:
        with self._lock:
            # Windows already supplies size and timestamp in the directory
            # listing. Avoid two separate attribute probes per cached file.
            files = []
            try:
                entries = os.scandir(self.directory)
            except OSError:
                return
            with entries:
                for entry in entries:
                    if not entry.name.lower().endswith(".npy"):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            files.append((info.st_mtime_ns, entry.path, info.st_size))
                    except OSError:
                        continue
            files.sort(key=lambda item: item[0], reverse=True)
            total = 0
            for index, (_, path, size) in enumerate(files):
                total += size
                if index >= self.max_items or total > self.max_bytes:
                    try:
                        os.unlink(path)
                    except OSError:
                        continue
