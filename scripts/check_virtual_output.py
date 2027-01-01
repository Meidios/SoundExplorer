"""Check channel order at the Player callback. Send only silence to two named virtual outputs."""

import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event

import numpy as np
import soundfile as sf


def check(root):
    os.environ["SD_ENABLE_ASIO"] = "1"
    for kind in ("DATA", "LEGACY", "TRANSFER"):
        os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / kind)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

    import sounddevice as sd
    from PySide6.QtCore import QCoreApplication

    from soundexplorer_core.monitor import Monitor
    from soundexplorer_services.player import Player

    def output(host, name, channels):
        matches = [
            index
            for index, device in enumerate(sd.query_devices())
            if device["name"] == name
            and device["max_output_channels"] == channels
            and sd.query_hostapis(device["hostapi"])["name"] == host
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one {host} {name} output, found {len(matches)}. No fallback.")
        return matches[0]

    app = QCoreApplication([])
    asio = output("ASIO", "VB-Matrix VASIO-8", 8)
    wasapi = output("Windows WASAPI", "CABLE Input (VB-Audio Virtual Cable)", 2)
    finished = Event()
    blocks, errors = [], []

    class Probe(Player):
        def _callback(self, out, frames, time_info, status):
            try:
                super()._callback(out, frames, time_info, status)
                if not finished.is_set() and (blocks or np.any(out)):
                    blocks.append(out.copy())
                    if status:
                        errors.append(str(status))
                    # playing becomes false before the last block has been copied.
                    if not self.playing:
                        finished.set()
            finally:
                out.fill(0)

    player = Probe()
    player.status.connect(errors.append)
    cases = [
        (wasapi, 2, 256, 0),
        (asio, 6, 512, 0),
        (asio, 8, 512, 17),
        (asio, 8, 512, 0),
        (wasapi, 6, 128, 0),
        (wasapi, 2, 256, 127),
    ]
    try:
        for index, (device, channels, size, start) in enumerate(cases * 2):
            # Nonzero values identify each frame/channel pair. Only leading and
            # trailing callback padding can be removed without losing a gap.
            raw = np.arange(1, 24037 * channels + 1, dtype=np.int32).reshape(-1, channels) << 8
            samples = raw.astype(np.float32) / (2**31)
            source = root / f"probe_{index}.wav"
            sf.write(source, raw, 48000, format="WAVEX", subtype="PCM_24")
            player.configure_output(device, size)
            first_pair = device == wasapi and channels == 6 and index < len(cases)
            player.configure_monitor(Monitor(route="First pair" if first_pair else "Auto"))
            if not player.load(str(source), (samples[:12288], 48000)):
                raise RuntimeError(errors)
            opened = player.output_status()
            width = channels if device == asio else 2
            if (opened["device"], opened["rate"], opened["channels"]) != (device, 48000, width):
                raise RuntimeError(f"Unexpected stream: {opened}")
            end = len(samples) - 19
            player.set_range(start, end)
            blocks.clear()
            finished.clear()
            if not player.play(start):
                raise RuntimeError(errors)
            deadline = time.monotonic() + 5
            while not finished.wait(0.005):
                app.processEvents()
                if time.monotonic() > deadline:
                    raise TimeoutError(f"No complete callback for {opened}. {errors}")
            app.processEvents()
            if errors:
                raise RuntimeError(errors)
            observed = np.concatenate(blocks)
            active = np.flatnonzero(np.any(observed, axis=1))
            expected = samples[start:end, :width]
            if channels == 6 and width == 2 and not first_pair:
                # FL FR FC LFE SL SR. Center and surrounds are attenuated, LFE muted.
                audio = samples[start:end]
                expected = (audio[:, :2] + 0.707 * (audio[:, 2:3] + audio[:, 4:6])) / 2.414
                np.testing.assert_allclose(observed[active[0] : active[-1] + 1], expected, rtol=3e-7)
            else:
                np.testing.assert_array_equal(observed[active[0] : active[-1] + 1], expected)
            print("ASIO" if device == asio else "WASAPI", f"{channels} -> {width}", size, end - start, "frames OK")
    finally:
        player.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-virtual-") as folder:
        check(Path(folder))
