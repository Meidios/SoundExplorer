import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.events import DEFAULT_REGIONS, RegionDetector, detect_takes

RATE = 48000


def detect(audio, rate=RATE):
    detector = RegionDetector(DEFAULT_REGIONS)
    detector.feed(audio, rate)
    return detector.takes()


def gesture(rate):
    rng = np.random.default_rng(810)
    audio = np.zeros(rate)
    for ms, gain, decay in [(45, .07, 30), (120, .4, 18), (187, .24, 22), (304, .15, 25), (505, .035, 25)]:
        start = round(rate * ms / 1000)
        t = np.arange(rate - start) / rate
        audio[start:] += rng.normal(0, gain, len(t)) * np.exp(-decay * t)
    return audio


@pytest.mark.parametrize("rate", [8000, 44100, 48000, 96000])
def test_footsteps_keep_their_lead_in_and_ignore_between_step_rustle(rate):
    rng = np.random.default_rng(431)
    starts = [.3, 1.05, 1.89, 2.6, 3.32, 4.2, 5.01]
    audio = rng.normal(0, .0005, 6 * rate)
    for i, start in enumerate(starts):
        for offset, level in [(-.04, .023), (0, .21), (.09, .1), (.34, .006)]:
            a = round((start + offset) * rate)
            t = np.arange(round(.45 * rate)) / rate
            audio[a:a + len(t)] += rng.normal(0, level / (1 + i % 3), len(t)) * np.exp(-18 * t)
    events = detect(audio, rate)
    assert len(events) == len(starts)
    for event, start in zip(events, starts, strict=True):
        assert start - .05 < event.start / rate <= start - .039
        assert start + .1 < event.end / rate < start + .6
        assert start <= event.peak / rate < start + .12

    # A moving bed keeps the gate open between some pairs of steps.
    t = np.arange(len(audio)) / rate
    audio += np.random.default_rng(28).normal(0, .002, len(t)) * (.6 + np.sin(t * np.pi * 6) ** 2)
    events = detect(audio, rate)
    assert len(events) == len(starts)
    for event, start in zip(events, starts, strict=True):
        assert event.start / rate <= start < start + .1 < event.end / rate
        assert start <= event.peak / rate < start + .12


def test_drum_tails_reach_the_next_accent():
    rng = np.random.default_rng(871)
    t = np.arange(5 * RATE) / RATE
    audio = rng.normal(0, .004, len(t))
    starts = [0, .5, 1.35, 1.95, 2.5, 3.35, 3.95, 4.5]
    for start in starts:
        j = round(start * RATE)
        age = t[:len(audio) - j]
        audio[j:] += .25 * np.cos(2 * np.pi * 180 * age) * np.exp(-4 * age)
    events = detect(audio)
    assert len(events) == len(starts)
    for event, start in zip(events, starts, strict=True):
        assert abs(event.start - round(start * RATE)) <= .002 * RATE
    assert all(a.end == b.start for a, b in zip(events, events[1:]))
    assert events[-1].end == len(audio)
    padded = np.pad(audio, RATE // 4)
    assert [(e.start - RATE // 4, e.end - RATE // 4) for e in detect(padded)] == [
        (e.start, e.end) for e in events
    ]


def test_quiet_pulse_train_keeps_the_same_boundaries_at_lower_gain():
    audio = np.random.default_rng(35).normal(0, 1e-6, 3 * RATE)
    t = np.arange(RATE // 5) / RATE
    pulse = .02 * np.exp(-85 * t) * np.cos(2 * np.pi * 440 * t)
    for start in range(RATE // 10, len(audio), RATE // 4):
        audio[start:start + len(pulse)] += pulse[:len(audio) - start]
    events = detect(audio)
    assert len(events) == 12
    assert detect(audio * .125) == events


def test_fluctuating_ambience_stays_whole_but_sharp_hits_over_room_tone_are_distinct():
    rng = np.random.default_rng(18)
    t = np.arange(18 * 8000) / 8000
    levels = .01 + .07 * np.sin(2 * np.pi * .77 * t) ** 12
    (whole,) = detect(rng.normal(0, levels), 8000)
    assert (whole.start, whole.end) == (0, len(t))
    room = rng.normal(0, .005, len(t))
    starts = np.arange(4000, len(t), 8000)
    for start in starts:
        room[start:start + 800] += .07 * np.cos(2 * np.pi * 600 * t[:800])
    hits = detect(room, 8000)
    assert len(hits) == len(starts)
    assert all(abs(hit.start - start) <= 8 for hit, start in zip(hits, starts, strict=True))


def test_multi_impact_action_and_variation_reel_keep_each_performance_intact(tmp_path):
    rate = 44100
    action = gesture(rate)
    (single,) = detect(action, rate)
    assert single.start <= .045 * rate and single.end > .55 * rate
    reel = np.tile(np.r_[action, np.zeros(2 * rate)], 5).astype("float32")
    samples = np.column_stack((reel, -reel))
    path = tmp_path / "variations.wav"
    sf.write(path, samples, rate, subtype="FLOAT")
    events = detect(samples, rate)
    assert len(events) == 5
    for i, take in enumerate(events):
        assert 3 * i < take.start / rate < 3 * i + .05
        assert 3 * i + .55 < take.end / rate < 3 * i + 1
        assert take.start <= min(take.onset, take.peak, take.rms_peak)
        assert max(take.onset, take.peak, take.rms_peak) < take.end
    assert detect_takes(str(path), DEFAULT_REGIONS, lambda: None)[1] == events
    take = events[2]
    assert detect_takes(str(path), DEFAULT_REGIONS, lambda: None, take.start, take.end)[1] == [take]
    assert detect(samples[:, ::-1] * .125, rate) == events
