"""Skyfall MCP server (`skyfall-brain mcp` stdio + optional loopback-only HTTP `/mcp`).

Exposes Skyfall's live running desktop stack to external MCP-compatible agents
(Antigravity, Claude Code, Codex, Cursor, Hermes, etc.) in two modes without
impacting normal Skyfall desktop voice/typed operation:
  1. Delegation (`skyfall_do`, `skyfall_steer`, `skyfall_status`, `skyfall_stop`):
     Uses Skyfall's own configured AI backend (e.g. `agy` CLI) to execute full
     multi-step visual workflows with the visible Cloud Cursor.
  2. Direct Computer Use (`skyfall_observe`, `skyfall_act`, `skyfall_guide`,
     `skyfall_say`, `skyfall_set_mode`):
     Lets vision-capable external agents inspect the screen (`0..1000` cyan grid,
     windows, monitors, cursor, AX `#N` elements) and execute batched actions or
     non-clicking Guide annotations directly through Skyfall's `cua-driver` +
     Cloud Cursor overlay.

Security:
  - Strictly loopback-only (`127.0.0.1`). Skyfall never binds `0.0.0.0` or any
    network interface for MCP.
  - Optional local HTTP MCP server is OFF by default and requires a Bearer token.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import sys
import uuid
from typing import Any, Awaitable, Callable

import websockets

from . import __version__
from .config import Config
from .types import ExecutionMode

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "skyfall_do",
        "description": (
            "Delegate a natural-language desktop task to Skyfall's own AI backend (e.g. agy CLI / Codex). "
            "Skyfall observes the screen, glides its visible Cloud Cursor, executes multi-step UI workflows, "
            "and returns the completed outcome. Prefer this when the user asks to delegate to Skyfall or for "
            "multi-step visual tasks you want Skyfall's own brain to handle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "Natural-language desktop goal for Skyfall to complete.",
                },
                "wait": {
                    "type": "boolean",
                    "default": True,
                    "description": "Wait for the task to finish (default true). Set false to start asynchronously and poll/steer.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["background", "drive", "guide"],
                    "description": "Optional temporary execution mode override for this task only.",
                },
                "monitor": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-based monitor index to focus before starting.",
                },
                "include_screenshot": {
                    "type": "boolean",
                    "default": False,
                    "description": "When wait=true, also attach a final JPEG screenshot of the active monitor.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "default": 300,
                    "description": "Max seconds to wait before returning status='still_running' (default 300).",
                },
            },
            "required": ["goal"],
        },
    },
    {
        "name": "skyfall_steer",
        "description": (
            "Send a highest-priority live mid-task steer to an actively running Skyfall task "
            "(interrupts in-flight steps immediately to redirect or correct Skyfall)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "instruction": {
                    "type": "string",
                    "description": "New steering instruction or correction.",
                }
            },
            "required": ["instruction"],
        },
    },
    {
        "name": "skyfall_status",
        "description": (
            "Inspect Skyfall's live status (idle/busy, active source, current goal, mode, provider, "
            "cua-driver readiness, connected monitors, cursor 0..1000 position, and last run summary)."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "skyfall_stop",
        "description": "Immediately cancel any active Skyfall task and clear Guide Mode ink and speech bubbles.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "skyfall_observe",
        "description": (
            "Direct Computer-Use perception: capture the active (or specified) monitor screenshot "
            "(with Skyfall's 0..1000 cyan coordinate grid by default) plus open windows, connected monitors, "
            "current cursor (x, y) on 0..1000 grid, and fresh accessibility #N elements. Use when driving the "
            "desktop directly yourself without delegating to Skyfall's LLM."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "monitor": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-based monitor index to switch to and capture.",
                },
                "high_res": {
                    "type": "boolean",
                    "default": False,
                    "description": "Capture at 2560px instead of 1920px for tiny icons/dense text.",
                },
                "include_grid": {
                    "type": "boolean",
                    "default": True,
                    "description": "Overlay Skyfall's cyan 0..1000 coordinate grid on the screenshot (default true).",
                },
                "refresh_ax": {
                    "type": "boolean",
                    "default": True,
                    "description": "Refresh accessibility #N elements within Skyfall's fast budget (default true).",
                },
                "include_image": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include the JPEG screenshot image block (default true).",
                },
            },
        },
    },
    {
        "name": "skyfall_act",
        "description": (
            "Run an ordered batch of Skyfall DSL actions through the animated cursor. The first failure stops the batch. "
            "Batch consecutive visible targets, binding pixel coordinates to the current observation. "
            "A single click line glides to the target and clicks with the chosen button (and optional modifier keys for Shift-range or Ctrl/Cmd multi-select). Use move for motion on its own. "
            "If a target window is behind another window or unfocused, activate it first (`open \"App\"` or click once to focus then click the control) so activation does not eat the click. "
            "Prefer direct controls, middle-click/Ctrl-click batches for multiple links, Shift/Ctrl-click multi-select, and keyboard shortcuts over right-click menus or retyping paths. "
            "Supported lines: `click X Y [left|right|middle] [shift|ctrl|alt|cmd]`, `click_label \"exact label\"`, `double X Y`, `move X Y`, `drag X1 Y1 X2 Y2`, "
            "`scroll X Y DX DY`, `zoom in [STEPS] [X Y]`, `zoom out [STEPS] [X Y]`, `zoom reset [X Y]`, "
            "`type \"text\"`, `press KEY[+KEY]`, `press #N`, `type #N \"text\"`, `open \"App or URL\"`, "
            "`monitor N`, `wait MS`, `wait_change [MS]`. Use wait_change only when genuinely waiting for a slow async/external change; otherwise use observe_after=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered list of Skyfall DSL action lines to execute.",
                },
                "observation_id": {
                    "type": "string",
                    "description": "ID returned by the screenshot used to choose this batch's pixel coordinates.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["background", "drive"],
                    "description": "Optional temporary mode override for this batch only.",
                },
                "observe_after": {
                    "type": "boolean",
                    "default": False,
                    "description": "Capture and return a fresh post-action observation + screenshot in the same call.",
                },
                "high_res": {
                    "type": "boolean",
                    "default": False,
                    "description": "When observe_after=true, capture at 2560px.",
                },
                "include_grid": {
                    "type": "boolean",
                    "default": True,
                    "description": "When observe_after=true, overlay the 0..1000 cyan grid (default true).",
                },
            },
            "required": ["actions"],
        },
    },
    {
        "name": "skyfall_guide",
        "description": (
            "Draw read-only visual Guide Mode demonstrations and annotations on Skyfall's click-through "
            "overlay without sending any OS mouse or keyboard input. All coordinates use normalized 0..1000 "
            "monitor space (coord_space='grid_1000'). Supports both structured demonstrations (`point`, "
            "`box` animated selection marquee, `drag` curved ghost demonstration, `sequence` ordered numbered "
            "targets visited by Cloud Cursor) AND legacy DSL `annotations` lines (`point`, `box`, `drag_demo`, "
            "`seq`, `circle`, `arrow`, `highlight`, `monitor N`, `clear`). Returns a render receipt (`render_id`, "
            "`rendered`, `monitor`) confirming overlay paint."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "monitor": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-based target monitor index (default: current active monitor).",
                },
                "clear_first": {
                    "type": "boolean",
                    "default": True,
                    "description": "Clear previous Guide marks before drawing a structured demonstration (default true).",
                },
                "duration_ms": {
                    "type": "integer",
                    "minimum": 1500,
                    "maximum": 30000,
                    "default": 8500,
                    "description": "How long to keep the demonstration visible before auto-clearing (default 8500ms).",
                },
                "point": {
                    "type": "object",
                    "description": "Point Cloud Cursor at one control with a target frame and optional short label (0..1000 grid or #N element).",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "w": {"type": "number"},
                        "h": {"type": "number"},
                        "element": {"type": "string", "description": "Optional fresh accessibility ref like '#5'."},
                        "label": {"type": "string"},
                    },
                },
                "box": {
                    "type": "object",
                    "description": "Demonstrate a rubber-band box selection over a target rectangle (0..1000 grid).",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "w": {"type": "number"},
                        "h": {"type": "number"},
                        "start_corner": {
                            "type": "string",
                            "enum": ["auto", "tl", "tr", "bl", "br"],
                            "default": "auto",
                            "description": "Corner to start dragging from ('auto' picks corner nearest current cursor).",
                        },
                        "label": {"type": "string"},
                    },
                    "required": ["x", "y", "w", "h"],
                },
                "drag": {
                    "type": "object",
                    "description": "Demonstrate dragging an item from `from` rect to `to` rect with a translucent silhouette ghost (0..1000 grid).",
                    "properties": {
                        "from": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "w": {"type": "number"},
                                "h": {"type": "number"},
                                "element": {"type": "string"},
                            },
                        },
                        "to": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "w": {"type": "number"},
                                "h": {"type": "number"},
                                "element": {"type": "string"},
                            },
                        },
                        "label": {"type": "string"},
                    },
                    "required": ["from", "to"],
                },
                "sequence": {
                    "type": "object",
                    "description": "Highlight an ordered list of targets with numbered badges (1..N) and sequential Cloud Cursor visits (0..1000 grid or #N).",
                    "properties": {
                        "targets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "x": {"type": "number"},
                                    "y": {"type": "number"},
                                    "w": {"type": "number"},
                                    "h": {"type": "number"},
                                    "element": {"type": "string"},
                                    "label": {"type": "string"},
                                },
                            },
                        },
                        "caption": {"type": "string"},
                    },
                    "required": ["targets"],
                },
                "annotations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Legacy/unordered Guide DSL commands (`point`, `circle`, `arrow`, `highlight`, `box`, `drag_demo`, `seq`, `monitor N`, `clear`).",
                },
            },
        },
    },
    {
        "name": "skyfall_say",
        "description": (
            "Display a floating typed text bubble next to Skyfall's animated Cloud Cursor. "
            "Silent by default (speak=false) so external agents don't unexpectedly speak aloud."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message to display in the floating bubble."},
                "speak": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also speak the message via Skyfall TTS (default false).",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "skyfall_set_mode",
        "description": "Switch Skyfall's live execution mode (`background`, `drive`, or `guide`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["background", "drive", "guide"],
                    "description": "Target Skyfall execution mode.",
                }
            },
            "required": ["mode"],
        },
    },
]


def _pack_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    """Convert a Skyfall tool dict into MCP content blocks, pulling any JPEG base64
    out of the JSON text into a native MCP `image` block so vision models see it directly."""
    data = dict(payload)
    image_b64 = data.pop("image_jpeg_b64", None)

    obs = data.get("observation")
    if isinstance(obs, dict) and "image_jpeg_b64" in obs:
        obs_copy = dict(obs)
        obs_img = obs_copy.pop("image_jpeg_b64", None)
        data["observation"] = obs_copy
        if not image_b64 and isinstance(obs_img, str):
            image_b64 = obs_img

    content: list[dict[str, Any]] = [
        {"type": "text", "text": json.dumps(data, ensure_ascii=False)}
    ]
    if isinstance(image_b64, str) and image_b64:
        content.append({"type": "image", "data": image_b64, "mimeType": "image/jpeg"})
    res: dict[str, Any] = {"content": content}
    if is_error:
        res["isError"] = True
    return res


async def dispatch_mcp_tool(loop: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one MCP tool call against the live SkyfallLoop and return an MCP `tools/call` result."""
    if loop is None:
        return _pack_tool_result(
            {
                "ok": False,
                "error": "Skyfall desktop session is not connected yet. Make sure Skyfall is open and retry.",
            },
            is_error=True,
        )

    try:
        if name == "skyfall_status":
            return _pack_tool_result(await loop.agent_status())

        if name == "skyfall_stop":
            await loop.cancel(reason="mcp_stop")
            return _pack_tool_result({"ok": True, "status": "stopped"})

        if name == "skyfall_say":
            res = await loop.show_agent_bubble(
                str(args.get("text") or ""),
                speak=bool(args.get("speak", False)),
            )
            return _pack_tool_result(res, is_error=not res.get("ok", False))

        if name == "skyfall_guide":
            mon_raw = args.get("monitor")
            mon = int(mon_raw) if mon_raw is not None else None
            raw_ann = args.get("annotations")
            lines = [str(x) for x in raw_ann] if isinstance(raw_ann, list) else None
            point_arg = args.get("point") if isinstance(args.get("point"), dict) else None
            box_arg = args.get("box") if isinstance(args.get("box"), dict) else None
            drag_arg = args.get("drag") if isinstance(args.get("drag"), dict) else None
            seq_arg = args.get("sequence") if isinstance(args.get("sequence"), dict) else None
            dur_raw = args.get("duration_ms", 8500)
            dur_ms = int(dur_raw) if dur_raw is not None else 8500
            res = await loop.run_guide_demo(
                annotations=lines,
                point=point_arg,
                box=box_arg,
                drag=drag_arg,
                sequence=seq_arg,
                monitor=mon,
                clear_first=bool(args.get("clear_first", True)),
                duration_ms=dur_ms,
            )
            return _pack_tool_result(res, is_error=not res.get("ok", False))

        if name == "skyfall_set_mode":
            raw_mode = str(args.get("mode") or "").strip().lower()
            try:
                new_mode = ExecutionMode(raw_mode)
            except ValueError:
                return _pack_tool_result({"ok": False, "error": f"Invalid mode: {raw_mode}"}, is_error=True)
            loop.set_mode(new_mode)
            await loop.emit("task.status", {"mode": new_mode.value})
            return _pack_tool_result({"ok": True, "mode": new_mode.value})

        if name == "skyfall_observe":
            mon_raw = args.get("monitor")
            mon = int(mon_raw) if mon_raw is not None else None
            res = await loop.observe_for_agent(
                monitor=mon,
                high_res=bool(args.get("high_res", False)),
                include_grid=bool(args.get("include_grid", True)),
                refresh_ax=bool(args.get("refresh_ax", True)),
                include_image=bool(args.get("include_image", True)),
            )
            return _pack_tool_result(res, is_error=not res.get("ok", False))

        if name == "skyfall_act":
            raw_actions = args.get("actions")
            lines = [str(x) for x in raw_actions] if isinstance(raw_actions, list) else []
            mode_arg = str(args["mode"]) if args.get("mode") else None
            res = await loop.execute_direct_actions(
                lines,
                mode=mode_arg,
                observe_after=bool(args.get("observe_after", False)),
                high_res=bool(args.get("high_res", False)),
                include_grid=bool(args.get("include_grid", True)),
                observation_id=str(args["observation_id"]) if args.get("observation_id") else None,
            )
            return _pack_tool_result(res, is_error=not res.get("ok", False))

        if name == "skyfall_do":
            mon_raw = args.get("monitor")
            mon = int(mon_raw) if mon_raw is not None else None
            mode_arg = str(args["mode"]) if args.get("mode") else None
            timeout_raw = args.get("timeout_seconds", 300)
            timeout_s = float(timeout_raw) if timeout_raw is not None else 300.0
            res = await loop.run_delegated_task(
                str(args.get("goal") or ""),
                wait=bool(args.get("wait", True)),
                mode=mode_arg,
                monitor=mon,
                include_screenshot=bool(args.get("include_screenshot", False)),
                timeout_s=timeout_s,
            )
            return _pack_tool_result(res, is_error=not res.get("ok", False))

        if name == "skyfall_steer":
            instr = str(args.get("instruction") or "").strip()
            if not instr:
                return _pack_tool_result({"ok": False, "error": "Steering instruction cannot be empty."}, is_error=True)
            if not loop.is_busy:
                return _pack_tool_result(
                    {
                        "ok": False,
                        "status": "idle",
                        "error": "No Skyfall task is currently running. Call `skyfall_do` to start a task.",
                    },
                    is_error=True,
                )
            await loop.steer(instr)
            return _pack_tool_result({"ok": True, "status": "steering", "instruction": instr})

        return _pack_tool_result({"ok": False, "error": f"Unknown tool: {name}"}, is_error=True)
    except Exception as exc:
        return _pack_tool_result({"ok": False, "error": str(exc)}, is_error=True)


