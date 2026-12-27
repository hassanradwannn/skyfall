"""Core domain types shared across the Skyfall brain, providers, and driver bridge."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from PIL.Image import Image


class ExecutionMode(str, Enum):
    BACKGROUND = "background"  # Default: cua-driver background (no focus steal, asks before foreground)
    DRIVE = "drive"            # Moves real OS cursor smoothly with instant human takeover
    GUIDE = "guide"            # Draws circles/arrows/bubbles only; never clicks or types
    DRY_RUN = "dry-run"        # Plans & animates companion cursor without posting input


class CursorState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    WAITING = "waiting"
    PAUSED = "paused"
    DONE = "done"
    ERROR = "error"


class ForegroundGrant(str, Enum):
    DENY = "deny"
    ONCE = "once"
    TASK = "task"
    SESSION = "session"


@dataclass(slots=True)
class Frame:
    """One captured desktop or window frame (JPEG bytes + dimensions + timestamp)."""

    jpeg: bytes
    width: int
    height: int
    ts: float = field(default_factory=time.monotonic)
    seq: int = 0
    display_id: str = "primary"
    scale_factor: float = 1.0
    target_pid: int | None = None
    target_window_id: int | None = None
    watch_thumb: Image | None = field(default=None, repr=False, compare=False)

    def data_url(self) -> str:
        return "data:image/jpeg;base64," + base64.b64encode(self.jpeg).decode("ascii")

    def b64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii")


@dataclass(slots=True)
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(slots=True)
class ElementInfo:
    """One accessibility element from cua-driver / UIA / AT-SPI / AX."""

    index: int
    token: str           # e.g. "s0000002a:11"
    role: str            # "button", "textfield", "link", ...
    label: str
    x: int               # screen center x
    y: int               # screen center y
    width: int
    height: int
    enabled: bool = True
    is_password: bool = False
    automation_id: str = ""
    edit_fingerprint: int | None = None


class WindowIdentity(NamedTuple):
    window_id: int
    pid: int


@dataclass(frozen=True, slots=True)
class FocusedWindow:
    identity: WindowIdentity
    owner: WindowIdentity | None = None
    center: tuple[int, int] | None = None
    sheet: bool | None = None  # None means the platform could not check for an attached sheet.


@dataclass(frozen=True, slots=True)
class FocusHandoff:
    kind: Literal["opened", "closed"]
    target: FocusedWindow | None


@dataclass(slots=True)
class ActionResult:
    ok: bool
    route: str = "accessibility"  # "accessibility" | "synthetic_events" | "foreground" | "guide" | "dry-run"
    effect: str = "confirmed"     # "confirmed" | "unverifiable" | "background_unavailable" | "denied" | "error"
    message: str = ""
    needs_foreground: bool = False
    target_x: int | None = None
    target_y: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    focus_handoff: FocusHandoff | None = None
