"""Collect just the FFT windows needed beyond a bounded feature prefix."""

import numpy as np

FFT_SIZE = 2048


class SpectralWindows:
    """Place one centered mono window per color bin, including partial edge windows."""

    def __init__(self, bins: int):
        self.bins = bins
        self._windows: np.ndarray | None = None
        self._starts: np.ndarray | None = None

    def feed(self, block: np.ndarray, position: int, frames: int) -> None:
        if self.bins <= 0:
            return
        if self._windows is None or self._starts is None:
            step = frames / self.bins
            self._starts = (np.arange(self.bins) * step + step / 2).astype(np.intp) - FFT_SIZE // 2
            self._windows = np.zeros((self.bins, FFT_SIZE), dtype=np.float32)
        end = position + len(block)
        # A window may straddle any number of blocks, and adjacent bins can overlap.
        first = self._starts.searchsorted(position - FFT_SIZE, side="right")
        last = self._starts.searchsorted(end)
        for index in range(first, last):
            start = int(self._starts[index])
            lo, hi = max(position, start), min(end, start + FFT_SIZE)
            samples = block[lo - position : hi - position]
            target = self._windows[index, lo - start : hi - start]
            if block.shape[1] == 1:
                target[:] = samples[:, 0]
            else:
                samples.mean(axis=1, out=target)

    def mono(self, prefix: np.ndarray) -> np.ndarray:
        if self._windows is None:
            return prefix.mean(axis=1) if prefix.shape[1] > 1 else prefix[:, 0]
        # Packed windows are exactly one FFT apart. The existing centered,
        # batched FFT therefore consumes each complete row without a copy.
        return self._windows.ravel()
