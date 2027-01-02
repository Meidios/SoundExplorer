"""Streaming audio output and device lifecycle, independent of the main window."""

import logging
import os
import threading
from collections import deque
from contextlib import suppress
from dataclasses import replace

import numpy as np
import sounddevice as sd
import soundfile as sf
from PySide6.QtCore import QObject, Qt, QTimer, Signal

from soundexplorer_core.analysis import wave_channel_mask
from soundexplorer_core.loops import LoopReader, check_source
from soundexplorer_core.monitor import Monitor, find_start, match_gain, monitor_channels
from soundexplorer_core.processing import Processing, Processor
from soundexplorer_core.safety import error_code, recovery_advice

try:
    import soxr

    HAS_SOXR = True
except ImportError:
    HAS_SOXR = False


class _OutputCallback:
    """The envelope belongs to the physical stream, even across player handoffs."""

    def __init__(self, player, rate, channels):
        self.player = player
        self._owner = None
        self._generation = -1
        self._audible = False
        self._gain = 1.
        self._last = np.zeros(channels, np.float32)
        self._from = np.zeros_like(self._last)
        # Only smooth a discontinuity. A quiet start and ordinary contiguous
        # samples, including adjacent takes, pass untouched.
        phase = np.linspace(0., np.pi, max(8, round(rate * .0008)), dtype=np.float32)
        self._rise = ((1 - np.cos(phase)) * .5)[:, None]
        self._fall = 1 - self._rise
        self._scratch = np.empty((len(phase), channels), np.float32)
        self._offset = len(phase)
        self.underflows = 0

    def __call__(self, out, frames, time_info, status):
        player = self.player
        generation, written, left, gain = player._callback(out, frames, time_info, status)
        if not frames:
            return
        underrun = getattr(status, "output_underflow", False)
        if underrun:
            self.underflows += 1
            self._last.fill(0)
        audible = written > 0
        if (underrun or self._audible != audible or
                (audible and (self._owner is not player or self._generation != generation
                              or abs(self._gain - gain) > .05))):
            self._from[:] = self._last
            self._offset = 0 if np.max(np.abs(out[0] - self._last)) > .002 else len(self._rise)
        self._audible = audible
        self._owner = player
        self._generation = generation
        self._gain = gain
        # A pause, stop or disk stall releases the last device value. A new
        # generation can arrive before that release has finished.
        n = min(frames, len(self._rise) - self._offset)
        if n:
            part = slice(self._offset, self._offset + n)
            np.multiply(self._from, self._fall[part], out=self._scratch[:n])
            out[:n] *= self._rise[part]
            out[:n] += self._scratch[:n]
            self._offset += n
        # Taper only the very end of the complete stream. Using the true
        # remaining count also covers EOF one frame into the next block.
        if written and 0 <= left < len(self._fall):
            n = min(written, len(self._fall) - left)
            start = len(self._fall) - left - n
            out[written - n:written] *= self._fall[start:start + n]
            if not left:
                out[written:] = 0
                self._offset = len(self._rise)
                self._audible = False
        self._last[:] = out[-1]


