"""Embedded cua-driver bridge (`trycua/cua`, MIT).

Speaks MCP JSON-RPC 2.0 over stdio to `cua-driver mcp` (optionally attached to
a host-owned `cua-driver serve --embedded --socket <path>` daemon).

Key invariant:
- Always defaults to `delivery_mode: "background"` so the user's physical mouse
  and foreground focus stay undisturbed.
- When `cua-driver` returns `background_unavailable`, returns
  `ActionResult(ok=False, needs_foreground=True)` so Skyfall's overlay asks the
  user for explicit foreground approval instead of silently stealing focus.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image

from ..capture_gate import encode_jpeg
from ..commands import Command
from ..types import ActionResult, ElementInfo, FocusedWindow, FocusHandoff, Frame, WindowIdentity
from . import desktop_focus, windows_apps, windows_focus

_POST_CLICK_FOCUS_ERROR = re.compile(
    r"exact target HWND (0x[0-9a-f]+) or a verified same-process post-action window "
    r"was not foreground after the click \(actual foreground HWND (0x[0-9a-f]+)\)",
    re.IGNORECASE,
)

_SHELL_APP_NAMES = {
    "gjs",
    "gnome-shell",
    "skyfall",
    "skyfall-desktop",
    "cua-driver",
    "cua-driver.exe",
    "cua-driver-uia.exe",
    "explorer",
    "program manager",
    "dock",
    "window server",
    "windowserver",
    "notification center",
    "control center",
    "window_sharing_indicator",
    "passive_popup",
}

_IGNORED_WINDOW_KINDS = {
    "window_sharing_indicator",
    "passive_popup",
}

_PERMISSION_ERROR_TOKENS = (
    "permissions_pending",
    "missing_accessibility",
    "missing_screen_recording",
    "accessibility_permission",
    "screen_recording_permission",
)


_CUA_MCP_FLAGS_CACHE: dict[str, list[str]] = {}


def _detect_cua_mcp_flags(exe: str) -> list[str]:
    """Detect CLI flags supported by `cua-driver mcp` across 0.73.x and 0.86.0+ on all OSes.

    - Includes `--legacy-mcp` when advertised (cua-driver 0.86.0+) so individual desktop tools work.
    - Omits `--no-overlay` on macOS unless explicitly listed in `mcp --help` (cua-driver 0.86.0
      on macOS treats `--no-overlay` as serve-only and rejects it on `mcp`).
    """
    cached = _CUA_MCP_FLAGS_CACHE.get(exe)
    if cached is not None:
        return list(cached)
    flags: list[str] = []
    help_txt = ""
    try:
        env = os.environ.copy()
        if sys.platform.startswith("linux"):
            env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 4.0,
            "check": False,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000
        res = subprocess.run([exe, "mcp", "--help"], **kwargs)
        help_txt = (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception:
        help_txt = ""

    if "--legacy-mcp" in help_txt:
        flags.append("--legacy-mcp")
    if "--no-overlay" in help_txt:
        flags.append("--no-overlay")
    elif sys.platform != "darwin":
        flags.append("--no-overlay")

    _CUA_MCP_FLAGS_CACHE[exe] = list(flags)
    return list(flags)


def _macos_display_metrics() -> tuple[int, int, float] | None:
    """Read physical pixel width, physical pixel height, and Retina scale factor via CoreGraphics."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
        cg.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsHigh.restype = ctypes.c_size_t

        class _CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        class _CGSize(ctypes.Structure):
            _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

        class _CGRect(ctypes.Structure):
            _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect

        did = cg.CGMainDisplayID()
        pw = int(cg.CGDisplayPixelsWide(did))
        ph = int(cg.CGDisplayPixelsHigh(did))
        lw = float(cg.CGDisplayBounds(did).size.width)
        scale = round(pw / lw, 2) if pw > 0 and lw > 0 else 1.0
        if pw > 0 and ph > 0:
            return pw, ph, max(1.0, scale)
    except Exception:
        pass
    return None


def _macos_frontmost_pid() -> int | None:
    """Return the PID of the currently active macOS application (for inactive-window click focus)."""
    if sys.platform != "darwin":
        return None
    try:
        from .macos_focus import frontmost_pid

        return frontmost_pid()
    except Exception:
        pass
    try:
        front = subprocess.run(
            ["lsappinfo", "front"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        ).stdout.strip()
        if front:
            info = subprocess.run(
                ["lsappinfo", "info", "-only", "pid", front],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            ).stdout
            for token in info.replace("=", " ").split():
                if token.isdigit():
                    return int(token)
    except Exception:
        pass
    return None


def _os_frontmost_pid() -> int | None:
    """Return the OS foreground window's PID (Windows/macOS) so we only call `bring_to_front`
    when switching away from another app (preserving open menus/dropdowns in the active app)."""
    if sys.platform == "darwin":
        return _macos_frontmost_pid()
    foreground = windows_focus.foreground_window()
    return foreground.pid if foreground is not None else None


def _is_permissions_error(code: str, msg: str, raw: dict[str, Any]) -> bool:
    hay = f"{code} {msg}".lower()
    if any(tok in hay for tok in _PERMISSION_ERROR_TOKENS):
        return True
    sc = raw.get("structuredContent") or {}
    if sc.get("permissions_pending") is True:
        return True
    refusal = sc.get("refusal") if isinstance(sc.get("refusal"), dict) else {}
    return str(refusal.get("code") or "").lower() in _PERMISSION_ERROR_TOKENS


def _primary_monitor_size() -> tuple[int, int] | None:
    try:
        import mss  # type: ignore[import-not-found]

        sct_cls = getattr(mss, "MSS", mss.mss)
        with sct_cls() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            w, h = int(mon.get("width") or 0), int(mon.get("height") or 0)
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return None


def _extract_error_info(raw: dict[str, Any]) -> tuple[str, str]:
    """Extract `(code, message)` across cua-driver 0.73.x flat errors and 0.86.0+ nested refusals."""
    sc = raw.get("structuredContent") or {}
    refusal = sc.get("refusal") if isinstance(sc.get("refusal"), dict) else {}
    code = str(sc.get("code") or refusal.get("code") or "")
    msg = str(
        sc.get("suggestion")
        or sc.get("message")
        or refusal.get("message")
        or refusal.get("detail")
        or sc.get("detail")
        or ""
    )
    if not msg:
        content = raw.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            msg = str(content[0].get("text") or "")
    return code, msg


def _reports_post_click_focus_error(raw: dict[str, Any], target: WindowIdentity, owner: WindowIdentity) -> bool:
    code, msg = _extract_error_info(raw)
    if code in ("", "tool_invocation_failed") and msg.startswith("foreground_unavailable: "):
        code = "foreground_unavailable"
    match = _POST_CLICK_FOCUS_ERROR.search(msg) if code == "foreground_unavailable" else None
    return match is not None and (int(match[1], 16), int(match[2], 16)) == (target.window_id, owner.window_id)


def _reports_opened_window(result: dict[str, Any], window: WindowIdentity) -> bool:
    windows = result.get("new_windows") or []
    return isinstance(windows, list) and any(
        isinstance(item, dict) and desktop_focus.window_identity(item) == window for item in windows
    )


def _cua_version_tuple(exe: str) -> tuple[int, ...]:
    try:
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 3.0, "check": False}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000
        out = subprocess.run([exe, "--version"], **kwargs).stdout or ""
        parts = [int(p) for p in out.strip().split()[-1].lstrip("v").split(".")[:3]]
        return tuple(parts)
    except Exception:
        return (0, 0, 0)


def find_cua_driver(explicit: str = "") -> str | None:
    """Locate `cua-driver`, preferring the newest installed/updated binary over an older bundled one."""
    if explicit:
        p = Path(os.path.expanduser(explicit))
        if p.is_file():
            return str(p)
        return None

    home = Path.home()
    candidates: list[Path] = []
    bin_name = "cua-driver.exe" if os.name == "nt" else "cua-driver"

    # System/canonical cua-driver locations (auto-updated by `cua-driver update --apply`)
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates.extend([
            local_app / "Programs" / "Cua" / "cua-driver" / "bin" / "cua-driver.exe",
            home / ".cua-driver" / "packages" / "current" / "cua-driver.exe",
            local_app / "cua-driver" / "cua-driver.exe",
            home / ".local" / "bin" / "cua-driver.exe",
        ])
    else:
        candidates.extend([
            Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver"),
            home / "Applications" / "CuaDriver.app" / "Contents" / "MacOS" / "cua-driver",
            home / ".local" / "bin" / "cua-driver",
            home / ".cua-driver" / "packages" / "current" / "cua-driver",
            Path("/opt/homebrew/bin/cua-driver"),
            Path("/usr/local/bin/cua-driver"),
        ])

    # Bundled installer binary (`<resources>/bin/cua-driver(.exe)` or SKYFALL_BUNDLED_CUA_DRIVER_BIN)
    for env_name in ("SKYFALL_CUA_DRIVER_BIN", "SKYFALL_BUNDLED_CUA_DRIVER_BIN"):
        if env_bin := os.environ.get(env_name, "").strip():
            candidates.append(Path(os.path.expanduser(env_bin)))
    if getattr(sys, "frozen", False):
        exe_parent = Path(sys.executable).resolve().parent
        candidates.extend([exe_parent.parent / "bin" / bin_name, exe_parent / bin_name])
    if which := shutil.which("cua-driver"):
        candidates.append(Path(which))

    existing: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        if c.is_file():
            resolved = str(c.resolve())
            key = resolved.lower() if os.name == "nt" else resolved
            if key not in seen:
                seen.add(key)
                existing.append(resolved)

    if not existing:
        return None
    if len(existing) == 1:
        return existing[0]
    # Pick the newest version so `cua-driver update --apply` immediately supersedes an older bundled copy
    return max(existing, key=_cua_version_tuple)


