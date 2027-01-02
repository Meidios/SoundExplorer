"""Test resumable takes and acoustic search using synthetic audio."""

from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf
from test_frontend import app_module, mapped_sound, window  # noqa: F401

from soundexplorer_services import loop_index as li


def populate(db, directory, count=4):
    directory.mkdir(exist_ok=True)
    result = []
    for n in range(count):
        path = directory / ("other.wav" if not n else f"Loop {n}.wav")
        rng = np.random.default_rng(n)
        samples = np.zeros(48000)
        for start in (1000, 16500, 34000):
            samples[start:start+6000] = rng.normal(0, .2, 6000)
        sf.write(path, samples, 48000)
        stat = path.stat()
        row = mapped_sound(path, n)
        row.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns, dur=1., rate=48000, ch=1)
        result.append(row)
    db.upsert_many(result)
    return result


def run(db, cfg, folder="", only=False, stop=None):
    return li.analyze(db, cfg, str(folder), only, stop or Event(), Event(), lambda _: None)


def test_pause_reopen_skip_modified_and_removed(window, tmp_path, monkeypatch):  # noqa: F811
    db = window.db
    data = populate(db, tmp_path / "Loop collection")
    original = li._extract
    stop = Event()
    cfg = dict(region_auto=False, region_threshold_db=-55)
    calls = []

    def interrupt(*args):
        calls.append(args[0])
        if len(calls) == 2:
            stop.set()
        return original(*args)

    monkeypatch.setattr(li, "_extract", interrupt)
    state = run(db.path, cfg, tmp_path / "Loop collection", True, stop)
    assert state["state"] == "paused" and state["done"] == 1 and state["slices"] == 3
    assert li.status(db.path, cfg) == state
    monkeypatch.setattr(li, "_extract", original)
    resumed = run(db.path, cfg, state["folder"], state["loops_only"])
    assert resumed["reused"] == 1 and resumed["done"] == 3 and resumed["slices"] == 9
    assert run(db.path, cfg)["reused"] == 3
    from soundexplorer_core.source_identity import result_path_key
    from soundexplorer_services import take_index
    from soundexplorer_services.search import SearchRequest

    def no_decode(*args):
        raise AssertionError("Already analyzed")

    monkeypatch.setattr(take_index, "detect_takes", no_decode)
    req = SearchRequest(databases=(db.path,), loop_index_dir=str(li.root(cfg)), region_settings=li.settings(cfg)[0])
    with take_index.take_reader(req, Event()) as reader:
        assert len(reader.load(data[1]["path"], result_path_key(data[1]["path"]))[1]) == 3
    hits = li.search([db.path], cfg, "短音 bright", Event())
    assert len(hits) == 12 and all(h["rate"] == 48000 and 0 <= h["start"] < h["end"] <= h["frames"] for h in hits)
    assert li.search([db.path], dict(cfg, take_pre_ms=25), "", Event()) == []
    src = Path(data[0]["path"])
    sf.write(src, np.zeros(1200), 48000)
    assert len(li.search([db.path], cfg, "", Event())) == 9
    db.conn.execute("UPDATE files SET is_missing=1 WHERE path=?", (data[1]["path"],))
    db.conn.commit()
    assert len(li.search([db.path], cfg, "", Event())) == 6
    assert run(db.path, cfg)["failed"] == 1


def test_reference_tolerates_gain_and_dither():
    from soundexplorer_core.analysis import FEATURE_WEIGHTS, compute_features, robust_statistics
    from soundexplorer_services.search import similarity_distances

    signals = []
    for n in range(24):
        x = np.zeros(48000, dtype=np.float32)
        for start in (500, 16500, 32500):
            t = np.arange(5600) / 48000
            x[start:start+5600] = (np.sin(2*np.pi*(260+n*103)*t)*.24 +
                                   np.random.default_rng(start+n).normal(0, .012+n/6200, len(t)))
        signals.append(x)
    vectors = [compute_features(x[:, None], 48000) for x in signals]
    matrix = np.asarray([[getattr(v, key) for key in FEATURE_WEIGHTS] for v in vectors], dtype=float)
    for gain, noise in ((1., 0.), (.25, 0.), (.87, .0001)):
        # Near-silence becomes a large zero-crossing outlier without changing the actual note.
        sample = signals[17]*gain + np.random.default_rng(78).normal(0, noise, 48000)
        ref = compute_features(sample.astype("float32")[:, None], 48000)
        target = np.asarray([getattr(ref, key) for key in FEATURE_WEIGHTS], dtype=float)
        distances = similarity_distances(matrix, target, None, robust_statistics([ref]+vectors), Event(), supplied=True)
        assert np.argmin(distances) == 17
