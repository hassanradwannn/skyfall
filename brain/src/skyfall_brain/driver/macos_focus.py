"""Read the focused AX window, attached sheets and Quartz geometry."""

from __future__ import annotations

from typing import Any

import ApplicationServices as AX
import Quartz
import objc
from AppKit import NSWorkspace

from ..types import FocusedWindow, WindowIdentity

_AX_READ_TIMEOUT = 0.03


def frontmost_pid() -> int | None:
    with objc.autorelease_pool():
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else None


def _attribute(element: Any, name: str) -> Any:
    error, value = AX.AXUIElementCopyAttributeValue(element, name, None)
    return value if error == AX.kAXErrorSuccess else None


def _geometry(element: Any) -> tuple[float, float, float, float] | None:
    position = _attribute(element, "AXPosition")
    size = _attribute(element, "AXSize")
    if position is None or size is None:
        return None
    position_ok, origin = AX.AXValueGetValue(position, AX.kAXValueCGPointType, None)
    size_ok, dimensions = AX.AXValueGetValue(size, AX.kAXValueCGSizeType, None)
    if not (position_ok and size_ok):
        return None
    x, y = origin
    width, height = dimensions
    return x, y, width, height


def _matching_window(element: Any, windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    AX.AXUIElementSetMessagingTimeout(element, _AX_READ_TIMEOUT)
    rectangle = _geometry(element)
    if rectangle is None:
        return None
    matches = [record for record in windows if all(
        abs(value - record["kCGWindowBounds"][key]) <= 2
        for key, value in zip(("X", "Y", "Width", "Height"), rectangle, strict=True)
    )]
    if len(matches) > 1:
        title = _attribute(element, "AXTitle")
        if title:
            matches = [record for record in matches if record.get("kCGWindowName") == title]
    return matches[0] if len(matches) == 1 else None


def _window_identity(record: dict[str, Any]) -> WindowIdentity:
    return WindowIdentity(int(record["kCGWindowNumber"]), int(record["kCGWindowOwnerPID"]))


def _focus(record: dict[str, Any], scale: float, *, owner=None, sheet=None) -> FocusedWindow:
    bounds = record["kCGWindowBounds"]
    center = (round((bounds["X"] + bounds["Width"] / 2) * scale),
              round((bounds["Y"] + bounds["Height"] / 2) * scale))
    return FocusedWindow(_window_identity(record), owner, center, sheet)


def focused_window(scale: float) -> FocusedWindow | None:
    with objc.autorelease_pool():
        pid = frontmost_pid()
        if pid is None:
            return None
        flags = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        window_info = Quartz.CGWindowListCopyWindowInfo(flags, Quartz.kCGNullWindowID) or []
        windows = [w for w in window_info if w.get("kCGWindowOwnerPID") == pid
                   and w.get("kCGWindowLayer") in (0, 8) and w.get("kCGWindowBounds")]
        if not AX.AXIsProcessTrusted():
            return _focus(windows[0], scale) if len(windows) == 1 else None
        app = AX.AXUIElementCreateApplication(pid)
        AX.AXUIElementSetMessagingTimeout(app, _AX_READ_TIMEOUT)
        window = _attribute(app, "AXFocusedWindow")
        if window is None:
            return None
        record = _matching_window(window, windows)
        role = _attribute(window, "AXRole")
        if role == "AXSheet":
            parent = _attribute(window, "AXParent")
            owner = _matching_window(parent, windows) if parent is not None else None
            if record is not None and owner is not None and _window_identity(record) != _window_identity(owner):
                return _focus(record, scale, owner=_window_identity(owner))
            return _focus(owner, scale, sheet=True) if owner is not None else None
        if record is None:
            return None
        sheet_error, sheets = AX.AXUIElementCopyAttributeValue(window, "AXSheets", None)
        sheet = (bool(sheets) if sheet_error == AX.kAXErrorSuccess else
                 False if sheet_error == AX.kAXErrorNoValue else None)
        if _attribute(window, "AXModal"):
            parent = _attribute(window, "AXParent") or _attribute(app, "AXMainWindow")
            owned_by = _matching_window(parent, windows) if parent is not None else None
            if owned_by is None and parent is not None:
                main_window = _attribute(app, "AXMainWindow")
                owned_by = _matching_window(main_window, windows) if main_window is not None else None
            if owned_by is not None and _window_identity(owned_by) != _window_identity(record):
                return _focus(record, scale, owner=_window_identity(owned_by), sheet=sheet)
        return _focus(record, scale, sheet=sheet)


def is_visible(identity: WindowIdentity) -> bool | None:
    with objc.autorelease_pool():
        windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, identity.window_id)
        if windows is None:
            return None
        return any(w.get("kCGWindowNumber") == identity.window_id and w.get("kCGWindowOwnerPID") == identity.pid
                   and w.get("kCGWindowIsOnscreen", False) for w in windows)
