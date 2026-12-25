"""Tier 0 Local Reflex: instant zero-LLM command matcher (<25 ms).

Matches common navigation, scrolling, tab, zoom, click, typing, Set-of-Mark,
and app-launch utterances directly into Skyfall DSL command lines without
waiting for any cloud or local model.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

_SCROLL_RE = re.compile(
    r"^(?:please\s+)?scroll\s+(up|down|left|right)(?:\s+(a\s+bit|a\s+little|more|far|\d+))?$",
    re.I,
)
_CLICK_NUM_RE = re.compile(r"^(?:click|press|tap|select)\s+(?:number\s+|#)(\d+)$", re.I)
_TYPE_RE = re.compile(r'^(?:type|write)\s+"(.+?)"$', re.I)
_PRESS_RE = re.compile(r"^(?:press|hit)\s+([a-z0-9_+ -]+)$", re.I)
_OPEN_URL_RE = re.compile(r"^(?:open|go\s+to)\s+(https?://\S+)$", re.I)
_LABEL_RE = re.compile(r"^label\s+(.+)$", re.I)

_VALID_KEYS = {
    "ctrl", "control", "alt", "option", "shift", "cmd", "command", "super", "meta", "primary",
    "enter", "return", "tab", "esc", "escape", "space", "backspace", "delete", "del",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    *(f"f{i}" for i in range(1, 13)),
}


@dataclass
class InstantMatch:
    lines: list[str]
    summary: str


class InstantMatcher:
    """Stateful local command matcher (supports 'again' / 'a little more' within 15s)."""

    def __init__(self) -> None:
        self._last_scroll: tuple[int, int, float] | None = None

    def match(
        self,
        utterance: str,
        *,
        platform: str = "windows",
        pointer_x: int | None = None,
        pointer_y: int | None = None,
    ) -> InstantMatch | None:
        raw = utterance.strip()
        if not raw:
            return None
        low = raw.lower().rstrip(".!?")
        primary = "cmd" if platform == "macos" else "ctrl"
        px = pointer_x if pointer_x is not None else -1
        py = pointer_y if pointer_y is not None else -1

        # Repeat last scroll ("again", "a little more")
        if low in ("again", "more", "a little more", "a bit more"):
            if self._last_scroll and (time.monotonic() - self._last_scroll[2]) <= 15.0:
                dx, dy, _ = self._last_scroll
                if "little" in low or "bit" in low:
                    dx, dy = int(dx * 0.5), int(dy * 0.5)
                self._last_scroll = (dx, dy, time.monotonic())
                if pointer_x is not None and pointer_y is not None:
                    return InstantMatch([f"scroll {pointer_x} {pointer_y} {dx} {dy}"], "Scrolling again")
                direction = ("down" if dy <= 0 else "up") if abs(dy) >= abs(dx) else ("left" if dx >= 0 else "right")
                mag = abs(dy) if abs(dy) >= abs(dx) else abs(dx)
                return InstantMatch([f"scroll {direction} {mag}"], "Scrolling again")
            return None

        # Scroll
        if m := _SCROLL_RE.match(low):
            direction, amt = m.group(1), (m.group(2) or "").strip()
            step = 360
            if amt.isdigit():
                step = max(40, min(2400, int(amt)))
            elif "bit" in amt or "little" in amt:
                step = 180
            elif "far" in amt or "more" in amt:
                step = 720
            dx, dy = {
                "down": (0, -step),
                "up": (0, step),
                "left": (step, 0),
                "right": (-step, 0),
            }[direction]
            self._last_scroll = (dx, dy, time.monotonic())
            if pointer_x is not None and pointer_y is not None:
                return InstantMatch([f"scroll {pointer_x} {pointer_y} {dx} {dy}"], f"Scrolled {direction}")
            return InstantMatch([f"scroll {direction} {step}"], f"Scrolled {direction}")

        # Tabs, zoom, common navigation
        fixed_map: dict[str, tuple[list[str], str]] = {
            "next tab": ([f"press {primary}+tab"], ""),
            "previous tab": ([f"press {primary}+shift+tab"], ""),
            "prev tab": ([f"press {primary}+shift+tab"], ""),
            "zoom in": (["zoom in"], ""),
            "zoom out": (["zoom out"], ""),
            "reset zoom": (["zoom reset"], ""),
            "zoom reset": (["zoom reset"], ""),
            "go back": (["press alt+left" if platform != "macos" else "press cmd+["], ""),
            "go forward": (["press alt+right" if platform != "macos" else "press cmd+]"], ""),
            "copy": ([f"press {primary}+c"], ""),
            "paste": ([f"press {primary}+v"], ""),
            "undo": ([f"press {primary}+z"], ""),
            "select all": ([f"press {primary}+a"], ""),
            "show numbers": (["numbers"], ""),
            "hide numbers": (["clear"], ""),
            "clear": (["clear"], ""),
        }
        if low in fixed_map:
            lines, summary = fixed_map[low]
            return InstantMatch(lines, summary)

        # Click numbered Set-of-Mark element: "click #3" / "press number 3"
        if m := _CLICK_NUM_RE.match(low):
            idx = int(m.group(1))
            return InstantMatch([f"press #{idx}"], "")

        # Direct press key combo ONLY when every token is a real keyboard key (never hijack "press the send button"!)
        if m := _PRESS_RE.match(low):
            raw_tokens = [t for t in re.split(r"[+\s]+", m.group(1).strip()) if t]
            if raw_tokens and all(t in _VALID_KEYS or (len(t) == 1 and t.isalnum()) for t in raw_tokens):
                combo = "+".join(primary if t == "primary" else t for t in raw_tokens)
                return InstantMatch([f"press {combo}"], "")

        # Direct quoted type: 'type "hello world"'
        if m := _TYPE_RE.match(raw):
            text = m.group(1).strip().replace('"', '\\"')
            if text and len(text) <= 200:
                return InstantMatch([f'type "{text}"'], "")

        # Label overlay test: "label Hello"
        if m := _LABEL_RE.match(raw):
            msg = m.group(1).strip().replace('"', '\\"')
            return InstantMatch([f'say "{msg}"'], msg)

        # Explicit URL only (never hijack UI targets like "open orion dm" or "open first server"!)
        if m := _OPEN_URL_RE.match(raw):
            url = m.group(1).strip()
            return InstantMatch([f'open "{url}"'], "")

        return None
