"""Source versions shared by the library, preview and file operations.

Paths identify slots in the library. The two indexed fields identify the
contents of each slot without another filesystem probe. Operations holding
two live stat results additionally verify the physical file.
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple


class SourceIdentity(NamedTuple):
    """Keep the persisted size/mtime order and tuple-compatible Qt payload."""

    size: int
    mtime_ns: int

    @classmethod
    def from_stat(cls, stat: os.stat_result) -> SourceIdentity:
        return cls(stat.st_size, stat.st_mtime_ns)

    @classmethod
    def from_row(cls, row: sqlite3.Row | Mapping[str, Any]) -> SourceIdentity:
        return cls(row["source_size"], row["mtime_ns"])

    @staticmethod
    def matches_row(row: sqlite3.Row | Mapping[str, Any], size: int, mtime_ns: int) -> bool:
        """Avoid constructing identities for every unchanged directory entry."""
        return bool(row["source_size"] == size and row["mtime_ns"] == mtime_ns)

    def conflicts_with(self, indexed: SourceIdentity) -> bool:
        """Old indexes may lack either field. Check every known value."""
        return bool(
            (indexed.size and indexed.size != self.size)
            or (indexed.mtime_ns and indexed.mtime_ns != self.mtime_ns)
        )

    def stale_index(self, indexed: SourceIdentity) -> bool:
        """Legacy GUI rows without a timestamp can contain placeholder sizes."""
        return bool(indexed.mtime_ns and self != indexed)


def same_file_version(before: os.stat_result, after: os.stat_result) -> bool:
    return os.path.samestat(before, after) and SourceIdentity.from_stat(before) == SourceIdentity.from_stat(after)


def normalize_path(path: str | Path) -> str:
    absolute = os.path.normpath(os.path.abspath(os.fspath(path)))
    # Keep Windows device names, relative components and trailing dots under
    # the platform's path rules. ASCII needs no locale-aware case mapping.
    if os.name == "nt" and absolute.isascii() and "/" not in absolute:
        return absolute.lower()
    return os.path.normcase(absolute)


def result_path_key(path: str) -> str:
    """Avoid a Win32 full-path lookup for already canonical, ordinary drive paths."""
    if (
        os.name == "nt"
        and path.isascii()
        and path[1:3] == ":\\"
        and path[0].isalpha()
        and not path.endswith((".", " ", "\\"))
        and "/" not in path
        and "\\\\" not in path
        and ".\\" not in path
        and path.rfind(":") == 1
        and "\0" not in path
    ):
        key = path.lower()
        # Let Windows resolve possible DOS devices, including extension and
        # space variants. False positives just take the normal lookup path.
        if not key.startswith(("con", "prn", "aux", "nul", "com", "lpt", "clock$"), key.rfind("\\") + 1):
            return key
    return normalize_path(path)
