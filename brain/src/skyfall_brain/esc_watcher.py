"""Passive OS-wide double-tap Escape watcher (Windows, Linux X11, macOS).

Never grabs or swallows single Escape presses in other applications.
Simply polls the Escape key state passively every ~25ms and fires the callback
whenever two distinct Escape taps occur within `window_s` (default 0.55s),
returning Skyfall immediately to Idle from any window on the desktop.
"""

from __future__ import annotations

import asyncio
import ctypes
import sys
import time
from typing import Awaitable, Callable


class _EscapeKeyPoller:
    """Platform-specific non-intrusive Escape key state reader."""

    def __init__(self) -> None:
        self._mode = "none"
        self._user32 = None
        self._x11 = None
        self._display = None
        self._esc_keycode = 0
        self._cg = None
        self._init_backend()

    def _init_backend(self) -> None:
        if sys.platform == "win32":
            try:
                self._user32 = ctypes.windll.user32
                # Flush any stale historical LSB (0x0001) on Escape at startup
                self._user32.GetAsyncKeyState(0x1B)
                self._mode = "win32"
            except Exception:
                pass
        elif sys.platform.startswith("linux"):
            try:
                x11 = ctypes.CDLL("libX11.so.6")
                x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
                x11.XOpenDisplay.restype = ctypes.c_void_p
                x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
                x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                x11.XKeysymToKeycode.restype = ctypes.c_ubyte
                x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char * 32]
                dpy = x11.XOpenDisplay(None)
                if dpy:
                    kc = int(x11.XKeysymToKeycode(dpy, 0xFF1B))  # XK_Escape
                    if kc > 0:
                        self._x11 = x11
                        self._display = dpy
                        self._esc_keycode = kc
                        self._mode = "x11"
                    else:
                        x11.XCloseDisplay(dpy)
            except Exception:
                pass
        elif sys.platform == "darwin":
            try:
                cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
                cg.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
                cg.CGEventSourceKeyState.restype = ctypes.c_bool
                self._cg = cg
                self._mode = "macos"
            except Exception:
                pass

    @property
    def available(self) -> bool:
        return self._mode != "none"

    def poll_escape(self) -> tuple[bool, bool]:
        """Return `(is_down_now, was_pressed_since_last_poll)`."""
        try:
            if self._mode == "win32" and self._user32 is not None:
                st = int(self._user32.GetAsyncKeyState(0x1B))
                return bool(st & 0x8000), bool(st & 0x0001)
            if self._mode == "x11" and self._x11 is not None and self._display:
                keys = (ctypes.c_char * 32)()
                self._x11.XQueryKeymap(self._display, keys)
                byte_val = keys[self._esc_keycode // 8][0]
                down = bool(byte_val & (1 << (self._esc_keycode % 8)))
                return down, False
            if self._mode == "macos" and self._cg is not None:
                # kCGEventSourceStateCombinedSessionState = 0, kVK_Escape = 53
                down = bool(self._cg.CGEventSourceKeyState(0, 53))
                return down, False
        except Exception:
            return False, False
        return False, False

    def is_escape_down(self) -> bool:
        down, _ = self.poll_escape()
        return down

    def close(self) -> None:
        if self._mode == "x11" and self._x11 is not None and self._display:
            try:
                self._x11.XCloseDisplay(self._display)
            except Exception:
                pass
            self._display = None
        self._mode = "none"


class DoubleEscapeWatcher:
    """Async background watcher triggering `on_double_escape()` on Esc × 2 anywhere."""

    def __init__(
        self,
        on_double_escape: Callable[[], Awaitable[None]],
        *,
        window_s: float = 0.70,
        poll_s: float = 0.020,
    ) -> None:
        self._cb = on_double_escape
        self._window_s = window_s
        self._poll_s = poll_s
        self._task: asyncio.Task[None] | None = None
        self._poller: _EscapeKeyPoller | None = None

    def start(self) -> bool:
        self._poller = _EscapeKeyPoller()
        if not self._poller.available:
            return False
        self._task = asyncio.create_task(self._run())
        return True

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._poller:
            self._poller.close()
            self._poller = None

    async def _run(self) -> None:
        assert self._poller is not None
        was_down = False
        last_press_at = 0.0
        while True:
            down, tapped_since_last = self._poller.poll_escape()
            pressed_edge = (down and not was_down) or (not was_down and not down and tapped_since_last)
            if pressed_edge:
                now = time.monotonic()
                if last_press_at > 0 and (now - last_press_at) <= self._window_s:
                    last_press_at = 0.0
                    try:
                        await self._cb()
                    except Exception:
                        pass
                else:
                    last_press_at = now
            was_down = down
            await asyncio.sleep(self._poll_s)
