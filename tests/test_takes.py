import json
import os
import time
from dataclasses import replace
from threading import Event
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.events import RegionDetector, RegionSettings, Take, TakeSettings, detect_takes
from soundexplorer_core.processing import Band
from soundexplorer_core.random_audition import Parameters, Shuffle, ranges
from soundexplorer_core.take_query import split_take_query
from soundexplorer_services.search import SearchRequest, run_search
from soundexplorer_ui.results import COL_FILENAME

RATE = 48000


def series(path):
    audio = np.zeros((RATE, 2), dtype=np.float32)
    for start, end in [(0, 4800), (14400, 24000), (38400, 48000)]:
        audio[start + 5:end, 0] = .15
        audio[start + 600:start + 1560, 0] = .45
        audio[start + 55, 0] = .75
    audio[:, 1] = -audio[:, 0]
    sf.write(path, audio, RATE)
    return audio


@pytest.fixture
def loaded(window, tmp_path, monkeypatch):  # noqa: F811
    w = window
    wait_results(w, 0)
    w._settings.update(auto_play=False, take_pre_ms=10, take_post_ms=20, take_sync="peak")
    path = tmp_path / "foley.wav"
    series(path)
    w.db.upsert(sample(path, 1))
    w._refresh()
    wait_results(w, 1)
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = RATE, 2
    from soundexplorer_ui.results import TableSelection
    w.tbl.restore_selection(TableSelection((str(path),), str(path)))
    w._request_preview(False, 0)
    assert w.tbl.get_selected_paths() == [str(path)]
    w.tbl.setFocus()
    until(lambda: len(w.takes.events) == 3)
    return w


def test_take_offsets_and_all_sync_modes(tmp_path):
    path = tmp_path / "series.wav"
    audio = series(path)
    settings = RegionSettings()
    detector = RegionDetector(settings)
    for block in np.array_split(audio, 173):
        detector.feed(block, RATE)
    rate, events = detect_takes(str(path), settings, lambda: None)
    assert rate == RATE and events == detector.takes()
    assert [(e.start, e.end) for e in events] == [(0, 4800), (14400, 24000), (38400, RATE)]
    for e in events:
        assert e.onset == e.start + 5 and e.peak == e.start + 55
        assert abs(e.rms_peak - e.start - 1080) <= detector.hop
        for mode, anchor in [("start", e.start), ("onset", e.onset), ("peak", e.peak),
                             ("rms_peak", e.rms_peak), ("manual", e.start + 960)]:
            assert TakeSettings(10, 25, mode, 20).bounds(e, RATE, 0, RATE) == (
                max(0, e.start - 480), min(RATE, e.end + 1200), anchor)
    assert TakeSettings(10, 20, "manual", 500).bounds(events[-1], RATE, 0, RATE)[2] == RATE - 1
    assert TakeSettings(10, 20, "manual", -500).bounds(events[0], RATE, 0, RATE)[2] == 0
    assert detect_takes(str(path), settings, lambda: None, 14400, 24000)[1] == events[1:2]


def test_partial_last_bin_and_close_attacks():
    detector = RegionDetector(RegionSettings(-45, 25, 2, "transient"))
    audio = np.full(1001, .02, np.float32)
    audio[0] = audio[500] = 1
    for block in np.array_split(audio, 7):
        detector.feed(block, 8000)
    events = detector.takes()
    assert len(events) == 2 and events[-1].peak == 500 and events[-1].end == 1001
    assert events[0].end == events[1].start
    detector = RegionDetector(RegionSettings())
    detector.feed(np.zeros(1), 48000)
    assert detector.takes() == []


@pytest.mark.parametrize("rate", [8000, 44100, 48000, 96000])
def test_auto_regions_follow_room_tone_and_preserve_short_hits(rate, tmp_path):
    from soundexplorer_services.waveform_jobs import detect_audio_regions

    rng = np.random.default_rng(41)
    audio = rng.normal(0, .0005, 2 * rate + 1).astype("float32")
    audio[rate:] *= 10
    expected = [(100, 112), (140, 156), (650, 850), (1350, 1450), (1920, 2000)]
    for start, end in expected:
        lo, hi = round(start * rate / 1000), round(end * rate / 1000)
        level = .03 if start < 1000 else .1
        audio[lo:hi] += level * np.cos(2 * np.pi * 440 * np.arange(hi - lo) / rate)
    audio[round(.075 * rate)] = .8
    audio = np.column_stack((audio, -audio))
    path = tmp_path / "hits.wav"
    sf.write(path, audio, rate, subtype="FLOAT")
    detector = RegionDetector(RegionSettings.from_config({}))
    for block in np.array_split(audio, 173):
        detector.feed(block, rate)
    events = detector.takes()
    assert events == detect_takes(str(path), detector.settings, lambda: None)[1]
    assert events == detect_audio_regions(audio, rate).takes
    assert len(events) == len(expected)
    for take, (start, end) in zip(events, expected, strict=True):
        assert abs(take.start * 1000 / rate - start) <= 2
        assert abs(take.end * 1000 / rate - end) <= 2
        assert take.start <= min(take.onset, take.peak, take.rms_peak)
        assert max(take.onset, take.peak, take.rms_peak) < take.end


def test_auto_regions_separate_attacks_on_tails_and_keep_a_single_decay():
    audio = np.random.default_rng(10).normal(0, .0003, RATE)
    for start, gain in [(100, .8), (320, .35), (550, .18)]:
        t = np.arange(RATE - start * 48) / RATE
        audio[start * 48:] += gain * np.cos(2 * np.pi * 530 * t) * np.exp(-18 * t)
    detector = RegionDetector(RegionSettings.from_config({}))
    detector.feed(audio, RATE)
    first, second, third = detector.takes()
    assert first.start == 100 * 48
    assert first.end == second.start == 320 * 48
    assert second.end == third.start == 550 * 48
    assert 800 * 48 < third.end < 950 * 48


@pytest.mark.parametrize("rate", [24000, 44100, 48000, 96000])
def test_auto_regions_four_overlapping_impacts_and_slow_swell(rate):
    rng = np.random.default_rng(72)
    t = np.arange(2 * rate) / rate
    sound = rng.normal(0, .2, len(t))
    audio = sound * .003
    starts = [round(v * rate) for v in (.08, .28, .48, .68)]
    for start in starts:
        audio[start:] += sound[:-start] * np.exp(-4 * t[:-start])
    detector = RegionDetector(RegionSettings.from_config({}))
    for block in np.array_split(audio, 29):
        detector.feed(block, rate)
    events = detector.takes()
    assert len(events) == 4
    for event, start in zip(events, starts, strict=True):
        assert abs(event.start - start) <= rate * .002
    assert [e.end for e in events[:-1]] == [e.start for e in events[1:]]
    for contour in (np.exp(-4 * t), np.sin(t * np.pi / 2) ** 2):
        detector = RegionDetector(RegionSettings.from_config({}))
        detector.feed(sound * contour, rate)
        assert len(detector.takes()) == 1


