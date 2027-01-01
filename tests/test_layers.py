import json
import os
import random
import sqlite3
from dataclasses import asdict
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from test_frontend import app_module, until, wait_results, window  # noqa: F401
from test_takes import series

from soundexplorer_core.layers import audible, composition, generate, layer, roll_layer, timeline
from soundexplorer_core.loops import Loop
from soundexplorer_core.processing import Band, Processing
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.studio import Studio, recording
from soundexplorer_services.layer_mix import MixSource, export_layers, mix_blocks, relink
from soundexplorer_services.layer_pools import PoolContext, resolve, variations
from soundexplorer_services.player import Player
from soundexplorer_ui.layers import Layers


def worker(cancelled=lambda: False):
    def check():
        if cancelled():
            raise InterruptedError
    return SimpleNamespace(isInterruptionRequested=cancelled, check=check, progress=SimpleNamespace(emit=lambda *args: None))


def pulse(path, rate=48000, anchor=12001, level=.35, channels=1):
    data = np.zeros((rate, channels), np.float32)
    data[anchor] = level
    sf.write(path, data, rate, subtype="FLOAT")
    return layer(dict(recording(path), anchor=anchor), list(SourceIdentity.from_stat(path.stat())))


@pytest.fixture
def scene(tmp_path):
    a = dict(pulse(tmp_path / "a.wav", 44100), offset=-10., pan=-100.)
    b = dict(pulse(tmp_path / "b.wav", 96000, 51002, channels=2), offset=25., reverse=True, speed=1.23, pan=100.)
    return dict(composition([a, b]), lead=18., tail=52.)


def render(preset, single=None):
    return np.concatenate([mix for mix, _ in mix_blocks(preset, single=single)])


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_sync_and_offsets(scene, rate):
    scene["rate"] = rate
    plan = timeline(scene)
    mix = render(scene)
    assert len(mix) == plan.frames
    assert not mix[:round(.018 * rate)].any() and not mix[-round(.052 * rate):].any()
    for i, item in enumerate(scene["layers"]):
        pos = np.argmax(abs(mix[:, i]))
        assert abs(pos - (plan.anchor + round(rate * item["offset"] / 1000))) <= 1


def test_eight_layers_undoable_solo_and_stems(scene, tmp_path):
    items = scene["layers"]
    scene["layers"] = items * 4
    scene["layers"][1] = dict(items[1], mute=True)
    scene["layers"][2] = dict(items[0], processing=asdict(Processing((Band(440, 4),))))
    assert audible(scene["layers"]) == [0, 2, 3, 4, 5, 6, 7]
    out, _ = export_layers([scene], tmp_path, "Impact", "Mix + stems", "FLOAT", worker())
    assert len(out) == 9
    mix = sf.read(out[0], dtype="float32")[0]
    stems = [sf.read(path, dtype="float32")[0] for path in out[1:-1]]
    np.testing.assert_array_equal(mix, sum(stems))
    np.testing.assert_array_equal(mix, render(scene))
    report = json.loads(out[-1].read_text(encoding="utf-8"))[0]
    assert report["frames"] == len(mix) and report["sync_frame"] == timeline(scene).anchor
    assert report["rendered_wav"]["mix"] == out[0].name
    scene["layers"][4] = dict(items[0], solo=True)
    np.testing.assert_array_equal(render(scene), render(scene, 4))
    assert render(scene, 1).any()


@pytest.mark.parametrize("reverse", [True, False])
def test_loop_and_reader(scene, reverse):
    item = scene["layers"][0]
    loop = Loop(0, 36000, 555, "S-curve")
    clip = loop.clip(item, (0, item["frames"]), SourceIdentity(*item["version"]))
    scene["layers"][0] = dict(clip, reverse=reverse, speed=.85)
    expected = render(scene)
    source = MixSource(scene)
    reader = source.open(lambda: False)
    parts = []
    try:
        while reader.position < source.frames:
            parts.append(reader.read(min(1151, source.frames - reader.position)))
    finally:
        reader.close()
    assert abs(np.argmax(abs(expected[:, 0])) - (timeline(scene).anchor - 480)) <= 1
    assert source.peak == np.max(abs(expected))
    np.testing.assert_array_equal(np.concatenate(parts), expected)


def test_conflict_cancel_pcm_and_versions(tmp_path, scene, monkeypatch):
    orig = tmp_path / "Shot_001_Mix.wav"
    orig.write_bytes(b"preserve")
    files, peak = export_layers([scene], tmp_path, "Shot", "Mix", "PCM_24", worker())
    assert peak > 0 and files[0] != orig and orig.read_bytes() == b"preserve"
    with pytest.raises(ValueError, match="clip"):
        export_layers([dict(scene, master=34.)], tmp_path, "Loud", "Mix", "PCM_16", worker())
    assert not list(tmp_path.glob("Loud*"))
    first = tmp_path / "Stop_001_Mix.wav"
    with pytest.raises(InterruptedError):
        export_layers([scene], tmp_path, "Stop", "Mix + stems", "FLOAT", worker(first.exists))
    assert not list(tmp_path.glob("Stop*"))
    with pytest.raises(InterruptedError):
        next(mix_blocks(scene, lambda: True))
    a = scene["layers"][0]
    os.utime(a["path"], ns=(a["version"][1], a["version"][1] + 4000000000))
    with pytest.raises(ValueError, match="changed"):
        render(scene)
    with pytest.raises(ValueError, match="changed"):
        relink(a, scene["layers"][1]["path"])
    scene["layers"][0] = relink(a, a["path"])
    assert render(scene).any()
    scene["layers"][0]["path"] = str(tmp_path / "missing.wav")
    with pytest.raises(ValueError, match="offline"):
        render(scene)


