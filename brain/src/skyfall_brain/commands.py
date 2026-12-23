"""Streaming line-by-line DSL command parser (adapted from Freefall's command grammar).

As the planner streams tokens, `StreamLineParser.feed(delta)` yields complete
parsed `Command` objects the instant each newline finishes so action #1 runs
while the model is still writing action #2.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any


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
            "double",
            "drag",
            "scroll",
            "type",
            "press",
            "press_el",
            "type_el",
            "focus_el",
            "open",
        }


_ELEMENT_RE = re.compile(r"^#(\d+)$")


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

    try:
        parts = shlex.split(line)
    except ValueError:
        # Handle unclosed quote gracefully for `say` or `done`
        if line.lower().startswith(("say ", "done ")):
            op, _, rest = line.partition(" ")
            return Command(op.lower(), {"text": rest.strip().strip('"')}, raw=line)
        return None

    if not parts:
        return None

    op = parts[0].lower()
    rest = parts[1:]

    if op == "move" and len(rest) >= 2:
        x, y = _parse_int(rest[0]), _parse_int(rest[1])
        if x is not None and y is not None:
            return Command("move", {"x": x, "y": y}, raw=line)

    elif op == "click" and len(rest) >= 2:
        x, y = _parse_int(rest[0]), _parse_int(rest[1])
        if x is not None and y is not None:
            button = rest[2].lower() if len(rest) >= 3 and rest[2].lower() in ("left", "right", "middle") else "left"
            count = 1
            for r in rest[2:]:
                if r.lower().startswith("x") and r[1:].isdigit():
                    count = max(1, min(3, int(r[1:])))
            return Command("click", {"x": x, "y": y, "button": button, "count": count}, raw=line)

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

    elif op == "scroll" and len(rest) >= 4:
        coords = [_parse_int(v) for v in rest[:4]]
        if all(c is not None for c in coords):
            return Command(
                "scroll",
                {"x": coords[0], "y": coords[1], "dx": coords[2], "dy": coords[3]},
                raw=line,
            )

    elif op == "press" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            return Command("press_el", {"index": int(m.group(1))}, raw=line)
        return Command("press", {"keys": rest[0]}, raw=line)

    elif op == "type" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            text = " ".join(rest[1:])
            return Command("type_el", {"index": int(m.group(1)), "text": text}, raw=line)
        return Command("type", {"text": " ".join(rest)}, raw=line)

    elif op == "focus" and len(rest) >= 1:
        if m := _ELEMENT_RE.match(rest[0]):
            return Command("focus_el", {"index": int(m.group(1))}, raw=line)

    elif op == "open" and len(rest) >= 1:
        return Command("open", {"target": " ".join(rest)}, raw=line)

    elif op == "wait" and len(rest) >= 1:
        ms = _parse_int(rest[0])
        if ms is not None:
            return Command("wait", {"ms": max(0, min(10_000, ms))}, raw=line)

    elif op in ("say", "done") and len(rest) >= 1:
        return Command(op, {"text": " ".join(rest)}, raw=line)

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
