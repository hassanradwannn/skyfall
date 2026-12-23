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
    if os.name == "nt" or os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        try:
            from PIL import ImageGrab

            return ImageGrab.grab()
        except Exception:
            return None

    # Linux Wayland / X11 fallback tools
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        path = tmp.name
    try:
        for cmd in (
            (["grim", path] if shutil.which("grim") and os.environ.get("WAYLAND_DISPLAY") else None),
            (["scrot", "-o", path] if shutil.which("scrot") and os.environ.get("DISPLAY") else None),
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
                        jpeg, w, h = await asyncio.to_thread(encode_jpeg, img, self.max_edge, 72)
                        self._seq += 1
                        self.ring.push(Frame(jpeg=jpeg, width=w, height=h, ts=now, seq=self._seq))
            except asyncio.CancelledError:
                return
            except Exception:
                pass
            await asyncio.sleep(self.interval)
