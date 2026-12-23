"""Safety gate: blocks forbidden OS shortcuts, enforces Guide mode read-only
invariant, and flags irreversible actions (send, delete, pay, quit, credentials)
for inline confirmation pills."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .commands import Command
from .types import ElementInfo, ExecutionMode

# Actions whose label or intent suggests an irreversible side effect
_CONFIRM_LABEL_RE = re.compile(
    r"\b(send|submit|delete|remove|trash|erase|pay|buy|purchase|checkout|order|"
    r"transfer|confirm\s+payment|quit|exit|shutdown|restart|sign\s*out|logout)\b",
    re.I,
)

# Forbidden system-level shortcuts that disrupt the shell or lock the machine
_DENIED_HOTKEYS = {
    "win+l",
    "super+l",
    "cmd+ctrl+q",
    "ctrl+alt+del",
    "ctrl+alt+delete",
    "alt+f4",
    "cmd+q",
}


@dataclass(slots=True)
class SafetyVerdict:
    decision: str   # "allow" | "confirm" | "deny"
    reason: str = ""
    summary: str = ""
    require_physical_click: bool = False  # True for pay/delete (no voice "Allow")


def assess(
    cmd: Command,
    *,
    mode: ExecutionMode,
    element: ElementInfo | None = None,
) -> SafetyVerdict:
    # Guide mode hard invariant: never allow acting commands
    if mode == ExecutionMode.GUIDE and cmd.is_acting:
        return SafetyVerdict("deny", reason="Guide mode never clicks or types.")

    # Never type into or read password fields without explicit confirmation
    if element and element.is_password:
        return SafetyVerdict(
            "confirm",
            reason="Target is a password field.",
            summary="Enter text into a password field?",
            require_physical_click=True,
        )

    # Check hotkeys
    if cmd.op == "press":
        combo = cmd.args.get("keys", "").lower().replace(" ", "")
        if combo in ("alt+f4", "cmd+q"):
            return SafetyVerdict(
                "confirm",
                reason="Quitting an application asks first.",
                summary=f"Quit application ({combo})?",
            )
        if combo in _DENIED_HOTKEYS:
            return SafetyVerdict("deny", reason=f"System shortcut {combo} is blocked.")

    # Check element labels for irreversible actions
    if element and cmd.op in ("press_el", "click", "double"):
        if m := _CONFIRM_LABEL_RE.search(element.label):
            verb = m.group(1).lower()
            physical = any(
                k in verb
                for k in ("delete", "remove", "trash", "erase", "pay", "buy", "purchase", "checkout", "transfer")
            )
            return SafetyVerdict(
                "confirm",
                reason=f"Action '{element.label}' may be irreversible.",
                summary=f'Click "{element.label}"?',
                require_physical_click=physical,
            )

    return SafetyVerdict("allow")
