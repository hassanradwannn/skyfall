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
_CLICK_NUM_RE = re.compile(r"^(?:click|press|tap|select)\s+(?:number\s+|#)?(\d+)$", re.I)
_TYPE_RE = re.compile(r'^(?:type|write|enter)\s+"?(.+?)"?$', re.I)
_PRESS_RE = re.compile(r"^(?:press|hit)\s+([a-z0-9_+ -]+)$", re.I)
_OPEN_RE = re.compile(r"^(?:open|launch|start)\s+(?:the\s+)?(.+?)(?:\s+folder|\s+app)?\.?$", re.I)
_LABEL_RE = re.compile(r"^label\s+(.+)$", re.I)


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
                return InstantMatch([f"scroll {px} {py} {dx} {dy}"], "Scrolling again")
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
            return InstantMatch([f"scroll {px} {py} {dx} {dy}"], f"Scrolled {direction}")

        # Tabs, zoom, common navigation
        fixed_map: dict[str, tuple[list[str], str]] = {
            "next tab": ([f"press {primary}+tab"], "Switched to next tab"),
            "previous tab": ([f"press {primary}+shift+tab"], "Switched to previous tab"),
            "prev tab": ([f"press {primary}+shift+tab"], "Switched to previous tab"),
            "new tab": ([f"press {primary}+t"], "Opened new tab"),
            "zoom in": ([f"press {primary}+="], "Zoomed in"),
            "zoom out": ([f"press {primary}+-"], "Zoomed out"),
            "reset zoom": ([f"press {primary}+0"], "Reset zoom"),
            "go back": (["press alt+left" if platform != "macos" else "press cmd+["], "Went back"),
            "go forward": (["press alt+right" if platform != "macos" else "press cmd+]"], "Went forward"),
            "copy": ([f"press {primary}+c"], "Copied"),
            "paste": ([f"press {primary}+v"], "Pasted"),
            "undo": ([f"press {primary}+z"], "Undid last action"),
            "select all": ([f"press {primary}+a"], "Selected all"),
            "show numbers": (["numbers"], "Showing control numbers"),
            "hide numbers": (["clear"], "Cleared overlay"),
            "clear": (["clear"], "Cleared overlay"),
            "click": ([f"click {px} {py} left"], "Clicked"),
            "double click": ([f"double {px} {py}"], "Double clicked"),
            "right click": ([f"click {px} {py} right"], "Right clicked"),
        }
        if low in fixed_map:
            lines, summary = fixed_map[low]
            return InstantMatch(lines, summary)

        # Click numbered Set-of-Mark element: "click 3" / "press #3"
        if m := _CLICK_NUM_RE.match(low):
            idx = int(m.group(1))
            return InstantMatch([f"press #{idx}"], f"Clicked element #{idx}")

        # Direct press key combo: "press ctrl+t", "press enter"
        if m := _PRESS_RE.match(low):
            combo = m.group(1).strip().replace(" ", "+").replace("primary", primary)
            if len(combo) <= 32:
                return InstantMatch([f"press {combo}"], f"Pressed {combo}")

        # Direct type: 'type hello world'
        if m := _TYPE_RE.match(raw):
            text = m.group(1).strip().replace('"', '\\"')
            if text and len(text) <= 200:
                return InstantMatch([f'type "{text}"'], f"Typed {text[:32]}")

        # Label overlay test: "label Hello"
        if m := _LABEL_RE.match(raw):
            msg = m.group(1).strip().replace('"', '\\"')
            return InstantMatch([f'say "{msg}"'], msg)

        # Simple open app/folder/URL (single noun phrase, no complex multi-step intent)
        if m := _OPEN_RE.match(raw):
            target = m.group(1).strip()
            if target and len(target.split()) <= 3 and " and " not in target.lower():
                safe = target.replace('"', '\\"')
                return InstantMatch([f'open "{safe}"', f'say "Opening {safe}"'], f"Opening {target}")

        return None