def test_random_controls_and_snapshots(scene):
    a, b = scene["layers"]
    a["rules"].update(offset=(-8, -2, False), pan=(10, 30, False), chance=(0, 0, False))
    b["locked"] = True
    r = roll_layer(a, random.Random(7), "offset")
    assert -8 <= r["offset"] <= -2 and r["pan"] == a["pan"] and r["present"]
    r = roll_layer(r, random.Random(7))
    assert not r["present"] and 10 <= r["pan"] <= 30 and -8 <= r["offset"] <= -2
    assert len(generate(scene, {})) == 1
    a["rules"]["chance"] = (100, 100, False)
    results = generate(scene, {})
    assert len(results) == 8 and generate(scene, {}) == results
    assert all(s["layers"][1] == b for s in results)
    store = Studio(sqlite3.connect(":memory:"))
    preset = store.save_layers("Work", scene)
    batch = store.save_layers("Work", scene, results)
    assert [entry[1] for entry in store.layer_sets()] == ["Results", "Preset"]
    assert store.load_layers(preset)["results"] is None
    restored = store.load_layers(batch)
    np.testing.assert_array_equal(render(restored["results"][0]), render(results[0]))
    np.testing.assert_array_equal(render(generate(restored["preset"], {})[1]), render(results[1]))
    assert not generate(dict(scene, duration=.001), {})


def test_pool_resolution_same_file_clips_and_empty_candidates(tmp_path):
    source = tmp_path / "events.wav"
    series(source)
    original = layer(dict(recording(source), anchor=55), list(SourceIdentity.from_stat(source.stat())))
    context = PoolContext((str(tmp_path / "library.db"),), [original], {}, {})
    original["pool"] = dict(kind="Same file Take", text="", duration=0., level=0.)
    choices, message = resolve(original, context, worker(), 17, limit=8)
    assert len(choices) >= 2
    assert not message
    assert all(choice["path"] == str(source) for choice in choices)
    assert all((choice["start"], choice["end"]) != (original["start"], original["end"]) for choice in choices)

    other = tmp_path / "other.wav"
    sf.write(other, np.zeros((4800, 1), np.float32), 48000)
    other_clip = layer(dict(recording(other), anchor=100), list(SourceIdentity.from_stat(other.stat())))
    original["pool"] = dict(kind="Clips", text="other", bin=None, duration=0., level=0.)
    context.clips.append(other_clip)
    choices, message = resolve(original, context, worker(), 23, limit=1)
    assert len(choices) == 1 and choices[0]["path"] == str(other)
    assert not message

    original["pool"] = dict(kind="Clips", text="other", bin=None, duration=1., level=0.)
    other_clip["end"] = other_clip["start"] + 2400
    choices, message = resolve(original, context, worker(), 23, limit=1)
    assert choices == [] and "No other online match" in message


def test_pool_variations_keep_source_when_pool_is_empty(scene):
    preset = dict(composition(scene["layers"]), mode="Layer pools", count=3, seed=11)
    for item in preset["layers"]:
        item["pool"] = dict(kind="Clips", text="does-not-exist", bin=None, duration=0., level=0.)
    context = PoolContext(("offline.db",), preset["layers"], {}, {})
    batch, warnings = variations(preset, context, worker())
    assert len(batch) == 1
    assert warnings and all(scene["layers"] == result["layers"] for result in batch)


def test_layers_dialog_preview_generation_and_undo(window, tmp_path, monkeypatch):  # noqa: F811
    wait_results(window, 0)
    monkeypatch.setattr(Player, "_ensure_stream", lambda player: setattr(player, "_output_sr", 48000) or
                        setattr(player, "_output_ch", 2) or True)
    clips = []
    for index in range(2):
        path = tmp_path / f"layer-{index}.wav"
        sf.write(path, np.eye(12000, 2, dtype=np.float32), 48000)
        clips.append(layer(dict(recording(path), anchor=1000 + index * 200),
                           list(SourceIdentity.from_stat(path.stat()))))
    dialog = Layers(window, "Layer test", composition(clips))
    dialog.show()
    try:
        assert dialog.table.rowCount() == 2
        dialog.count.setValue(2)
        dialog.generate.click()
        assert dialog.results.rowCount() == 3
        old_gain = dialog.item["gain"]
        dialog.fields["gain"].setValue(old_gain - 3)
        assert dialog.item["gain"] == old_gain - 3
        dialog.undo.click()
        assert dialog.item["gain"] == old_gain
        dialog.play()
        until(lambda: dialog.audition.player is not None and dialog.audition.player._ring_frames > 0)
        dialog.stop()
    finally:
        dialog.reject()
        dialog.deleteLater()
