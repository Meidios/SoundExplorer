import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import numpy as np
import pytest
import soundfile as sf
from test_layers import pulse, render, worker

from soundexplorer_core.creation import assemble, reverse_layer, variants
from soundexplorer_core.layers import composition, layer, timeline
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.studio import Studio, recording
from soundexplorer_services import layer_automation, layer_mix
from soundexplorer_services.creation import render_compounds
from soundexplorer_services.layer_mix import BLOCK, MixHeads, MixSource, export_layers, mix_blocks


def note(path, frequency=440):
    t = np.arange(24000) / 48000
    x = .2 * np.sin(2 * np.pi * frequency * t)
    sf.write(path, np.stack([x, -x], axis=1), 48000, subtype="FLOAT")
    return layer(recording(path), list(SourceIdentity.from_stat(path.stat())))


def controls():
    return dict(amounts=dict(pitch=(5, 4), offset=(40, 1), gain=(6, 4), pan=(60, 6), tone=(5, 4)),
                count=4, items=5, seed=17, strength=100, pitch_mode="Playrate", reverse=20, trim=True,
                length=.25, random=True, normalize=False)


@pytest.mark.parametrize("mode,steps,frames", [
    ("Playrate", 12, 12000), ("Pitch Shift", 12, 24000),
    ("Playrate", -12, 48000), ("Pitch Shift", -12, 24000),
])
def test_pitch_and_duration(tmp_path, mode, steps, frames):
    item = note(tmp_path / "source.wav")
    scene = composition([dict(item, curves={"pitch": [steps]}, pitch_mode=mode), dict(item, mute=True)])
    mix = render(scene)
    assert len(mix) == frames
    spectrum = np.abs(np.fft.rfft(mix[:, 0] * np.hanning(frames)))
    assert abs(np.argmax(spectrum) * 48000 / frames - 440 * 2 ** (steps / 12)) <= 4
    np.testing.assert_allclose(mix[:, 0], -mix[:, 1], atol=1e-6)


def test_bypass_curves_and_compound_roundtrip(tmp_path):
    a, b = note(tmp_path / "a.wav"), note(tmp_path / "b.wav", 610)
    preset = composition([a, b])
    batch = variants(preset, controls())
    assert len(batch) == 4 and batch == variants(preset, controls())
    assert "curves" not in a and "curves" not in b
    other = variants(composition([dict(a, bypass=["gain"]), dict(b, bypass=["tone", "pan"])]), controls())
    first, second = other[0]["layers"]
    assert "gain" not in first["curves"] and set(second["curves"]) == {"pitch", "gain"}
    assert first["curves"]["pan"] == batch[0]["layers"][0]["curves"]["pan"]
    assert first["offset"] == batch[0]["layers"][0]["offset"]
    scene = other[0]
    audio = render(scene)
    reader = MixSource(scene).open(lambda: False)
    try:
        preview = np.concatenate([reader.read(777), reader.read(len(audio) - 777)])
    finally:
        reader.close()
    np.testing.assert_array_equal(preview, audio)
    clips, _ = render_compounds(other[:2], tmp_path / "saved", "Hits", worker())
    studio = Studio(sqlite3.connect(":memory:"))
    studio.save(clips)
    saved = list(studio.picks())
    assert [c["label"] for c in saved] == ["Hits_01", "Hits_02"]
    np.testing.assert_array_equal(render(saved[0]["compound"]), audio)
    np.testing.assert_array_equal(sf.read(saved[0]["path"], dtype="float32")[0], audio)
    files, _ = export_layers([scene], tmp_path / "delivered", "Hits", "Mix + stems", "FLOAT", worker())
    np.testing.assert_array_equal(sf.read(files[0], dtype="float32")[0], audio)
    stems = [sf.read(path, dtype="float32")[0] for path in files[1:-1]]
    assert len(stems) == 2
    np.testing.assert_array_equal(stems[0] + stems[1], audio)


def test_locked_variations_keep_audio_and_other_groups_keep_their_seeds(tmp_path):
    original = composition([note(tmp_path / "a.wav"), note(tmp_path / "b.wav", 610)])
    first = variants(original, controls())
    before = render(first[1])
    changed = dict(controls(), seed=49, strength=20)
    rerolled = variants(original, changed, locked={2: first[1], 4: first[3]})
    baseline = variants(original, changed)
    assert rerolled[::2] == baseline[::2] and rerolled[1::2] == first[1::2]
    np.testing.assert_array_equal(render(rerolled[1]), before)


def test_item_pools_can_reassign_an_earlier_draw_for_a_later_row(tmp_path):
    a, b, c = [note(tmp_path / f"{i}.wav") for i in range(3)]
    pools = [[a, b], [a, c], [a, c]]
    values = dict(controls(), items=3, random=False)
    for scene in assemble([], values, worker().check, item_pools=pools):
        paths = [item["path"] for item in scene["layers"]]
        assert paths[0] == b["path"] and set(paths[1:]) == {a["path"], c["path"]}


