"""Passive, short-lived mouse-circle spatial reference detector for Skyfall Guide Mode.

Strictly passive pointer-position sampling (~25 Hz):
  - Never captures screen pixels
  - Never injects mouse or keyboard input
  - Scoped to the active foreground window (clears automatically on window switch)
  - 12-second TTL matching Orion's spatial reference behavior

Works cross-platform on Windows (Win32), Linux X11 (libX11), and macOS (CoreGraphics).
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
import uuid
from collections import deque
from typing import Any

from .capture import MonitorInfo, list_monitors, monitor_for_point

CIRCLE_TTL_S = 12.0


def circle_from_points(points: list[tuple[int, int]]) -> list[int] | None:
    """Return a tight desktop rect `[x, y, width, height]` for one deliberate closed loop, or None."""
    if len(points) < 16:
        return None
    for start in range(max(0, len(points) - 100), len(points) - 15):
        path = points[start:]
        xs = [pt[0] for pt in path]
        ys = [pt[1] for pt in path]
        width = max(xs) - min(xs)
        height = max(ys) - min(ys)
        if min(width, height) < 48 or max(width, height) > 2400:
            continue
        close = math.dist(path[0], path[-1])
        if close > max(30.0, min(width, height) * 0.30):
            continue
        cx = (max(xs) + min(xs)) / 2.0
        cy = (max(ys) + min(ys)) / 2.0
        angles = [math.atan2(y - cy, x - cx) for x, y in path]
        changes = [
            (b - a + math.pi) % (2.0 * math.pi) - math.pi
            for a, b in zip(angles, angles[1:])
        ]
        sweep = sum(changes)
        total_turn = sum(abs(v) for v in changes)
        if abs(sweep) < 5.1 or abs(sweep) / max(1e-6, total_turn) < 0.78:
            continue
        distance = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        if distance < 1.35 * (width + height):
            continue
        return [int(min(xs)), int(min(ys)), int(width), int(height)]
    return None


def _sample_pointer_and_window() -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Return `((x, y), (pid, window_id))` passively without injecting input or capturing pixels."""
    try:
        if sys.platform == "win32":
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            hwnd = user32.GetForegroundWindow()
            pt = wintypes.POINT()
            if not hwnd or not user32.GetCursorPos(ctypes.byref(pt)):
                return None
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return (int(pt.x), int(pt.y)), (int(pid.value), int(hwnd))

        if sys.platform.startswith("linux"):
            x11 = ctypes.CDLL("libX11.so.6")
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XQueryPointer.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint),
            ]
            x11.XQueryPointer.restype = ctypes.c_int
            x11.XGetInputFocus.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int),
            ]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return None
            try:
                root = x11.XDefaultRootWindow(dpy)
                r_ret, c_ret = ctypes.c_ulong(), ctypes.c_ulong()
                rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                mask = ctypes.c_uint()
                if not x11.XQueryPointer(
                    dpy,
                    root,
                    ctypes.byref(r_ret),
                    ctypes.byref(c_ret),
                    ctypes.byref(rx),
                    ctypes.byref(ry),
                    ctypes.byref(wx),
                    ctypes.byref(wy),
                    ctypes.byref(mask),
                ):
                    return None
                focus_win = ctypes.c_ulong()
                revert = ctypes.c_int()
                x11.XGetInputFocus(dpy, ctypes.byref(focus_win), ctypes.byref(revert))
                return (int(rx.value), int(ry.value)), (0, int(focus_win.value))
            finally:
                x11.XCloseDisplay(dpy)

        if sys.platform == "darwin":
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            cg.CGEventCreate.argtypes = [ctypes.c_void_p]
            cg.CGEventCreate.restype = ctypes.c_void_p
            cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
            cg.CGEventGetLocation.restype = _CGPoint
            cg.CFRelease.argtypes = [ctypes.c_void_p]
            ev = cg.CGEventCreate(None)
            if not ev:
                return None
            try:
                pt = cg.CGEventGetLocation(ev)
                pos = (int(round(pt.x)), int(round(pt.y)))
            finally:
                cg.CFRelease(ev)
            # Active app PID via AppKit/NSWorkspace when available (lightweight fallback to 0)
            pid = 0
            try:
                from AppKit import NSWorkspace  # type: ignore[import-not-found]

                app = NSWorkspace.sharedWorkspace().frontmostApplication()
                if app is not None:
                    pid = int(app.processIdentifier())
            except Exception:
                pass
            return pos, (pid, pid)
    except Exception:
        pass
    return None


