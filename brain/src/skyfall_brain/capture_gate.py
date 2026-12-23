"""Continuous change-gated frame buffer (adapted from Freefall's ChangeGate).

Keeps the latest screen frame hot in memory before the user finishes speaking
so inference has 0 ms screenshot-capture wait.
"""

from __future__ import annotations

import io
import time
from collections import deque

from PIL import Image, ImageChops, ImageStat

from .types import Frame

THUMB_SIZE = (96, 60)


def fit_size(width: int, height: int, max_edge: int = 1280) -> tuple[int, int]:
    long_edge = max(width, height)
    if long_edge <= max_edge:
        return width, height
    scale = max_edge / long_edge
    return max(1, round(width * scale)), max(1, round(height * scale))


def encode_jpeg(img: Image.Image, max_edge: int = 1280, quality: int = 72) -> tuple[bytes, int, int]:
    size = fit_size(img.width, img.height, max_edge)
    if size != img.size:
        img = img.resize(size, Image.Resampling.BILINEAR)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue(), img.width, img.height


class ChangeGate:
    """Keep frames when mean luma diff >= threshold or heartbeat_s has elapsed."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self._last_thumb: Image.Image | None = None
        self._last_kept_t: float | None = None

    def check(self, img: Image.Image, now: float | None = None) -> tuple[bool, bool, float]:
        t = time.monotonic() if now is None else now
        thumb = img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR)
        if self._last_thumb is None:
            score = 255.0
        else:
            score = float(ImageStat.Stat(ImageChops.difference(self._last_thumb, thumb)).mean[0])
        changed = score >= self.threshold
        heartbeat = self._last_kept_t is None or (t - self._last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self._last_thumb = thumb
            self._last_kept_t = t
        return keep, changed, score


class FrameRingBuffer:
    """Bounded hot ring buffer of recent desktop frames."""

    def __init__(self, maxlen: int = 6):
        self._buf: deque[Frame] = deque(maxlen=maxlen)

    def push(self, frame: Frame) -> None:
        self._buf.append(frame)

    @property
    def latest(self) -> Frame | None:
        return self._buf[-1] if self._buf else None

    def recent(self, count: int = 2) -> list[Frame]:
        return list(self._buf)[-count:]

    def clear(self) -> None:
        self._buf.clear()