def test_twenty_groups_five_layers(tmp_path):
    pool = [note(tmp_path / f"source{i}.wav") for i in range(7)]
    c = dict(controls(), count=20, reverse=100, transient_sync=False)
    scenes = assemble(pool, c, worker().check)
    assert len(scenes) == 20
    for scene in scenes:
        assert len({item["path"] for item in scene["layers"]}) == 5
        assert all(item["reverse"] and item["anchor"] == item["end"] - 1 for item in scene["layers"])
        assert abs(timeline(scene).frames - 12000) <= 2
    assert all(item["end"] == 24000 for item in pool)


def test_playrate_sweep_tracks_sync_and_reverse(tmp_path):
    item = dict(pulse(tmp_path / "hit.wav", anchor=18450), pitch_mode="Playrate", curves={"pitch": [-12, 12]})
    scene = composition([item, dict(item, mute=True)])
    plan = timeline(scene)
    assert plan.frames == 38400
    assert abs(np.argmax(render(scene)[:, 0]) - plan.anchor) <= 1
    flipped = reverse_layer(item)
    assert timeline(composition([flipped, dict(item, mute=True)])) == plan
    assert reverse_layer(flipped) == item


def test_automation_gain_balance_and_tone(tmp_path):
    item = note(tmp_path / "high.wav", 8000)

    def channel_mix(curves):
        return render(composition([dict(item, curves=curves), dict(item, mute=True)]))

    flat = channel_mix({})
    moving = channel_mix({"gain": [-12, 0], "pan": [-100, 100]})
    t = np.linspace(0, 1, len(flat))
    gain = 10 ** ((-12 + 12 * t) / 20)
    np.testing.assert_allclose(moving[:, 0], flat[:, 0] * gain * np.minimum(1, 2 - 2*t), atol=1e-6)
    np.testing.assert_allclose(moving[:, 1], flat[:, 1] * gain * np.minimum(1, 2*t), atol=1e-6)
    tone = channel_mix({"tone": [-9, 9]})
    assert np.std(tone[:1000]) < np.std(flat) * .6
    assert np.std(tone[-1000:]) > np.std(flat) * 2


@pytest.mark.parametrize("mode", ["Playrate", "Pitch Shift"])
def test_short_stereo_and_extreme_motion(tmp_path, mode):
    item = note(tmp_path / "micro.wav")
    for end in (8, 200, 24000):
        voice = dict(item, end=end, pitch_mode=mode, curves={"pitch": [24, -24, 24, -24]})
        scene = composition([voice, dict(item, mute=True)])
        x = render(scene)
        assert len(x) == timeline(scene).frames and np.isfinite(x).all()
        np.testing.assert_allclose(x[:, 0], -x[:, 1], atol=1e-6)


def test_create_sync_swells_and_attacks_keep_a_single_hit(tmp_path, monkeypatch):
    from soundexplorer_core.events import TakeSettings
    from soundexplorer_services import take_index
    from soundexplorer_services.creation import CreateSources
    from soundexplorer_services.search import SearchRequest

    rate = 48000
    rng = np.random.default_rng(73)
    t = np.arange(2 * rate) / rate
    pool = []
    starts = [4800, 24000, 43200, 62400]
    for i in range(5):
        if i < 2:
            x = rng.normal(0, .08, len(t)) * np.exp(-((t - (.55 + .25 * i)) / .17) ** 2)
            x[12000] = .98  # Loudest individual sample is not the energy center.
        elif i < 4:
            x = np.zeros_like(t)
            for start in starts:
                x[start:start + 8400] = .3 * np.cos(2 * np.pi * 900 * t[:8400]) * np.exp(-20 * t[:8400])
        else:
            x = rng.normal(0, .02, len(t))
        path = tmp_path / f"source{i}.wav"
        sf.write(path, np.column_stack([x, -x]), rate, subtype="FLOAT")
        pool.append(layer(recording(path), list(SourceIdentity.from_stat(path.stat()))))
    request = SearchRequest((), take_cache=tmp_path / "cuts.sqlite")
    sources = CreateSources(request, TakeSettings(35, 20), pool=pool)
    values = dict(controls(), count=1, items=4, strength=0, trim=False, reverse=0, transient_sync=True, random=False)
    assert sources.build(values, {}) is None
    (scene,), peaks = sources.build(values, {}, worker())
    assert len(sources.cuts) == 4
    assert sources.build(values, peaks) == ([scene], peaks)
    plan = timeline(scene)
    for j, (item, slot) in enumerate(zip(scene["layers"], plan.placements, strict=True)):
        assert slot.start + item["anchor"] - item["start"] == plan.anchor
        if j < 2:
            assert abs(item["anchor"] / rate - (.55 + .25 * j)) < .03
            assert slot.start < plan.placements[2].start
        else:
            assert item["anchor"] == starts[0] and item["end"] < starts[1]
            assert item["label"].endswith("Take 1")
    cache = CreateSources(request, pool=pool)
    monkeypatch.setattr(take_index, "detect_takes", lambda *_: pytest.fail("Cold read"))
    cache.build(values, {}, worker())
    (off,), _ = sources.build(dict(values, transient_sync=False), peaks)
    assert all(i["anchor"] == i["start"] for i in off["layers"])
    assert [v.start for v in timeline(off).placements] == [0] * 4