def test_auto_regions_reject_isolated_spikes_and_keep_quiet_channel(tmp_path):
    audio = np.zeros((RATE, 6), dtype="float32")
    audio[1200, 0] = .9
    audio[2405:7200, 0] = .4
    audio[8400, 1] = .8
    audio[24007:33600, 5] = .00008
    path = tmp_path / "quiet.wav"
    sf.write(path, audio, RATE, subtype="FLOAT")
    settings = RegionSettings.from_config({})
    _, events = detect_takes(str(path), settings, lambda: None, start=960, end=RATE - 13)
    assert [(t.start, t.end, t.onset) for t in events] == [(2400, 7200, 2405), (24000, 33600, 24007)]
    assert detect_takes(str(path), RegionSettings(-80, 100, 50), lambda: None)[1][-1].end < 24000


def test_auto_regions_noise_silence_and_sustained_sound():
    from soundexplorer_services.waveform_jobs import detect_audio_regions

    rng = np.random.default_rng(55)
    hiss = rng.normal(0, .001, 2 * RATE)
    assert not detect_audio_regions(hiss, RATE)
    assert not detect_audio_regions(np.zeros(RATE), RATE)
    tone = .25 * np.sin(2 * np.pi * 440 * np.arange(2 * RATE) / RATE)
    tone[RATE // 2:] *= .1
    assert detect_audio_regions(tone, RATE) == [(0, 1)]
    tone[:4800] = tone[-4800:] = tone[RATE:RATE + 480] = 0
    assert detect_audio_regions(tone, RATE) == [(.05, .95)]


@pytest.mark.parametrize("hum", [50, 60])
def test_auto_regions_keep_room_tone_outside_takes_and_preserve_selected_bounds(hum, tmp_path):
    from soundexplorer_core.events import DEFAULT_REGIONS

    t = np.arange(2 * RATE) / RATE
    audio = np.random.default_rng(18).normal(0, .0003, len(t)) + .004 * np.sin(2 * np.pi * hum * t)
    starts = [14400, 43200, 72000]
    for start in starts:
        audio[start:start + 2880] += .1 * np.cos(2 * np.pi * 2000 * t[:2880])
    path = tmp_path / "hum.wav"
    sf.write(path, audio, RATE, subtype="FLOAT")
    _, events = detect_takes(str(path), DEFAULT_REGIONS, lambda: None)
    assert len(events) == 3
    for event, start in zip(events, starts, strict=True):
        assert abs(event.start - start) <= 48
        assert abs(event.end - start - 2880) <= 96
        assert detect_takes(str(path), DEFAULT_REGIONS, lambda: None, event.start, event.end)[1] == [event]
    lo, hi = starts[1] + 95, starts[1] + 1707
    for preview in (None, events):
        _, (part,) = detect_takes(str(path), DEFAULT_REGIONS, lambda: None, lo, hi, detected=preview)
        assert (part.start, part.end) == (lo, hi)
        assert lo <= part.onset < hi and lo <= part.rms_peak < hi
        assert part.peak == lo + int(np.abs(audio[lo:hi].astype("float32")).argmax())


def test_auto_regions_sync_main_attack_but_retain_quiet_lead_in():
    audio = np.random.default_rng(41).normal(0, .001, RATE)
    audio[21120:24000] += .003 * np.cos(2 * np.pi * 1000 * np.arange(2880) / RATE)
    audio[24005:28800] += .1 * np.cos(2 * np.pi * 2000 * np.arange(4795) / RATE)
    for pad in (0, 4800, 24000):
        detector = RegionDetector(RegionSettings.from_config({}))
        detector.feed(np.pad(audio, pad), RATE)
        event, = detector.takes(offset=-pad)
        assert abs(event.start - 21120) <= 48 and abs(event.end - 28800) <= 48
        assert event.onset == 24005
        assert TakeSettings().bounds(event, RATE, 0, RATE)[2] == event.onset


def test_auto_regions_detect_bright_hit_over_bass_but_ignore_a_single_spike():
    t = np.arange(RATE) / RATE
    audio = np.random.default_rng(52).normal(0, .0003, RATE)
    audio[4800:] += .4 * np.cos(2 * np.pi * 230 * t[:-4800]) * np.exp(-5 * t[:-4800])
    audio[12000] = .8
    audio[19200:] += .04 * np.cos(2 * np.pi * 6000 * t[:-19200]) * np.exp(-40 * t[:-19200])
    data = np.column_stack((audio, -audio)).astype("float32")
    detector = RegionDetector(RegionSettings.from_config({}))
    for block in np.array_split(data, 377):
        detector.feed(block, RATE)
    first, second = detector.takes()
    assert first.start == 4800 and first.end == second.start
    assert abs(second.start - 19200) <= 96
    whole = RegionDetector(detector.settings)
    whole.feed(data, RATE)
    assert whole.takes() == [first, second]


@pytest.mark.parametrize("rate", [32000, 44100, 48000, 96000])
def test_auto_regions_find_masked_treble_hit_across_blocks(rate):
    rng = np.random.default_rng(113)
    audio = rng.normal(0, .0001, rate)
    tail = np.arange(rate - rate // 10) / rate
    audio[rate // 10:] += .4 * np.cos(2 * np.pi * 250 * tail) * np.exp(-3 * tail)
    # A spike, a broadband reflection and a single ringing band are all
    # inside the decay. Only the quiet two-band hit should split it.
    width = rate // 100
    t = np.arange(width) / rate
    audio[rate // 5] = .7
    audio[rate // 3:rate // 3 + width] += rng.normal(0, .001, width)
    ring = 3 * rate // 4
    audio[ring:ring + width] += .002 * np.cos(2 * np.pi * 10000 * t)
    start = rate // 2 + 13
    audio[start:start + width] += .0015 * (np.cos(2 * np.pi * 10000 * t) + np.cos(2 * np.pi * 14000 * t))

    detector = RegionDetector(RegionSettings.from_config({}))
    for block in np.split(audio, [start + 17, start + width // 2]):
        detector.feed(block, rate)
    first, second = detector.takes()
    assert abs(first.start - rate // 10) <= rate * .001
    assert first.end == second.start
    assert abs(second.start - start) <= rate * .003
    whole = RegionDetector(detector.settings)
    whole.feed(audio, rate)
    assert whole.takes() == [first, second]


@pytest.mark.parametrize("rate, frequency", [(48000, 730), (44100, 1350), (96000, 17800)])
def test_auto_regions_separate_a_focused_hit_from_a_wide_tail(rate, frequency):
    rng = np.random.default_rng(191)
    t = np.arange(rate - rate // 10) / rate
    audio = rng.normal(0, .0002, (rate, 2))
    bed = rng.normal(0, .25, (len(t), 2)) + np.sin(2 * np.pi * 220 * t[:, None])
    audio[rate // 10:] += .09 * np.exp(-3 * t[:, None]) * bed
    start = rate // 2
    phase = 2 * np.pi * frequency * np.arange(round(.012 * rate)) / rate
    envelope = .038 * np.sqrt(np.hanning(len(phase)))
    hit = np.sin(phase) * envelope
    span = slice(start, start + len(hit))
    focused = audio.copy()
    focused[span] += hit[:, None] * [1, .94]

    settings = RegionSettings.from_config({})
    detector = RegionDetector(settings)
    for block in np.split(focused, [start + 11, start + len(hit) // 2]):
        detector.feed(block, rate)
    first, second = detector.takes()
    assert first.end == second.start
    assert abs(second.start - start) <= .004 * rate
    swapped = RegionDetector(settings)
    swapped.feed(focused[:, ::-1], rate)
    assert swapped.takes() == [first, second]

    # Same level but decorrelated, almost dual mono, and a centered spike.
    diffuse = focused.copy()
    diffuse[span, 1] = audio[span, 1] + .94 * np.cos(phase) * envelope
    dual = focused.mean(axis=1, keepdims=True) + rng.normal(0, .00001, audio.shape)
    spike = audio.copy()
    spike[start] = .9
    for control in (diffuse, dual, spike):
        whole = RegionDetector(settings)
        whole.feed(control, rate)
        assert len(whole.takes()) == 1


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_auto_regions_distinguish_a_short_focused_attack_from_spikes_and_ringing(rate):
    rng = np.random.default_rng(713)
    audio = rng.normal(0, .00015, (rate, 2))
    t = np.arange(rate - rate // 10)[:, None] / rate
    bed = np.sin(2 * np.pi * 320 * t) + rng.normal(0, .35, (len(t), 2))
    audio[rate // 10:] += .13 * np.exp(-4 * t) * bed

    # The whole attack fits inside one 4 ms spectrum.
    center = 500 * round(rate / 1000)
    width = round(.002 * rate)
    start = center - width // 2
    span = slice(start, start + width)
    envelope = np.hanning(width)
    click = envelope * np.random.default_rng(42).normal(0, .065, width)
    hit = audio.copy()
    hit[span] += click[:, None] * [.98, 1]
    settings = RegionSettings.from_config({})
    detector = RegionDetector(settings)
    for block in np.split(hit, [start + 3, center, start + width - 1]):
        detector.feed(block, rate)
    first, second = detector.takes()
    assert first.end == second.start
    assert abs(second.start - start) <= .002 * rate
    whole = RegionDetector(settings)
    whole.feed(hit[:, ::-1], rate)
    assert whole.takes() == [first, second]

    spike = audio.copy()
    spike[center] += np.linalg.norm(click)
    ring = audio.copy()
    # A tone on the band boundary spills into both halves of the spectrum.
    ring[span] += (.065 * envelope * np.cos(2 * np.pi * 20000 * np.arange(width) / rate))[:, None]
    diffuse = hit.copy()
    diffuse[span, 1] = audio[span, 1] + envelope * rng.normal(0, .065, width)
    for control in (audio, spike, ring, diffuse):
        detector = RegionDetector(settings)
        detector.feed(control, rate)
        assert len(detector.takes()) == 1


def test_auto_regions_keep_decay_reference_after_a_quieter_hit():
    audio = np.random.default_rng(123).normal(0, .0001, RATE)
    t = np.arange(RATE) / RATE
    audio[4800:] += np.cos(2 * np.pi * 500 * t[4800:]) * (.8 * np.exp(-21 * t[:-4800]) + .0007)
    for start, gain in [(16800, .02), (33600, .0012)]:
        audio[start:start + 720] += gain * np.cos(2 * np.pi * 3200 * t[:720])
    detector = RegionDetector(RegionSettings.from_config({}))
    detector.feed(audio, RATE)
    first, second = detector.takes()
    assert first.start == 4800 and first.end == second.start
    assert abs(second.start - 16800) <= 96
    assert second.end == RATE


def test_auto_regions_weak_surround_signal_and_short_clicks_at_different_offsets():
    audio = np.random.default_rng(123).normal(0, .001, (RATE, 6))
    audio[12000:16800, 5] += .006 * np.cos(2 * np.pi * 1000 * np.arange(4800) / RATE)
    t = np.arange(192)
    click = .4 * np.cos(2 * np.pi * 5000 * t / RATE) * np.exp(-5 * t / 192)
    for offset in (0, 12, 24, 36, 47):
        data = audio.copy()
        start = 30000 + offset
        data[start:start + len(click), 0] += click
        detector = RegionDetector(RegionSettings.from_config({}))
        detector.feed(data, RATE)
        first, second = detector.takes()
        assert abs(first.start - 12000) <= 48 and abs(first.end - 16800) <= 48
        assert abs(second.start - start) <= 48


def test_auto_regions_isolated_noise_burst_between_digital_handles():
    audio = np.zeros(RATE)
    audio[12000:18000] = np.random.default_rng(45).normal(0, .05, 6000)
    detector = RegionDetector(RegionSettings.from_config({}))
    detector.feed(audio, RATE)
    event, = detector.takes()
    assert (event.start, event.end) == (12000, 18000)


@pytest.mark.parametrize("text", ["take:-1s", "take:1s-0.3s", "takes:1.5", "takes:2ms", "take:"])
def test_invalid_filters(text):
    with pytest.raises(ValueError):
        split_take_query(text)


def test_same_take_predicates():
    query, filters = split_take_query('wood "door take:1s" take:>200ms take:<0.5s takes:2-6')
    assert query == 'wood "door take:1s"'
    assert not filters.matches([Take(0, 200, 0, 0, 0), Take(0, 500, 0, 0, 0)], 1000)
    assert filters.matches([Take(0, 201, 0, 0, 0), Take(0, 500, 0, 0, 0)], 1000)


def test_file_and_take_filters_cache_invalidation_and_cancel(window, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_services import take_index

    path = tmp_path / "foley.wav"
    series(path)
    window.db.upsert(sample(path, 1))
    quiet = tmp_path / "silent.wav"
    sf.write(quiet, np.zeros(RATE), RATE)
    window.db.upsert(sample(quiet, 1))
    read = MagicMock(wraps=detect_takes)
    monkeypatch.setattr(take_index, "detect_takes", read)
    request = SearchRequest((window.db.path,), "dur:<0.5s", take_cache=tmp_path / "events.sqlite3")
    assert not run_search(request, Event()).rows and not read.called
    request = replace(request, text="foley dur:>=1s take:0.2s-1s takes:>=3")
    assert len(run_search(request, Event()).rows) == 1 and read.call_count == 1
    again = replace(request, text="foley take:<0.2s")
    assert len(run_search(again, Event()).rows) == 1 and read.call_count == 1
    assert not run_search(replace(again, region_settings=RegionSettings(min_dur_ms=150)), Event()).rows
    assert read.call_count == 2
    sf.write(path, np.zeros(RATE // 2), RATE)
    assert not run_search(request, Event()).rows and read.call_count == 3
    assert len(run_search(replace(request, text="takes:0"), Event()).rows) == 2
    cancel = Event()

    def stop(path, settings, check):
        cancel.set()
        check()

    monkeypatch.setattr(take_index, "detect_takes", stop)
    assert run_search(replace(request, take_cache=None), cancel) is None


def test_shuffle_and_random_parameters():
    chooser = Shuffle()
    assert chooser.pick("A", 0, None, True) is None
    assert chooser.pick("A", 1, 0, True) == 0
    picks = [chooser.pick("B", 5, 0, True) for _ in range(15)]
    assert picks[0] != 0
    for i in (0, 5, 10):
        assert set(picks[i:i+5]) == set(range(5))
    assert all(a != b for a, b in zip(picks, picks[1:]))
    start = Parameters(.5, -3, False, (Band(1200, 1), Band(80, mode="Low Cut")), True)
    options = ranges({"pitch": (12, 12, False), "gain": (1, 1, False),
                      "reverse": (0, 100, False), "eq": (-2, -2, False)})
    first = start.roll(start, options)
    assert first == Parameters(1, -2, True, (Band(1200, -1), Band(80, mode="Low Cut")), True)
    assert start.roll(first, options) == first
    assert start.roll(first, ranges({name: (0, 0, True) for name in options})) == first


def test_large_take_search_snapshot_and_cache(window, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_core.source_identity import normalize_path
    from soundexplorer_services import take_index
    from soundexplorer_services.search_results import CompactRows

    source = tmp_path / "source.wav"
    sf.write(source, np.ones(800) * .2, 8000)
    payload = source.read_bytes()
    paths = [tmp_path / f"hit{i:04}.wav" for i in range(1051)]
    for p in paths:
        p.write_bytes(payload)
    window.db.upsert_many([sample(p, .1) for p in paths])
    request = SearchRequest((window.db.path,), "hit take:100ms", take_cache=tmp_path / "events.sqlite3")
    pages = []
    result = run_search(request, Event(), pages.append)
    assert len(pages) == 1 and len(pages[0].rows) == len(pages[0].positions) == 20
    assert isinstance(result.rows, CompactRows) and len(result.rows) == len(paths)
    for i in (0, 19, 500, 501, 1001, 1050):
        key = normalize_path(paths[i])
        assert result.rows[i]["path"] == str(paths[i])
        assert result.positions[key] == i and result.sources[key] == window.db.path
    monkeypatch.setattr(take_index, "detect_takes", lambda *_: pytest.fail("cache miss"))
    again = run_search(replace(request, text="take:<0.11s takes:1", descending=True), Event())
    assert again.rows[0]["path"] == str(paths[-1])
    multi = run_search(replace(request, databases=(window.db.path,) * 2), Event())
    assert len(multi.rows) == len(paths) and len(multi.sources) == len(paths)


def test_takes_query_next_generation_wins(window, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_services import take_index

    w = window
    wait_results(w, 0)
    path = tmp_path / "stone.wav"
    series(path)
    w.db.upsert(sample(path, 1))
    started, cancelled = Event(), Event()

    def slow(path, settings, check):
        import time
        started.set()
        try:
            for _ in range(300):
                time.sleep(.01)
                check()
            raise AssertionError("Stale take search was not cancelled")
        finally:
            cancelled.set()

    monkeypatch.setattr(take_index, "detect_takes", slow)
    w.inp.setText("take:>10ms")
    w._refresh()
    until(started.is_set)
    w.inp.setText("stone")
    w._refresh()
    wait_results(w, 1)
    assert cancelled.wait(.5)
    assert not w.takes.enabled and w.takes.filter is None


def test_take_navigation_capture_drag_and_manual_priority(loaded, monkeypatch):
    w = loaded
    assert w.wav.timeline.selection is None
    w.bTake.click()
    assert w.wav.timeline.selection == (0, 5760) and "1/3" in w.bTake.text()
    w.inp.setFocus()
    QTest.keyClick(w.inp, Qt.Key_Right)
    assert w.regions.index == 0
    w.tbl.setFocus()
    QTest.keyClick(w.tbl, Qt.Key_Right)
    assert w.regions.index == 1 and w.regions.active
    assert w.wav.timeline.selection == (13920, 24960) == (w.player._rng_s, w.player._rng_e)
    point = QPoint(round(w.wav.width() * .4), w.wav.height() - 2)
    assert w.wav._drag_target(point) == (13920, 24960)
    assert w.wav._drag_target(QPoint(round(w.wav.width() * .9), point.y())) == (37920, RATE)
    QTest.keyClick(w.tbl, Qt.Key_B, Qt.ControlModifier)
    first, = w.studio.picks()
    assert (first["start"], first["end"], first["anchor"]) == (13920, 24960, 14455)
    QTest.keyClick(w.tbl, Qt.Key_Left)
    assert w.regions.index == 0
    QTest.mouseClick(w.wav, Qt.LeftButton, pos=QPoint(round(w.wav.width() * .9), w.wav.height() // 2))
    assert w.regions.index == 2 and w.wav.timeline.selection == (37920, RATE)
    end = point + QPoint(30, 0)
    QTest.mousePress(w.wav, Qt.LeftButton, Qt.ShiftModifier, point)
    QTest.mouseRelease(w.wav, Qt.LeftButton, Qt.ShiftModifier, end)
    QTest.keyRelease(w.wav, Qt.Key_Shift)
    manual = w.wav.timeline.selection
    assert manual and not w.takes.automatic
    w.bAddClip.click()
    last = list(w.studio.picks())[-1]
    assert (last["start"], last["end"]) == manual
    w.bTake.click()
    assert w.wav.timeline.selection == manual
    w.wav.clear_selection()
    w.regions.start()
    assert w.regions.active and w.wav.timeline.selection is None
    w._stop()
    w.bTake.click()
    w._audition.play_take(first, autoplay=False)
    until(lambda: w._audition.editing_clip is not None)
    assert w._audition.current_take()["anchor"] == 14455
    assert w.wav.timeline.selection == (13920, 24960) and not w.takes.automatic


def click_file(w):
    w._settings["auto_play"] = True
    w.bTake.click()
    w.tbl.clearSelection()
    index = w.tbl.model().index(0, COL_FILENAME)
    QTest.mouseClick(w.tbl.viewport(), Qt.LeftButton, pos=w.tbl.visualRect(index).center())


def render_frames(player, count, *, finish=True):
    output = np.empty((count, 2), np.float32)
    for at in range(0, len(output), 512):
        block = output[at:at + 512]
        until(lambda: player._ring_frames >= len(block))
        player._callback(block, len(block), None, None)
    if finish:
        until(lambda: player._eof_generation == player._generation)
        player._callback(np.empty((1, 2), np.float32), 1, None, None)
    return output


@pytest.mark.parametrize("take_mode", [True, False])
def test_gapless_ranges_cross_callback_without_ui_or_retrigger(loaded, monkeypatch, take_mode):
    w = loaded
    p = w.player
    p.vol = 1
    source, _ = sf.read(w._loaded_fp, dtype="float32")
    # Both non-aligned and exact 512-frame boundaries, a skip, and an overlap.
    spans = [(0, 333), (333, 512), (512, 1024), (14405, 15063), (15000, 15710)]
    w._settings.update(take_pre_ms=0, take_post_ms=0)
    if take_mode:
        w.bTake.click()
    w.takes.install([Take(a, b, a, a, a) for a, b in spans])
    if not take_mode:
        w.wav._auto_regions = [(a / RATE, b / RATE) for a, b in spans]
    starts = MagicMock(wraps=p.play)
    monkeypatch.setattr(p, "play", starts)
    w.regions.start()
    expected = np.concatenate([source[a:b] for a, b in spans])
    # No UI ticks while the device drains the bounded live EQ buffer.
    output = np.empty((2560, 2), np.float32)
    for at in range(0, len(output), 512):
        deadline = time.monotonic() + 4
        while p._ring_frames < 512 and p._eof_generation != p._generation and time.monotonic() < deadline:
            time.sleep(.001)
        p._callback(output[at:at + 512], 512, None, None)
    np.testing.assert_array_equal(output[:len(expected)], expected)
    assert not output[len(expected):].any()
    assert not p.playing and starts.call_count == 1
    until(lambda: not w.regions.active)
    assert w.regions.index == len(spans) - 1
    assert w.wav.timeline.selection == (spans[-1] if take_mode else None)


def test_list_autoplay_continues_if_first_take_finishes_during_start(loaded, monkeypatch):
    w = loaded
    player = w.player
    play = player.play
    starts = []

    def start(frame):
        starts.append(frame)
        started = play(frame)
        if len(starts) == 1:
            # A cached short hit may finish while the GUI is handling playbackStateChanged.
            render_frames(player, player._rng_e - frame, finish=False)
        return started

    monkeypatch.setattr(player, "play", start)
    click_file(w)
    until(lambda: starts and not w._preview.pending)
    assert w.regions.active
    until(lambda: w.regions.index == 1 and player.playing)
    assert starts == [0] and w.wav.timeline.selection == (13920, 24960)
    assert player.current_frame == 13920


@pytest.mark.parametrize("position, expected", [(800, 0), (8500, 1)])
def test_list_autoplay_joins_late_take_sequence(window, tmp_path, monkeypatch, position, expected):  # noqa: F811
    w = window
    wait_results(w, 0)
    path = tmp_path / "hits.wav"
    series(path)
    w.db.upsert(sample(path, 1))
    w._refresh()
    wait_results(w, 1)
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = RATE, 2
    monkeypatch.setattr(w, "_start_wf_analysis", lambda *_: None)
    w.player.vol = 1.
    click_file(w)
    until(lambda: w.takes.waiting)
    w.takes.play_pending()
    render_frames(w.player, position, finish=False)
    w.takes.install(detect_takes(str(path), RegionSettings(), lambda: None)[1])
    assert w.takes.automatic and w.regions.active and w.regions.index == expected
    lo, hi, _ = w.takes.bounds[expected]
    assert w.player.current_frame == max(lo, position)
    audio, _ = sf.read(path, dtype="float32")
    output = render_frames(w.player, hi - w.player.current_frame, finish=False)
    np.testing.assert_array_equal(output, audio[max(lo, position):hi])
    until(lambda: w.regions.index == expected + 1 and w.player.playing)


def test_default_sequence_stops_on_pause_manual_range_and_final_take(loaded):
    w = loaded
    w.bTake.click()
    assert w.takes.continuous and not w.regions.active
    w._space_toggle()
    assert w.regions.active
    w._toggle_play()
    assert not w.player.playing and not w.regions.active
    w._toggle_play()
    audio, _ = sf.read(w._loaded_fp, dtype="float32")
    w.player.vol = 1.
    for index, (start, end, _) in enumerate(w.takes.bounds):
        until(lambda: w.regions.index == index and w.player.playing)
        assert w.wav.timeline.selection == (start, end)
        output = render_frames(w.player, end - start, finish=index == len(w.takes.bounds) - 1)
        np.testing.assert_array_equal(output, audio[start:end])
    until(lambda: not w.regions.active)
    assert w.regions.index == 2 and not w.player.playing
    w.takes.select(0)
    w.bLoop.click()
    assert not w.regions.active
    w.bLoop.click()
    assert w.regions.active
    w.wav.select_frames(100, 500)
    assert not w.regions.active and not w.takes.automatic
    w._stop()
    w.takes.playback("once")
    w.takes.select(1)
    assert not w.regions.active and w.player.playing


def test_sequence_loop_and_random_take(loaded):
    w = loaded
    w.takes.playback("loop")
    assert w.bLoop.isChecked() and w.player.loop
    w.takes.playback("continuous")
    assert not w.player.loop
    w.regions.start()
    assert w.regions.active
    for i, (start, end, _) in enumerate(w.takes.bounds):
        render_frames(w.player, end - start, finish=i == 2)
        w.regions._check_region_advance()
        assert w.regions.index == min(i + 1, 2)
    assert not w.regions.active and w.wav.timeline.selection == (37920, RATE)
    w.takes.playback("once")
    w._settings["random_shuffle"] = True
    w.randomizer.choose("take", play=False)
    picks = []
    for _ in range(6):
        w.bRandom.click()
        picks.append(w.regions.index)
    assert len(set(picks[:3])) == len(set(picks[3:])) == 3 and picks[2] != picks[3]
    w.bTake.click()
    assert not w.wav.timeline.selection and w.randomizer.target == "file"


def test_take_search_focus_and_detection_import(loaded, monkeypatch):
    from soundexplorer_ui import spotting

    w = loaded
    w.inp.setText("take:0.2s takes:>=2")
    w._on_search_committed(w.inp.text())
    until(lambda: w.takes.enabled and w.takes.automatic and len(w.takes.events) == 2)
    assert w.wav.timeline.selection == (13920, 24960)
    monkeypatch.setattr(spotting, "show_picks", lambda *_: None)
    spotting.import_events(w)
    assert [(t["start"], t["end"], t["anchor"]) for t in w.studio.picks()] == [
        (0, 5760, 55), (13920, 24960, 14455), (37920, RATE, 38455)]
    w.inp.clear()
    until(lambda: not w.takes.enabled)
    assert not w.wav.timeline.selection


def test_take_search_cold_preview_and_disabled_detection(window, tmp_path, monkeypatch):  # noqa: F811
    from soundexplorer_ui.results import TableSelection

    w = window
    wait_results(w, 0)
    w._settings.update(enable_region_detection=False, enable_spectral_colors=False)
    path = str(tmp_path / "shots.wav")
    series(path)
    w.db.upsert(sample(tmp_path / "shots.wav", 1))
    monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
    w.player._output_sr, w.player._output_ch = RATE, 2
    w.inp.setText("shots take:200ms")
    w._refresh()
    wait_results(w, 1)
    assert w.takes.enabled
    w.tbl.restore_selection(TableSelection((path,), path))
    w._request_preview(True, 0)
    until(lambda: w.player.playing and w.takes.automatic)
    assert w.wav.timeline.selection == (14400, 24000)
    assert w._analysis_cache[path]["takes"][1].peak == 14455
    w._stop()
    w.inp.clear()
    w._refresh()
    until(lambda: not w.takes.enabled)
    assert not w.wav.auto_regions and not w.wav.timeline.selection
    assert not w._settings["enable_region_detection"]


def test_whole_file_restores_original_gaps_and_prior_take(loaded):
    w = loaded
    w.player.vol = 1.
    w.bTake.click()
    w.takes.select(1)
    bounds = list(w.takes.bounds)
    w.wav.fit_selection()
    assert w.takes.automatic and w.player.playing
    w.bFullFile.click()
    assert w.bFullFile.isChecked() and not w.takes.enabled and w.player.playing
    assert not w.regions.active and not w.wav.timeline.selection and not w.wav.auto_regions
    assert w.wav.timeline.span == RATE and w.player.current_frame == 0
    assert w.player.sequence_index is None
    assert w.wav._drag_target(QPoint(w.wav.width() // 2, w.wav.height() - 2)) == (0, RATE)
    take = w._audition.current_take()
    assert (take["start"], take["end"], take["anchor"]) == (0, RATE, 0)
    original, _ = sf.read(w._loaded_fp, dtype="float32")
    np.testing.assert_array_equal(render_frames(w.player, RATE), original)
    w._space_toggle()
    assert not w.regions.active and w.player.playing
    np.testing.assert_array_equal(render_frames(w.player, 6400, finish=False), original[:6400])
    w._toggle_play()
    assert not w.player.playing
    w._toggle_play()
    assert w.player.current_frame == 6400
    w._stop()
    w.bTake.click()
    assert not w.bFullFile.isChecked() and w.takes.automatic
    assert w.takes.bounds == bounds and w.wav.timeline.selection == bounds[1][:2]


def test_whole_file_keeps_loop_and_survives_late_detection_and_manual_edits(loaded):
    w = loaded
    w.player.vol = 1.
    w.takes.playback("loop")
    w.takes.edit_take("split", 1, 18000)
    w.takes.select(2, play=False)
    bounds = list(w.takes.bounds)
    w.bClearRange.click()
    assert not w.player.playing and w.player.loop and w.bFullFile.isChecked()
    assert w.player.current_frame == 0
    w.takes.install(w.takes.original)
    assert not w.wav.auto_regions and not w.wav.timeline.selection
    w._toggle_play()
    original, _ = sf.read(w._loaded_fp, dtype="float32")
    repeated = render_frames(w.player, RATE + 1024, finish=False)
    np.testing.assert_array_equal(repeated, np.concatenate((original, original[:1024])))
    w._stop()
    w.bTake.click()
    assert w.takes.bounds == bounds and w.wav.timeline.selection == bounds[2][:2]
    assert len(w.takes.edits) == 1


def test_take_menu_and_dice_actions(loaded, monkeypatch):
    w = loaded

    def trigger(button, label):
        def choose():
            menu = QApplication.activePopupWidget()
            if menu:
                for action in menu.actions():
                    if action.text() == label:
                        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
                        return
                menu.close()

        QTimer.singleShot(25, choose)
        button.click()

    trigger(w.bTakeMenu, "Loop current take")
    assert w.bLoop.isChecked() and w.takes.automatic
    monkeypatch.setattr(QInputDialog, "getDouble", lambda *args: (700., True))
    trigger(w.bTakeMenu, "Set sync frame…")
    assert w._audition.current_take()["anchor"] == 700
    open_settings = MagicMock()
    monkeypatch.setattr(w, "_open_settings", open_settings)
    trigger(w.bTakeMenu, "Region settings…")
    open_settings.assert_called_once_with(page="Region")
    trigger(w.bRandomMenu, "Shuffle without repeats")
    assert w.randomizer.shuffle
    trigger(w.bRandomMenu, "Random take")
    assert w.randomizer.target == "take" and w.regions.index in (1, 2)
    trigger(w.bRandomMenu, "Ranges, locks and presets…")
    assert w.randomizer.dialog.isVisible()


def test_late_detection_respects_stop_and_newer_range(loaded):
    w = loaded
    events = w.takes.all
    w.takes.reset()
    w.bTake.click()
    w.regions.start()
    assert w.takes.waiting and not w.player.playing
    w._space_toggle()
    w.takes.install(events)
    assert w.takes.automatic and not w.player.playing
    w.wav.select_frames(201, 842)
    w.takes.install(events[:1])
    assert w.wav.timeline.selection == (201, 842)
    w.wav.clear_selection()
    w.takes.install([])
    w.randomizer.choose("take")
    w.bAddClip.click()
    assert not list(w.studio.picks()) and not w.player.playing
    w.takes.install(events[:1])
    w.randomizer.play()
    assert w.wav.timeline.selection == (0, 5760) and w.player.playing


def test_empty_take_keeps_file_transport_and_respects_explicit_search(loaded):
    w = loaded
    events = w.takes.all
    w.bTake.click()
    w.takes.install([])
    w.regions.start()
    assert w.player.playing and not w.wav.timeline.selection
    assert "Full file" in w.bTake.toolTip()
    w._stop()
    w.takes.no_takes()
    assert "No takes" in w.statusBar().currentMessage()
    w.takes.install(events)
    assert not w.statusBar().currentMessage()
    w.takes.install([])
    w.takes.set_filter(MagicMock())
    w.regions.start()
    assert not w.player.playing and "filter" in w.statusBar().currentMessage()
    w.takes.set_filter(None)
    w.takes.reset()
    w.regions.start()
    until(lambda: w.player.playing)
    w.takes.install(events)
    assert w.player.playing and not w.wav.timeline.selection
    w._stop()
    w.regions.start()
    assert w.takes.automatic and w.player.playing


def test_region_settings_apply_detection_and_roll_to_current_take(loaded, app_module, monkeypatch):  # noqa: F811
    from soundexplorer_ui import settings
    from soundexplorer_ui.take_detection import DetectionPreset

    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    w = loaded
    w.bTake.click()
    w.takes.select(1, play=False)
    original = w.takes.all
    dialog = app_module.SettingsDialog(w._settings, w, persist=app_module.save_config)
    dialog.applied.connect(lambda: w._apply_settings(dialog))
    dialog.nav.setCurrentItem(dialog.nav.findItems("Region", Qt.MatchExactly)[0])
    dialog.show()
    preset = dialog.findChild(DetectionPreset)
    assert preset.automatic() and dialog.sbMinDur.isHidden()
    assert dialog.sbPreRoll.isVisible() and dialog.sbPostRoll.isVisible()
    dialog.sbPreRoll.setValue(25)
    dialog.sbPostRoll.setValue(50)
    assert w.wav.timeline.selection == (13920, 24960)
    assert dialog.apply()
    assert w.takes.all is original and w.wav.timeline.selection == (13200, 26400)
    saved = app_module.load_config()
    assert (saved["take_pre_ms"], saved["take_post_ms"]) == (25, 50)

    preset.setCurrentIndex(preset.findText("Custom"))
    dialog.sbMinDur.setValue(500)
    assert dialog.apply()
    until(lambda: w.takes.all == [])
    assert not w.wav.timeline.selection and "Full file" in w.bTake.toolTip()
    w.wav.select_frames(480, 1000)
    preset.activated.emit(preset.findText("Foley"))
    assert dialog.apply()
    until(lambda: len(w.takes.events) == 3)
    assert w.wav.timeline.selection == (480, 1000)
    assert w._settings["region_min_dur_ms"] == 40 and not w._settings["region_auto"]
    dialog.reject()


def test_legacy_region_settings_default_to_auto_and_manual_options_round_trip(window, app_module, monkeypatch):  # noqa: F811
    from soundexplorer_services.preferences import Preferences
    from soundexplorer_ui.take_detection import DetectionPreset

    monkeypatch.setattr(app_module.sd, "query_devices", lambda: [])
    monkeypatch.setattr(app_module.sd, "query_hostapis", lambda: [])
    store = Preferences(app_module.RUNTIME_PATHS)
    old = dict(region_threshold_db=-120, region_min_gap_ms=200, region_min_dur_ms=200, region_mode="transient")
    assert store.save_config(old)
    loaded = store.load_config()
    assert RegionSettings.from_config(loaded).mode == "auto"
    dialog = app_module.SettingsDialog(loaded, window)
    preset = dialog.findChild(DetectionPreset)
    assert preset.automatic() and dialog.sbMinGap.isHidden()
    preset.setCurrentIndex(preset.findText("Custom"))
    assert not dialog.sbMinGap.isHidden() and dialog.sbMinGap.value() == 200
    manual = {k: read() for k, read in dialog.fields.items() if k.startswith("region_")}
    assert store.save_config(manual)
    assert RegionSettings.from_config(store.load_config()) == RegionSettings(-120, 200, 200, "transient")
    assert window._analysis_settings_signature(loaded) != window._analysis_settings_signature(loaded | manual)
    dialog.reject()


def test_context_menu_starts_a_take_in_a_gap_and_respects_roll(loaded):
    w = loaded
    w.bTake.click()
    original = w.takes.events[:]
    before = w.takes.bounds[:]
    point = QPoint(round(.11 * w.wav.width()), w.wav.height() // 2)
    frame = w.wav.timeline.frame(point.x(), w.wav.width())
    assert original[0].end < frame < before[0][1]

    def choose():
        menu = QApplication.activePopupWidget()
        if menu:
            action = next(a for a in menu.actions() if not a.isSeparator())
            if action.isEnabled() and action.text() == "Start new take here":
                QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
            else:
                menu.close()

    QTimer.singleShot(25, choose)
    w.wav.customContextMenuRequested.emit(point)
    end = original[1].start
    new_take = Take(frame, end, frame, frame, frame)
    assert w.takes.events == [original[0], new_take, *original[1:]]
    assert w.takes.automatic and w.regions.index == 1
    assert w.takes.bounds[0][1] == frame and w.takes.bounds[2][0] == end
    assert w.wav.timeline.selection == (frame, end) and w.wav.sync_frame == frame
    assert w._audition.current_take()["start"] == frame
    w.takes.edit_take("undo", -1, 0)
    assert w.takes.events == original and w.takes.bounds == before and w.regions.index == 0


def test_add_take_before_after_and_without_detected_events(loaded):
    w = loaded
    w.bTake.click()
    middle = w.takes.events[1]
    w.takes.install([middle])
    for frame in (-1, middle.start, middle.peak, RATE):
        w.takes.edit_take("new", -1, frame)
    assert w.takes.events == [middle] and not w.takes.edits
    w.takes.edit_take("new", -1, 0)
    w.takes.edit_take("new", -1, middle.end)
    assert [t[:2] for t in w.takes.events] == [(0, middle.start), middle[:2], (middle.end, RATE)]
    w.takes.edit_take("merge", 1, 0)
    assert w.takes.events[1][:2] == (middle.start, RATE)
    w.takes.set_filter(MagicMock())
    w.takes.edit_take("new", -1, 0)
    assert w.takes.events == [middle] and not w.takes.edits
    w.takes.set_filter(None)
    w.takes.install([])
    w.takes.edit_take("new", -1, 1234)
    assert w.wav.timeline.selection == (1234, RATE)
    w.takes.edit_take("split", 0, 5000)
    assert [t[:2] for t in w.takes.events] == [(1234, 5000), (5000, RATE)]
    w.takes.edit_take("undo", -1, 0)
    w.takes.edit_take("undo", -1, 0)
    assert not w.takes.events and not w.wav.timeline.selection


def test_edit_takes_and_restore_on_filter(loaded):
    w = loaded
    w.bTake.click()
    original = w.takes.events[:]
    w.takes.edit_take("split", 1, 16000)
    assert w.takes.events[1].end == w.takes.events[2].start == 16000
    w.takes.edit_take("merge", 1, 0)
    assert w.takes.events == original
    w.wav.select_frames(15111, 17000)
    w.takes.edit_take("trim", 1, 0)
    assert w.takes.events[1][:2] == (15111, 17000)
    assert w.wav.timeline.selection == (15111, 17000)
    w.takes.edit_take("undo", 1, 0)
    assert w.takes.events == original
    w.takes.edit_take("split", 1, 16000)
    w.wav.select_frames(15111, 17000)
    w.takes.set_filter(MagicMock())
    assert not w.takes.edits and w.takes.events == original
    assert w.wav.timeline.selection == (15111, 17000)


def test_random_dialog_preset_export_and_unload(loaded, tmp_path, monkeypatch):
    from soundexplorer_services.delivery import ExportOptions, export_take

    w = loaded
    w.bTake.click()
    r = w.randomizer
    r.configure()
    d = r.dialog
    settings = {"pitch": (12, 12, False), "gain": (-6, -6, False),
                "reverse": (0, 100, False), "eq": (-2, -2, False)}
    d.populate(settings)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("Test", True))
    d.save_preset()
    d.load_preset(1)
    d.load_preset(2)
    assert json.loads(json.dumps(w._settings["random_ranges"])) == {k: list(v) for k, v in settings.items()}
    original = r.capture()
    d.roll.click()
    assert w.player.playing and r.target == "parameters"
    variation = r.capture()
    assert variation.speed == 2 and variation.gain == -6 and variation.reverse
    assert variation.bands[1].gain == -2
    d.controls["gain"][2].click()
    d.controls["pitch"][0].setValue(0)
    d.controls["pitch"][1].setValue(0)
    w.bRandom.click()
    assert r.capture().speed == 1 and r.capture().gain == -6
    d.previous.click()
    assert r.capture() == variation
    w.bAddClip.click()
    take, = w.studio.picks()
    path = export_take(take, tmp_path / "clips", 1, ExportOptions(speed=True, reverse=True), lambda: False)
    assert sf.info(path).frames == 2880
    from soundexplorer_services.file_tasks import RegionTransfer

    transfer = RegionTransfer(w._loaded_fp, "foley.wav", None, RATE, tmp_path / "drag", 0, 5760,
                              frames=RATE, take=w.wav.drag_take())
    transfer.run()
    assert not transfer.error and transfer.output
    assert np.array_equal(sf.read(transfer.output)[0], sf.read(path)[0])
    assert transfer._output_stat.st_ino == transfer.output.stat().st_ino
    d.original.click()
    assert r.capture() == original
    d.roll.click()
    w.spdSld.setValue(75)
    d.roll.click()
    assert r.capture().speed == .75
    other = tmp_path / "rain.wav"
    series(other)
    w._audition.play_source(str(other), w.db.path, autoplay=False)
    until(lambda: w._loaded_fp == str(other))
    assert r.capture().speed == .75 and not r.capture().reverse and w.player.clip_gain == 1.
    assert r.base is r.previous is None
    w._audition.play_take(take, autoplay=False)
    until(lambda: w._audition.editing_clip is not None)
    assert r.capture() == variation


def test_wave_toolbar_refits_when_clip_actions_appear(loaded):
    w = loaded
    w._settings.update(font_size=18, reduce_motion=True)
    w._apply_theme()
    w.bTake.click()
    w.bSidebar.setChecked(False)
    w.bToggleInfo.setChecked(False)
    # Let the compact search row release its minimum width first.
    w.resize(820, 720)
    QApplication.processEvents()
    w.resize(690, 720)
    until(lambda: w.bLoopMaker.isVisible() and w.transport.width() < 690)
    w.bUndoClip.show()
    w.bUpdateClip.show()
    until(lambda: w.bLoopMaker.isHidden() and w.bTake.width() >= w.bTake.sizeHint().width())
    w.bUndoClip.hide()
    w.bUpdateClip.hide()
    until(lambda: w.bLoopMaker.isVisible() and w.bLoopMaker.width() >= w.bLoopMaker.sizeHint().width())


@pytest.mark.parametrize("mode", ["dark", "light", "graphite", "contrast", "signal"])
def test_take_ui_layout(loaded, mode):
    w = loaded
    w._settings["theme"] = mode
    w._apply_theme()
    w.bTake.click()
    assert not hasattr(w, "bDetect") and not hasattr(w, "takeHint")
    assert not w.bTake.icon().isNull() and not w.bLoopMaker.icon().isNull()
    tabs = w.ucsBrowser.tabs
    assert tabs.tabText(2) == "Clips (0)"
    tabs.setTabText(2, "Clips (1024)")
    assert all(not tabs.tabIcon(i).isNull() for i in range(3))
    w.randomizer.configure()
    w.bUndoClip.show()
    w.bUpdateClip.show()
    for width in (1440, 980, 680, 480):
        w.resize(width, 740)
        QApplication.processEvents()
        QApplication.processEvents()
        controls = [w.spdSld, w.spdLabel, w.pitchLabel, w.bSteps, w.bResetTransport, w.bFullFile, w.bTake, w.bTakeMenu, w.bLoopMaker,
                    w.bUndoClip, w.bUpdateClip, w.bZoomRange, w.bFitAll, w.bClearRange]
        visible = [c for c in controls if c.isVisible()]
        if width == 1440:
            assert w.bLoopMaker.isVisible() and tabs.isVisible()
        assert w.bTake.width() >= w.bTake.sizeHint().width()
        if w.bLoopMaker.isVisible():
            assert w.bLoopMaker.width() >= w.bLoopMaker.sizeHint().width()
            assert w.bLoopMaker.x() - w.bTakeMenu.geometry().right() - 1 >= 16
        if tabs.isVisible():
            assert tabs.tabRect(2).right() < tabs.width()
        for a, b in [*zip(visible, visible[1:]),
                     (w.bRandom, w.bRandomMenu), (w.bRandomMenu, w.bFilters)]:
            assert a.isVisible() and b.isVisible() and a.geometry().right() < b.geometry().left()
        if root := os.getenv("SE_TAKE_PREVIEW"):
            w.grab().save(os.path.join(root, f"{mode}-{width}.png"))
            w.randomizer.dialog.grab().save(os.path.join(root, f"{mode}-ranges.png"))
