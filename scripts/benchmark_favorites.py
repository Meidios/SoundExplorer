"""Time the production Favorites query on an isolated, sparsely selected library."""
import argparse
import json
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from statistics import median
from threading import Event
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from soundexplorer_core.source_identity import normalize_path  # noqa: E402
from soundexplorer_core.storage import AudioDatabase  # noqa: E402
from soundexplorer_services import search  # noqa: E402


def benchmark(root, rows, favorites, rounds):
    def path(index):
        return str(root / f"Pack-{index % 100:02}" / f"FX-{index:09}.wav")

    library = AudioDatabase(str(root / "favorites.db"))
    with closing(library.conn):
        with library.conn:
            library.conn.executemany(
                "INSERT INTO files(path,name,fmt,duration,rate,channels) VALUES(?,?,'WAV',2,48000,2)",
                ((path(i), f"FX-{i:09}.wav") for i in range(rows)),
            )
        if library.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Library integrity check failed")

    # Select across the library including both endpoints, independently of SQL order.
    expected = [path(i * (rows - 1) // max(1, favorites - 1)) for i in range(favorites)]
    request = search.SearchRequest((library.path,), favorites=frozenset(map(normalize_path, expected)))
    materialized = 0
    original = search._result_cursor

    def count_rows(cursor):
        cursor = original(cursor)
        factory = cursor.row_factory

        def record(c, values):
            nonlocal materialized
            materialized += 1
            return factory(c, values)

        cursor.row_factory = record
        return cursor

    # Verify the query scope separately, keeping instrumentation out of timed rounds.
    with patch.object(search, "_result_cursor", count_rows):
        result = search.run_search(request, Event())
    if materialized != favorites or [r["path"] for r in result.rows] != expected:
        raise RuntimeError(f"Expected {favorites} favorites, materialized {materialized} rows")
    samples = []
    for _ in range(rounds):
        start = perf_counter()
        result = search.run_search(request, Event())
        samples.append((perf_counter() - start) * 1000)
        if result.unavailable or [r["path"] for r in result.rows] != expected:
            raise RuntimeError("Favorites changed between runs")
    return dict(rows=rows, favorites=favorites, materialized=materialized,
                median_ms=round(median(samples), 3), rounds_ms=[round(v, 3) for v in samples])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=300_000)
    parser.add_argument("--favorites", type=int, default=20)
    parser.add_argument("--rounds", type=int, default=7)
    args = parser.parse_args()
    if args.rows < 1 or not 0 <= args.favorites <= args.rows or args.rounds < 1:
        parser.error("Expected positive rows and rounds, and a valid favorite count")
    with tempfile.TemporaryDirectory(prefix="sound-favorites-") as root:
        print(json.dumps(benchmark(Path(root), args.rows, args.favorites, args.rounds)))


if __name__ == "__main__":
    main()
