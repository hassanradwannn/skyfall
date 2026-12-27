"""Read focus and ownership from the host or explicit driver window records."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from ..types import FocusedWindow, WindowIdentity
from . import windows_focus

_FOCUS_READ_TIMEOUT = 0.16


def window_identity(record: dict[str, Any]) -> WindowIdentity | None:
    window_id, pid = record.get("window_id"), record.get("pid")
    if isinstance(window_id, int) and isinstance(pid, int) and window_id > 0 and pid > 0:
        return WindowIdentity(window_id, pid)
    return None


def on_screen(record: dict[str, Any]) -> bool:
    return bool(record.get("is_on_screen", True) and record.get("on_current_space", True)
                and not record.get("minimized", False))


def center_of(record: dict[str, Any]) -> tuple[int, int] | None:
    bounds = record.get("bounds") or record
    width, height = int(bounds.get("width") or 0), int(bounds.get("height") or 0)
    if width > 0 and height > 0:
        return int(bounds.get("x") or 0) + width // 2, int(bounds.get("y") or 0) + height // 2
    return None


def recorded_focus(windows: list[dict[str, Any]]) -> FocusedWindow | None:
    focused = [w for w in windows if on_screen(w) and (w.get("is_focused") or w.get("focused") or w.get("is_active"))]
    if len(focused) != 1 or (identity := window_identity(focused[0])) is None:
        return None
    record = focused[0]
    owner_id = record.get("owner_window_id")
    owners = [owner for w in windows if (owner := window_identity(w)) is not None
              and owner.window_id == owner_id and w["pid"] == record.get("owner_pid", w["pid"])]
    return FocusedWindow(identity, owners[0] if len(owners) == 1 else None, center_of(record))


def is_x11() -> bool:
    return (sys.platform.startswith("linux") and bool(os.environ.get("DISPLAY"))
            and os.environ.get("XDG_SESSION_TYPE") != "wayland" and not os.environ.get("WAYLAND_DISPLAY"))


def _focused_window(known: dict[int, int], scale: float) -> FocusedWindow | None:
    if os.name == "nt":
        identity = windows_focus.foreground_window()
        if identity is not None and windows_focus.is_visible(identity.window_id):
            return FocusedWindow(identity, windows_focus.owner_window(identity.window_id),
                                 windows_focus.window_center(identity.window_id))
    elif is_x11():
        from . import x11_focus

        return x11_focus.focused_window(known)
    elif sys.platform == "darwin":
        from . import macos_focus

        return macos_focus.focused_window(scale)
    return None


def _is_visible(identity: WindowIdentity) -> bool | None:
    if os.name == "nt":
        return windows_focus.is_visible(identity.window_id)
    if is_x11():
        from . import x11_focus

        return x11_focus.is_visible(identity)
    if sys.platform == "darwin":
        from . import macos_focus

        return macos_focus.is_visible(identity)
    return None


async def _read(reader, *args):
    try:
        if os.name == "nt":
            return reader(*args)
        if is_x11() or sys.platform == "darwin":
            async with asyncio.timeout(_FOCUS_READ_TIMEOUT):
                return await asyncio.to_thread(reader, *args)
    except Exception:
        # Window servers and accessibility permissions can change while Skyfall is running.
        return None
    return None


async def focused_window(windows: list[dict[str, Any]], scale: float) -> FocusedWindow | None:
    known = {identity.window_id: identity.pid for w in windows if (identity := window_identity(w)) is not None}
    return await _read(_focused_window, known, scale)


async def is_visible(identity: WindowIdentity) -> bool | None:
    return await _read(_is_visible, identity)


async def owner_of(identity: WindowIdentity, windows: list[dict[str, Any]]) -> WindowIdentity | None:
    if os.name == "nt":
        return windows_focus.owner_window(identity.window_id)
    if is_x11():
        try:
            from . import x11_focus
        except ImportError:
            return None
        known = {item.window_id: item.pid for w in windows if (item := window_identity(w)) is not None}
        return await _read(x11_focus.owner_of, identity, known)
    return None
