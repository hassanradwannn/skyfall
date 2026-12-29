"""Streaming line-by-line DSL command parser (adapted from Freefall's command grammar).

As the planner streams tokens, `StreamLineParser.feed(delta)` yields complete
parsed `Command` objects the instant each newline finishes so action #1 runs
while the model is still writing action #2.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any


DEFAULT_SCREEN_WATCH_MS = 30_000


@dataclass(slots=True)
class Command:
    op: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def is_acting(self) -> bool:
        """True if this command mutates OS input/app state (blocked in Guide mode)."""
        return self.op in {
            "click",
            "click_label",
            "double",
            "drag",
            "scroll",
            "zoom",
            "type",
            "press",
            "press_el",
            "type_el",
            "invalid_text",
            "focus_el",
            "open",
        }


_ELEMENT_RE = re.compile(r"^#(\d+)$")
_MODIFIER_ALIASES: dict[str, str] = {
    "shift": "shift",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "cmd": "cmd",
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "win",
}


def _parse_click_modifiers(token: str) -> list[str]:
    """Parse one modifier token like `shift`, `ctrl`, or `ctrl+shift` into normalized modifier names."""
    parts = [p.strip().lower() for p in token.split("+") if p.strip()]
    if not parts:
        return []
    mapped: list[str] = []
    for p in parts:
        norm = _MODIFIER_ALIASES.get(p)
        if not norm:
            return []
        if norm not in mapped:
            mapped.append(norm)
    return mapped
_TEXT_COMMAND = re.compile(r"^(type|draft|type_draft)(?=\s|$)\s*(.*)$", re.IGNORECASE)
_SAY_COMMAND = re.compile(r"^say(?=\s|$)\s*(.*)$", re.IGNORECASE)
_DRAFT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_LEGACY_DRIVE_PATH = re.compile(r'^"[a-z]:\\(?!\\)', re.IGNORECASE)
_LATEX_N_CMD = re.compile(
    r"^(?:neq|ne|neg|nabla|nu|notin|ni|nless|ngtr|nleq|ngeq|nmid|nparallel|natural|normalsize|notag|nonumber|newline|nobreak|nvdash|nvDash)(?![A-Za-z])"
)


def decode_say_text(raw_tail: str) -> str:
    """Decode a `say` payload while preserving LaTeX commands (`\\bar`, `\\frac`, `\\neq`, `\\nabla`)
    and turning `\\n` escapes into real line breaks for rich bubble formatting."""
    s = raw_tail.strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and not s.endswith('\\"'):
        s = s[1:-1]
    elif s.startswith('"'):
        s = s[1:]
        if s.endswith('"') and not s.endswith('\\"'):
            s = s[:-1]

    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == '"':
                out.append('"')
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt == "n" and not _LATEX_N_CMD.match(s[i + 1 :]):
                out.append("\n")
                i += 2
                continue
            # Keep all other backslash escapes verbatim (`\bar`, `\frac`, `\times`, `\neq`, `\(`, etc.)
            out.append(s[i : i + 2])
            i += 2
            continue
        out.append(s[i])
        i += 1
    return "".join(out).strip()


def _text_command(op: str, tail: str, raw: str) -> Command:
    args: dict[str, Any] = {}
    error = Command("invalid_text", {"message": "Use one JSON-quoted text value with \\n for line breaks."}, raw=op)
    if op == "draft":
        name, _, tail = tail.partition(" ")
        tail = tail.lstrip()
        if not _DRAFT_NAME.fullmatch(name):
            return error
        args["name"] = name
    elif match := re.match(r"^#(\d+)(?:\s+|$)", tail):
        args["index"] = int(match[1])
        tail = tail[match.end():]

    if op == "type_draft":
        if not _DRAFT_NAME.fullmatch(tail):
            return error
        return Command(op, {**args, "name": tail}, raw=raw)
    if not tail:
        return error

    if tail.startswith('"') and not _LEGACY_DRIVE_PATH.match(tail):
        try:
            value = json.loads(tail)
        except ValueError:
            return error
        if not isinstance(value, str):
            return error
    elif op == "type":
        try:
            parts = shlex.split(tail)
        except ValueError:
            return error
        if tail.startswith('"') and len(parts) != 1:
            return error
        value = " ".join(parts)
    else:
        return error
    if any(ord(char) < 32 and char not in "\r\n" for char in value):
        return Command("invalid_text", {"message": "Text contains a control character. Use a separate key command for navigation."}, raw=op)
    if op == "type" and "index" in args:
        op = "type_el"
    return Command(op, {**args, "text": value}, raw=raw)


def _parse_int(tok: str) -> int | None:
    try:
        return int(round(float(tok)))
    except ValueError:
        return None


def parse_line(raw_line: str) -> Command | None:
    """Parse one command line into a structured Command, or None for comments/blanks."""
    line = raw_line.strip()
    if not line or line.startswith("#") or line.startswith("```"):
        return None

    if text_match := _TEXT_COMMAND.fullmatch(line):
        return _text_command(text_match[1].lower(), text_match[2], line)

    if say_match := _SAY_COMMAND.fullmatch(line):
        decoded = decode_say_text(say_match[1])
        return Command("say", {"text": decoded}, raw=line) if decoded else None

    try:
        parts = shlex.split(line)
    except ValueError:
        # Handle unclosed quote gracefully for `done`
        if line.lower().startswith("done "):
            op, _, rest = line.partition(" ")
            return Command(op.lower(), {"text": rest.strip().strip('"')}, raw=line)
        return None

    if not parts:
        return None

    op = parts[0].lower()
    rest = parts[1:]

    # Ergonomic modifier-prefix click aliases: `shift+click X Y`, `ctrl+click X Y`, `cmd+click X Y`
    prefix_mods: list[str] = []
    if op.endswith("+click"):
        prefix_mods = _parse_click_modifiers(op[: -len("+click")])
        if prefix_mods:
            op = "click"

    if op == "move" and len(rest) >= 2:
        x, y = _parse_int(rest[0]), _parse_int(rest[1])
        if x is not None and y is not None:
            return Command("move", {"x": x, "y": y}, raw=line)

    elif op == "click" and len(rest) >= 2:
        x, y = _parse_int(rest[0]), _parse_int(rest[1])
        if x is not None and y is not None:
            button = "left"
            count = 1
            modifiers: list[str] = list(prefix_mods)
            for r in rest[2:]:
                rl = r.lower()
                if rl in ("left", "right", "middle"):
                    button = rl
                elif rl.startswith("x") and rl[1:].isdigit():
                    count = max(1, min(3, int(rl[1:])))
                else:
                    mods = _parse_click_modifiers(rl)
                    for m in mods:
                        if m not in modifiers:
                            modifiers.append(m)
            cargs: dict[str, Any] = {"x": x, "y": y, "button": button, "count": count}
            if modifiers:
                cargs["modifiers"] = modifiers
            return Command("click", cargs, raw=line)

    elif op == "click_label" and len(rest) == 1 and rest[0].strip():
        return Command("click_label", {"label": rest[0].strip()}, raw=line)

    elif op == "double" and len(rest) >= 2:
        x, y = _parse_int(rest[0]), _parse_int(rest[1])
        if x is not None and y is not None:
            return Command("double", {"x": x, "y": y}, raw=line)

    elif op == "drag" and len(rest) >= 4:
        coords = [_parse_int(v) for v in rest[:4]]
        if all(c is not None for c in coords):
            return Command(
                "drag",
                {"x1": coords[0], "y1": coords[1], "x2": coords[2], "y2": coords[3]},
                raw=line,
            )

    elif op == "scroll" and len(rest) >= 1:
        # Form 1: scroll X Y DX DY
        if len(rest) >= 4:
            coords = [_parse_int(v) for v in rest[:4]]
            if all(c is not None for c in coords):
                return Command(
                    "scroll",
                    {"x": coords[0], "y": coords[1], "dx": coords[2], "dy": coords[3]},
                    raw=line,
                )
        # Form 2: scroll X Y up|down|left|right [AMOUNT]
        if len(rest) >= 3 and rest[2].lower() in ("up", "down", "left", "right"):
            x, y = _parse_int(rest[0]), _parse_int(rest[1])
            if x is not None and y is not None:
                amt = _parse_int(rest[3]) if len(rest) >= 4 else None
                mag = max(120, min(2400, (amt * 120) if (amt and amt <= 20) else (amt or 360)))
                dx, dy = {
                    "down": (0, -mag),
                    "up": (0, mag),
                    "left": (mag, 0),
                    "right": (-mag, 0),
                }[rest[2].lower()]
                return Command("scroll", {"x": x, "y": y, "dx": dx, "dy": dy}, raw=line)
        # Form 3: scroll up|down|left|right [AMOUNT]
        if rest[0].lower() in ("up", "down", "left", "right"):
            amt = _parse_int(rest[1]) if len(rest) >= 2 else None
            mag = max(120, min(2400, (amt * 120) if (amt and amt <= 20) else (amt or 360)))
            dx, dy = {
                "down": (0, -mag),
                "up": (0, mag),
                "left": (mag, 0),
                "right": (-mag, 0),
            }[rest[0].lower()]
            return Command("scroll", {"x": None, "y": None, "dx": dx, "dy": dy}, raw=line)

    elif op in ("monitor", "screen", "display") and len(rest) >= 1:
        tok = rest[0].lower().lstrip("#")
        if tok in ("primary", "main"):
            return Command("monitor", {"index": 1}, raw=line)
        idx = _parse_int(tok)
        if idx is not None and idx >= 1:
            return Command("monitor", {"index": idx}, raw=line)
        if tok in ("left", "right", "above", "below"):
            return Command("monitor", {"hint": tok}, raw=line)

    elif op == "zoom" and len(rest) >= 1:
        direction = rest[0].lower()
        if direction in ("100", "100%", "normal", "default"):
            direction = "reset"
        if direction in ("in", "out", "reset"):
            zargs: dict[str, Any] = {"direction": direction, "steps": 1}
            nums = [_parse_int(tok) for tok in rest[1:4]]
            if len(rest) == 2 and nums[0] is not None:
                zargs["steps"] = max(1, min(10, nums[0]))
            elif len(rest) == 3 and nums[0] is not None and nums[1] is not None:
                zargs["x"] = nums[0]
                zargs["y"] = nums[1]
            elif len(rest) >= 4 and all(n is not None for n in nums):
                v1, v2, v3 = nums[0], nums[1], nums[2]
                assert v1 is not None and v2 is not None and v3 is not None
                if v1 <= 10 and (v2 > 10 or v3 > 10):
                    # Prompt order: `zoom in STEPS X Y`
                    zargs["steps"] = max(1, min(10, v1))
                    zargs["x"] = v2
                    zargs["y"] = v3
                elif v3 <= 10:
                    # Alternate order: `zoom in X Y STEPS`
                    zargs["x"] = v1
                    zargs["y"] = v2
                    zargs["steps"] = max(1, min(10, v3))
                else:
                    zargs["steps"] = max(1, min(10, v1))
                    zargs["x"] = v2
                    zargs["y"] = v3
            return Command("zoom", zargs, raw=line)

    elif op == "press" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            return Command("press_el", {"index": int(m.group(1))}, raw=line)
        return Command("press", {"keys": rest[0]}, raw=line)

    elif op == "focus" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            return Command("focus_el", {"index": int(m.group(1))}, raw=line)

    elif op == "open" and len(rest) >= 1:
        return Command("open", {"target": " ".join(rest)}, raw=line)

    elif op == "wait" and len(rest) >= 1:
        ms = _parse_int(rest[0])
        if ms is not None:
            return Command("wait", {"ms": max(0, min(10_000, ms))}, raw=line)

    elif op == "wait_change" and len(rest) <= 1:
        ms = _parse_int(rest[0]) if rest else DEFAULT_SCREEN_WATCH_MS
        if ms is not None and ms > 0:
            return Command("wait_change", {"ms": min(60_000, ms)}, raw=line)

    elif op == "say" and len(rest) >= 1:
        return Command("say", {"text": " ".join(rest)}, raw=line)

    elif op == "done":
        return Command("done", {"text": " ".join(rest)}, raw=line)

    elif op == "point" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            label = " ".join(rest[1:])
            return Command("point_el", {"index": int(m.group(1)), "label": label}, raw=line)
        if len(rest) >= 2:
            x, y = _parse_int(rest[0]), _parse_int(rest[1])
            if x is not None and y is not None:
                return Command("point", {"x": x, "y": y, "label": " ".join(rest[2:])}, raw=line)
        # Pointer grounding lane: `point "Click the Apply button"`
        return Command("point_query", {"query": " ".join(rest)}, raw=line)

    elif op == "circle" and len(rest) >= 3:
        vals = [_parse_int(v) for v in rest[:3]]
        if all(v is not None for v in vals):
            return Command("circle", {"x": vals[0], "y": vals[1], "r": max(8, vals[2])}, raw=line)

    elif op == "arrow" and len(rest) >= 4:
        vals = [_parse_int(v) for v in rest[:4]]
        if all(v is not None for v in vals):
            return Command(
                "arrow",
                {"x1": vals[0], "y1": vals[1], "x2": vals[2], "y2": vals[3]},
                raw=line,
            )

    elif op == "highlight" and len(rest) >= 4:
        vals = [_parse_int(v) for v in rest[:4]]
        if all(v is not None for v in vals):
            return Command(
                "highlight",
                {"x": vals[0], "y": vals[1], "w": vals[2], "h": vals[3]},
                raw=line,
            )

    elif op in ("box", "guide_box") and len(rest) >= 4:
        vals = [_parse_int(v) for v in rest[:4]]
        if all(v is not None for v in vals):
            tail = rest[4:]
            start_corner = "auto"
            if tail and tail[0].lower() in ("auto", "tl", "tr", "bl", "br"):
                start_corner = tail[0].lower()
                tail = tail[1:]
            return Command(
                "guide_box",
                {
                    "x": vals[0],
                    "y": vals[1],
                    "w": max(4, vals[2]),
                    "h": max(4, vals[3]),
                    "start_corner": start_corner,
                    "label": " ".join(tail).strip(),
                },
                raw=line,
            )

    elif op in ("drag_demo", "guide_drag") and len(rest) >= 8:
        vals = [_parse_int(v) for v in rest[:8]]
        if all(v is not None for v in vals):
            return Command(
                "guide_drag",
                {
                    "x1": vals[0],
                    "y1": vals[1],
                    "w1": max(4, vals[2]),
                    "h1": max(4, vals[3]),
                    "x2": vals[4],
                    "y2": vals[5],
                    "w2": max(4, vals[6]),
                    "h2": max(4, vals[7]),
                    "label": " ".join(rest[8:]).strip(),
                },
                raw=line,
            )

    elif op in ("seq", "guide_seq") and len(rest) >= 1:
        targets: list[dict[str, Any]] = []
        caption_parts: list[str] = []
        for tok in rest:
            if not caption_parts:
                if m := _ELEMENT_RE.match(tok):
                    targets.append({"element": f"#{int(m.group(1))}"})
                    continue
                if "," in tok:
                    coords = [_parse_int(c) for c in tok.split(",")]
                    if len(coords) == 2 and all(c is not None for c in coords):
                        targets.append({"x": coords[0], "y": coords[1]})
                        continue
                    if len(coords) == 4 and all(c is not None for c in coords):
                        targets.append({"x": coords[0], "y": coords[1], "w": max(4, coords[2]), "h": max(4, coords[3])})
                        continue
            caption_parts.append(tok)
        if targets:
            return Command(
                "guide_seq",
                {"targets": targets, "caption": " ".join(caption_parts).strip()},
                raw=line,
            )

    elif op in ("clear", "numbers"):
        return Command(op, {}, raw=line)

    return None


class StreamLineParser:
    """Incrementally turns streaming text deltas into parsed Command objects
    and live `say` text chunks for instant speech-bubble type-on."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, delta: str) -> list[Command]:
        self._buf += delta
        out: list[Command] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            cmd = parse_line(line)
            if cmd is not None:
                out.append(cmd)
        return out

    def flush(self) -> list[Command]:
        if not self._buf.strip():
            self._buf = ""
            return []
        cmd = parse_line(self._buf)
        self._buf = ""
        return [cmd] if cmd is not None else []
