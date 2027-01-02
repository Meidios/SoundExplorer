import time

from PySide6.QtCore import QTimer

from .i18n import tr


class RegionTransport:
    """Region navigation and playback, owned by one workspace."""

    def __init__(self, player, waveform, button, search, play_from):
        self.player = player
        self.wav = waveform
        self.bPlay = button
        self.inp = search
        self._play_from = play_from
        self.index = 0
        self.takes = None
        self.active = False
        self.tracking_selection = False
        self._left_arrow_time = 0
        self._region_timer = QTimer(waveform)
        self._region_timer.setInterval(30)
        self._region_timer.timeout.connect(self._check_region_advance)

    def cancel(self):
        self.active = False
        self._region_timer.stop()
        self.player.set_sequence()

    def follow(self):
        if self.takes and self.takes.automatic:
            ranges = tuple((a, b) for a, b, _ in self.takes.bounds)
        else:
            frames = self.player.frames
            ranges = tuple((round(a * frames), round(b * frames)) for a, b in self.wav.auto_regions)
        if self.index < len(ranges):
            self.player.set_sequence(ranges, self.index)
        self.active = True
        self._region_timer.start()

    def start(self):
        if not self.wav.isEnabled():
            return
        if self.takes and self.takes.enabled and self.takes.start():
            return
        regions = self.wav.auto_regions
        if regions and not self.wav.timeline.selection:
            self.index = 0
            self.active = True
            self._play_region_at(0)
        else:
            selection = self.wav.timeline.selection
            self._play_from(selection[0] if selection else 0)

    def _play_region_at(self, idx):
        self._region_timer.stop()
        if not self.active:
            return
        regions = self.wav.auto_regions
        if not regions or idx < 0 or idx >= len(regions):
            self.cancel()
            self.player.clear_range()
            self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
            self.wav.set_playing(False)
            return
        self.index = idx
        s, e = regions[idx]
        fs = round(s * self.player.frames)
        fe = round(e * self.player.frames)
        self.player.set_range(fs, fe)
        self.follow()
        if self.player.play(fs) is False:
            self.cancel()
            self.wav.set_playing(False)
            self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
            return
        self.bPlay.set_command("pause", tr("Pause"), tr("Pause playback"))
        self.wav.set_playing(True)

    def sync_position(self):
        # The audio cursor owns transitions. Painting a new selection must
        # never flush audio or start another play request.
        index = self.player.sequence_index
        if not self.active or index is None or index == self.index:
            return
        self.index = index
        if self.takes and self.takes.automatic:
            self.tracking_selection = True
            try:
                self.takes.select(index, play=False)
            finally:
                self.tracking_selection = False

    def _check_region_advance(self):
        if not self.active:
            return
        self.sync_position()
        if self.player.playing:
            return
        self.cancel()
        if not (self.takes and self.takes.automatic):
            self.player.clear_range()
        self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
        self.wav.set_playing(False)

    def next(self):
        if self.inp.hasFocus() or not self.wav.isEnabled():
            return
        self.sync_position()
        if self.takes and self.takes.enabled:
            self.takes.step(1)
            return
        regions = self.wav.auto_regions
        if not regions:
            return
        next_idx = self.index + 1
        if next_idx < len(regions):
            self.active = True
            self._play_region_at(next_idx)

    def previous(self):
        if self.inp.hasFocus() or not self.wav.isEnabled():
            return
        self.sync_position()
        if self.takes and self.takes.enabled:
            self.takes.step(-1)
            return
        regions = self.wav.auto_regions
        if not regions:
            return
        now = time.monotonic()
        if (now - self._left_arrow_time) < 0.4:
            prev_idx = self.index - 1
            if prev_idx >= 0:
                self.active = True
                self._play_region_at(prev_idx)
            self._left_arrow_time = 0
        else:
            self._left_arrow_time = now
            self.active = True
            self._play_region_at(self.index)
