"""Continuous change-gated frame buffer (adapted from Freefall's ChangeGate).

Keeps the latest screen frame hot in memory before the user finishes speaking
so inference has 0 ms screenshot-capture wait.
"""

from __future__ import annotations

import io
import time
from collections import deque
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageStat

from .types import Frame

THUMB_SIZE = (96, 60)


def fit_size(width: int, height: int, max_edge: int = 1280) -> tuple[int, int]:
    long_edge = max(width, height)
    if long_edge <= max_edge:
        return width, height
    scale = max_edge / long_edge
    return max(1, round(width * scale)), max(1, round(height * scale))


@lru_cache(maxsize=8)
def _cached_grid_overlay(w: int, h: int) -> Image.Image:
    """Pre-render the translucent 0..1000 coordinate ruler once per `(w, h)` frame size."""
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Subtle 50-unit minor ticks along edges + 100-unit translucent guide lines
    for step in range(50, 1000, 50):
        px = round(w * step / 1000)
        py = round(h * step / 1000)
        if step % 100 == 0:
            draw.line([(px, 0), (px, h)], fill=(45, 180, 255, 58), width=1)
            draw.line([(0, py), (w, py)], fill=(45, 180, 255, 58), width=1)
            lbl = str(step)
            # Top & bottom X labels
            for ly in (2, max(2, h - 16)):
                draw.rectangle([px - 14, ly, px + 14, ly + 13], fill=(10, 12, 16, 175))
                draw.text((px - 11, ly + 1), lbl, fill=(140, 225, 255, 235))
            # Left & right Y labels
            for lx in (2, max(2, w - 30)):
                draw.rectangle([lx, py - 7, lx + 28, py + 6], fill=(10, 12, 16, 175))
                draw.text((lx + 3, py - 6), lbl, fill=(140, 225, 255, 235))
        else:
            # Small 50-unit midpoint ticks on top/bottom/left/right borders
            draw.line([(px, 0), (px, 10)], fill=(45, 180, 255, 120), width=1)
            draw.line([(px, h - 10), (px, h)], fill=(45, 180, 255, 120), width=1)
            draw.line([(0, py), (10, py)], fill=(45, 180, 255, 120), width=1)
            draw.line([(w - 10, py), (w, py)], fill=(45, 180, 255, 120), width=1)

    return overlay


def annotate_coord_grid(img: Image.Image) -> Image.Image:
    """Overlay a cached 0..1000 coordinate ruler onto the VLM screenshot copy (~4ms vs ~50ms)."""
    base = img.convert("RGBA")
    overlay = _cached_grid_overlay(*base.size)
    return Image.alpha_composite(base, overlay).convert("RGB")


def frame_luma_thumb(img: Image.Image, size: tuple[int, int] = THUMB_SIZE) -> Image.Image:
    """Build a small grayscale thumbnail for local change detection."""
    return img.convert("L").resize(size, Image.Resampling.BILINEAR)


def frame_watch_thumb(img: Image.Image) -> Image.Image:
    """Keep small controls visible at one cell per eight pixels, up to a bounded size."""
    edge = min(480, max(1, round(max(img.size) / 8)))
    return frame_luma_thumb(img, fit_size(*img.size, max_edge=edge))


def luma_thumb_diff(a: Image.Image | None, b: Image.Image | None) -> float:
    """Return mean pixel luma difference (0..255) between two thumbnails."""
    if a is None or b is None:
        return 255.0
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


def luma_thumb_change_metrics(
    a: Image.Image | None,
    b: Image.Image | None,
    *,
    pixel_threshold: int = 22,
) -> tuple[float, int]:
    """Return mean luma difference and the count of cells at or above the pixel threshold."""
    if a is None or b is None:
        return 255.0, THUMB_SIZE[0] * THUMB_SIZE[1]
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    histogram = ImageChops.difference(a, b).histogram()
    mean_diff = float(ImageStat.Stat(histogram).mean[0])
    thresh = max(1, min(255, int(pixel_threshold)))
    changed_cells = sum(histogram[thresh:])
    return mean_diff, changed_cells


def encode_jpeg(
    img: Image.Image,
    max_edge: int = 1280,
    quality: int = 72,
    *,
    coord_grid: bool = True,
) -> tuple[bytes, int, int]:
    size = fit_size(img.width, img.height, max_edge)
    if size != img.size:
        img = img.resize(size, Image.Resampling.BILINEAR)
    if coord_grid and img.width >= 320 and img.height >= 200:
        img = annotate_coord_grid(img)
    elif img.mode != "RGB":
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
