"""Exercise the device callback without touching real hardware or a user library."""

import numpy as np
import pytest
import soundfile as sf
from test_frontend import app_module, until, window  # noqa: F401
from test_streaming_player import _FakeOutputStream


@pytest.fixture
def device(window, app_module, monkeypatch):  # noqa: F811
    player = window.player
    monkeypatch.setattr(app_module.sd, "OutputStream", _FakeOutputStream)
    monkeypatch.setattr(app_module.sd, "query_devices", lambda *a, **kw: dict(default_samplerate=48000, max_output_channels=2))
    player.configure_output(None, 128)
    return player


def render(player, frames=128, status=None):
    out = np.empty((frames, 2), np.float32)
    player._output_callback(out, frames, None, status)
    assert np.isfinite(out).all()
    return out


def start(player, path, value, length=4096):
    data = np.full((length, 2), value, np.float32)
    data[:, 1] *= -.5
    sf.write(path, data, 48000, subtype="FLOAT")
    assert player.load(str(path)) and player.play(0)
    until(lambda: player._eof_generation == player._generation)
    return data


def test_device_smooths_real_unsliced_edges_and_preserves_middle_and_source(device, tmp_path):
    path = tmp_path / "no-clips.wav"
    data = start(device, path, .8, 8 * 128 + 3)
    blocks = [render(device) for _ in range(10)]
    output = np.concatenate(blocks)
    assert not device.playing and device.current_frame == len(data)
    assert np.array_equal(output[64:900], data[64:900])
    assert np.array_equal(sf.read(path, dtype="float32")[0], data)
    assert not output[len(data):].any()
    jump = np.max(np.abs(np.diff(np.vstack((np.zeros((1, 2)), output)), axis=0)))
    assert jump < .09, jump


def test_device_pause_seek_switch_stop_and_underflow(device, tmp_path):
    from types import SimpleNamespace
    path = tmp_path / "first.wav"
    data = start(device, path, .8)
    blocks = [render(device)]
    device.pause()
    blocks.append(render(device))
    assert not blocks[-1][-1].any() and device.current_frame == 128
    device.play()
    until(lambda: device._eof_generation == device._generation)
    blocks.append(render(device))
    device.seek_frame(1200)
    until(lambda: device._eof_generation == device._generation)
    blocks.append(render(device))
    assert device.current_frame == 1328 and np.array_equal(blocks[-1][-1], data[1327])
    start(device, tmp_path / "next.wav", -.8)
    blocks.extend([render(device, 32), render(device, 32), render(device, 64)])
    assert blocks[-1][-1, 0] == np.float32(-.8)
    device.stop()
    blocks.extend([render(device, 32), render(device, 96)])
    assert not blocks[-1][-1].any()
    jump = np.max(np.abs(np.diff(np.concatenate(blocks), axis=0)))
    assert jump < .10, jump
    device.play(0)
    until(lambda: device._eof_generation == device._generation)
    render(device)
    recovered = render(device, status=SimpleNamespace(output_underflow=True))
    assert abs(recovered[0, 0]) < .05 and recovered[-1, 0] == np.float32(-.8)
    assert device.output_status()["underflows"] == 1


def test_uncut_short_cache_and_starvation_keep_cursor(device, tmp_path):
    path = tmp_path / "cache.wav"
    data = np.full((8000, 2), .75, np.float32)
    sf.write(path, data, 48000, subtype="FLOAT")
    assert device.load(str(path), cached_data=(data[:43], 48000))
    with device._condition:
        assert device.play(0)
        assert not render(device).any() and device.current_frame == 0
        assert device._ring_frames == 43
    until(lambda: device._eof_generation == device._generation)
    assert render(device)[-1, 0] == .75
    with device._condition:
        # Simulate a disk stall just before a device block. No partial block is lost.
        device._eof_generation = -1
        previous = device._ring_frames
        device._ring_frames = 17
        silent_tail = render(device)
        assert silent_tail[0, 0] > .70 and silent_tail[-1, 0] == 0
        assert device.current_frame == 128 and device._ring_frames == 17
        assert not render(device).any()
        device._ring_frames = previous
        device._eof_generation = device._generation
    assert device.output_status()["starvations"] == 1
    resumed = render(device)
    assert abs(resumed[0, 0]) < .05 and resumed[-1, 0] == .75
    assert device.current_frame == 256


def test_zero_start_transient_and_contiguous_takes_unchanged_at_output(device, tmp_path):
    path = tmp_path / "attack.wav"
    data = np.zeros((1024, 2), np.float32)
    data[1:900] = np.linspace(.91, .06, 899, dtype=np.float32)[:, None]
    sf.write(path, data, 48000, subtype="FLOAT")
    assert device.load(str(path))
    spans = ((0, 97), (97, 128), (128, 523), (523, 1024))
    device.set_range(*spans[0])
    device.set_sequence(spans)
    assert device.play(0)
    until(lambda: device._eof_generation == device._generation)
    rendered = np.concatenate([render(device) for _ in range(8)])
    np.testing.assert_array_equal(rendered, data)
    assert device.sequence_index == 3