class CuaDriverBridge:
    """Async MCP client for `cua-driver` across Windows, Linux, and macOS."""

    def __init__(
        self,
        *,
        binary: str = "",
        socket_path: str = "",
        session_label: str = "skyfall",
        dry_fallback: bool = False,
    ) -> None:
        self.binary = find_cua_driver(binary)
        self.socket_path = socket_path
        self.session_label = session_label
        self.dry_fallback = dry_fallback
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self.connected = False
        self.permissions_pending = False
        self._tools: set[str] = set()
        self._tool_props: dict[str, set[str]] = {}
        self.elements: dict[int, ElementInfo] = {}
        self.windows: list[dict[str, Any]] = []
        self.bar_bounds: tuple[int, int, int, int] | None = None
        self.screen_width: int = 1920
        self.screen_height: int = 1080
        self.scale_factor: float = 1.0
        self.primary_left: int = 0
        self.primary_top: int = 0
        self.active_pid: int | None = None
        self.active_window_id: int | None = None
        self._dialog_owners: dict[WindowIdentity, WindowIdentity] = {}
        self._desktop_primed = False
        self._primed_windows: set[tuple[int, int]] = set()

    def _is_on_primary(self, x: int, y: int) -> bool:
        return (
            self.primary_left <= x < self.primary_left + self.screen_width
            and self.primary_top <= y < self.primary_top + self.screen_height
        )

    def _hotkey_call(self, keys: list[str], base_args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Map a key or modifier chord onto `hotkey` (0.73.x) or `press_key` + `modifiers` (0.86.0+)."""
        primary = "cmd" if sys.platform == "darwin" else "ctrl"
        aliases = {
            "primary": primary,
            "control": "ctrl",
            "command": "cmd",
            "option": "alt",
            "esc": "escape",
            "del": "delete",
        }
        clean = [aliases.get(k.strip().lower(), k.strip()) for k in keys if k and k.strip()]
        if not clean:
            return "press_key", {**base_args, "key": "return"}
        if len(clean) == 1:
            return "press_key", {**base_args, "key": clean[0]}
        if "hotkey" in self._tools:
            return "hotkey", {**base_args, "keys": clean}
        return "press_key", {**base_args, "key": clean[-1], "modifiers": clean[:-1]}

    async def start(self) -> bool:
        if self.dry_fallback or not self.binary:
            return False
        # Suppress the native renderer at runtime startup (`--no-overlay`), and include
        # `--legacy-mcp` on cua-driver 0.86.0+ so the full individual-tool registry is exposed.
        mcp_flags = await asyncio.to_thread(_detect_cua_mcp_flags, self.binary)
        argv = [self.binary, "mcp", *mcp_flags]
        if self.socket_path:
            argv.extend(["--socket", self.socket_path])
        env = os.environ.copy()
        if sys.platform.startswith("linux"):
            # Keep AT-SPI IsEnabled active for full CUA trees without enabling ScreenReaderEnabled/Orca.
            env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
        if self.socket_path:
            env["CUA_DRIVER_EMBEDDED"] = "1"
        try:
            extra_kw: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                limit=32 * 1024 * 1024,
                **extra_kw,
            )
        except OSError:
            return False
        self._reader = asyncio.create_task(self._read_loop())
        try:
            await self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "skyfall", "version": "0.2.21"},
                },
                timeout=15.0,
            )
            await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.connected = True
            # Discover advertised tool surface & schemas so both 0.73.x and 0.86.0+ work seamlessly
            try:
                listed = await self._rpc("tools/list", {}, timeout=5.0)
                raw_tools = listed.get("tools") if isinstance(listed, dict) else []
                self._tools = set()
                self._tool_props = {}
                for t in raw_tools or []:
                    if isinstance(t, dict) and t.get("name"):
                        name = str(t["name"])
                        self._tools.add(name)
                        props = (t.get("inputSchema") or {}).get("properties")
                        if isinstance(props, dict):
                            self._tool_props[name] = {str(k) for k in props.keys()}
            except Exception:
                self._tools = set()
                self._tool_props = {}
            if not self._tools or "start_session" in self._tools:
                try:
                    await self.call_tool(
                        "start_session",
                        {
                            "session": self.session_label,
                            "cursor_badge": {"show_session_label": False},
                            "cursor_motion": {"timing": "native", "glide_duration_ms": 1},
                        },
                        timeout=5.0,
                    )
                except Exception:
                    pass
            # Ensure CUA's native cursor stays completely hidden across both 0.73.x and 0.86.0+
            cursor_tool = (
                "set_agent_cursor_enabled"
                if "set_agent_cursor_enabled" in self._tools
                else ("set_agent_cursor" if "set_agent_cursor" in self._tools else "")
            )
            if cursor_tool:
                try:
                    await self.call_tool(
                        cursor_tool,
                        {"enabled": False, "session": self.session_label},
                        timeout=3.0,
                    )
                except Exception:
                    pass
            # Read exact display bounds & Retina scale factor across 0.73.x and 0.86.0+
            got_bounds = False
            if sys.platform == "darwin":
                mac_metrics = await asyncio.to_thread(_macos_display_metrics)
                if mac_metrics is not None:
                    self.screen_width, self.screen_height, self.scale_factor = mac_metrics
                    got_bounds = True
            if "get_desktop_state" in self._tools:
                try:
                    res = await self.call_tool(
                        "get_desktop_state",
                        {"metadata_only": "display", "session": self.session_label},
                        timeout=4.0,
                    )
                    if res.get("isError"):
                        code, msg = _extract_error_info(res)
                        if _is_permissions_error(code, msg, res):
                            self.permissions_pending = True
                    else:
                        sc = res.get("structuredContent") or {}
                        sf = float(sc.get("scale_factor") or sc.get("backing_scale_factor") or 0.0)
                        if sf >= 1.0:
                            self.scale_factor = sf
                        w = int(sc.get("width") or 0)
                        h = int(sc.get("height") or 0)
                        if w > 0 and h > 0:
                            # If macOS display metadata returned logical points while scale > 1, normalize to physical
                            if sys.platform == "darwin" and self.scale_factor > 1.0 and not got_bounds:
                                w = round(w * self.scale_factor)
                                h = round(h * self.scale_factor)
                            if not got_bounds or w >= self.screen_width:
                                self.screen_width = w
                                self.screen_height = h
                                got_bounds = True
                except Exception:
                    pass
            if not got_bounds and "get_screen_size" in self._tools:
                try:
                    sc = (
                        await self.call_tool("get_screen_size", {"session": self.session_label}, timeout=3.0)
                    ).get("structuredContent") or {}
                    if sc.get("width") and sc.get("height"):
                        self.screen_width = int(sc["width"])
                        self.screen_height = int(sc["height"])
                        got_bounds = True
                except Exception:
                    pass
            if not got_bounds:
                mon = await asyncio.to_thread(_primary_monitor_size)
                if mon is not None:
                    self.screen_width, self.screen_height = mon
            # Prime desktop screenshot context once on startup so cua-driver 0.86.0+ never refuses
            # clicks with `screenshot_context_missing` (`desktop_never_read`)!
            if "get_desktop_state" in self._tools and not self.permissions_pending:
                await self._prime_desktop_context()
            return True
        except Exception:
            await self.close()
            return False

    async def _send(self, payload: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin or self._proc.stdin.is_closing():
            raise RuntimeError("cua-driver stdin is closed")
        self._proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
        finally:
            self.connected = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("cua-driver exited"))
            self._pending.clear()

    async def _rpc(self, method: str, params: dict[str, Any], timeout: float = 20.0) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            async with asyncio.timeout(timeout):
                await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                msg = await fut
        finally:
            self._pending.pop(rid, None)
            if not fut.done():
                fut.cancel()
        if "error" in msg:
            raise RuntimeError(str(msg["error"]))
        return msg.get("result") or {}

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        if not self.connected:
            return {"isError": True, "structuredContent": {"code": "driver_disconnected"}}
        return await self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    async def capture_desktop(self) -> Frame | None:
        if not self.connected:
            return None
        try:
            result = await self.call_tool("get_desktop_state", {"session": self.session_label}, timeout=3.0)
            for item in result.get("content", []):
                if item.get("type") == "image" and item.get("data"):
                    with Image.open(io.BytesIO(base64.b64decode(item["data"]))) as image:
                        jpeg, width, height = await asyncio.to_thread(encode_jpeg, image, 1920)
                    return Frame(jpeg, width, height)
        except (TimeoutError, OSError, RuntimeError, ValueError):
            pass
        return None

    async def _prime_desktop_context(self) -> bool:
        """Prime cua-driver's desktop screenshot context so coordinate-based clicks never fail with
        `screenshot_context_missing` (`desktop_never_read`)."""
        if not self.connected or ("get_desktop_state" not in self._tools and self._tools):
            return False
        try:
            res = await self.call_tool("get_desktop_state", {"session": self.session_label}, timeout=5.0)
            if res.get("isError"):
                code, msg = _extract_error_info(res)
                if _is_permissions_error(code, msg, res):
                    self.permissions_pending = True
                return False
            self._desktop_primed = True
            return True
        except Exception:
            return False

    async def _prime_window_context(self, pid: int, window_id: int) -> bool:
        """Prime cua-driver's per-window screenshot context so window-targeted clicks never fail with
        `screenshot_context_missing` (`window_never_read`)."""
        if not self.connected or ("get_window_state" not in self._tools and self._tools):
            return False
        try:
            res = await self.call_tool(
                "get_window_state",
                {
                    "pid": int(pid),
                    "window_id": int(window_id),
                    "include_screenshot": True,
                    "include_accessibility_tree": False,
                    "session": self.session_label,
                },
                timeout=4.0,
            )
            if res.get("isError"):
                code, msg = _extract_error_info(res)
                if _is_permissions_error(code, msg, res):
                    self.permissions_pending = True
                return False
            self._primed_windows.add((int(pid), int(window_id)))
            return True
        except Exception:
            return False

    def _is_real_window(self, w: dict[str, Any]) -> bool:
        app = str(w.get("app_name") or "").strip().lower()
        title = str(w.get("title") or "").strip().lower()
        kind = str(w.get("kind") or w.get("window_kind") or w.get("role") or "").strip().lower()
        if kind in _IGNORED_WINDOW_KINDS:
            return False
        if app in _SHELL_APP_NAMES or title.startswith("@!0,0"):
            return False
        if "skyfall" in app or title in ("skyfall", "skyfall overlay"):
            return False
        return True

    def _scale_macos_window(self, w: dict[str, Any]) -> dict[str, Any]:
        """Scale macOS logical window bounds into physical Retina pixels matching screenshots/overlay."""
        if sys.platform != "darwin" or self.scale_factor <= 1.0:
            return w
        sf = self.scale_factor
        out = dict(w)
        if isinstance(w.get("bounds"), dict):
            b = dict(w["bounds"])
            for k in ("x", "y", "width", "height"):
                if b.get(k) is not None:
                    b[k] = round(float(b[k]) * sf)
            out["bounds"] = b
        else:
            for k in ("x", "y", "width", "height"):
                if out.get(k) is not None:
                    out[k] = round(float(out[k]) * sf)
        return out

    async def focused_window(self, fresh_windows: list[dict[str, Any]] | None = None) -> FocusedWindow | None:
        windows = self.windows if fresh_windows is None else fresh_windows
        focus = await desktop_focus.focused_window(windows, self.scale_factor)
        if focus is None and fresh_windows is not None:
            focus = desktop_focus.recorded_focus(fresh_windows)
        if focus is not None and focus.owner is None and (owner := self._dialog_owners.get(focus.identity)):
            focus = replace(focus, owner=owner)
        return focus

    async def refresh_windows(self) -> list[dict[str, Any]]:
        """Refresh the list of open application windows (excluding desktop shell & Skyfall)."""
        if not self.connected:
            return self.windows
        try:
            wins = await self.call_tool("list_windows", {"session": self.session_label}, timeout=2.5)
            if wins.get("isError"):
                code, msg = _extract_error_info(wins)
                if _is_permissions_error(code, msg, wins):
                    self.permissions_pending = True
                return self.windows
            sc = wins.get("structuredContent") or {}
            raw_list = sc.get("windows") or []
            self.bar_bounds = None
            for win in raw_list:
                if not isinstance(win, dict) or not desktop_focus.on_screen(win):
                    continue
                app = str(win.get("app_name") or "").strip().casefold()
                if "skyfall" not in app or str(win.get("title") or "").strip().casefold() != "skyfall":
                    continue
                scaled = self._scale_macos_window(win)
                bounds = scaled.get("bounds") or scaled
                width, height = int(bounds.get("width") or 0), int(bounds.get("height") or 0)
                if width > 0 and 0 < height <= 192:
                    x, y = int(bounds.get("x") or 0), int(bounds.get("y") or 0)
                    self.bar_bounds = (x, y, x + width, y + height)
                    break
            filtered = [
                self._scale_macos_window(w)
                for w in raw_list
                if isinstance(w, dict) and self._is_real_window(w)
            ]
            focus = await self.focused_window(filtered)
            foreground = focus.identity if focus is not None else None
            if focus is not None:
                for win in filtered:
                    if desktop_focus.window_identity(win) == foreground:
                        win["is_focused"] = True
                        if focus.sheet is not None:
                            win["has_sheet"] = focus.sheet
                        if focus.owner is not None:
                            win["owner_window_id"] = focus.owner.window_id
                            win["owner_pid"] = focus.owner.pid
                        break
            # Sort topmost / current-Space windows first so `_window_at` hits the front window accurately
            filtered.sort(
                key=lambda w: (
                    1 if w.get("on_current_space", True) else 0,
                    0 if w.get("minimized", False) else 1,
                    1 if w.get("is_on_screen", True) else 0,
                    foreground is not None and desktop_focus.window_identity(w) == foreground,
                    1 if (w.get("is_focused") or w.get("focused") or w.get("is_active")) else 0,
                    int(w.get("z_index") or 0),
                ),
                reverse=True,
            )
            self.windows = filtered
            visible = [
                w for w in filtered
                if not w.get("minimized", False)
                and w.get("is_on_screen", True)
                and w.get("on_current_space", True)
            ]
            top = visible[0] if visible else (filtered[0] if filtered else None)
            if top is not None:
                if top.get("pid") is not None:
                    self.active_pid = int(top["pid"])
                if top.get("window_id") is not None:
                    self.active_window_id = int(top["window_id"])
        except Exception:
            pass
        return self.windows

    async def _focus_handoff(
        self, raw: dict[str, Any], target: WindowIdentity | None, before: FocusedWindow | None,
    ) -> FocusHandoff | None:
        error = bool(raw.get("isError"))
        if error and (before is None or before.owner is None
                      or not _reports_post_click_focus_error(raw, before.identity, before.owner)):
            return None  # A pre-delivery refusal can never confirm a click.

        result = raw.get("structuredContent") or {}
        if before is None:
            return await self._reported_focus_handoff(result, target) if not error else None

        after = await self.focused_window()
        if after is not None and before.identity == after.identity:
            if not error and before.sheet is not None and after.sheet is not None and before.sheet != after.sheet:
                return FocusHandoff("opened" if after.sheet else "closed", after)
            return None

        if await desktop_focus.is_visible(before.identity) is False:
            owner_focused = after is not None and after.identity == before.owner
            if error and not owner_focused:
                return None
            self._dialog_owners.pop(before.identity, None)
            self.windows = [w for w in self.windows if desktop_focus.window_identity(w) != before.identity]
            # A successful close is confirmed even if the WM chose another app.
            # Only keep following the verified owner or a window of the same app.
            follow = after is not None and (owner_focused or after.identity.pid == before.identity.pid)
            return FocusHandoff("closed", after if follow else None)

        if not error and after is not None and (
            after.owner == before.identity
            or (after.identity.pid == before.identity.pid and _reports_opened_window(result, after.identity))
        ):
            self._dialog_owners[after.identity] = before.identity
            if len(self._dialog_owners) > 16:
                self._dialog_owners.pop(next(iter(self._dialog_owners)))
            return FocusHandoff("opened", after)
        return await self._reported_focus_handoff(result, target) if not error else None

    async def _reported_focus_handoff(
        self, result: dict[str, Any], target: WindowIdentity | None,
    ) -> FocusHandoff | None:
        if target is None:
            return None
        if result.get("focus_window_closed") == target.window_id:
            return FocusHandoff("closed", None)
        opened = result.get("app_window_opened")
        modal_opened = (result.get("focus_modal_for") == target.window_id
                        and isinstance(opened, dict) and opened.get("focused") is True)
        evidence = result.get("evidence")
        window_changed = (result.get("effect") == "confirmed" and isinstance(evidence, list)
                          and any(isinstance(item, dict) and item.get("kind") == "window_change" for item in evidence))
        if not (modal_opened or window_changed):
            return None
        # A compositor may expose the exact modal in its action receipt even
        # when a separate foreground query is unavailable, e.g. on Wayland.
        old_windows = self.windows
        try:
            async with asyncio.timeout(0.3):
                windows = await self.refresh_windows()
        except TimeoutError:
            return None
        if windows is old_windows:
            return None
        visible = {window: record for record in windows if desktop_focus.on_screen(record)
                   and (window := desktop_focus.window_identity(record)) is not None}
        if (window_changed and target not in visible and any(
                desktop_focus.window_identity(record) == target and desktop_focus.on_screen(record)
                for record in old_windows)):
            focus = desktop_focus.recorded_focus(windows)
            follow = focus is not None and (focus.identity == self._dialog_owners.get(target)
                                            or focus.identity.pid == target.pid)
            self._dialog_owners.pop(target, None)
            return FocusHandoff("closed", focus if follow else None)
        if modal_opened:
            for window, record in visible.items():
                if window.window_id != opened.get("window_id"):
                    continue
                self._dialog_owners[window] = target
                return FocusHandoff("opened", FocusedWindow(window, target, desktop_focus.center_of(record)))
        return None

    def _windows_at(self, x: int, y: int) -> list[dict[str, Any]]:
        """Return all real visible windows containing screen point (x, y) in top-to-bottom order."""
        hits: list[dict[str, Any]] = []
        for w in self.windows:
            if not w.get("is_on_screen", True):
                continue
            b = w.get("bounds") or w
            wx = int(b.get("x") or 0)
            wy = int(b.get("y") or 0)
            ww = int(b.get("width") or 0)
            wh = int(b.get("height") or 0)
            if ww > 10 and wh > 10 and wx <= x <= wx + ww and wy <= y <= wy + wh:
                hits.append(w)
        return hits

    def _window_at(self, x: int, y: int) -> dict[str, Any] | None:
        """Return the topmost real window whose bounding box contains screen point (x, y)."""
        hits = self._windows_at(x, y)
        return hits[0] if hits else None

    async def _activate_existing_window(self, target: str) -> ActionResult | None:
        """If an app matching `target` is already open (e.g. minimized or in GNOME Stage Manager),
        activate and bring it straight onto the desktop."""
        needle = target.strip().lower()
        if not needle:
            return None
        wins = await self.refresh_windows()
        matched: dict[str, Any] | None = None
        for w in wins:
            app = str(w.get("app_name") or "").lower()
            title = str(w.get("title") or "").lower()
            if needle == app or needle in app or needle in title:
                matched = w
                break
        if matched is None:
            return None

        pid = matched.get("pid")
        wid = matched.get("window_id")
        self.active_pid = int(pid) if pid is not None else self.active_pid
        self.active_window_id = int(wid) if wid is not None else self.active_window_id
        app_name = str(matched.get("app_name") or "").strip().casefold()
        if needle.casefold().removesuffix(".exe") == app_name.removesuffix(".exe") and desktop_focus.on_screen(matched):
            identity = desktop_focus.window_identity(matched)
            focus = await self.focused_window(wins)
            if identity is not None and focus is not None and focus.identity == identity:
                center = focus.center or desktop_focus.center_of(matched)
                if center is not None:
                    return ActionResult(ok=True, route="already_focused", effect="confirmed",
                                        message="The requested window is already in the foreground.",
                                        target_x=center[0], target_y=center[1])

        if sys.platform.startswith("linux") and wid is not None:
            hex_wid = hex(int(wid))
            activated = False
            if shutil.which("wmctrl"):
                r = await asyncio.to_thread(
                    subprocess.run,
                    ["wmctrl", "-i", "-a", hex_wid],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                activated = r.returncode == 0
            if shutil.which("xdotool"):
                await asyncio.to_thread(
                    subprocess.run,
                    ["xdotool", "windowmap", str(int(wid)), "windowactivate", "--sync", str(int(wid))],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                activated = True
            if not activated and pid is not None:
                res = await self.call_tool(
                    "bring_to_front",
                    {"pid": int(pid), "window_id": int(wid), "session": self.session_label},
                    timeout=5.0,
                )
                activated = not res.get("isError")
            if activated:
                b = matched.get("bounds") or matched
                cx = int((b.get("x") or 0) + (b.get("width") or 400) / 2)
                cy = int((b.get("y") or 0) + (b.get("height") or 300) / 2)
                return ActionResult(
                    ok=True,
                    route="window_activate",
                    effect="confirmed",
                    message=f"Activated {matched.get('title') or matched.get('app_name')}",
                    target_x=cx,
                    target_y=cy,
                )
        elif sys.platform == "win32" and pid is not None:
            args: dict[str, Any] = {"pid": int(pid), "session": self.session_label}
            if wid is not None:
                args["window_id"] = int(wid)
            res = await self.call_tool("bring_to_front", args, timeout=5.0)
            if not res.get("isError"):
                b = matched.get("bounds") or matched
                cx = int((b.get("x") or 0) + (b.get("width") or 400) / 2)
                cy = int((b.get("y") or 0) + (b.get("height") or 300) / 2)
                return ActionResult(
                    ok=True,
                    route="bring_to_front",
                    effect="confirmed",
                    target_x=cx,
                    target_y=cy,
                )
        elif sys.platform == "darwin":
            app_name = str(matched.get("app_name") or target)
            await asyncio.to_thread(
                subprocess.run,
                ["open", "-a", app_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            return ActionResult(ok=True, route="open_activate", effect="confirmed")
        return None

    async def _bring_window_front(self, pid: int, window_id: int, settle_s: float = 0.08) -> bool:
        """Bring a background/unfocused window forward on Windows, Ubuntu/Linux, or macOS."""
        activated = False
        try:
            res = await self.call_tool(
                "bring_to_front",
                {
                    "pid": pid,
                    "window_id": window_id,
                    "session": self.session_label,
                },
                timeout=3.0,
            )
            activated = not res.get("isError")
        except Exception:
            activated = False
        if not activated and sys.platform.startswith("linux") and window_id > 0:
            try:
                if shutil.which("wmctrl"):
                    r = await asyncio.to_thread(
                        subprocess.run,
                        ["wmctrl", "-i", "-a", hex(int(window_id))],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2,
                    )
                    activated = r.returncode == 0
                if not activated and shutil.which("xdotool"):
                    r = await asyncio.to_thread(
                        subprocess.run,
                        ["xdotool", "windowactivate", "--sync", str(int(window_id))],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2,
                    )
                    activated = r.returncode == 0
            except Exception:
                pass
        if activated and settle_s > 0:
            await asyncio.sleep(settle_s)
        return activated

    def invalidate_elements(self) -> None:
        """Clear cached `#N` accessibility elements after an acting step so stale tokens/coords
        from a previous screen can never be clicked."""
        self.elements.clear()

    async def refresh_elements(self, query: str | None = None, *, track_edits: bool = False) -> list[ElementInfo]:
        """Read bounded accessibility elements from the active window via cua-driver."""
        if not self.connected:
            return list(self.elements.values())
        try:
            if self.active_pid is None or self.active_window_id is None:
                await self.refresh_windows()
            if self.active_pid is None or self.active_window_id is None:
                return []

            args: dict[str, Any] = {
                "pid": self.active_pid,
                "window_id": self.active_window_id,
                "max_elements": 40,
                "max_depth": 6,
                "tree_format": "elements",
                "include_screenshot": False,
                "session": self.session_label,
            }
            if query:
                args["query"] = query
            res = await self.call_tool("get_window_state", args, timeout=2.5)
        except Exception:
            return list(self.elements.values())
        sc = res.get("structuredContent") or {}
        raw_els = sc.get("elements") or []
        sf = self.scale_factor if (sys.platform == "darwin" and self.scale_factor > 1.0) else 1.0
        parsed: dict[int, ElementInfo] = {}
        for idx, el in enumerate(raw_els, start=1):
            if not isinstance(el, dict):
                continue
            bounds = el.get("frame") or el.get("bounds") or el.get("rect") or {}
            w = round(float(bounds.get("width") or bounds.get("w") or 24) * sf)
            h = round(float(bounds.get("height") or bounds.get("h") or 24) * sf)
            x = round((float(bounds.get("x") or 0) * sf) + w / 2.0)
            y = round((float(bounds.get("y") or 0) * sf) + h / 2.0)
            role = str(el.get("role") or "control")
            password = bool(el.get("is_password", False) or "password" in role.lower())
            edit_fingerprint = None
            if track_edits and not password and role.casefold().replace(" ", "").removeprefix("ax") in (
                "edit", "entry", "textfield", "textarea", "textbox", "combobox", "text",
            ):
                value = el.get("value")
                if value is None or isinstance(value, str):
                    edit_fingerprint = hash(value or "")
            parsed[idx] = ElementInfo(
                index=idx,
                token=str(el.get("element_token") or el.get("token") or ""),
                role=role,
                label=str(el.get("title") or el.get("name") or el.get("label") or ""),
                x=x,
                y=y,
                width=w,
                height=h,
                enabled=bool(el.get("enabled", True)),
                is_password=password,
                automation_id=str(el.get("automation_id") or ""),
                edit_fingerprint=edit_fingerprint,
            )
        self.elements = parsed
        return list(parsed.values())

    async def _open_linux_destination(self, url: str, app: str = "") -> ActionResult:
        executable = (shutil.which(app) or shutil.which(app.casefold())) if app else shutil.which("xdg-open")
        argv = [executable] if executable else []
        if not argv and app and "list_apps" in self._tools:
            try:
                result = await self.call_tool("list_apps", {}, timeout=1.4)
            except TimeoutError:
                result = {}
            apps = (result.get("structuredContent") or {}).get("apps", [])
            target = app.casefold()
            installed = [(str(item.get("name") or "").casefold(), str(item.get("bundle_id") or "").casefold(),
                          item["launch_path"]) for item in apps
                         if isinstance(item, dict) and isinstance(item.get("launch_path"), str)]
            paths = {path for name, bundle, path in installed if target in (name, bundle)}
            if not paths:
                paths = {path for name, _, path in installed if name.startswith(f"{target} ")}
            if len(paths) == 1:
                try:
                    argv = shlex.split(next(iter(paths)))
                except ValueError:
                    argv = []
        if not argv:
            message = f'Could not find an installed browser named “{app}”.' if app else "The system link opener is unavailable."
            return ActionResult(ok=False, message=message)
        launcher = f'“{app}”' if app else "The system opener"
        env = os.environ.copy()
        if getattr(sys, "frozen", False):
            original = env.pop("LD_LIBRARY_PATH_ORIG", None)
            if original is None:
                env.pop("LD_LIBRARY_PATH", None)
            else:
                env["LD_LIBRARY_PATH"] = original
        try:
            # Existing browser instances accept the URL in a new tab. No new window is required.
            child = await asyncio.create_subprocess_exec(
                *argv, url, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True, env=env,
            )
        except OSError as exc:
            return ActionResult(ok=False, message=f'{launcher} could not open the destination: {exc.strerror or exc}.')
        try:
            code = await asyncio.wait_for(child.wait(), timeout=0.08)
            if code:
                return ActionResult(ok=False, message=f'{launcher} could not open the destination (exit {code}).')
        except TimeoutError:
            pass  # The app was started and may still be loading.
        return ActionResult(ok=True, route="application", detail={"pid": child.pid})

    async def execute(
        self,
        cmd: Command,
        *,
        delivery_mode: str = "background",
    ) -> ActionResult:
        """Execute one parsed Skyfall Command through cua-driver (with Win32 fallback if disconnected)."""
        if not self.connected:
            if sys.platform == "win32" and not self.dry_fallback and delivery_mode != "background":
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            # Offline/simulated execution when cua-driver isn't running
            return ActionResult(
                ok=True,
                route="simulated",
                effect="confirmed",
                message=f"Simulated {cmd.op}",
                target_x=cmd.args.get("x"),
                target_y=cmd.args.get("y"),
            )

        tool_name = ""
        args: dict[str, Any] = {"session": self.session_label}
        click_window: dict[str, Any] | None = None

        if cmd.op == "open":
            target = str(cmd.args.get("target") or "")
            url_in_app = cmd.args.get("url_in_app")
            local_file = cmd.args.get("local_file") is True
            if (identity := cmd.args.get("launch_window")) is not None:
                window = next((w for w in self.windows if [w.get("pid"), w.get("window_id")] == identity
                               and desktop_focus.on_screen(w)), None)
                if window is None:
                    return ActionResult(ok=False, message="The saved destination window is no longer available.")
                pid, wid = identity
                try:
                    focus = await self.call_tool("bring_to_front", {"session": self.session_label, "pid": pid,
                                                                   "window_id": wid}, timeout=3.0)
                except Exception as exc:
                    return ActionResult(ok=False, message=str(exc))
                if focus.get("isError"):
                    return ActionResult(ok=False, message=_extract_error_info(focus)[1])
                self.active_pid, self.active_window_id = pid, wid
                center = desktop_focus.center_of(window)
                return ActionResult(ok=True, route="foreground", target_x=center[0] if center else None,
                                    target_y=center[1] if center else None)
            if not url_in_app and not local_file and not target.startswith(("http://", "https://", "mailto:")):
                activated = await self._activate_existing_window(target)
                if activated is not None and activated.ok:
                    return activated
            tool_name = "launch_app"
            if isinstance(url_in_app, str) and url_in_app.startswith(("http://", "https://")):
                launch_props = self._tool_props.get("launch_app", set())
                if sys.platform == "darwin":
                    args.update(name=target, urls=[url_in_app])
                elif sys.platform.startswith("linux"):
                    return await self._open_linux_destination(url_in_app, target)
                elif sys.platform == "win32" and {"path", "additional_arguments"} <= launch_props:
                    # The name route can reuse a running instance without delivering its URL argument.
                    path = await asyncio.to_thread(windows_apps.browser_executable, target)
                    if path is None:
                        return ActionResult(ok=False, message=f'Could not find an installed browser named “{target}”.')
                    args.update(path=path, additional_arguments=[url_in_app])
                else:
                    return ActionResult(ok=False, message="This control driver cannot open a URL in a selected app.")
            elif (local_file and target.startswith("file://")) or target.startswith(("http://", "https://", "mailto:")):
                if cmd.args.get("glide") and sys.platform.startswith("linux"):
                    return await self._open_linux_destination(target)
                args["urls"] = [target]
            else:
                args["name"] = target
        elif cmd.op == "press_el":
            el = self.elements.get(int(cmd.args["index"]))
            if not el:
                return ActionResult(ok=False, effect="error", message=f"Element #{cmd.args['index']} not found")
            tool_name = "click"
            args.update({
                "pid": self.active_pid,
                "window_id": self.active_window_id,
                "element_token": el.token,
                "delivery_mode": delivery_mode,
            })
            click_window = args
        elif cmd.op == "type_el":
            el = self.elements.get(int(cmd.args["index"]))
            if not el:
                return ActionResult(ok=False, effect="error", message=f"Element #{cmd.args['index']} not found")
            tool_name = "type_text"
            args.update({
                "pid": self.active_pid,
                "window_id": self.active_window_id,
                "element_token": el.token,
                "text": cmd.args["text"],
                "delivery_mode": delivery_mode,
            })
        elif cmd.op in ("click", "double"):
            tool_name = "click"
            btn = str(cmd.args.get("button", "left") or "left").lower()
            cnt = 2 if cmd.op == "double" else int(cmd.args.get("count", 1) or 1)
            raw_mods = cmd.args.get("modifiers") or []
            mods = [str(m).strip().lower() for m in raw_mods if str(m).strip()]
            args["button"] = btn
            # cua-driver 0.86.0+ rejects `count` on non-left clicks (and redundant count=1).
            if btn == "left" and cnt > 1:
                args["count"] = cnt
            if mods and ("modifier" in self._tool_props.get("click", set()) or not self._tool_props):
                args["modifier"] = mods
            sx = int(cmd.args["x"])
            sy = int(cmd.args["y"])
            on_primary = self._is_on_primary(sx, sy)
            # On secondary monitors (which may have x < 0 or x >= primary_width), ALWAYS resolve
            # the window under (sx, sy) so window-local positive coords hit accurately across OSes!
            hit_win = self._window_at(sx, sy)
            click_window = hit_win
            use_window_target = (
                hit_win is not None
                and hit_win.get("pid")
                and hit_win.get("window_id")
                and (delivery_mode == "background" or not on_primary)
            )
            if use_window_target and hit_win is not None:
                b = hit_win.get("bounds") or hit_win
                wpid = int(hit_win["pid"])
                wwid = int(hit_win["window_id"])
                bw = int(b.get("width") or 0)
                bh = int(b.get("height") or 0)
                prev_active = (self.active_pid, self.active_window_id)
                self.active_pid = wpid
                self.active_window_id = wwid
                # In foreground/Drive mode, bring the target window forward BEFORE clicking when
                # another app (or another window of the same app on Windows/Ubuntu) holds OS focus
                # so click #1 isn't eaten and cua-driver never restores focus back to that prior app!
                if delivery_mode == "foreground":
                    front_pid = await asyncio.to_thread(_os_frontmost_pid)
                    if front_pid is not None:
                        need_activate = front_pid != wpid
                        if not need_activate and sys.platform == "win32":
                            fw = await asyncio.to_thread(windows_focus.foreground_window)
                            if fw is not None and fw.pid == wpid and fw.window_id and fw.window_id != wwid:
                                need_activate = True
                    elif sys.platform.startswith("linux"):
                        front_focus = await self.focused_window() or desktop_focus.recorded_focus(self.windows)
                        if front_focus is not None:
                            need_activate = (
                                front_focus.identity.pid != wpid
                                or (bool(front_focus.identity.window_id) and front_focus.identity.window_id != wwid)
                            )
                        else:
                            need_activate = (wpid, wwid) != prev_active
                    else:
                        need_activate = (wpid, wwid) != prev_active
                    if need_activate:
                        await self._bring_window_front(wpid, wwid, settle_s=0.06)
                args.update({
                    "target": {
                        "kind": "window",
                        "pid": wpid,
                        "window_id": wwid,
                    },
                    "x": max(0, sx - int(b.get("x") or 0)),
                    "y": max(0, sy - int(b.get("y") or 0)),
                    "delivery_mode": delivery_mode,
                })
                # ALWAYS pass `coordinate_space` on ALL OSes whenever priming succeeded! cua-driver 0.86.0+
                # downscales large window captures (e.g. 1920x1032 -> 1456x782, frame_scale=0.759),
                # which otherwise causes +31.7% click drift on non-primary monitors & background clicks.
                if (
                    bw > 0
                    and bh > 0
                    and "coordinate_space" in self._tool_props.get("click", set())
                ):
                    if (wpid, wwid) not in self._primed_windows:
                        await self._prime_window_context(wpid, wwid)
                    if (wpid, wwid) in self._primed_windows:
                        args["coordinate_space"] = {"width": bw, "height": bh}
            elif not on_primary and sys.platform == "win32":
                # Secondary monitor bare desktop / taskbar on Windows: Win32 SetCursorPos supports full virtual desktop
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            else:
                if hit_win is not None and hit_win.get("pid") and hit_win.get("window_id"):
                    self.active_pid = int(hit_win["pid"])
                    self.active_window_id = int(hit_win["window_id"])
                # On Windows, Ubuntu/Linux, and macOS foreground/Drive clicks, activate an
                # inactive/background target window first so click #1 isn't eaten just to raise/focus
                # the window (without disturbing already-focused windows that may have open popups).
                if (
                    (sys.platform in ("darwin", "win32") or sys.platform.startswith("linux"))
                    and delivery_mode == "foreground"
                    and hit_win is not None
                    and hit_win.get("pid")
                    and hit_win.get("window_id")
                ):
                    target_pid = int(hit_win["pid"])
                    target_wid = int(hit_win["window_id"])
                    if sys.platform == "darwin":
                        front_pid = await asyncio.to_thread(_macos_frontmost_pid)
                        need_focus = front_pid is not None and front_pid != target_pid
                    elif sys.platform == "win32":
                        front_win = await asyncio.to_thread(windows_focus.foreground_window)
                        need_focus = front_win is not None and (
                            front_win.pid != target_pid
                            or (bool(front_win.window_id) and front_win.window_id != target_wid)
                        )
                    else:
                        front_focus = await self.focused_window() or desktop_focus.recorded_focus(self.windows)
                        need_focus = front_focus is not None and (
                            front_focus.identity.pid != target_pid
                            or (bool(front_focus.identity.window_id) and front_focus.identity.window_id != target_wid)
                        )
                    if need_focus:
                        await self._bring_window_front(target_pid, target_wid, settle_s=0.08)
                args.update({
                    "x": sx,
                    "y": sy,
                    "target": {"kind": "desktop", "display_id": "primary"},
                    "delivery_mode": "foreground",
                })
                if "coordinate_space" in self._tool_props.get("click", set()):
                    if not self._desktop_primed:
                        await self._prime_desktop_context()
                    if self._desktop_primed:
                        args["coordinate_space"] = {"width": self.screen_width, "height": self.screen_height}
        elif cmd.op == "scroll":
            tool_name = "scroll"
            raw_x = cmd.args.get("x")
            raw_y = cmd.args.get("y")
            if raw_x is None or raw_y is None:
                sx, sy = self.primary_left + self.screen_width // 2, self.primary_top + self.screen_height // 2
            else:
                sx, sy = int(raw_x), int(raw_y)
            dx = int(cmd.args.get("dx") or 0)
            dy = int(cmd.args.get("dy") or 0)
            if abs(dy) >= abs(dx):
                direction = "down" if dy <= 0 else "up"
                mag = abs(dy)
            else:
                direction = "left" if dx >= 0 else "right"
                mag = abs(dx)
            amount = max(1, min(50, int(round(mag / 120.0)) if mag >= 60 else (mag or 3)))
            on_primary = self._is_on_primary(sx, sy)
            hit_win = self._window_at(sx, sy) if (delivery_mode == "background" or not on_primary) else None
            args.update({
                "direction": direction,
                "amount": amount,
                "by": "line",
            })
            if hit_win is not None and hit_win.get("pid") and hit_win.get("window_id"):
                b = hit_win.get("bounds") or hit_win
                wpid = int(hit_win["pid"])
                wwid = int(hit_win["window_id"])
                bw = int(b.get("width") or 0)
                bh = int(b.get("height") or 0)
                args["target"] = {
                    "kind": "window",
                    "pid": wpid,
                    "window_id": wwid,
                }
                args["x"] = max(0, sx - int(b.get("x") or 0))
                args["y"] = max(0, sy - int(b.get("y") or 0))
                args["delivery_mode"] = delivery_mode
                if (
                    bw > 0
                    and bh > 0
                    and "coordinate_space" in self._tool_props.get("scroll", set())
                ):
                    if (wpid, wwid) not in self._primed_windows:
                        await self._prime_window_context(wpid, wwid)
                    if (wpid, wwid) in self._primed_windows:
                        args["coordinate_space"] = {"width": bw, "height": bh}
            elif not on_primary and sys.platform == "win32":
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            else:
                args["x"] = sx
                args["y"] = sy
                args["target"] = {"kind": "desktop", "display_id": "primary"}
                args["delivery_mode"] = "foreground"
                if "coordinate_space" in self._tool_props.get("scroll", set()):
                    if not self._desktop_primed:
                        await self._prime_desktop_context()
                    if self._desktop_primed:
                        args["coordinate_space"] = {"width": self.screen_width, "height": self.screen_height}
        elif cmd.op == "zoom":
            direction = str(cmd.args.get("direction") or "in").lower()
            steps = 1 if direction == "reset" else max(1, min(10, int(cmd.args.get("steps", 1))))
            primary = "cmd" if sys.platform == "darwin" else "ctrl"
            key = {"in": "=", "out": "-", "reset": "0"}.get(direction, "=")
            z_base: dict[str, Any] = {"session": self.session_label}
            raw_x = cmd.args.get("x")
            raw_y = cmd.args.get("y")
            has_xy = isinstance(raw_x, int) and isinstance(raw_y, int)
            hit_win = self._window_at(raw_x, raw_y) if has_xy else None
            if hit_win is not None and hit_win.get("pid") and hit_win.get("window_id"):
                z_base["target"] = {
                    "kind": "window",
                    "pid": int(hit_win["pid"]),
                    "window_id": int(hit_win["window_id"]),
                }
                z_base["delivery_mode"] = delivery_mode
            elif delivery_mode == "background" and self.active_pid and self.active_window_id:
                z_base["target"] = {
                    "kind": "window",
                    "pid": int(self.active_pid),
                    "window_id": int(self.active_window_id),
                }
                z_base["delivery_mode"] = delivery_mode
            else:
                z_base["target"] = {"kind": "desktop", "display_id": "primary"}
                z_base["delivery_mode"] = "foreground"

            z_tool, z_args = self._hotkey_call([primary, key], z_base)
            last_sc: dict[str, Any] = {}
            for i in range(steps):
                try:
                    raw_z = await self.call_tool(z_tool, z_args)
                except Exception as exc:
                    return ActionResult(ok=False, route="error", effect="error", message=str(exc))
                last_sc = raw_z.get("structuredContent") or {}
                if raw_z.get("isError"):
                    code, err_msg = _extract_error_info(raw_z)
                    if code == "background_unavailable" or "background_unavailable" in json.dumps(raw_z):
                        return ActionResult(
                            ok=False,
                            route="background",
                            effect="background_unavailable",
                            needs_foreground=True,
                            message=err_msg or "Target requires foreground access to zoom.",
                            target_x=raw_x if has_xy else None,
                            target_y=raw_y if has_xy else None,
                            detail=last_sc,
                        )
                    return ActionResult(
                        ok=False,
                        route=str(last_sc.get("route") or "error"),
                        effect="error",
                        message=err_msg or str(raw_z),
                        detail=last_sc,
                    )
                if i + 1 < steps:
                    await asyncio.sleep(0.06)
            return ActionResult(
                ok=True,
                route=str(last_sc.get("route") or delivery_mode),
                effect=str(last_sc.get("effect") or "confirmed"),
                target_x=raw_x if has_xy else None,
                target_y=raw_y if has_xy else None,
                detail=last_sc,
            )
        elif cmd.op == "type":
            tool_name = "type_text"
            text_val = str(cmd.args["text"])
            args.update({"text": text_val})
            if window := cmd.args.get("window_target"):
                args.update(pid=window.pid, window_id=window.window_id, delivery_mode=delivery_mode)
            elif delivery_mode == "background" and self.active_pid and self.active_window_id:
                args["target"] = {
                    "kind": "window",
                    "pid": int(self.active_pid),
                    "window_id": int(self.active_window_id),
                }
                args["delivery_mode"] = delivery_mode
            else:
                args["target"] = {"kind": "desktop", "display_id": "primary"}
                args["delivery_mode"] = "foreground"
            # Chromium/Electron omniboxes & editors on Windows stall `SendInput` around ~112 chars
            # when a long single-line string is injected in one burst (`text_delivery_stalled`).
            # Splitting long foreground strings into 64-char chunks with a brief queue-drain pause
            # avoids the stall completely without touching the user's clipboard.
            if args.get("delivery_mode") == "foreground" and len(text_val) > 72:
                chunks = [text_val[i : i + 64] for i in range(0, len(text_val), 64)]
                last_sc: dict[str, Any] = {}
                for idx_c, chunk in enumerate(chunks):
                    chunk_args = {**args, "text": chunk}
                    try:
                        raw_c = await self.call_tool("type_text", chunk_args)
                    except Exception as exc:
                        return ActionResult(ok=False, route="error", effect="error", message=str(exc))
                    last_sc = raw_c.get("structuredContent") or {}
                    if raw_c.get("isError"):
                        code, err_msg = _extract_error_info(raw_c)
                        if _is_permissions_error(code, err_msg, raw_c):
                            self.permissions_pending = True
                        return ActionResult(
                            ok=False,
                            route=str(last_sc.get("route") or "error"),
                            effect="error",
                            message=err_msg or str(raw_c),
                            detail=last_sc,
                        )
                    if idx_c + 1 < len(chunks):
                        await asyncio.sleep(0.06)
                return ActionResult(
                    ok=True,
                    route=str(last_sc.get("route") or "foreground"),
                    effect=str(last_sc.get("effect") or "confirmed"),
                    detail=last_sc,
                )
        elif cmd.op == "press":
            keys = [k.strip() for k in str(cmd.args["keys"]).split("+") if k.strip()]
            if window := cmd.args.get("window_target"):
                args.update(pid=window.pid, window_id=window.window_id, delivery_mode=delivery_mode)
                if token := cmd.args.get("element_token"):
                    args["element_token"] = token
            elif delivery_mode == "background" and self.active_pid and self.active_window_id:
                args["target"] = {
                    "kind": "window",
                    "pid": int(self.active_pid),
                    "window_id": int(self.active_window_id),
                }
                args["delivery_mode"] = delivery_mode
            else:
                args["target"] = {"kind": "desktop", "display_id": "primary"}
                args["delivery_mode"] = "foreground"
            tool_name, args = self._hotkey_call(keys, args)
        elif cmd.op == "drag":
            x1, y1 = int(cmd.args["x1"]), int(cmd.args["y1"])
            x2, y2 = int(cmd.args["x2"]), int(cmd.args["y2"])
            on_primary = self._is_on_primary(x1, y1) and self._is_on_primary(x2, y2)
            hit_win = self._window_at(x1, y1) if not on_primary else None
            if not on_primary and hit_win is not None and hit_win.get("pid") and hit_win.get("window_id"):
                b = hit_win.get("bounds") or hit_win
                wx, wy = int(b.get("x") or 0), int(b.get("y") or 0)
                bw, bh = int(b.get("width") or 0), int(b.get("height") or 0)
                wpid, wwid = int(hit_win["pid"]), int(hit_win["window_id"])
                tool_name = "drag"
                args.update({
                    "from_x": max(0, x1 - wx),
                    "from_y": max(0, y1 - wy),
                    "to_x": max(0, x2 - wx),
                    "to_y": max(0, y2 - wy),
                    "delivery_mode": "foreground",
                    "target": {
                        "kind": "window",
                        "pid": wpid,
                        "window_id": wwid,
                    },
                })
                if bw > 0 and bh > 0 and "coordinate_space" in self._tool_props.get("drag", set()):
                    if (wpid, wwid) not in self._primed_windows:
                        await self._prime_window_context(wpid, wwid)
                    if (wpid, wwid) in self._primed_windows:
                        args["coordinate_space"] = {"width": bw, "height": bh}
            elif not on_primary and sys.platform == "win32":
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            else:
                tool_name = "drag"
                args.update({
                    "from_x": x1,
                    "from_y": y1,
                    "to_x": x2,
                    "to_y": y2,
                    "delivery_mode": "foreground",
                    "target": {"kind": "desktop", "display_id": "primary"},
                })
                if "coordinate_space" in self._tool_props.get("drag", set()):
                    if not self._desktop_primed:
                        await self._prime_desktop_context()
                    if self._desktop_primed:
                        args["coordinate_space"] = {"width": self.screen_width, "height": self.screen_height}
        else:
            return ActionResult(ok=True, route="noop", effect="confirmed")

        async def call() -> tuple[dict[str, Any], FocusHandoff | None]:
            if cmd.op not in ("click", "double", "press_el", "press"):
                return await self.call_tool(tool_name, args), None
            target_args = args.get("target") or {}
            if target_args.get("kind") != "window":
                target_args = click_window or {}
            target = desktop_focus.window_identity(target_args)
            before = None
            if args.get("delivery_mode") == "foreground" and (target is not None or cmd.op == "press"):
                focus = await self.focused_window()
                if focus is not None and (target is None or focus.identity == target):
                    before = focus
                    target = focus.identity
            raw = await self.call_tool(tool_name, args)
            return raw, await self._focus_handoff(raw, target, before)

        try:
            raw, handoff = await call()
        except Exception as exc:
            return ActionResult(ok=False, route="error", effect="error", message=str(exc))

        # Auto-recover from transient cua-driver 0.86.0+ refusals:
        # 1. `screenshot_context_missing` -> prime desktop or window screenshot and retry.
        # 2. `user_busy` -> brief pause and retry.
        # 3. `focus moved away from the guarded window` (multi-process WebView2/UWP/Electron apps
        #    like WhatsApp/Teams where focus legitimately moves to an embedded child renderer PID) ->
        #    retry on the inner overlapping window at (x, y) or deliver a direct OS foreground click
        #    so focus stays pinned on the clicked input!
        tried_child_pids: set[int] = set()
        for _retry in range(2):
            if handoff is not None or not raw.get("isError"):
                break
            code, err_msg = _extract_error_info(raw)
            err_blob = f"{code} {err_msg}".lower()
            if "screenshot_context_missing" in err_blob or "desktop_never_read" in err_blob or "window_never_read" in err_blob:
                tgt = args.get("target") if isinstance(args.get("target"), dict) else {}
                if tgt.get("kind") == "window" and tgt.get("pid") and tgt.get("window_id"):
                    primed_ok = await self._prime_window_context(int(tgt["pid"]), int(tgt["window_id"]))
                else:
                    primed_ok = await self._prime_desktop_context()
                if not primed_ok:
                    # Never get stuck refusing clicks if screenshot priming fails — strip coordinate_space!
                    args.pop("coordinate_space", None)
            elif "user_busy" in err_blob:
                await asyncio.sleep(0.6)
            elif (
                "desktop target not active" in err_blob
                and delivery_mode == "foreground"
                and cmd.op in ("click", "double", "scroll", "drag")
            ):
                px = cmd.args.get("x") if "x" in cmd.args else cmd.args.get("x1")
                py = cmd.args.get("y") if "y" in cmd.args else cmd.args.get("y1")
                win_under = self._window_at(px, py) if isinstance(px, int) and isinstance(py, int) else None
                if win_under is not None and win_under.get("pid") and win_under.get("window_id"):
                    cb = win_under.get("bounds") or win_under
                    cpid = int(win_under["pid"])
                    cwid = int(win_under["window_id"])
                    cbw = int(cb.get("width") or 0)
                    cbh = int(cb.get("height") or 0)
                    self.active_pid = cpid
                    self.active_window_id = cwid
                    try:
                        await self.call_tool(
                            "bring_to_front",
                            {"pid": cpid, "window_id": cwid, "session": self.session_label},
                            timeout=3.0,
                        )
                        await asyncio.sleep(0.06)
                    except Exception:
                        pass
                    args["target"] = {"kind": "window", "pid": cpid, "window_id": cwid}
                    if "x" in args and "y" in args and isinstance(px, int) and isinstance(py, int):
                        args["x"] = max(0, px - int(cb.get("x") or 0))
                        args["y"] = max(0, py - int(cb.get("y") or 0))
                    if cbw > 0 and cbh > 0 and "coordinate_space" in self._tool_props.get(tool_name, set()):
                        if (cpid, cwid) not in self._primed_windows:
                            await self._prime_window_context(cpid, cwid)
                        if (cpid, cwid) in self._primed_windows:
                            args["coordinate_space"] = {"width": cbw, "height": cbh}
                else:
                    os_res = await asyncio.to_thread(_native_foreground_fallback, cmd)
                    if os_res is not None and os_res.ok:
                        return os_res
                    break
            elif (
                ("focus moved away" in err_blob or "guarded window" in err_blob or "input interrupted" in err_blob)
                and delivery_mode == "foreground"
                and cmd.op in ("click", "double", "scroll", "drag")
            ):
                tgt = args.get("target") if isinstance(args.get("target"), dict) else {}
                cur_pid = int(tgt.get("pid") or 0)
                if cur_pid:
                    tried_child_pids.add(cur_pid)
                px = cmd.args.get("x") if "x" in cmd.args else cmd.args.get("x1")
                py = cmd.args.get("y") if "y" in cmd.args else cmd.args.get("y1")
                alt_win = None
                if isinstance(px, int) and isinstance(py, int):
                    for cand in self._windows_at(px, py):
                        cpid = int(cand.get("pid") or 0)
                        if cpid and cpid not in tried_child_pids and cand.get("window_id"):
                            alt_win = cand
                            break
                if alt_win is not None and isinstance(px, int) and isinstance(py, int):
                    cb = alt_win.get("bounds") or alt_win
                    cpid = int(alt_win["pid"])
                    cwid = int(alt_win["window_id"])
                    cbw = int(cb.get("width") or 0)
                    cbh = int(cb.get("height") or 0)
                    tried_child_pids.add(cpid)
                    self.active_pid = cpid
                    self.active_window_id = cwid
                    args["target"] = {"kind": "window", "pid": cpid, "window_id": cwid}
                    if "x" in args and "y" in args:
                        args["x"] = max(0, px - int(cb.get("x") or 0))
                        args["y"] = max(0, py - int(cb.get("y") or 0))
                    if cbw > 0 and cbh > 0 and "coordinate_space" in self._tool_props.get(tool_name, set()):
                        if (cpid, cwid) not in self._primed_windows:
                            await self._prime_window_context(cpid, cwid)
                        args["coordinate_space"] = {"width": cbw, "height": cbh}
                elif (
                    isinstance(px, int)
                    and isinstance(py, int)
                    and self._is_on_primary(px, py)
                    and tgt.get("kind") == "window"
                ):
                    # Primary-display multi-process WebView/Electron window: retry as desktop click
                    args["target"] = {"kind": "desktop", "display_id": "primary"}
                    if "x" in args and "y" in args:
                        args["x"] = px
                        args["y"] = py
                    if "coordinate_space" in self._tool_props.get(tool_name, set()):
                        if not self._desktop_primed:
                            await self._prime_desktop_context()
                        args["coordinate_space"] = {"width": self.screen_width, "height": self.screen_height}
                else:
                    # Direct OS foreground fallback (keeps focus on embedded WebView/child process)
                    os_res = await asyncio.to_thread(_native_foreground_fallback, cmd)
                    if os_res is not None and os_res.ok:
                        return os_res
                    break
            else:
                break
            try:
                raw, handoff = await call()
            except Exception as exc:
                return ActionResult(ok=False, route="error", effect="error", message=str(exc))

        sc = raw.get("structuredContent") or {}
        if handoff is not None:
            destination = handoff.target.identity if handoff.target is not None else None
            self.active_pid = destination.pid if destination is not None else None
            self.active_window_id = destination.window_id if destination is not None else None
            return ActionResult(
                ok=True,
                route=str(sc.get("route") or delivery_mode),
                message="The dialog closed." if handoff.kind == "closed" else "The dialog opened.",
                target_x=cmd.args.get("x"),
                target_y=cmd.args.get("y"),
                detail=sc if not raw.get("isError") else {},
                focus_handoff=handoff,
            )
        if raw.get("isError"):
            code, err_msg = _extract_error_info(raw)
            if _is_permissions_error(code, err_msg, raw):
                self.permissions_pending = True
            if code == "background_unavailable" or "background_unavailable" in json.dumps(raw):
                return ActionResult(
                    ok=False,
                    route="background",
                    effect="background_unavailable",
                    needs_foreground=True,
                    message=err_msg or "Target requires foreground access.",
                    target_x=cmd.args.get("x"),
                    target_y=cmd.args.get("y"),
                    detail=sc,
                )
            return ActionResult(
                ok=False,
                route=str(sc.get("route") or "error"),
                effect="error",
                message=err_msg or str(raw),
                detail=sc,
            )

        if tool_name == "launch_app":
            if pid := sc.get("pid"):
                self.active_pid = int(pid)
            wins = sc.get("windows") or []
            if wins and isinstance(wins[0], dict) and wins[0].get("window_id"):
                self.active_window_id = int(wins[0]["window_id"])

        return ActionResult(
            ok=True,
            route=str(sc.get("route") or delivery_mode),
            effect=str(sc.get("effect") or "confirmed"),
            target_x=cmd.args.get("x"),
            target_y=cmd.args.get("y"),
            detail=sc,
        )

    async def close(self) -> None:
        if self.connected:
            try:
                await self.call_tool("end_session", {"session": self.session_label}, timeout=3.0)
            except Exception:
                pass
        self.connected = False
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                async with asyncio.timeout(2):
                    await self._proc.wait()
            except Exception:
                try:
                    self._proc.kill()
                except OSError:
                    pass
        if self._reader:
            self._reader.cancel()


def _native_foreground_fallback(cmd: Command) -> ActionResult | None:
    """Cross-platform direct OS foreground fallback used only when cua-driver's single-PID window
    guard aborts on multi-process embedded WebViews/UWP/child renderers."""
    if sys.platform == "win32":
        return _win32_fallback_execute(cmd)
    if sys.platform.startswith("linux") and shutil.which("xdotool"):
        try:
            if cmd.op in ("click", "double"):
                sx, sy = int(cmd.args["x"]), int(cmd.args["y"])
                btn = {"left": "1", "middle": "2", "right": "3"}.get(
                    str(cmd.args.get("button", "left")).lower(), "1"
                )
                cnt = 2 if cmd.op == "double" else max(1, int(cmd.args.get("count", 1) or 1))
                xdo_mods = {
                    "shift": "Shift_L",
                    "ctrl": "Control_L",
                    "alt": "Alt_L",
                    "cmd": "Super_L",
                    "win": "Super_L",
                }
                held = [xdo_mods[m] for m in (cmd.args.get("modifiers") or []) if m in xdo_mods]
                argv = ["xdotool", "mousemove", "--sync", str(sx), str(sy)]
                for k in held:
                    argv.extend(["keydown", k])
                argv.append("click")
                if cnt > 1:
                    argv.extend(["--repeat", str(cnt), "--delay", "50"])
                argv.append(btn)
                for k in reversed(held):
                    argv.extend(["keyup", k])
                r = subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                if r.returncode == 0:
                    return ActionResult(ok=True, route="xdotool_fallback", effect="confirmed", target_x=sx, target_y=sy)
        except Exception:
            pass
    return None


def _win32_fallback_execute(cmd: Command) -> ActionResult:
    """Zero-dependency native Win32 input fallback used only if cua-driver is unavailable."""
    if sys.platform != "win32":
        return ActionResult(ok=False, route="win32_fallback", effect="error", message="Not on Windows")
    import ctypes
    import time

    user32 = ctypes.windll.user32
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x01000
    KEYEVENTF_KEYUP = 0x0002
    VK_CONTROL = 0x11
    VK_OEM_PLUS = 0xBB
    VK_OEM_MINUS = 0xBD

    try:
        if cmd.op in ("click", "double"):
            sx, sy = int(cmd.args["x"]), int(cmd.args["y"])
            btn = str(cmd.args.get("button", "left")).lower()
            count = 2 if cmd.op == "double" else int(cmd.args.get("count", 1))
            mod_vks = {"shift": 0x10, "ctrl": 0x11, "alt": 0x12, "win": 0x5B, "cmd": 0x5B}
            held_vks = [mod_vks[m] for m in (cmd.args.get("modifiers") or []) if m in mod_vks]
            down, up = {
                "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
            }.get(btn, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
            user32.SetCursorPos(sx, sy)
            time.sleep(0.02)
            for vk in held_vks:
                user32.keybd_event(vk, 0, 0, 0)
            if held_vks:
                time.sleep(0.015)
            try:
                for _ in range(max(1, count)):
                    user32.mouse_event(down, 0, 0, 0, 0)
                    time.sleep(0.015)
                    user32.mouse_event(up, 0, 0, 0, 0)
                    time.sleep(0.04)
            finally:
                for vk in reversed(held_vks):
                    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            return ActionResult(ok=True, route="win32_fallback", effect="confirmed", target_x=sx, target_y=sy)
        if cmd.op == "scroll":
            raw_x, raw_y = cmd.args.get("x"), cmd.args.get("y")
            sx = int(raw_x) if isinstance(raw_x, int) else (user32.GetSystemMetrics(0) // 2)
            sy = int(raw_y) if isinstance(raw_y, int) else (user32.GetSystemMetrics(1) // 2)
            dx = int(cmd.args.get("dx") or 0)
            dy = int(cmd.args.get("dy") or 0)
            user32.SetCursorPos(sx, sy)
            if abs(dy) >= abs(dx):
                user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(dy or -360), 0)
            else:
                user32.mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, int(-dx), 0)
            return ActionResult(ok=True, route="win32_fallback", effect="confirmed", target_x=sx, target_y=sy)
        if cmd.op == "zoom":
            direction = str(cmd.args.get("direction") or "in").lower()
            steps = 1 if direction == "reset" else max(1, min(10, int(cmd.args.get("steps", 1))))
            vk = {"in": VK_OEM_PLUS, "out": VK_OEM_MINUS, "reset": 0x30}.get(direction, VK_OEM_PLUS)
            for _ in range(steps):
                user32.keybd_event(VK_CONTROL, 0, 0, 0)
                user32.keybd_event(vk, 0, 0, 0)
                time.sleep(0.015)
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
                user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
                time.sleep(0.04)
            return ActionResult(ok=True, route="win32_fallback", effect="confirmed")
        if cmd.op == "drag":
            x1, y1, x2, y2 = int(cmd.args["x1"]), int(cmd.args["y1"]), int(cmd.args["x2"]), int(cmd.args["y2"])
            user32.SetCursorPos(x1, y1)
            time.sleep(0.02)
            user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            steps = 12
            for i in range(1, steps + 1):
                nx = int(x1 + (x2 - x1) * i / steps)
                ny = int(y1 + (y2 - y1) * i / steps)
                user32.SetCursorPos(nx, ny)
                time.sleep(0.015)
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            return ActionResult(ok=True, route="win32_fallback", effect="confirmed", target_x=x2, target_y=y2)
        if cmd.op == "open":
            target = str(cmd.args.get("target") or "").strip()
            if target:
                os.startfile(target)  # type: ignore[attr-defined]
                return ActionResult(ok=True, route="win32_startfile", effect="confirmed")
    except Exception as exc:
        return ActionResult(ok=False, route="win32_fallback", effect="error", message=str(exc))
    return ActionResult(ok=False, route="win32_fallback", effect="error", message=f"cua-driver required for {cmd.op}")