@pytest.mark.parametrize("reverse", [0, 100])
def test_create_sync_cropped_playrate_renders_one_common_anchor(tmp_path, reverse):
    sources = [pulse(tmp_path / f"{i}.wav", rate, anchor) for i, (rate, anchor) in enumerate(
        [(48000, 27600), (44100, 17500), (48000, 0), (96000, 1201)])]
    config = dict(controls(), transient_sync=True, items=4, count=5, reverse=reverse, length=.17)
    for scene in assemble(sources, config, worker().check):
        plan = timeline(scene)
        assert plan.frames <= 8160 + 2
        stems = [group for _, group in mix_blocks(scene)]
        for i, item in enumerate(scene["layers"]):
            assert item["start"] <= item["anchor"] < item["end"] and item["offset"] == 0
            stem = np.concatenate([group[i] for group in stems])
            assert abs(np.abs(stem[:, 0]).argmax() - plan.anchor) <= 3


@pytest.mark.parametrize("mode", ["Playrate", "Pitch Shift"])
def test_group_head_preserves_filter_history_and_timing(tmp_path, monkeypatch, mode):
    a = dict(note(tmp_path / "a.wav"), offset=-7., reverse=True, pitch_mode=mode,
             curves={"pitch": [-3, 5, 1], "tone": [4, -5], "gain": [-6, 1]})
    b = dict(pulse(tmp_path / "b.wav", 44100, 5000), offset=2.)
    scene = dict(composition([a, b]), lead=9., tail=32.)
    expected = render(scene)
    with ThreadPoolExecutor(max_workers=1) as pool:
        heads = MixHeads(pool)
        heads.prepare([scene])
    head = heads.get(scene)
    assert head.shape == (BLOCK, 2)
    assert heads.get(dict(scene, master=0.)) is None
    cold = layer_mix.mix_blocks
    opened = []

    def track(*args):
        opened.append(args[0])
        return cold(*args)

    monkeypatch.setattr(layer_mix, "mix_blocks", track)
    source = MixSource(scene, head=head)
    with closing(source.open(lambda: False)) as reader:
        first = reader.read(777)
        assert not opened
        rest = reader.read(len(expected) - 777)
    assert len(opened) == 1
    np.testing.assert_array_equal(np.concatenate([first, rest]), expected)
    assert source.peak == np.max(abs(expected))
    assert MixSource(scene, single=0, head=head).head is None

    sf.write(a["path"], np.zeros(100), 48000)
    with closing(source.open(lambda: False)) as reader, pytest.raises(ValueError, match="changed"):
        reader.read(1)
    assert "changed" in source.error


def test_group_head_cancellation_short_clip_and_network_skip(tmp_path, monkeypatch):
    item = dict(note(tmp_path / "short.wav"), end=1100, anchor=0)
    old = composition([item, item])
    current = dict(old, master=-12.)
    expected = render(current)
    started, release = Event(), Event()
    opened = []
    cold = layer_mix.mix_blocks

    def delayed(scene, *args):
        opened.append(scene)
        if scene is old:
            started.set()
            assert release.wait(4)
        yield from cold(scene, *args)

    monkeypatch.setattr(layer_mix, "mix_blocks", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        heads = MixHeads(pool)
        heads.prepare([old])
        try:
            assert started.wait(4)
            assert heads.get(old) is None
            heads.prepare([current])
        finally:
            release.set()
    assert heads.get(old) is None
    source = MixSource(current, head=heads.get(current))
    with closing(source.open(lambda: False)) as reader:
        np.testing.assert_array_equal(reader.read(source.frames), expected)
    assert len(opened) == 2
    heads.prepare([])
    assert heads.get(current) is None
    monkeypatch.setattr(layer_mix, "is_network_path", lambda path: True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        heads = MixHeads(pool)
        heads.prepare([old])
    assert heads.get(old) is None and len(opened) == 2


@pytest.mark.parametrize("rate", [44100, 48000, 96000, 192000])
def test_tone_cold_start_handoff_matches_lfilter(monkeypatch, rate):
    data = np.random.default_rng(7).normal(size=(16384, 2)).astype(np.float32)
    curves = {"tone": [7., -5., 3.]}
    item = dict(curves=curves, pitch_mode="Playrate")
    blocks = [data[:777], data[777:8192], data[8192:]]
    expected = list(layer_automation.automate(blocks, item, len(data), rate, lambda: False))
    started, release = Event(), Event()

    def wait_for_import(name):
        assert name == "scipy.signal"
        started.set()
        assert release.wait(4)

    monkeypatch.setattr(layer_automation, "import_module", wait_for_import)
    actual = layer_automation.automate(blocks, item, len(data), rate, lambda: False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(layer_automation.warm_filters)
        try:
            assert started.wait(4)
            np.testing.assert_array_equal(next(actual), expected[0])
            np.testing.assert_array_equal(next(actual), expected[1])
        finally:
            release.set()
        future.result()
    np.testing.assert_array_equal(next(actual), expected[2])
