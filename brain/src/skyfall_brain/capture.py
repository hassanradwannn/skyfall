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

from PIL import Image

from .capture_gate import ChangeGate, FrameRingBuffer, encode_jpeg
from .types import Frame


def _grab_pil_sync() -> Image.Image | None:
    # Fast native cross-platform capture via `mss` (~12ms on Windows, Linux X11, macOS, zero external binaries)
    try:
        import mss  # type: ignore[import-not-found]

        sct_cls = getattr(mss, "MSS", mss.mss)
        with sct_cls() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(mon)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        pass

    if os.name == "nt" or os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        try:
            from PIL import ImageGrab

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


def capture_frame_now(max_edge: int = 1920) -> Frame | None:
    """Synchronous one-shot screen capture (native 1:1 up to 1080p for pixel-accurate grounding)."""
    img = _grab_pil_sync()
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
