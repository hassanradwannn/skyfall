"""Background continuous screen capture worker feeding Skyfall's ChangeGate ring buffer.

Uses the fastest available cross-platform route so frames are ALWAYS hot in RAM
before the user finishes speaking:
- Primary: Binary JPEG frames pushed over loopback WS from the Rust Tauri host
- Fallback: Local OS capture (`PIL.ImageGrab` on Windows/macOS, `grim`/`scrot`/`gnome-screenshot` on Linux)
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time

from dataclasses import dataclass
from typing import Any

from PIL import Image

from .capture_gate import (
    ChangeGate,
    FrameRingBuffer,
    encode_jpeg,
    frame_luma_thumb,
    frame_watch_thumb,
    luma_thumb_change_metrics,
    luma_thumb_diff,
)
from .types import Frame


def _macos_backing_scale() -> float:
    """Return the primary display's Retina backing scale factor on macOS (e.g. 2.0), else 1.0."""
    if sys.platform != "darwin":
        return 1.0
    try:
        import ctypes

        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t

        class _CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        class _CGSize(ctypes.Structure):
            _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

        class _CGRect(ctypes.Structure):
            _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect

        did = cg.CGMainDisplayID()
        phys_w = float(cg.CGDisplayPixelsWide(did))
        log_w = float(cg.CGDisplayBounds(did).size.width)
        if phys_w > 0 and log_w > 0:
            ratio = phys_w / log_w
            if 1.0 <= ratio <= 4.0:
                return round(ratio, 2)
    except Exception:
        pass
    return 1.0


@dataclass(slots=True)
class MonitorInfo:
    index: int       # 1-based display index (1 = primary)
    left: int
    top: int
    width: int
    height: int
    is_primary: bool = False
    position_hint: str = "primary"
    scale_factor: float = 1.0

    @property
    def phys_left(self) -> int:
        return round(self.left * self.scale_factor) if self.scale_factor != 1.0 else self.left

    @property
    def phys_top(self) -> int:
        return round(self.top * self.scale_factor) if self.scale_factor != 1.0 else self.top

    @property
    def phys_width(self) -> int:
        return max(1, round(self.width * self.scale_factor)) if self.scale_factor != 1.0 else self.width

    @property
    def phys_height(self) -> int:
        return max(1, round(self.height * self.scale_factor)) if self.scale_factor != 1.0 else self.height

    def contains(self, x: int, y: int) -> bool:
        return (
            self.phys_left <= x < self.phys_left + self.phys_width
            and self.phys_top <= y < self.phys_top + self.phys_height
        )

    @property
    def center(self) -> tuple[int, int]:
        return self.phys_left + self.phys_width // 2, self.phys_top + self.phys_height // 2

    def describe(self) -> str:
        tag = "primary" if self.is_primary else self.position_hint
        return f"Monitor {self.index} ({tag}): {self.phys_width}x{self.phys_height} at ({self.phys_left}, {self.phys_top})"


def list_monitors() -> list[MonitorInfo]:
    """Enumerate all connected OS displays (1-based; index 1 is always primary when known)."""
    try:
        import mss  # type: ignore[import-not-found]

        sct_cls = getattr(mss, "MSS", mss.mss)
        with sct_cls() as sct:
            raw_mons = sct.monitors[1:] if len(sct.monitors) > 1 else sct.monitors[:1]
            if not raw_mons:
                return [MonitorInfo(1, 0, 0, 1920, 1080, is_primary=True, position_hint="primary")]

            # Determine primary reference (explicit is_primary, or monitor containing (0, 0), or first)
            prim_raw = next(
                (m for m in raw_mons if m.get("is_primary")),
                next((m for m in raw_mons if int(m.get("left", 0)) == 0 and int(m.get("top", 0)) == 0), raw_mons[0]),
            )
            p_cx = int(prim_raw.get("left", 0)) + int(prim_raw.get("width", 1920)) / 2.0
            p_cy = int(prim_raw.get("top", 0)) + int(prim_raw.get("height", 1080)) / 2.0

            # Put primary first so Monitor 1 is always the user's primary display
            ordered = [prim_raw] + [m for m in raw_mons if m is not prim_raw]
            mac_scale = _macos_backing_scale() if sys.platform == "darwin" else 1.0
            out: list[MonitorInfo] = []
            for idx, m in enumerate(ordered, start=1):
                left = int(m.get("left", 0))
                top = int(m.get("top", 0))
                width = max(1, int(m.get("width", 1920)))
                height = max(1, int(m.get("height", 1080)))
                is_prim = idx == 1
                if is_prim:
                    hint = "primary"
                else:
                    cx = left + width / 2.0
                    cy = top + height / 2.0
                    dx = cx - p_cx
                    dy = cy - p_cy
                    if abs(dx) >= abs(dy):
                        hint = "right" if dx > 0 else "left"
                    else:
                        hint = "below" if dy > 0 else "above"
                out.append(
                    MonitorInfo(
                        idx,
                        left,
                        top,
                        width,
                        height,
                        is_primary=is_prim,
                        position_hint=hint,
                        scale_factor=mac_scale,
                    )
                )
            return out
    except Exception:
        return [MonitorInfo(1, 0, 0, 1920, 1080, is_primary=True, position_hint="primary")]