async def handle_mcp_jsonrpc(
    req: dict[str, Any],
    *,
    call_tool: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Process one MCP JSON-RPC 2.0 message. Returns `None` for notifications (no `id`)."""
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "initialize":
        req_ver = str(params.get("protocolVersion") or "")
        ver = req_ver if req_ver in SUPPORTED_MCP_VERSIONS else SUPPORTED_MCP_VERSIONS[0]
        res: dict[str, Any] = {
            "protocolVersion": ver,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "skyfall", "version": __version__},
        }
    elif method in ("notifications/initialized", "notifications/cancelled"):
        return None
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        res = await call_tool(tname, targs)
    else:
        if rid is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid, "result": res}


class LocalMCPHttpServer:
    """Optional loopback-only (`127.0.0.1`) Streamable HTTP MCP server.

    Strictly binds `127.0.0.1` (never exposed to LAN/WAN) and enforces Bearer
    token auth on `/mcp`. Zero background overhead when disabled.
    """

    def __init__(
        self,
        *,
        port: int,
        token: str,
        get_loop: Callable[[], Any],
    ) -> None:
        self.host = "127.0.0.1"  # Hardcoded loopback-only by design
        self.port = int(port)
        self.token = token
        self._get_loop = get_loop
        self._server: asyncio.AbstractServer | None = None

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    async def start(self) -> None:
        if self.running:
            return
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    async def _send_http(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: bytes = b"",
        *,
        content_type: str = "application/json",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                headers.append(f"{k}: {v}")
        raw = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + body
        writer.write(raw)
        await writer.drain()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        try:
            head_lines = head_bytes.decode("latin-1").split("\r\n")
            req_line = head_lines[0].split(" ")
            if len(req_line) < 2:
                await self._send_http(writer, 400, "Bad Request", b'{"error":"bad_request"}')
                return
            method = req_line[0].upper()
            path = req_line[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            for line in head_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = 0
            if "content-length" in headers:
                try:
                    content_len = max(0, int(headers["content-length"]))
                except ValueError:
                    await self._send_http(writer, 400, "Bad Request", b'{"error":"invalid_content_length"}')
                    return
            if content_len > 4 * 1024 * 1024:
                await self._send_http(writer, 413, "Payload Too Large", b'{"error":"payload_too_large"}')
                return

            body = await asyncio.wait_for(reader.readexactly(content_len), timeout=15.0) if content_len else b""

            if path == "/health" and method == "GET":
                payload = json.dumps(
                    {"ok": True, "service": "skyfall-mcp", "version": __version__}
                ).encode("utf-8")
                await self._send_http(writer, 200, "OK", payload)
                return

            if path != "/mcp":
                await self._send_http(writer, 404, "Not Found", b'{"error":"not_found"}')
                return

            # Enforce Bearer token auth whenever configured
            expected = self.token.strip()
            if expected:
                auth = headers.get("authorization", "")
                provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not provided or not hmac.compare_digest(provided, expected):
                    await self._send_http(
                        writer,
                        401,
                        "Unauthorized",
                        b'{"error":"unauthorized","detail":"Missing or invalid Bearer token."}',
                        extra_headers={"WWW-Authenticate": "Bearer"},
                    )
                    return

            if method == "DELETE":
                await self._send_http(writer, 200, "OK", b'{"ok":true}')
                return

            if method != "POST":
                await self._send_http(
                    writer,
                    405,
                    "Method Not Allowed",
                    b'{"error":"method_not_allowed"}',
                    extra_headers={"Allow": "POST, DELETE"},
                )
                return

            try:
                req = json.loads(body.decode("utf-8"))
            except Exception:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                await self._send_http(writer, 400, "Bad Request", json.dumps(err).encode("utf-8"))
                return

            async def _call(tname: str, targs: dict[str, Any]) -> dict[str, Any]:
                return await dispatch_mcp_tool(self._get_loop(), tname, targs)

            if isinstance(req, list):
                replies = []
                for item in req:
                    if isinstance(item, dict):
                        r = await handle_mcp_jsonrpc(item, call_tool=_call)
                        if r is not None:
                            replies.append(r)
                if not replies:
                    await self._send_http(writer, 202, "Accepted", b"")
                else:
                    await self._send_http(writer, 200, "OK", json.dumps(replies, ensure_ascii=False).encode("utf-8"))
                return

            if not isinstance(req, dict):
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
                await self._send_http(writer, 400, "Bad Request", json.dumps(err).encode("utf-8"))
                return

            resp = await handle_mcp_jsonrpc(req, call_tool=_call)
            if resp is None:
                await self._send_http(writer, 202, "Accepted", b"")
            else:
                await self._send_http(writer, 200, "OK", json.dumps(resp, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:
            try:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
                await self._send_http(writer, 500, "Internal Server Error", json.dumps(err).encode("utf-8"))
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def _call_brain_control(control_url: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Forward one MCP `tools/call` to the running Skyfall Brain's `/v1/control` socket."""
    req_id = uuid.uuid4().hex[:10]
    try:
        timeout = 5.0 if name in ("skyfall_status", "skyfall_stop", "skyfall_steer") else 60.0
        if name == "skyfall_do" and args.get("wait", True):
            timeout = max(1.0, min(900.0, float(args.get("timeout_seconds") or 300.0))) + 10.0
        async with asyncio.timeout(timeout), websockets.connect(
            control_url, max_size=16 * 1024 * 1024, open_timeout=5.0, close_timeout=0.5,
        ) as ws:
            await ws.send(
                json.dumps(
                    {"type": "mcp.call", "id": req_id, "name": name, "arguments": args},
                    ensure_ascii=False,
                )
            )
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    continue
                msg = json.loads(raw)
                if msg.get("type") == "mcp.result" and msg.get("id") == req_id:
                    res = msg.get("result")
                    if isinstance(res, dict):
                        return res
                    return _pack_tool_result({"ok": False, "error": "Malformed response from Skyfall Brain."}, is_error=True)
    except TimeoutError:
        return _pack_tool_result(
            {"ok": False, "error": "Skyfall did not reply before the deadline. Check status before retrying."},
            is_error=True,
        )
    except OSError:
        return _pack_tool_result(
            {
                "ok": False,
                "error": (
                    f"Skyfall is not running (could not connect to {control_url}). "
                    "Launch the Skyfall desktop app first, then retry."
                ),
            },
            is_error=True,
        )
    except Exception as exc:
        return _pack_tool_result({"ok": False, "error": str(exc)}, is_error=True)
    return _pack_tool_result({"ok": False, "error": "Skyfall Brain closed control connection."}, is_error=True)


async def run_mcp_stdio(cfg: Config, *, control_url: str | None = None) -> None:
    """Run Skyfall MCP server over stdio JSON-RPC 2.0, forwarding tool calls to the
    live Skyfall Brain's loopback `/v1/control` endpoint."""
    url = control_url or f"ws://127.0.0.1:{cfg.port}/v1/control"

    async def _call(tname: str, targs: dict[str, Any]) -> dict[str, Any]:
        return await _call_brain_control(url, tname, targs)

    async def respond(req: dict[str, Any]) -> None:
        resp = await handle_mcp_jsonrpc(req, call_tool=_call)
        if resp is not None:
            async with write_lock:
                await asyncio.to_thread(write_response, resp)

    def write_response(resp: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    write_lock = asyncio.Lock()
    async with asyncio.TaskGroup() as replies:
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                req = json.loads(line)
            except ValueError:
                continue
            if isinstance(req, dict):
                replies.create_task(respond(req))
