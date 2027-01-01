from dataclasses import replace
from threading import Event

import pytest

from soundexplorer_core.storage import AudioDatabase, CollectionsDB, normalize_path
from soundexplorer_core.studio import Studio
from soundexplorer_mcp.schema import Search
from soundexplorer_services import search
from soundexplorer_services.automation import Session
from soundexplorer_services.search import SearchRequest, completion_values, run_search


def item(path):
    return dict(path=str(path), name=path.name, size=256, fmt="WAV", dur=1, rate=48000, ch=2, bits=16)


@pytest.fixture
def libraries(tmp_path):
    a = AudioDatabase(str(tmp_path / "a.db"))
    b = AudioDatabase(str(tmp_path / "b.db"))
    shared = CollectionsDB(tmp_path)
    try:
        paths = [tmp_path / name for name in ("A_Slam.wav", "B_Slam.wav", "C_Slam.wav", "Écho.wav")]
        a.upsert_many([item(p) for p in paths[:2]])
        b.upsert_many([item(p) for p in paths[1:]])
        for path in paths[1:]:
            shared.set_favorite(str(path), True)
        yield a, b, shared, paths
    finally:
        a.conn.close()
        b.conn.close()
        shared.conn.close()


def test_favorites_intersect_notes_collection_and_text(libraries):
    a, b, shared, paths = libraries
    studio = Studio(shared.conn)
    studio.annotate(paths[:2], rating=5)
    studio.annotate(paths[2:3], hidden=True)
    request = SearchRequest((a.path, b.path), favorites=frozenset(shared.get_favorites()),
                            descending=True, workspace=shared.path)

    def results(**kwargs):
        return [r["path"] for r in run_search(replace(request, **kwargs), Event()).rows]

    assert results() == [str(paths[3]), str(paths[1])]
    assert results(text="slam rating:5") == [str(paths[1])]
    assert results(text="hidden:yes") == [str(paths[2])]
    assert results(favorites=frozenset()) == []
    assert results(collection=tuple(map(str, paths[:3]))) == [str(paths[1])]
    assert results(collection=(str(paths[0]),)) == []
    assert "Slam" in completion_values((a.path,), "Sla", Event(), paths=list(request.favorites))


def test_only_favorites_reach_result_materialization(libraries, tmp_path, monkeypatch):
    a, _, _, paths = libraries
    a.upsert_many(item(tmp_path / f"extra-{i}.wav") for i in range(2000))
    request = SearchRequest((a.path,), favorites=frozenset([normalize_path(paths[1])]))
    materialized = []
    original = search._result_cursor

    def count_rows(cursor):
        cursor = original(cursor)
        factory = cursor.row_factory

        def record(c, values):
            materialized.append(values[0])
            return factory(c, values)

        cursor.row_factory = record
        return cursor

    monkeypatch.setattr(search, "_result_cursor", count_rows)
    assert len(run_search(request, Event()).rows) == 1
    assert materialized == [str(paths[1])]


def test_mcp_favorites_paginate_after_scope_and_deduplication(libraries):
    a, b, shared, paths = libraries
    session = Session()
    session.libraries = {"a": a.path, "b": b.path}
    context = {"shared": shared.path}
    options = dict(favorites_only=True, query="slam", limit=1)
    first = session.search(Search(**options), context)
    assert first["results"][0]["name"] == paths[1].name and first["has_more"]
    second = session.search(Search(**options, offset=1), context)
    assert second["results"][0]["name"] == paths[2].name and not second["has_more"]
    assert session.search(Search(**options, collection_id=42), context)["results"] == []
