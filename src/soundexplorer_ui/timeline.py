"""Integer frame coordinates. All ranges include the start and exclude the end."""

from dataclasses import dataclass


@dataclass
class Timeline:
    frames: int = 0
    rate: int = 44100
    start: int = 0
    span: int = 0
    selection: tuple[int, int] | None = None

    def __post_init__(self):
        self.span = self.frames

    @property
    def end(self):
        return self.start + self.span

    def frame(self, x, width):
        return self.start + round(self.span * max(0, min(x / max(1, width), 1)))

    def pixel(self, frame, width):
        return round((frame - self.start) * width / max(1, self.span))

    def select(self, a, b):
        lo, hi = sorted((round(a), round(b)))
        lo, hi = max(0, lo), min(self.frames, hi)
        self.selection = (lo, hi) if hi > lo else None

    def view(self, start, span):
        self.span = min(self.frames, max(1, round(span)))
        self.start = max(0, min(round(start), self.frames - self.span))

    def zoom(self, factor, anchor):
        fraction = max(0, min(1, anchor))
        size = round(self.span / factor)
        if factor < 1 and size == self.span:
            size += 1
        size = min(self.frames, max(1, size))
        self.view(self.start + fraction * (self.span - size), size)

    def fit_selection(self):
        if self.selection:
            a, b = self.selection
            margin = max(1, round((b - a) * 0.08))
            self.view(a - margin, b - a + 2 * margin)

    def ticks(self, width, label_width):
        # Choose a 1/2/5 step in seconds, then fall back to individual frames.
        if not self.span:
            return
        min_frames = self.span * label_width / max(1, width)
        scale = 1 if min_frames < self.rate / 1000 else self.rate / 1000
        while scale * 10 < min_frames:
            scale *= 10
        step = next(max(1, round(n * scale)) for n in (1, 2, 5, 10) if n * scale >= min_frames)
        first = ((self.start + step - 1) // step) * step
        for frame in range(first, self.end, step):
            yield self.pixel(frame, width), frame, step


def timecode(frame, rate, precise=False):
    scale = 1_000_000 if precise else 1000
    ticks = round(frame * scale / rate)
    minutes, rest = divmod(ticks, 60 * scale)
    seconds, sub = divmod(rest, scale)
    return f"{minutes:02}:{seconds:02}.{sub:0{6 if precise else 3}d}"