class PassiveCircleTracker:
    """Passively tracks deliberate user-drawn mouse circles scoped to the active window."""

    def __init__(self, *, ttl_s: float = CIRCLE_TTL_S, poll_s: float = 0.04) -> None:
        self.ttl_s = ttl_s
        self.poll_s = poll_s
        self._points: deque[tuple[float, tuple[int, int]]] = deque(maxlen=180)
        self._window: tuple[int, int] | None = None
        self._found: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="skyfall-guide-circle",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.25)
            self._thread = None

    def clear(self) -> None:
        with self._lock:
            self._points.clear()
            self._found = None

    def _switch_window_locked(self, window: tuple[int, int]) -> None:
        if window != self._window:
            self._points.clear()
            self._found = None
            self._window = window

    def feed_sample(
        self,
        position: tuple[int, int],
        window: tuple[int, int],
        *,
        mono_now: float | None = None,
        wall_now: float | None = None,
    ) -> dict[str, Any] | None:
        """Feed one `(x, y)` + `(pid, window_id)` sample (also used directly by unit tests)."""
        now_m = time.monotonic() if mono_now is None else mono_now
        now_w = time.time() if wall_now is None else wall_now
        with self._lock:
            self._switch_window_locked(window)
            while self._points and now_m - self._points[0][0] > 5.0:
                self._points.popleft()
            if self._points and math.dist(position, self._points[-1][1]) < 4.0:
                return None
            self._points.append((now_m, position))
            rect = circle_from_points([row[1] for row in self._points])
            if rect is not None:
                self._found = {
                    "id": uuid.uuid4().hex[:10],
                    "at": now_w,
                    "pid": int(window[0]),
                    "window_id": int(window[1]),
                    "bounds": rect,  # [x, y, width, height] in OS desktop pixels
                }
                self._points.clear()
                return dict(self._found)
        return None

    def recent(
        self,
        *,
        monitors: list[MonitorInfo] | None = None,
        current_window: tuple[int, int] | None = None,
        wall_now: float | None = None,
    ) -> dict[str, Any] | None:
        """Return the latest valid circle (with normalized 0..1000 monitor coords), or None if expired/stale."""
        now_w = time.time() if wall_now is None else wall_now
        with self._lock:
            val = dict(self._found) if self._found else None
            active_win = self._window
        if not val:
            return None
        age = now_w - float(val["at"])
        if age < 0 or age > self.ttl_s:
            return None
        win_check = current_window if current_window is not None else active_win
        if win_check is not None and (val["pid"], val["window_id"]) != win_check:
            return None

        bx, by, bw, bh = val["bounds"]
        mons = monitors if monitors is not None else list_monitors()
        mon = monitor_for_point(bx + bw // 2, by + bh // 2, mons)
        gx = max(0, min(1000, round((bx - mon.phys_left) * 1000 / max(1, mon.phys_width))))
        gy = max(0, min(1000, round((by - mon.phys_top) * 1000 / max(1, mon.phys_height))))
        gw = max(1, min(1000 - gx, round(bw * 1000 / max(1, mon.phys_width))))
        gh = max(1, min(1000 - gy, round(bh * 1000 / max(1, mon.phys_height))))
        return {
            "id": val["id"],
            "at": val["at"],
            "age_s": round(age, 2),
            "expires_in_s": round(max(0.0, self.ttl_s - age), 2),
            "pid": val["pid"],
            "window_id": val["window_id"],
            "monitor": mon.index,
            "bounds_px": [bx, by, bw, bh],
            "grid_1000": {"x": gx, "y": gy, "w": gw, "h": gh},
        }

    def _poll_loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            sample = _sample_pointer_and_window()
            if sample is None:
                continue
            pos, win = sample
            self.feed_sample(pos, win)
