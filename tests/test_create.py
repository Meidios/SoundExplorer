import json
import sqlite3
from types import SimpleNamespace

import soundfile as sf
from PySide6.QtWidgets import QApplication, QWidget

from soundexplorer_core.create import MODES, make_recipe, validate_recipe
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.storage import AudioFilters
from soundexplorer_core.studio import Studio, recording
from soundexplorer_services.layer_pools import PoolContext, _request
from soundexplorer_ui.create import CreateDialog, _pool_for_search, _preflight_versions


def clip(path, rate=48000):
    sf.write(path, [[0.0], [0.2], [0.0], [0.0]], rate, subtype="FLOAT")
    return recording(path, "library.db")


def test_create_recipe_round_trip_and_search_snapshot(tmp_path):
    first = clip(tmp_path / "impact-a.wav")
    second = clip(tmp_path / "impact-b.wav")
    query = dict(kind="Same query", text="impact", databases=["library.db"])
    recipe = make_recipe("Impact create", [first, second], [query, query], seed=23, count=4)
    assert recipe["items"][0].get("version") is None
    assert recipe["mode"] == MODES[3]
    restored = validate_recipe(json.loads(json.dumps(recipe)))
    assert restored["name"] == "Impact create"
    assert restored["pools"][0]["text"] == "impact"

    studio = Studio(sqlite3.connect(":memory:"))
    key = studio.save_create_recipe(recipe["name"], recipe)
    assert studio.create_recipes()[0][0] == key
    assert studio.load_create_recipe(key)["seed"] == 23
    studio.save_create_recipe(recipe["name"], dict(recipe, seed=24))
    assert studio.load_create_recipe(key)["seed"] == 24


def test_current_search_pool_captures_scope_filters_and_favorites():
    request = SimpleNamespace(
        text="metal",
        folder="D:/SFX",
        filters=AudioFilters(channels=2),
        databases=("D:/one.db", "D:/two.db"),
        collection=("D:/SFX/a.wav",),
        favorites=frozenset(("D:/SFX/a.wav",)),
        segment=True,
        segment_deduplicate=False,
        reference="D:/SFX/ref.wav",
        reference_bounds=(100, 200),
        external_reference=True,
        weights={"brightness": 2.0},
    )
    window = SimpleNamespace(_search=SimpleNamespace(_request=request))
    pool = _pool_for_search(window)
    assert pool["kind"] == "Same query"
    assert pool["text"] == "metal"
    assert pool["folder"] == "D:/SFX"
    assert pool["databases"] == ["D:/one.db", "D:/two.db"]
    assert pool["paths"] == ["D:/SFX/a.wav"]
    assert pool["favorites"] == ["D:/SFX/a.wav"]
    assert pool["filters"]["channels"] == 2
    assert pool["segment"] and not pool["segment_deduplicate"]
    assert pool["reference_bounds"] == [100, 200]
    request = _request({}, pool, PoolContext(("D:/one.db", "D:/two.db"), [], {}, {}), None)
    assert request.segment and not request.segment_deduplicate
    assert request.reference_bounds == (100, 200)
    assert request.weights == {"brightness": 2.0}


def test_create_source_preflight_detects_change_and_offline(tmp_path):
    first = clip(tmp_path / "first.wav")
    second = clip(tmp_path / "second.wav")
    first["version"] = list(SourceIdentity.from_stat((tmp_path / "first.wav").stat()))
    second["version"] = list(SourceIdentity.from_stat((tmp_path / "second.wav").stat()))
    recipe = make_recipe("Preflight", [first, second], [{"kind": "Same file Take"}] * 2)
    (tmp_path / "first.wav").write_bytes(b"changed")
    (tmp_path / "second.wav").unlink()
    items, changed = _preflight_versions(recipe["items"], recipe)
    assert len(items) == 2 and changed == [0, 1]


def test_create_dialog_builds_recipe_from_source_clips(tmp_path):
    items = [clip(tmp_path / "a.wav"), clip(tmp_path / "b.wav")]
    app = QApplication.instance() or QApplication([])
    window = SimpleNamespace(_search=SimpleNamespace(_request=None))
    parent = QWidget()
    dialog = CreateDialog(window, items, parent)
    try:
        assert dialog.table.rowCount() == 2
        dialog.name.setText("Quick impact")
        dialog.count.setValue(3)
        dialog.seed.setValue(17)
        dialog.use_search.setChecked(False)
        recipe = dialog.values()
        assert recipe["name"] == "Quick impact"
        assert recipe["count"] == 3 and recipe["seed"] == 17
        assert len(recipe["items"]) == 2
        assert all(pool["kind"] == "Same file Take" for pool in recipe["pools"])
    finally:
        dialog.deleteLater()
        parent.deleteLater()
        app.processEvents()


def test_reopened_create_dialog_keeps_saved_source_version(tmp_path):
    items = [clip(tmp_path / "a.wav"), clip(tmp_path / "b.wav")]
    saved_versions = [[11, 22], [33, 44]]
    recipe = make_recipe(
        "Saved", [dict(item, create_source_version=version) for item, version in zip(items, saved_versions, strict=True)],
        [{"kind": "Same file Take"}] * 2,
    )
    app = QApplication.instance() or QApplication([])
    window = SimpleNamespace(_search=SimpleNamespace(_request=None))
    parent = QWidget()
    dialog = CreateDialog(window, recipe["items"], parent, recipe)
    try:
        assert [item["create_source_version"] for item in dialog.values()["items"]] == saved_versions
    finally:
        dialog.deleteLater()
        parent.deleteLater()
        app.processEvents()
