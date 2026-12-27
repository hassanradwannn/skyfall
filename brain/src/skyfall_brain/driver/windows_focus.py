"""Read native foreground and window ownership on Windows."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from functools import cache
from typing import NamedTuple


class WindowIdentity(NamedTuple):
    hwnd: int
    pid: int


@cache
def _user32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsWindowVisible.restype = wintypes.BOOL
    return user32


def _identity(hwnd: int | None) -> WindowIdentity | None:
    if hwnd:
        pid = wintypes.DWORD()
        if _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and pid.value:
            return WindowIdentity(hwnd, pid.value)
    return None


def foreground_window() -> WindowIdentity | None:
    if sys.platform == "win32":
        return _identity(_user32().GetForegroundWindow())
    return None


def owner_window(hwnd: int) -> WindowIdentity | None:
    if sys.platform == "win32":
        return _identity(_user32().GetWindow(hwnd, 4))  # GW_OWNER
    return None


def is_visible(hwnd: int) -> bool:
    return sys.platform == "win32" and bool(_user32().IsWindowVisible(hwnd))


@cache
def _dwm_window_attribute():
    attribute = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    attribute.restype = ctypes.c_long
    return attribute


def window_center(hwnd: int) -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    rect = wintypes.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS returns physical pixels at any display scale.
    if _dwm_window_attribute()(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
        if rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    return None
