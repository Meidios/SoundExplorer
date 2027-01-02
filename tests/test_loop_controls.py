"""Loop dialog and restart tests with isolated catalogs."""

from pathlib import Path
from threading import Event

from test_frontend import app_module, preview_output, until, window  # noqa: F401
from test_loop_index import populate

from soundexplorer_services import loop_index as li


def test_dialog_controls(window, tmp_path, monkeypatch, preview_output):  # noqa: F811
    data = populate(window.db, tmp_path / "media")
    source = Path(data[1]["path"])
    original = source.read_bytes()
    window._settings.update(region_auto=False, region_threshold_db=-55)
    window.bLoops.click()
    d = window.loop_dialog
    d.start.click()
    d.pause.click()
    until(lambda: not d.job)
    assert d.saved["state"] == "paused"
    d.hide()
    window.bLoops.click()
    assert d.saved["state"] == "paused"
    d.cancel.click()
    assert li.status(window.db.path, window._settings)["state"] == "cancelled"
    d.start.click()
    until(lambda: not d.job)
    assert d.saved["state"] == "complete" and d.hits
    d.query.setText("Loop 1 short")
    d.find.click()
    until(lambda: not d.job)
    assert len(d.hits) == 3
    d.play(True)
    until(lambda: window.player.frames == 48000 and not window._preview.pending)
    d.play(False)
    until(lambda: not window._preview.pending)
    assert not window.wav.timeline.selection and not window.bTake.isChecked()
    assert original == source.read_bytes()
    d.start.click()
    d.cancel.click()
    until(lambda: not d.job)
    assert d.saved["state"] == "cancelled"


def test_shutdown_during_analysis_persists(app_module, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_ui.ucs import UCSManager

    monkeypatch.setattr(UCSManager, "start_updates", lambda self: None)
    first = app_module.MainWindow()
    first.show()
    db = first.db.path
    populate(first.db, tmp_path / "My Loops", 8)
    original = li._extract
    waiting = Event()

    def controlled(*args):
        if args[0].endswith("Loop 2.wav"):
            waiting.set()
            while True:
                args[3]()
                Event().wait(.01)
        return original(*args)

    monkeypatch.setattr(li, "_extract", controlled)
    try:
        first.bLoops.click()
        first.loop_dialog.start.click()
        until(waiting.is_set)
    finally:
        first.close()
        until(lambda: first._closed)
    monkeypatch.setattr(li, "_extract", original)
    second = app_module.MainWindow()
    try:
        second.show()
        assert second.db.path == db
        second.bLoops.click()
        d = second.loop_dialog
        assert d.saved["state"] == "paused" and d.saved["done"] == 1
        d.start.click()
        until(lambda: d.job is None)
        # The one-shot in My Loops does not match the default filename/metadata filter.
        assert d.only.isChecked()
        assert d.saved["reused"] == 1 and d.saved["done"] == 7
    finally:
        second.close()
        until(lambda: second._closed)
