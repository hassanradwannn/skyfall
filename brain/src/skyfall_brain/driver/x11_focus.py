"""Read foreground and transient windows without touching AT-SPI settings."""

from __future__ import annotations

from threading import local

from Xlib import X, Xatom, display, error

from ..types import FocusedWindow, WindowIdentity

_connections = local()


def _display() -> display.Display:
    if not hasattr(_connections, "display"):
        _connections.display = display.Display()
    return _connections.display


def _property(connection, window, name: str, kind: int) -> int | None:
    atom = connection.intern_atom(name, only_if_exists=True)
    value = window.get_full_property(atom, kind) if atom else None
    if value is not None and len(value.value) == 1:
        return int(value.value[0]) or None
    return None


def _identity(connection, window, known: dict[int, int]) -> WindowIdentity | None:
    pid = _property(connection, window, "_NET_WM_PID", Xatom.CARDINAL) or known.get(window.id)
    return WindowIdentity(window.id, pid) if pid else None


def focused_window(known: dict[int, int]) -> FocusedWindow | None:
    try:
        connection = _display()
        root = connection.screen().root
        window_id = _property(connection, root, "_NET_ACTIVE_WINDOW", Xatom.WINDOW)
        if window_id is None:
            return None
        window = connection.create_resource_object("window", window_id)
        if window.get_attributes().map_state != X.IsViewable:
            return None
        identity = _identity(connection, window, known)
        if identity is None:
            return None
        parent = window.get_wm_transient_for()
        owner = _identity(connection, parent, known) if parent is not None and parent.id != root.id else None
        bounds = window.get_geometry()
        location = root.translate_coords(window, 0, 0)
        center = location.x + bounds.width // 2, location.y + bounds.height // 2
        return FocusedWindow(identity, owner, center)
    except (OSError, error.XError, error.DisplayError):
        return None


def is_visible(identity: WindowIdentity) -> bool | None:
    try:
        connection = _display()
        window = connection.create_resource_object("window", identity.window_id)
        return window.get_attributes().map_state == X.IsViewable
    except error.BadWindow:
        return False
    except (OSError, error.XError, error.DisplayError):
        return None


def owner_of(identity: WindowIdentity, known: dict[int, int]) -> WindowIdentity | None:
    try:
        connection = _display()
        window = connection.create_resource_object("window", identity.window_id)
        if _identity(connection, window, known) != identity:
            return None
        owner = window.get_wm_transient_for()
        return _identity(connection, owner, known) if owner is not None and owner.id != connection.screen().root.id else None
    except (OSError, error.XError, error.DisplayError):
        return None
