from threading import Event

import numpy as np
import pytest
import soundfile as sf
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.events import RegionSettings, TakeSettings
from soundexplorer_services import segment_search
from soundexplorer_services.reaper_plan import (
    preview_boundaries,
    replace_preflight,
    transfer_capabilities,
)

RATE = 48_000


def write_events(path, *, scale=1.0):
    audio = np.zeros((RATE, 2), dtype=np.float32)
    for start, end in ((0, 4_800), (14_400, 24_000), (38_400, RATE)):
        audio[start + 5 : end, 0] = 0.15 * scale
        audio[start + 600 : start + 1_560, 0] = 0.45 * scale
        audio[start + 55, 0] = 0.75 * scale
    audio[:, 1] = -audio[:, 0]
    sf.write(path, audio, RATE, subtype="FLOAT")


def file_row(path):
    return {"path": str(path), "name": path.name, "category": "Test", "subcategory": "Events"}


def test_segment_search_keeps_same_file_segments_distinct_and_deduplicates(tmp_path):
    reference = tmp_path / "reference.wav"
    candidate = tmp_path / "candidate.wav"
    write_events(reference)
    write_events(candidate, scale=0.9)

    rows = segment_search.build_segments(
        [file_row(candidate), file_row(candidate)],
        region_settings=RegionSettings(),
        take_settings=TakeSettings(0, 0, "start", 0),
        cache=tmp_path / "segments.sqlite3",
    )
    assert len(rows) >= 3
    assert len({row["segment_id"] for row in rows}) == len(rows) // 2

    ranked = segment_search.rank_segments((reference, 0, RATE), rows, deduplicate=True)
    duplicate_ranked = segment_search.rank_segments((reference, 0, RATE), rows, deduplicate=False)
    assert len(ranked) * 2 == len(duplicate_ranked)
    assert all(row["start_frame"] < row["end_frame"] for row in ranked)
    assert all("segment_id" in row and row["reference"]["path"] == str(reference) for row in ranked)


def test_segment_feature_cache_is_reused_and_cancelled(tmp_path, monkeypatch):
    path = tmp_path / "events.wav"
    write_events(path)
    cache = tmp_path / "segments.sqlite3"
    rows = [file_row(path)]
    first = segment_search.build_segments(rows, cache=cache)
    assert first

    def cache_miss(*_args, **_kwargs):
        raise AssertionError("segment feature cache was not used")

    monkeypatch.setattr(segment_search, "compute_features", cache_miss)
    second = segment_search.build_segments(rows, cache=cache)
    assert [row["segment_id"] for row in second] == [row["segment_id"] for row in first]

    cancelled = Event()
    cancelled.set()
    with pytest.raises(InterruptedError):
        segment_search.build_segments(rows, cache=cache, cancel=cancelled)


def test_segment_rows_keep_source_identity_and_refresh_shared_thumbnail(app_module):  # noqa: F811
    from soundexplorer_ui.results import FileTableModel

    path = "C:/synthetic/shared.wav"
    rows = [
        {"path": path, "segment_id": "segment:one", "name": "shared.wav"},
        {"path": path, "segment_id": "segment:two", "name": "shared.wav"},
    ]
    model = FileTableModel(app_module.MainWindow.COLS)
    model.set_rows(rows, sources={"segment:one": "one.db", "segment:two": "two.db"})

    assert model.source_for_row(rows[0]) == "one.db"
    assert model.source_for_key("segment:two") == "two.db"
    assert model.source_for(path) == "one.db"

    batches = []
    changed = []
    model.thumbnailRequested.connect(batches.append)
    model.dataChanged.connect(lambda top, bottom, *_: changed.append((top.row(), bottom.row())))
    assert model.thumbnail(rows[0]) == []
    until(lambda: batches)
    assert model.thumbnail(rows[1]) == []
    model.accept_thumbnails({app_module.normalize_path(path): [[0.6, -0.2]]})

    assert model.thumbnail(rows[0]) == [[0.6, -0.2]]
    assert model.thumbnail(rows[1]) == [[0.6, -0.2]]
    assert {row for row, _ in changed} == {0, 1}


def test_reaper_boundary_policies_preserve_trim_pad_and_reject():
    selected = [{"item_id": "item-1", "take_id": "take-1", "length": 1.0}]

    preserve = replace_preflight(selected, [{"item_id": "item-1", "take_id": "take-1", "source_length": 0.5, "boundary": "preserve"}])[0]
    assert preserve["item_length"] == pytest.approx(1.0)
    assert not preserve["render_required"]

    trim_short = replace_preflight(selected, [{"item_id": "item-1", "source_length": 0.5, "boundary": "trim"}])[0]
    trim_long = replace_preflight(selected, [{"item_id": "item-1", "source_length": 1.5, "boundary": "trim"}])[0]
    assert trim_short["item_length"] == pytest.approx(0.5)
    assert trim_long["item_length"] == pytest.approx(1.0)

    pad_short = replace_preflight(selected, [{"item_id": "item-1", "source_length": 0.5, "boundary": "pad"}])[0]
    pad_long = replace_preflight(selected, [{"item_id": "item-1", "source_length": 1.5, "boundary": "pad"}])[0]
    assert pad_short["item_length"] == pytest.approx(1.0) and pad_short["render_required"]
    assert pad_long["item_length"] == pytest.approx(1.5) and not pad_long["render_required"]

    with pytest.raises(ValueError, match="differs"):
        replace_preflight(selected, [{"item_id": "item-1", "source_length": 0.5, "boundary": "reject"}])


def test_reaper_layer_preview_and_parameter_capabilities():
    preview = preview_boundaries(
        [{"items": [{"position": -0.25, "length": 0.5}, {"position": 0.1, "length": 0.25}]}],
        policy="pad",
    )
    assert preview["start"] == pytest.approx(-0.25)
    assert preview["end"] == pytest.approx(0.35)
    assert preview["requires_confirmation"]
    assert {item["action"] for item in preview["columns"][0]["items"]} == {"pad"}

    capabilities = transfer_capabilities([{"pan": 0.4, "processing": {"bands": [{"frequency": 800}]}}])
    assert "pan" not in capabilities["unsupported"]
    assert "eq" in capabilities["unsupported"] and capabilities["render_required"]


def test_desktop_segment_search_selects_and_restores_the_first_range(window, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_ui.results import TableSelection

    window._settings["auto_play"] = False
    reference = tmp_path / "reference.wav"
    candidate = tmp_path / "candidate.wav"
    write_events(reference)
    write_events(candidate, scale=0.9)
    window.db.upsert(sample(reference, 1))
    window.db.upsert(sample(candidate, 2))
    window._refresh()
    wait_results(window, 2)
    window.tbl.restore_selection(TableSelection((str(reference),), str(reference)))
    monkeypatch.setattr(window.player, "_ensure_stream", lambda: True)
    window._request_preview(False, 0)
    until(lambda: window.infoPanel.path == str(reference))
    window.wav.select_frames(0, 4_800)

    window._segment_similarity_selection()
    until(
        lambda: bool(window.tbl.model().rows)
        and window._active_tab.segment_search
        and window.cnt.text().endswith("segments")
    )
    row = window.tbl.model().rows[0]
    assert row["segment_id"].startswith("segment:")
    assert window.tbl.get_selected_paths() == [row["path"]]
    until(lambda: window.wav.timeline.selection == (row["start_frame"], row["end_frame"]))
