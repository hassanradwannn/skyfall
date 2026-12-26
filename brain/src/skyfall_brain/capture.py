"""Background continuous screen capture worker feeding Skyfall's ChangeGate ring buffer.

Uses the fastest available cross-platform route so frames are ALWAYS hot in RAM
before the user finishes speaking:
- Primary: Binary JPEG frames pushed over loopback WS from the Rust Tauri host
- Fallback: Local OS capture (`PIL.ImageGrab` on Windows/macOS, `grim`/`scrot`/`gnome-screenshot` on Linux)
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time

from dataclasses import dataclass

from PIL import Image

from .capture_gate import (
    ChangeGate,
    FrameRingBuffer,
    encode_jpeg,
    frame_luma_thumb,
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
) -> Frame | None:
    """Synchronous one-shot screen capture of a monitor (1920px default for crisp VLM loops,
    2560px when high-res precision escalation is requested)."""
    img = _grab_pil_sync(monitor)
    if img is None:
        return None
    jpeg, w, h = encode_jpeg(img, max_edge, quality, coord_grid=coord_grid)
    return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0)


def grab_screen_thumb(monitor: MonitorInfo | None = None) -> Image.Image | None:
    """Fast 96x60 luma thumbnail grab (~8ms) for short-cap early-exit change detection."""
    img = _grab_pil_sync(monitor)
    if img is None:
        return None
    return frame_luma_thumb(img)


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
    return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0)


def wait_for_screen_change_or_timeout_sync(
    baseline_thumb: Image.Image | None,
    monitor: MonitorInfo | None,
    *,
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
    """Wake-on-change `wait <ms>`: polls a lightweight 96x60 luma thumbnail every `poll_s`
    and wakes immediately once a meaningful UI change appears (page load, modal, build output,
    game move), ignoring tiny blinking cursors or single ticking clock digits.

    Returns `(frame, woke_on_change)` so the caller can reuse the captured Frame directly with
    zero redundant screenshot grab. Interrupts within <=20ms if `stop_check()` returns True.
    """
    t0 = time.monotonic()
    max_wait_s = max(0.0, float(max_wait_s))

    def _sleep_interruptible(dur_s: float) -> bool:
        end = time.monotonic() + max(0.0, dur_s)
        while True:
            if stop_check is not None and stop_check():
                return True
            rem = end - time.monotonic()
            if rem <= 0:
                return False
            time.sleep(min(0.02, rem))

    # Headless / no-capture fallback: never exit at 0ms when no baseline screen is available
    if baseline_thumb is None:
        if _sleep_interruptible(max_wait_s):
            return None, False
        img = _grab_pil_sync(monitor)
        if img is None:
            return None, False
        jpeg, w, h = encode_jpeg(img, max_edge, quality)
        return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0), False

    if min_wait_s > 0 and _sleep_interruptible(min(min_wait_s, max_wait_s)):
        return None, False

    last_img: Image.Image | None = None
    woke_on_change = False
    while True:
        if stop_check is not None and stop_check():
            return None, False
        img = _grab_pil_sync(monitor)
        if img is not None:
            last_img = img
            mean_diff, changed_cells = luma_thumb_change_metrics(
                baseline_thumb,
                frame_luma_thumb(img),
                pixel_threshold=pixel_threshold,
            )
            if changed_cells >= changed_cells_threshold or mean_diff >= mean_diff_threshold:
                woke_on_change = True
                if post_change_settle_s > 0:
                    if _sleep_interruptible(post_change_settle_s):
                        return None, False
                    settled = _grab_pil_sync(monitor)
                    if settled is not None:
                        last_img = settled
                break
        remaining = max_wait_s - (time.monotonic() - t0)
        if remaining <= 0:
            break
        if _sleep_interruptible(min(poll_s, remaining)):
            return None, False

    if last_img is None:
        return None, woke_on_change
    jpeg, w, h = encode_jpeg(last_img, max_edge, quality)
    return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0), woke_on_change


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
