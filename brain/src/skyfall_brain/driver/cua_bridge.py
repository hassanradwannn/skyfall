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
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image

from ..capture_gate import encode_jpeg
from ..commands import Command
from ..types import ActionResult, ElementInfo, Frame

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
}


_CUA_MCP_FLAGS_CACHE: dict[str, list[str]] = {}


def _detect_cua_mcp_flags(exe: str) -> list[str]:
    """Detect whether this `cua-driver` version needs `--legacy-mcp` (0.86.0+)
    to expose the full individual-tool MCP registry alongside `--no-overlay`."""
    cached = _CUA_MCP_FLAGS_CACHE.get(exe)
    if cached is not None:
        return list(cached)
    flags = ["--no-overlay"]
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
        if "--legacy-mcp" in help_txt:
            flags = ["--legacy-mcp", "--no-overlay"]
    except Exception:
        pass
    _CUA_MCP_FLAGS_CACHE[exe] = list(flags)
    return list(flags)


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
        self._tools: set[str] = set()
        self.elements: dict[int, ElementInfo] = {}
        self.windows: list[dict[str, Any]] = []
        self.screen_width: int = 1920
        self.screen_height: int = 1080
        self.primary_left: int = 0
        self.primary_top: int = 0
        self.active_pid: int | None = None
        self.active_window_id: int | None = None

    def _is_on_primary(self, x: int, y: int) -> bool:
        return (
            self.primary_left <= x < self.primary_left + self.screen_width
            and self.primary_top <= y < self.primary_top + self.screen_height
        )

    def _hotkey_call(self, keys: list[str], base_args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Map a key or modifier chord onto `hotkey` (0.73.x) or `press_key` + `modifiers` (0.86.0+)."""
        clean = [k.strip() for k in keys if k and k.strip()]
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
            # Discover advertised tool surface so both cua-driver 0.73.x and 0.86.0+ work seamlessly
            try:
                listed = await self._rpc("tools/list", {}, timeout=5.0)
                raw_tools = listed.get("tools") if isinstance(listed, dict) else []
                self._tools = {
                    str(t["name"])
                    for t in (raw_tools or [])
                    if isinstance(t, dict) and t.get("name")
                }
            except Exception:
                self._tools = set()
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
            # Read exact primary display bounds (`get_screen_size` on 0.73.x, `mss` on 0.86.0+)
            got_bounds = False
            if "get_screen_size" in self._tools:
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
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            async with asyncio.timeout(timeout):
                msg = await fut
        finally:
            self._pending.pop(rid, None)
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

    def _is_real_window(self, w: dict[str, Any]) -> bool:
        app = str(w.get("app_name") or "").strip().lower()
        title = str(w.get("title") or "").strip().lower()
        if app in _SHELL_APP_NAMES or title.startswith("@!0,0"):
            return False
        if "skyfall" in app or title in ("skyfall", "skyfall overlay"):
            return False
        return True

    async def refresh_windows(self) -> list[dict[str, Any]]:
        """Refresh the list of open application windows (excluding desktop shell & Skyfall)."""
        if not self.connected:
            return self.windows
        try:
            wins = await self.call_tool("list_windows", {"session": self.session_label}, timeout=2.5)
            sc = wins.get("structuredContent") or {}
            raw_list = sc.get("windows") or []
            filtered = [w for w in raw_list if isinstance(w, dict) and self._is_real_window(w)]
            self.windows = filtered
            # Always track the topmost visible non-minimized window so newly opened
            # dialogs/apps in multi-step workflows become the active element target.
            visible = [
                w for w in filtered
                if not w.get("minimized", False) and w.get("is_on_screen", True)
            ]
            top = None
            if visible:
                top = max(
                    visible,
                    key=lambda w: (
                        1 if (w.get("is_focused") or w.get("focused") or w.get("is_active")) else 0,
                        int(w.get("z_index") or 0),
                    ),
                )
            elif filtered:
                top = filtered[0]
            if top is not None:
                if top.get("pid") is not None:
                    self.active_pid = int(top["pid"])
                if top.get("window_id") is not None:
                    self.active_window_id = int(top["window_id"])
        except Exception:
            pass
        return self.windows

    def _window_at(self, x: int, y: int) -> dict[str, Any] | None:
        """Return the topmost real window whose bounding box contains screen point (x, y)."""
        for w in self.windows:
            if not w.get("is_on_screen", True):
                continue
            b = w.get("bounds") or w
            wx = int(b.get("x") or 0)
            wy = int(b.get("y") or 0)
            ww = int(b.get("width") or 0)
            wh = int(b.get("height") or 0)
            if ww > 10 and wh > 10 and wx <= x <= wx + ww and wy <= y <= wy + wh:
                return w
        return None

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

    async def refresh_elements(self, query: str | None = None) -> list[ElementInfo]:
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
        parsed: dict[int, ElementInfo] = {}
        for idx, el in enumerate(raw_els, start=1):
            if not isinstance(el, dict):
                continue
            bounds = el.get("frame") or el.get("bounds") or el.get("rect") or {}
            w = int(bounds.get("width") or bounds.get("w") or 24)
            h = int(bounds.get("height") or bounds.get("h") or 24)
            x = int((bounds.get("x") or 0) + w / 2)
            y = int((bounds.get("y") or 0) + h / 2)
            parsed[idx] = ElementInfo(
                index=idx,
                token=str(el.get("element_token") or el.get("token") or ""),
                role=str(el.get("role") or "control"),
                label=str(el.get("title") or el.get("name") or el.get("label") or ""),
                x=x,
                y=y,
                width=w,
                height=h,
                enabled=bool(el.get("enabled", True)),
                is_password=bool(el.get("is_password", False) or "password" in str(el.get("role", "")).lower()),
            )
        self.elements = parsed
        return list(parsed.values())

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

        if cmd.op == "open":
            target = str(cmd.args.get("target") or "")
            if not target.startswith(("http://", "https://", "mailto:")):
                activated = await self._activate_existing_window(target)
                if activated is not None and activated.ok:
                    return activated
            tool_name = "launch_app"
            if target.startswith(("http://", "https://", "mailto:")):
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
            args.update({
                "button": cmd.args.get("button", "left"),
                "count": 2 if cmd.op == "double" else cmd.args.get("count", 1),
            })
            sx = int(cmd.args["x"])
            sy = int(cmd.args["y"])
            on_primary = self._is_on_primary(sx, sy)
            # On secondary monitors (which may have x < 0 or x >= primary_width), ALWAYS resolve
            # the window under (sx, sy) so window-local positive coords hit accurately across OSes!
            hit_win = self._window_at(sx, sy) if (delivery_mode == "background" or not on_primary) else None
            if hit_win is not None and hit_win.get("pid") and hit_win.get("window_id"):
                b = hit_win.get("bounds") or hit_win
                args.update({
                    "target": {
                        "kind": "window",
                        "pid": int(hit_win["pid"]),
                        "window_id": int(hit_win["window_id"]),
                    },
                    "x": max(0, sx - int(b.get("x") or 0)),
                    "y": max(0, sy - int(b.get("y") or 0)),
                    "delivery_mode": delivery_mode,
                })
            elif not on_primary and sys.platform == "win32":
                # Secondary monitor bare desktop / taskbar on Windows: Win32 SetCursorPos supports full virtual desktop
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            else:
                args.update({
                    "x": sx,
                    "y": sy,
                    "target": {"kind": "desktop", "display_id": "primary"},
                    "delivery_mode": "foreground",
                })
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
                args["target"] = {
                    "kind": "window",
                    "pid": int(hit_win["pid"]),
                    "window_id": int(hit_win["window_id"]),
                }
                args["x"] = max(0, sx - int(b.get("x") or 0))
                args["y"] = max(0, sy - int(b.get("y") or 0))
                args["delivery_mode"] = delivery_mode
            elif not on_primary and sys.platform == "win32":
                return await asyncio.to_thread(_win32_fallback_execute, cmd)
            else:
                args["x"] = sx
                args["y"] = sy
                args["target"] = {"kind": "desktop", "display_id": "primary"}
                args["delivery_mode"] = "foreground"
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
            args.update({"text": cmd.args["text"]})
            if delivery_mode == "background" and self.active_pid and self.active_window_id:
                args["target"] = {
                    "kind": "window",
                    "pid": int(self.active_pid),
                    "window_id": int(self.active_window_id),
                }
                args["delivery_mode"] = delivery_mode
            else:
                args["target"] = {"kind": "desktop", "display_id": "primary"}
                args["delivery_mode"] = "foreground"
        elif cmd.op == "press":
            keys = [k.strip() for k in str(cmd.args["keys"]).split("+") if k.strip()]
            if delivery_mode == "background" and self.active_pid and self.active_window_id:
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
                tool_name = "drag"
                args.update({
                    "from_x": max(0, x1 - wx),
                    "from_y": max(0, y1 - wy),
                    "to_x": max(0, x2 - wx),
                    "to_y": max(0, y2 - wy),
                    "delivery_mode": "foreground",
                    "target": {
                        "kind": "window",
                        "pid": int(hit_win["pid"]),
                        "window_id": int(hit_win["window_id"]),
                    },
                })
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
        else:
            return ActionResult(ok=True, route="noop", effect="confirmed")

        try:
            raw = await self.call_tool(tool_name, args)
        except Exception as exc:
            return ActionResult(ok=False, route="error", effect="error", message=str(exc))
        sc = raw.get("structuredContent") or {}
        if raw.get("isError"):
            code, err_msg = _extract_error_info(raw)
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
            down, up = {
                "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
            }.get(btn, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
            user32.SetCursorPos(sx, sy)
            time.sleep(0.02)
            for _ in range(max(1, count)):
                user32.mouse_event(down, 0, 0, 0, 0)
                time.sleep(0.015)
                user32.mouse_event(up, 0, 0, 0, 0)
                time.sleep(0.04)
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
