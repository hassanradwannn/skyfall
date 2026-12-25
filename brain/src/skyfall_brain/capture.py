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
import tempfile
import time

from dataclasses import dataclass

from PIL import Image

from .capture_gate import ChangeGate, FrameRingBuffer, encode_jpeg
from .types import Frame


@dataclass(slots=True)
class MonitorInfo:
    index: int       # 1-based display index (1 = primary)
    left: int
    top: int
    width: int
    height: int
    is_primary: bool = False
    position_hint: str = "primary"

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2

    def describe(self) -> str:
        tag = "primary" if self.is_primary else self.position_hint
        return f"Monitor {self.index} ({tag}): {self.width}x{self.height} at ({self.left}, {self.top})"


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
                out.append(MonitorInfo(idx, left, top, width, height, is_primary=is_prim, position_hint=hint))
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


def capture_frame_now(max_edge: int = 1920, monitor: MonitorInfo | None = None) -> Frame | None:
    """Synchronous one-shot screen capture of a monitor (native 1:1 up to 1080p for pixel-accurate grounding)."""
    img = _grab_pil_sync(monitor)
    if img is None:
        return None
    jpeg, w, h = encode_jpeg(img, max_edge, 68)
    return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0)


class BackgroundCapturer:
    """Continuously maintains a change-gated hot frame ring buffer (~2 Hz max)."""

    def __init__(self, ring: FrameRingBuffer, *, fps: float = 2.0, max_edge: int = 1920) -> None:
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
