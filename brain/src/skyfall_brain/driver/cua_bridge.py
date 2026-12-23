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
import json
import os
import shutil
from pathlib import Path
from typing import Any

from ..commands import Command
from ..types import ActionResult, ElementInfo


def find_cua_driver(explicit: str = "") -> str | None:
    if explicit:
        p = Path(os.path.expanduser(explicit))
        if p.is_file():
            return str(p)
        return None

    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates.extend([
            local_app / "cua-driver" / "cua-driver.exe",
            home / ".cua-driver" / "packages" / "current" / "cua-driver.exe",
            home / ".local" / "bin" / "cua-driver.exe",
        ])
    else:
        candidates.extend([
            home / ".local" / "bin" / "cua-driver",
            home / ".cua-driver" / "packages" / "current" / "cua-driver",
            Path("/opt/homebrew/bin/cua-driver"),
            Path("/usr/local/bin/cua-driver"),
        ])

    for c in candidates:
        if c.is_file():
            return str(c)

    return shutil.which("cua-driver")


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
        self.elements: dict[int, ElementInfo] = {}
        self.active_pid: int | None = None
        self.active_window_id: int | None = None

    async def start(self) -> bool:
        if self.dry_fallback or not self.binary:
            return False
        argv = [self.binary, "mcp"]
        if self.socket_path:
            argv.extend(["--socket", self.socket_path])
        env = os.environ.copy()
        if self.socket_path:
            env["CUA_DRIVER_EMBEDDED"] = "1"
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=32 * 1024 * 1024,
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
                    "clientInfo": {"name": "skyfall", "version": "0.2.0"},
                },
                timeout=15.0,
            )
            await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            # Disable cua-driver's own cursor overlay when Skyfall renders the Cloud Cursor
            try:
                await self.call_tool("set_agent_cursor_enabled", {"enabled": False, "session": self.session_label})
            except Exception:
                pass
            self.connected = True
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
        async with asyncio.timeout(timeout):
            msg = await fut
        if "error" in msg:
            raise RuntimeError(str(msg["error"]))
        return msg.get("result") or {}

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        if not self.connected:
            return {"isError": True, "structuredContent": {"code": "driver_disconnected"}}
        return await self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    async def refresh_elements(self, query: str | None = None) -> list[ElementInfo]:
        """Read bounded accessibility elements from the active window via cua-driver."""
        if not self.connected:
            return list(self.elements.values())
        try:
            if self.active_pid is None or self.active_window_id is None:
                wins = await self.call_tool("list_windows", {"session": self.session_label}, timeout=2.5)
                sc = wins.get("structuredContent") or {}
                wlist = sc.get("windows") or []
                if wlist:
                    first = wlist[0]
                    self.active_pid = first.get("pid")
                    self.active_window_id = first.get("window_id")
            if self.active_pid is None or self.active_window_id is None:
                return []

            args: dict[str, Any] = {
                "pid": self.active_pid,
                "window_id": self.active_window_id,
                "max_elements": 40,
                "max_depth": 6,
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
            bounds = el.get("bounds") or el.get("rect") or {}
            w = int(bounds.get("width") or 24)
            h = int(bounds.get("height") or 24)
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
        """Execute one parsed Skyfall Command through cua-driver."""
        if not self.connected:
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
            tool_name = "double_click" if cmd.op == "double" else "click"
            args.update({
                "x": cmd.args["x"],
                "y": cmd.args["y"],
                "delivery_mode": delivery_mode,
            })
            if self.active_pid and self.active_window_id and delivery_mode == "background":
                args["pid"] = self.active_pid
                args["window_id"] = self.active_window_id
            else:
                args["target"] = {"kind": "desktop", "display_id": "primary"}
        elif cmd.op == "scroll":
            tool_name = "scroll"
            args.update({
                "x": max(0, int(cmd.args["x"])),
                "y": max(0, int(cmd.args["y"])),
                "delta_x": int(cmd.args["dx"]),
                "delta_y": int(cmd.args["dy"]),
                "delivery_mode": delivery_mode,
            })
            if self.active_pid and self.active_window_id and delivery_mode == "background":
                args["pid"] = self.active_pid
                args["window_id"] = self.active_window_id
            else:
                args["target"] = {"kind": "desktop", "display_id": "primary"}
        elif cmd.op == "type":
            tool_name = "type_text"
            args.update({"text": cmd.args["text"], "delivery_mode": delivery_mode})
            if self.active_pid and self.active_window_id:
                args["pid"] = self.active_pid
                args["window_id"] = self.active_window_id
        elif cmd.op == "press":
            keys = [k.strip() for k in str(cmd.args["keys"]).split("+") if k.strip()]
            tool_name = "hotkey" if len(keys) > 1 else "press_key"
            if len(keys) > 1:
                args["keys"] = keys
            else:
                args["key"] = keys[0]
            args["delivery_mode"] = delivery_mode
            if self.active_pid and self.active_window_id:
                args["pid"] = self.active_pid
                args["window_id"] = self.active_window_id
        elif cmd.op == "drag":
            tool_name = "drag"
            args.update({
                "from_x": cmd.args["x1"],
                "from_y": cmd.args["y1"],
                "to_x": cmd.args["x2"],
                "to_y": cmd.args["y2"],
                "delivery_mode": delivery_mode,
            })
            if self.active_pid and self.active_window_id:
                args["pid"] = self.active_pid
                args["window_id"] = self.active_window_id
        else:
            return ActionResult(ok=True, route="noop", effect="confirmed")

        raw = await self.call_tool(tool_name, args)
        sc = raw.get("structuredContent") or {}
        if raw.get("isError"):
            code = str(sc.get("code") or "")
            if code == "background_unavailable" or "background_unavailable" in json.dumps(raw):
                return ActionResult(
                    ok=False,
                    route="background",
                    effect="background_unavailable",
                    needs_foreground=True,
                    message=str(sc.get("suggestion") or "Target requires foreground access."),
                    target_x=cmd.args.get("x"),
                    target_y=cmd.args.get("y"),
                    detail=sc,
                )
            return ActionResult(
                ok=False,
                route=str(sc.get("route") or "error"),
                effect="error",
                message=str(sc.get("message") or raw),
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