class Player(QObject):
    tick = Signal(float)
    stopped = Signal()
    status = Signal(str)
    playbackStateChanged = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._path = ""
        self._reader_factory = None
        self._data = None
        self._program = None
        self._sr = 44100
        self._ch = 1
        self._frame = 0
        self._exact_frame = False
        self._total = 0
        self._playing = False
        self._loop = False
        self._vol = 1.0
        self._speed = 1.0
        self.options = Monitor()
        self.clip_gain = 1.0
        self._limits = (0, 0)
        self._mask = 0
        self.levels = (None, None)
        self._stream = None
        self._output_callback = None
        self._condition = threading.Condition()
        self._rng_s = 0
        self._rng_e = 0
        self._device = None
        self._blocksize = 1024
        self._stream_key = None
        self._output_sr = 0
        self._output_ch = 0
        self._fraction = 0.0
        self.processing = Processing()
        self.live_controls = False
        self.monitor = deque(maxlen=32)
        self._ring = deque()
        self._priming = False
        self._starvations = 0
        self._rebuffer = False
        self._sequence = ()
        self._sequence_index = 0
        self._transitions = deque()  # Prepared range changes, consumed at the audio cursor.
        self._ring_frames = 0
        self._ring_offset = 0
        self._generation = 0
        self._eof_generation = -1
        self._closed = False
        self._feeder = threading.Thread(target=self._feed_loop, name="soundexplorer-audio-feeder", daemon=True)
        self._feeder.start()
        self._tmr = QTimer(self)
        self._tmr.setInterval(25)
        self._tmr.timeout.connect(lambda: self.tick.emit(self.pos))
        self._cursor_timer = None
        self.stopped.connect(self._stop_timers)

    def watch_cursor(self, update):
        """Sample the real playback position separately from meters and transport text."""
        if self._cursor_timer is None:
            self._cursor_timer = QTimer(self, interval=16, timerType=Qt.PreciseTimer)
        self._cursor_timer.timeout.connect(update)
        if self._playing:
            self._cursor_timer.start()

    def _stop_timers(self):
        if self._playing:
            return  # A queued end notification can arrive after a new audition starts.
        self._tmr.stop()
        if self._cursor_timer:
            self._cursor_timer.stop()

    @property
    def ok(self):
        return bool(self._path)

    @property
    def playing(self):
        return self._playing

    @property
    def sr(self):
        return self._sr

    @property
    def dur(self):
        return self._total / self._sr if self._sr else 0

    @property
    def pos(self):
        return self._frame / self._sr if self._sr else 0

    @property
    def current_frame(self):
        return self._frame

    @property
    def frames(self):
        return self._total

    @property
    def data(self):
        return self._data

    @property
    def loop(self):
        return self._loop

    @loop.setter
    def loop(self, v):
        if self._loop != v:
            self._loop = v
            if self.playing:
                self._restart_at(self._frame)

    @property
    def vol(self):
        return self._vol

    @vol.setter
    def vol(self, v):
        self._vol = max(0.0, min(1.0, v))

    @property
    def speed(self):
        return self._speed

    @speed.setter
    def speed(self, v):
        value = max(0.01, min(4.0, v))
        changed = abs(value - self._speed) > 1e-9
        self._speed = value
        if changed and self._playing:
            self._restart_at(self._frame)

    def configure_monitor(self, options):
        with self._condition:
            if self.options == options:
                return
            restart = options.reverse != self.options.reverse or options.skip != self.options.skip
            self.options = options
            self._restart_at(self._rng_s if restart else self._frame)

    def output_status(self):
        """Snapshot the open stream. A device default is not a latency measurement."""
        stream = self._stream
        if stream is None or self._stream_key is None:
            return None
        device, requested, _, channels = self._stream_key
        rate = self._output_sr
        try:
            device = stream.device
            rate = stream.samplerate
            channels = stream.channels
        except (AttributeError, RuntimeError, sd.PortAudioError):
            pass
        try:
            latency = float(stream.latency)
        except (AttributeError, RuntimeError, TypeError, ValueError, sd.PortAudioError):
            latency = None
        return dict(device=device, rate=rate, channels=channels, requested=requested, latency=latency,
                    starvations=self._starvations, underflows=getattr(self._output_callback, "underflows", 0))

    def configure_output(self, device, blocksize):
        blocksize = max(32, min(8192, blocksize))
        if (device, blocksize) == (self._device, self._blocksize):
            return
        active = self.playing
        if active:
            self.pause()
        self._device = device
        self._blocksize = blocksize
        if self._stream is not None:
            self._kill()
        if active:
            self.play()
            if not self.playing:
                self.stopped.emit()

    def set_device(self, dev):
        self.configure_output(dev, self._blocksize)

    def set_blocksize(self, n):
        self.configure_output(self._device, n)

    @property
    def sequence_index(self):
        """The audible region, independent of how far the feeder has read ahead."""
        return self._sequence_index if self._sequence else None

    def set_sequence(self, ranges=(), index=0):
        """Queue the rest of this file's regions in playback order, using source frames."""
        with self._condition:
            if ranges and (self._program or ranges[index] != (self._rng_s, self._rng_e)):
                return
            if not ranges and not self._sequence:
                return
            self._sequence = ranges
            self._sequence_index = index
            if self._playing:
                self._restart_at(self._frame)

    def set_range(self, s, e):
        with self._condition:
            if (s, e) == (self._rng_s, self._rng_e):
                return
            self._sequence = ()
            self._rng_s, self._rng_e = s, e
            self._program = None
            # Buffered audio belongs to the previous boundaries.
            self._restart_at(self._frame if s <= self._frame < (e or self._total) else s)

    def clear_range(self):
        self.set_range(0, 0)

    def set_program(self, program):
        """Attach a loop to this range only. All virtual reads happen on the feeder."""
        with self._condition:
            self._data = None
            self._sequence = ()
            self._program = program
            self._restart_at(program.origin)

    def unload(self):
        """Invalidate queued audio without closing the reusable device stream."""
        self.pause()
        with self._condition:
            self._path = ""
            self._reader_factory = None
            self._data = None
            self._program = None
            self._sequence = ()
            self._frame = self._total = 0
            self._rng_s = self._rng_e = 0

    def load(self, fp, cached_data=None, file_info=None, *, reader_factory=None):
        if self._closed:
            return False
        try:
            info = file_info or sf.info(fp)
            head = None
            if cached_data is not None:
                head, cached_sr = cached_data
                if (
                    int(cached_sr) != int(info.samplerate)
                    or not isinstance(head, np.ndarray)
                    or head.ndim != 2
                    or head.shape[1] != int(info.channels)
                    or len(head) > int(info.frames)
                ):
                    head = None
            with self._condition:
                self._playing = False
                self._generation += 1
                self._clear_ring_locked()
                self._path = os.path.normpath(fp)
                self._reader_factory = reader_factory
                self._data = head
                self._sequence = ()
                self._program = None
                self._sr = int(info.samplerate)
                self._ch = int(info.channels)
                self.options = replace(self.options, mute=())
                self.clip_gain = 1.0
                self._mask = 0
                self.levels = (None, None)
                self._total = int(info.frames)
                self._frame = 0
                self._rng_s = 0
                self._rng_e = 0
                self._condition.notify_all()
            self._stop_timers()
            self.playbackStateChanged.emit(False)
            return self._ensure_stream()
        except Exception as e:
            logging.warning("Playback setup failed (%s)", error_code(e))
            return False

    def play(self, frame=None, *, exact_frame=False):
        if self._closed or not self.ok or not self._ensure_stream():
            return False
        with self._condition:
            if frame is not None:
                self._frame = max(0, min(int(frame), self._total))
            self._exact_frame = exact_frame
            self._limits = (self._rng_s, self._rng_e or self._total)
            if self._program:
                first = self._program.origin
                self._limits = first, first + self._program.frames
                self._frame = max(first, self._frame)
            self._playing = True
            self._generation += 1
            self._eof_generation = -1
            self._clear_ring_locked()
            # The scanner supplies interleaved float32. Queue the first block
            # by reference before waking the feeder, without opening the file
            # or doing conversion on the GUI or PortAudio thread.
            # Never replay a head validated for a previous start. The feeder
            # continues at the end of the queued block in the open file.
            head, self._data = self._data, None
            if (
                head is not None
                and self.options == Monitor()
                and self.clip_gain == 1
                and not self.processing.active(self._ch)
                and len(head)
                and self._frame == 0
                and not self._loop
                and self._speed == 1.0
                and self._sr == self._output_sr
                and self._ch == self._output_ch
                and head.dtype == np.float32
                and head.flags.c_contiguous
            ):
                block = head[: min(8192, self._rng_e or self._total)]
                self._ring.append(block)
                self._ring_frames = len(block)
            self._condition.notify_all()
        self._tmr.start()
        if self._cursor_timer:
            self._cursor_timer.start()
        self.playbackStateChanged.emit(True)
        return True

    def _clear_ring_locked(self):
        self._fraction = 0.0
        self.monitor.clear()
        self._ring.clear()
        self._transitions.clear()
        self._priming = True
        self._rebuffer = False
        self._ring_frames = 0
        self._ring_offset = 0

    def _restart_at(self, frame, *, exact_frame=False):
        with self._condition:
            self._frame = max(0, min(int(frame), self._total))
            self._exact_frame = exact_frame
            self._generation += 1
            self._eof_generation = -1
            self._clear_ring_locked()
            self._condition.notify_all()

    def _output_channels(self, dev):
        try:
            available = max(1, int(dev["max_output_channels"]))
        except Exception:
            available = max(2, self._ch)
        if self._ch <= 2:
            return 2 if available >= 2 else 1
        return self._ch if available >= self._ch else min(2, available)

    def take_idle_output(self, other):
        """Move an open mono/stereo output between stopped transports on the GUI thread."""
        if (self._closed or other._closed or self.playing or other.playing
                or self._stream is not None or other._stream is None or other._output_callback is None
                or other._output_ch not in (1, 2)
                or (self._device, self._blocksize) != (other._device, other._blocksize)):
            return False
        try:
            if not other._stream.active:
                return False
        except (AttributeError, RuntimeError, sd.PortAudioError):
            return False
        self._stream, other._stream = other._stream, None
        self._stream_key, other._stream_key = other._stream_key, None
        self._output_sr, other._output_sr = other._output_sr, 0
        self._output_ch, other._output_ch = other._output_ch, 0
        self._output_callback, other._output_callback = other._output_callback, None
        self._output_callback.player = self
        return True

    def _ensure_stream(self):
        dev = None
        try:
            dev = (
                sd.query_devices(self._device, "output")
                if self._device is not None
                else sd.query_devices(kind="output")
            )
            output_sr = int(float(dev["default_samplerate"])) or self._sr
        except Exception:
            output_sr = self._sr
        output_ch = self._output_channels(dev)
        key = (self._device, self._blocksize, output_sr, output_ch)
        if self._stream is not None and self._stream_key == key:
            return True
        self._kill()
        kwargs = dict(channels=output_ch, blocksize=self._blocksize, latency="low")
        if self._device is not None:
            kwargs["device"] = self._device
        # An ASIO driver may advertise 44.1 kHz even when its clock is locked to 48 kHz.
        # Keep the advertised rate in the reuse key and resample to the rate that opened.
        rates = list(dict.fromkeys((output_sr, 48000, 44100)))
        for rate in rates:
            try:
                self._output_callback = _OutputCallback(self, rate, output_ch)
                self._stream = sd.OutputStream(samplerate=rate, callback=self._output_callback, **kwargs)
                self._stream.start()
            except Exception as error:
                self._kill()
                if isinstance(error, sd.PortAudioError) and error.args[1:2] == (-9997,) and rate != rates[-1]:
                    continue
                self.status.emit(
                    f"Audio output unavailable ({error_code(error)}). Check the device and buffer in Settings."
                )
                return False
            self._stream_key = key
            self._output_sr = rate
            self._output_ch = output_ch
            return True
        return False

    def _callback(self, out, frames, _time_info, _status):
        out[:] = 0
        completed = False
        with self._condition:
            generation = self._generation
            gain = self._vol * self.clip_gain
            if not self._playing:
                return generation, 0, -1, gain
            eof = self._eof_generation == generation
            if not eof:
                # Cached heads and resampler output may be shorter than a
                # block even without takes. Hold partial data across stalls.
                block = min(frames, self._blocksize)
                # Start as soon as one complete device block is ready. After
                # a real stall, build a reserve before resuming to avoid chatter.
                needed = block
                if self._rebuffer:
                    reserve = min(3 * self._blocksize, int(self._output_sr * .04))
                    needed = min(self._buffer_target(), max(block, reserve))
                if self._ring_frames < needed:
                    if not self._priming:
                        self._starvations += 1
                        self._rebuffer = True
                    self._priming = True
                    self._condition.notify()
                    return generation, 0, -1, gain
            self._priming = self._rebuffer = False
            written = 0
            while written < frames and self._ring:
                chunk = self._ring[0]
                available = len(chunk) - self._ring_offset
                take = min(frames - written, available)
                np.multiply(chunk[self._ring_offset : self._ring_offset + take], gain,
                            out=out[written : written + take])
                written += take
                self._ring_offset += take
                self._ring_frames -= take
                advance = take * self._sr * self._speed / max(1, self._output_sr)
                advance += self._fraction
                self._fraction = advance - int(advance)
                lower, end = self._limits
                reverse = self.options.reverse
                self._frame += -int(advance) if reverse else int(advance)
                # A callback can span multiple takes. Carry the overshoot into the
                # next source range, including when a join lands exactly on a block.
                while self._transitions and (self._frame < lower if reverse else self._frame >= end):
                    extra = lower - 1 - self._frame if reverse else self._frame - end
                    self._sequence_index, lower, end = self._transitions.popleft()
                    self._rng_s, self._rng_e = self._sequence[self._sequence_index]
                    self._limits = lower, end
                    self._frame = end - 1 - extra if reverse else lower + extra
                if self._loop and end > lower:
                    self._frame = lower + (self._frame - lower) % (end - lower)
                else:
                    self._frame = max(lower, min(end, self._frame))
                if self._ring_offset >= len(chunk):
                    self._ring.popleft()
                    self._ring_offset = 0
            if written:
                self.monitor.append(out[:written, :2].copy())
            if self._ring_frames < self._buffer_target():
                self._condition.notify_all()
            left = self._ring_frames if eof else -1
            if written < frames and eof:
                self._playing = False
                completed = True
        if completed:
            self.playbackStateChanged.emit(False)
            self.stopped.emit()
        return generation, written, left, gain

    def _convert_channels(self, data):
        if self.options != Monitor() or data.shape[1] > self._output_ch:
            return monitor_channels(data, self._output_ch, self.options, self._mask)
        if data.shape[1] == self._output_ch:
            return data
        if self._output_ch == 1:
            return data.mean(axis=1, keepdims=True)
        if data.shape[1] == 1:
            return np.repeat(data, self._output_ch, axis=1)
        pad = np.zeros((len(data), self._output_ch - data.shape[1]), dtype=np.float32)
        return np.concatenate((data, pad), axis=1)

    def _buffer_target(self):
        if not self.live_controls and not self.processing.active(self._ch):
            return max(2 * self._blocksize, int(self._output_sr * 0.5))
        return max(3 * self._blocksize, int(self._output_sr * 0.075))

    def take_monitor(self):
        with self._condition:
            chunks = list(self.monitor)
            self.monitor.clear()
        return self._output_sr, chunks

    def _feed_loop(self):
        active_generation = -1
        source = None
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: (
                        self._closed
                        or (source is not None and active_generation != self._generation)
                        or (
                            self._playing
                            and self._eof_generation != self._generation
                            and (active_generation != self._generation or self._ring_frames < self._buffer_target())
                        )
                    )
                )
                if source is not None and active_generation != self._generation:
                    # Close outside the condition, including on stop and pause.
                    previous, source = source, None
                else:
                    previous = None
                if self._closed and previous is None:
                    return
                generation = self._generation
                path = self._path
                reader_factory = self._reader_factory
                # Only a 1:1 cached start can have queued frames in a new
                # generation. The callback may already have consumed some.
                start = self._frame + self._ring_frames
                exact_frame = self._exact_frame
                options = self.options
                levels = self.levels
                lower, upper = self._rng_s, self._rng_e or self._total
                program = self._program
                if generation != active_generation:
                    # This is the feeder's cursor. The output can be several ranges behind.
                    sequence, index = self._sequence, self._sequence_index
                if program:
                    lower = program.origin
                    upper = lower + program.frames
                    start = max(start, lower)
                loop = self._loop and lower < upper
                settings, channels = self.processing, self._ch
                # Source L/R audition overrides an older clip's mono render only while muted.
                if options.mute and channels == 2 and settings.channel:
                    settings = replace(settings, channel=0)
                source_sr = self._sr
                output_sr = self._output_sr
                speed = self._speed
            if previous is not None:
                with suppress(Exception):
                    previous.close()
                continue
            if generation != active_generation:
                active_generation = generation
                try:
                    loop_start, end = lower, upper
                    reverse = options.reverse
                    if reverse:
                        # Transport reset means "play from the end". A placed cursor
                        # can also request the very first sample before wrapping.
                        reset = start == lower and not exact_frame
                        start = end if reset or not lower <= start < end else start + 1
                    if start >= end and not loop and not reverse and index + 1 >= len(sequence):
                        with self._condition:
                            if generation == self._generation:
                                self._eof_generation = generation
                        continue
                    processor = Processor(settings, source_sr, channels)
                    def cancelled(ticket=generation):
                        return self._closed or ticket != self._generation

                    source = reader_factory(cancelled) if reader_factory else sf.SoundFile(path)
                    if generation != self._generation:
                        continue
                    mask = 0 if reader_factory else wave_channel_mask(source)
                    if program:
                        check_source(program.source, os.stat(path))
                        source = LoopReader(source, program)
                    if generation == self._generation:
                        self._mask = mask

                    def prepare_range(lo, hi, pos):
                        if options.skip and pos == (hi if reverse else lo):
                            pos = find_start(source, lo, hi, options, cancelled)
                            if reverse:
                                hi = pos
                            else:
                                lo = pos
                        if options.length:
                            length = max(1, round(options.length * source_sr))
                            if reverse:
                                lo = max(lo, pos - length)
                            else:
                                hi = min(hi, pos + length)
                                lo = pos
                        level = match_gain(
                            source, lo, hi, options.target, *levels, cancelled, mask,
                        ) if options.match and hi > lo else 1
                        return lo, hi, pos, level

                    loop_start, end, start, gain = prepare_range(lower, upper, start)
                    with self._condition:
                        if cancelled():
                            continue
                        self._limits = (loop_start, end)
                        if reverse or options.skip:
                            self._frame = start - 1 if reverse else start
                    source.seek(start)
                    if generation != self._generation:
                        continue
                    cursor = start
                    target_rate = max(1.0, output_sr / speed)
                    resampler = (
                        soxr.ResampleStream(source_sr, target_rate, self._output_ch, dtype="float32", quality="HQ")
                        if HAS_SOXR and abs(target_rate - source_sr) > 1e-6
                        else None
                    )
                except Exception as error:
                    if source is not None:
                        with suppress(Exception):
                            source.close()
                        source = None
                    with self._condition:
                        if generation != self._generation:
                            continue
                        self._eof_generation = generation
                        self._condition.notify_all()
                    self.status.emit("Could not open audio. " + recovery_advice(error))
                    continue
            with self._condition:
                if generation != self._generation:
                    continue
                if self._ring_frames >= self._buffer_target():
                    self._condition.wait(timeout=0.02)
                    continue
            try:
                if (cursor <= loop_start if reverse else cursor >= end):
                    if loop:
                        # Keep the resampler history across the join. Resetting it
                        # discards every short loop before the first output block.
                        cursor = end if reverse else loop_start
                        source.seek(cursor)
                        continue
                    if index + 1 < len(sequence):
                        # Read ahead on the same stream. Adjacent regions need
                        # neither a seek nor a resampler/processor reset.
                        index += 1
                        lo, hi = sequence[index]
                        loop_start, end, pos, gain = prepare_range(lo, hi, hi if reverse else lo)
                        if cancelled():
                            continue
                        if not reverse and (pos != cursor or options.skip or options.match):
                            source.seek(pos)
                        cursor = pos
                        with self._condition:
                            if not cancelled():
                                self._transitions.append((index, loop_start, end))
                        continue
                    tail = (
                        resampler.resample_chunk(np.empty((0, self._output_ch), np.float32), last=True)
                        if resampler is not None
                        else np.empty((0, self._output_ch), np.float32)
                    )
                    with self._condition:
                        if generation == self._generation:
                            if len(tail):
                                self._ring.append(tail)
                                self._ring_frames += len(tail)
                            self._eof_generation = generation
                    source.close()
                    source = None
                    active_generation = -1
                    continue
                read_size = max(512, int(source_sr * speed * 0.025)) if self.live_controls else 8192
                count = min(read_size, cursor - loop_start if reverse else end - cursor)
                if reverse:
                    cursor -= count
                    source.seek(cursor)
                    block = source.read(count, dtype="float32", always_2d=True)[::-1].copy()
                    if len(block) != count:
                        raise EOFError("Incomplete reverse read")
                else:
                    block = source.read(count, dtype="float32", always_2d=True)
                    cursor += len(block)
                if generation != self._generation:
                    continue
                if not len(block):
                    raise EOFError("Audio ended before the requested range")
                if loop and len(block) == end - loop_start and len(block) < 4096:
                    # Feed whole cycles together to avoid a seek per sample.
                    block = np.tile(block, (8192 // len(block), 1))
                if processor.settings != settings:
                    old = processor
                    processor = Processor(settings, source_sr, channels)
                    fade = min(len(block), max(1, int(source_sr * 0.005)))
                    previous = self._convert_channels(old.process(block[:fade]))
                    block = self._convert_channels(processor.process(block)).copy()
                    mix = np.linspace(0, 1, fade, dtype=np.float32)[:, None]
                    block[:fade] = previous * (1 - mix) + block[:fade] * mix
                else:
                    block = self._convert_channels(processor.process(block))
                if gain != 1:
                    block = block * np.float32(gain)
                if resampler is not None:
                    block = resampler.resample_chunk(block, last=False)
                elif abs(target_rate - source_sr) > 1e-6:
                    block = soxr.resample(block, source_sr, target_rate) if HAS_SOXR else block
                if len(block):
                    with self._condition:
                        if generation == self._generation:
                            self._ring.append(np.ascontiguousarray(block, dtype=np.float32))
                            self._ring_frames += len(block)
            except Exception as error:
                with suppress(Exception):
                    source.close()
                source = None
                active_generation = -1
                with self._condition:
                    if generation != self._generation:
                        continue
                    self._eof_generation = generation
                self.status.emit("Playback read failed. " + recovery_advice(error))

    def pause(self):
        with self._condition:
            self._playing = False
            self._generation += 1
            self._clear_ring_locked()
            self._condition.notify_all()
        self._stop_timers()
        self.playbackStateChanged.emit(False)

    def stop(self):
        with self._condition:
            self._playing = False
            self._generation += 1
            self._clear_ring_locked()
            self._frame = self._rng_s
            self._condition.notify_all()
        self._stop_timers()
        self.playbackStateChanged.emit(False)

    def seek(self, sec):
        was = self._playing
        self._restart_at(max(0, min(int(sec * self._sr), self._total)))
        if not was:
            self._stop_timers()

    def seek_frame(self, frame):
        """Seek to a literal sample, even at the lower limit in reverse."""
        self._restart_at(frame, exact_frame=True)

    def _kill(self):
        s = self._stream
        self._stream = None
        self._output_callback = None
        self._stream_key = None
        if s:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        self._output_sr = 0
        self._output_ch = 0

    def _fin(self):
        if not self._playing:
            self._stop_timers()
            self.stopped.emit()

    def close(self, shutdown=None):
        with self._condition:
            self._closed = True
            self._playing = False
            self._generation += 1
            self._clear_ring_locked()
            self._condition.notify_all()
        if shutdown is None:
            self._feeder.join(timeout=2)
        else:
            shutdown.stop_feeder(self._feeder)
        self._kill()
        self._stop_timers()