def monitor_for_point(x: int, y: int, monitors: list[MonitorInfo] | None = None) -> MonitorInfo:
    mons = monitors if monitors is not None else list_monitors()
    for m in mons:
        if m.contains(x, y):
            return m
    return mons[0]


def display_glide_segments(
    start: tuple[int, int], target: tuple[int, int], monitors: list[MonitorInfo],
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Clip a physical cursor path to each display it crosses, in travel order."""
    if len(monitors) < 2 or monitor_for_point(*start, monitors) == monitor_for_point(*target, monitors):
        return []
    dx, dy = target[0] - start[0], target[1] - start[1]
    intervals = []
    for mon in monitors:
        enter, leave = 0.0, 1.0
        for coord, delta, lower, size in zip(start, (dx, dy), (mon.phys_left, mon.phys_top),
                                               (mon.phys_width, mon.phys_height)):
            upper = lower + size - 1
            if delta == 0:
                if not lower <= coord <= upper:
                    leave = -1.0
                    break
                continue
            a, b = sorted(((lower - coord) / delta, (upper - coord) / delta))
            enter, leave = max(enter, a), min(leave, b)
        if enter <= leave:
            intervals.append((enter, leave))

    def point(t: float) -> tuple[int, int]:
        return round(start[0] + dx * t), round(start[1] + dy * t)

    segments = [(point(enter), point(leave)) for enter, leave in sorted(intervals)]
    return segments if segments and segments[-1][1] == target else []


def _grab_pil_sync(monitor: MonitorInfo | None = None) -> Image.Image | None:
    # Fast native cross-platform capture via `mss` (~12ms on Windows, Linux X11, macOS, zero external binaries)
    try:
        import mss  # type: ignore[import-not-found]

        sct_cls = getattr(mss, "MSS", mss.mss)
        with sct_cls() as sct:
            if monitor is not None:
                region = {
                    "left": monitor.left,
                    "top": monitor.top,
                    "width": monitor.width,
                    "height": monitor.height,
                }
                raw = sct.grab(region)
            else:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(mon)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        pass

    if os.name == "nt" or os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        try:
            from PIL import ImageGrab

            if monitor is not None:
                bbox = (monitor.left, monitor.top, monitor.left + monitor.width, monitor.top + monitor.height)
                return ImageGrab.grab(bbox=bbox, all_screens=True)
            return ImageGrab.grab()
        except Exception:
            return None

    # Linux Wayland / fallback CLI tools
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        path = tmp.name
    try:
        for cmd in (
            (["grim", path] if shutil.which("grim") and os.environ.get("WAYLAND_DISPLAY") else None),
            (["scrot", "-o", path] if shutil.which("scrot") and os.environ.get("DISPLAY") else None),
            (["gnome-screenshot", "-f", path] if shutil.which("gnome-screenshot") and os.environ.get("DISPLAY") else None),
            (["import", "-window", "root", path] if shutil.which("import") and os.environ.get("DISPLAY") else None),
        ):
            if cmd is None:
                continue
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
            if r.returncode == 0 and os.path.getsize(path) > 0:
                with open(path, "rb") as fh:
                    return Image.open(io.BytesIO(fh.read())).convert("RGB")
        return None
    except Exception:
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def capture_frame_now(
    max_edge: int = 1920,
    monitor: MonitorInfo | None = None,
    *,
    quality: int = 72,
    coord_grid: bool = True,
    retain_watch_thumb: bool = False,
) -> Frame | None:
    """Synchronous one-shot screen capture of a monitor (1920px default for crisp VLM loops,
    2560px when high-res precision escalation is requested)."""
    img = _grab_pil_sync(monitor)
    if img is None:
        return None
    jpeg, w, h = encode_jpeg(img, max_edge, quality, coord_grid=coord_grid)
    return Frame(jpeg=jpeg, width=w, height=h, watch_thumb=frame_watch_thumb(img) if retain_watch_thumb else None)


def grab_screen_thumb(monitor: MonitorInfo | None = None) -> Image.Image | None:
    """Fast 96x60 luma thumbnail grab (~8ms) for short-cap early-exit change detection."""
    img = _grab_pil_sync(monitor)
    if img is None:
        return None
    return frame_luma_thumb(img)


_DEFAULT_GRAB_PIL_SYNC = _grab_pil_sync


def _grab_monitors_batch(
    monitors: list[MonitorInfo],
    sct: Any = None,
) -> dict[int, Image.Image]:
    """Grab all requested monitors in one fast pass, reusing a persistent `mss` handle
    when `_grab_pil_sync` has not been monkeypatched."""
    out: dict[int, Image.Image] = {}
    if sct is not None and _grab_pil_sync is _DEFAULT_GRAB_PIL_SYNC:
        for mon in monitors:
            try:
                raw = sct.grab({
                    "left": mon.left,
                    "top": mon.top,
                    "width": mon.width,
                    "height": mon.height,
                })
                out[mon.index] = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            except Exception:
                pass
        if out:
            return out
    for mon in monitors:
        img = _grab_pil_sync(mon)
        if img is not None:
            out[mon.index] = img
    return out


def wait_for_monitors_change_sync(
    active_mon: MonitorInfo | None,
    monitors: list[MonitorInfo] | None = None,
    *,
    baseline_thumbs: dict[int, Image.Image] | None = None,
    observed_thumb: Image.Image | None = None,
    bar_bounds: tuple[int, int, int, int] | None = None,
    max_edge: int = 1920,
    quality: int = 72,
    min_wait_s: float = 0.25,
    max_wait_s: float = 5.0,
    poll_s: float = 0.15,
    post_change_settle_s: float = 0.10,
    mean_diff_threshold: float = 0.55,
    changed_cells_threshold: int = 15,
    pixel_threshold: int = 22,
    stable_change_s: float = 0.0,
    stop_check: Any = None,
) -> tuple[Frame | None, bool, int | None]:
    """Poll display thumbnails using one capture handle.

    A stable watch keeps its own settling interval for each display and uses
    finer thumbnails to detect small changes on high-resolution monitors.
    Returns `(active_monitor_frame, woke_on_change, changed_monitor_index)`.
    """
    t0 = time.monotonic()
    max_wait_s = max(0.0, float(max_wait_s))

    detailed_watch = stable_change_s > 0 and baseline_thumbs is None
    if detailed_watch:
        changed_cells_threshold = max(18, changed_cells_threshold)

    def changed(before: Image.Image, after: Image.Image) -> bool:
        mean, cells = luma_thumb_change_metrics(before, after, pixel_threshold=pixel_threshold)
        return cells >= changed_cells_threshold or mean >= mean_diff_threshold

    def _sleep_interruptible(dur_s: float) -> bool:
        end = time.monotonic() + max(0.0, dur_s)
        while True:
            if stop_check is not None and stop_check():
                return True
            rem = end - time.monotonic()
            if rem <= 0:
                return False
            time.sleep(min(0.02, rem))

    watch_mons: list[MonitorInfo] = []
    if monitors:
        watch_mons = list(monitors)
    elif active_mon is not None:
        watch_mons = [active_mon]
    active_idx = active_mon.index if active_mon is not None else (watch_mons[0].index if watch_mons else 1)
    monitors_by_index = {mon.index: mon for mon in watch_mons}

    def without_bar(thumb: Image.Image, idx: int) -> Image.Image:
        monitor = monitors_by_index.get(idx)
        if not detailed_watch or bar_bounds is None or monitor is None:
            return thumb
        x1, y1, x2, y2 = bar_bounds
        scale_x = thumb.width / monitor.phys_width
        scale_y = thumb.height / monitor.phys_height
        left = max(0, math.floor((x1 - monitor.phys_left) * scale_x))
        top = max(0, math.floor((y1 - monitor.phys_top) * scale_y))
        right = min(thumb.width, math.ceil((x2 - monitor.phys_left) * scale_x))
        bottom = min(thumb.height, math.ceil((y2 - monitor.phys_top) * scale_y))
        if left >= right or top >= bottom:
            return thumb
        masked = thumb.copy()
        masked.paste(0, (max(0, left - 1), max(0, top - 1),
                         min(thumb.width, right + 1), min(thumb.height, bottom + 1)))
        return masked

    def thumb_for(image: Image.Image, idx: int) -> Image.Image:
        if detailed_watch:
            return without_bar(frame_watch_thumb(image), idx)
        return frame_luma_thumb(image)

    sct = None
    if _grab_pil_sync is _DEFAULT_GRAB_PIL_SYNC:
        try:
            import mss  # type: ignore[import-not-found]

            sct_cls = getattr(mss, "MSS", mss.mss)
            sct = sct_cls()
        except Exception:
            sct = None

    try:
        baselines: dict[int, Image.Image] = dict(baseline_thumbs) if baseline_thumbs is not None else {}
        if baseline_thumbs is None:
            if detailed_watch and observed_thumb is not None:
                baselines[active_idx] = without_bar(observed_thumb, active_idx)
            if watch_mons:
                init_imgs = _grab_monitors_batch([mon for mon in watch_mons if mon.index not in baselines], sct)
                for idx, im in init_imgs.items():
                    baselines[idx] = thumb_for(im, idx)
            elif active_idx not in baselines:
                im = _grab_pil_sync(active_mon)
                if im is not None:
                    baselines[active_idx] = thumb_for(im, active_idx)

        # Headless / no-capture fallback: never exit at 0ms when no baseline screen is available
        if not baselines:
            if _sleep_interruptible(max_wait_s):
                return None, False, None
            if stable_change_s > 0:
                return None, False, None
            img = _grab_pil_sync(active_mon)
            if img is None:
                return None, False, None
            jpeg, w, h = encode_jpeg(img, max_edge, quality)
            return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0), False, None

        side_ambient: set[int] = set()
        side_mid_thumbs: dict[int, Image.Image] = {}
        side_mid_changed: set[int] = set()

        if min_wait_s > 0:
            eff_min = min(min_wait_s, max_wait_s)
            if stable_change_s <= 0 and len(watch_mons) > 1 and eff_min >= 0.16:
                # Sample side monitors halfway through `min_wait_s` so continuous video playback
                # on a non-active display (moving on both half-intervals) doesn't false-wake.
                half = eff_min * 0.5
                if _sleep_interruptible(half):
                    return None, False, None
                side_only = [m for m in watch_mons if m.index != active_idx]
                mid_imgs = _grab_monitors_batch(side_only, sct)
                for idx, im in mid_imgs.items():
                    th = thumb_for(im, idx)
                    side_mid_thumbs[idx] = th
                    base_th = baselines.get(idx)
                    if base_th is not None and changed(base_th, th):
                        side_mid_changed.add(idx)
                if _sleep_interruptible(max(0.0, eff_min - half)):
                    return None, False, None
            else:
                if _sleep_interruptible(eff_min):
                    return None, False, None

        last_active_img: Image.Image | None = None
        woke_on_change = False
        changed_mon_idx: int | None = None
        first_poll = True
        candidates: dict[int, tuple[Image.Image, float]] = {}
        first_changed_at: dict[int, float] = {}
        max_settle_s = max(1.0, stable_change_s * 6.0) if stable_change_s > 0 else 0.0
        monitor_order = [active_idx, *(idx for idx in baselines if idx != active_idx)]

        while True:
            if stop_check is not None and stop_check():
                return None, False, None

            if watch_mons:
                imgs = _grab_monitors_batch(watch_mons, sct)
            else:
                im0 = _grab_pil_sync(active_mon)
                imgs = {active_idx: im0} if im0 is not None else {}

            if active_idx in imgs:
                last_active_img = imgs[active_idx]
            elif imgs and last_active_img is None:
                last_active_img = next(iter(imgs.values()))

            for idx in monitor_order:
                image, baseline = imgs.get(idx), baselines.get(idx)
                if image is None or baseline is None or idx in side_ambient:
                    candidates.pop(idx, None)
                    first_changed_at.pop(idx, None)
                    continue
                thumb = thumb_for(image, idx)
                if first_poll and idx in side_mid_changed and changed(side_mid_thumbs[idx], thumb):
                    side_ambient.add(idx)
                    continue
                if not changed(baseline, thumb):
                    candidates.pop(idx, None)
                    first_changed_at.pop(idx, None)
                    continue
                if stable_change_s > 0:
                    now = time.monotonic()
                    first_ts = first_changed_at.setdefault(idx, now)
                    candidate = candidates.get(idx)
                    # Cap continuous-animation settling (e.g. live clock, video, playback bar, spinner)
                    # so `wait_change` never resets forever until the 30s timeout!
                    if now >= first_ts + max_settle_s:
                        woke_on_change = True
                        changed_mon_idx = idx
                        break
                    if candidate is None or changed(candidate[0], thumb):
                        candidates[idx] = thumb, now
                        continue
                    if now < candidate[1] + stable_change_s:
                        continue
                woke_on_change = True
                changed_mon_idx = idx
                break

            first_poll = False
            if woke_on_change:
                if stable_change_s <= 0 and post_change_settle_s > 0:
                    if _sleep_interruptible(post_change_settle_s):
                        return None, False, None
                    settled = _grab_monitors_batch([active_mon], sct) if active_mon is not None else {}
                    if active_idx in settled:
                        last_active_img = settled[active_idx]
                    else:
                        im_s = _grab_pil_sync(active_mon)
                        if im_s is not None:
                            last_active_img = im_s
                break

            now = time.monotonic()
            remaining = max_wait_s - (now - t0)
            if remaining <= 0:
                break
            pause = min(poll_s, remaining)
            if candidates:
                # Confirm at the settling deadline (or continuous-change cap) instead of adding another poll.
                confirm_at = min(
                    min(since + stable_change_s, first_changed_at.get(idx, since) + max_settle_s)
                    for idx, (_, since) in candidates.items()
                )
                pause = min(pause, max(0.0, confirm_at - now))
            if _sleep_interruptible(pause):
                return None, False, None

        if last_active_img is None or (stable_change_s > 0 and not woke_on_change):
            return None, woke_on_change, changed_mon_idx
        jpeg, w, h = encode_jpeg(last_active_img, max_edge, quality)
        watch_thumb = frame_watch_thumb(last_active_img) if stable_change_s > 0 else None
        return Frame(jpeg=jpeg, width=w, height=h, watch_thumb=watch_thumb), woke_on_change, changed_mon_idx
    finally:
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass


def wait_for_screen_change_sync(
    baseline_thumb: Image.Image | None,
    monitor: MonitorInfo | None,
    *,
    max_edge: int = 1920,
    quality: int = 72,
    min_wait_s: float = 0.08,
    max_wait_s: float = 0.30,
    poll_s: float = 0.05,
    diff_threshold: float = 1.1,
    stop_check: Any = None,
) -> Frame | None:
    """Short-cap early-exit settle: exits immediately once screen pixels change after an action
    (typically ~80-130ms) and NEVER waits longer than `max_wait_s` (300ms), returning the
    already-captured Frame so no second screenshot grab is wasted."""
    t0 = time.monotonic()
    if min_wait_s > 0:
        end_min = t0 + min_wait_s
        while time.monotonic() < end_min:
            if stop_check is not None and stop_check():
                return None
            time.sleep(min(0.02, max(0.0, end_min - time.monotonic())))

    last_img: Image.Image | None = None
    while True:
        if stop_check is not None and stop_check():
            return None
        img = _grab_pil_sync(monitor)
        if img is not None:
            last_img = img
            if baseline_thumb is None or luma_thumb_diff(baseline_thumb, frame_luma_thumb(img)) >= diff_threshold:
                break
        if time.monotonic() - t0 >= max_wait_s:
            break
        remaining = max_wait_s - (time.monotonic() - t0)
        time.sleep(min(poll_s, max(0.01, remaining)))

    if last_img is None:
        return None
    jpeg, w, h = encode_jpeg(last_img, max_edge, quality)
    return Frame(jpeg=jpeg, width=w, height=h, watch_thumb=frame_watch_thumb(last_img))


def wait_for_screen_change_or_timeout_sync(
    baseline_thumb: Image.Image | None,
    monitor: MonitorInfo | None,
    *,
    monitors: list[MonitorInfo] | None = None,
    max_edge: int = 1920,
    quality: int = 72,
    min_wait_s: float = 0.25,
    max_wait_s: float = 5.0,
    poll_s: float = 0.15,
    post_change_settle_s: float = 0.10,
    mean_diff_threshold: float = 0.55,
    changed_cells_threshold: int = 15,
    pixel_threshold: int = 22,
    stop_check: Any = None,
) -> tuple[Frame | None, bool]:
    """Backwards-compatible wrapper around `wait_for_monitors_change_sync`."""
    if baseline_thumb is None and not monitors:
        frame, woke, _ = wait_for_monitors_change_sync(
            monitor,
            monitors=[],
            baseline_thumbs={},
            max_edge=max_edge,
            quality=quality,
            min_wait_s=min_wait_s,
            max_wait_s=max_wait_s,
            poll_s=poll_s,
            post_change_settle_s=post_change_settle_s,
            mean_diff_threshold=mean_diff_threshold,
            changed_cells_threshold=changed_cells_threshold,
            pixel_threshold=pixel_threshold,
            stop_check=stop_check,
        )
        return frame, woke
    active_idx = monitor.index if monitor is not None else 1
    b_map = {active_idx: baseline_thumb} if baseline_thumb is not None else None
    frame, woke, _ = wait_for_monitors_change_sync(
        monitor,
        monitors=monitors,
        baseline_thumbs=b_map,
        max_edge=max_edge,
        quality=quality,
        min_wait_s=min_wait_s,
        max_wait_s=max_wait_s,
        poll_s=poll_s,
        post_change_settle_s=post_change_settle_s,
        mean_diff_threshold=mean_diff_threshold,
        changed_cells_threshold=changed_cells_threshold,
        pixel_threshold=pixel_threshold,
        stop_check=stop_check,
    )
    return frame, woke


class BackgroundCapturer:
    """Continuously maintains a change-gated hot frame ring buffer (~2 Hz max)."""

    def __init__(self, ring: FrameRingBuffer, *, fps: float = 2.0, max_edge: int = 1280) -> None:
        self.ring = ring
        self.interval = 1.0 / max(0.5, fps)
        self.max_edge = max_edge
        self.gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
        self._task: asyncio.Task[None] | None = None
        self._seq = 0
        self._stopped = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopped = False
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stopped = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        while not self._stopped:
            try:
                img = await asyncio.to_thread(_grab_pil_sync)
                if img is not None:
                    now = time.monotonic()
                    keep, _changed, _score = self.gate.check(img, now)
                    if keep:
                        jpeg, w, h = await asyncio.to_thread(encode_jpeg, img, self.max_edge, 68)
                        self._seq += 1
                        self.ring.push(Frame(jpeg=jpeg, width=w, height=h, ts=now, seq=self._seq))
            except asyncio.CancelledError:
                return
            except Exception:
                pass
            await asyncio.sleep(self.interval)
