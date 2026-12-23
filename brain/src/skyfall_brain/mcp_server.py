"""Skyfall MCP server (`skyfall-brain mcp`) over stdio JSON-RPC 2.0.

Allows external agents (Antigravity, Claude Code, Cursor, Codex) to show
Skyfall's floating speech bubbles, glide the animated Cloud Cursor, draw Guide
Mode circles/arrows, and run safety-gated desktop tasks.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import websockets

from .config import Config

TOOLS = [
    {
        "name": "skyfall_say",
        "description": "Display a live typed response bubble next to Skyfall's animated Cloud Cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "skyfall_run",
        "description": "Send a natural-language desktop command to the running Skyfall Brain.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "skyfall_stop",
        "description": "Immediately cancel active Skyfall tasks and clear Guide ink.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


async def _send_to_brain(cfg: Config, event_type: str, data: dict[str, Any]) -> None:
    url = f"ws://{cfg.host}:{cfg.port}/v1/session"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": event_type, "ts": 0, "data": data}))
        await asyncio.sleep(0.05)


async def run_mcp_stdio(cfg: Config) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid = req.get("id")
        method = req.get("method")
        if method == "initialize":
            res = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "skyfall", "version": "0.1.0"},
            }
        elif method == "tools/list":
            res = {"tools": TOOLS}
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if name == "skyfall_say":
                    await _send_to_brain(cfg, "input.text", {"text": f"label {args.get('text', '')}"})
                elif name == "skyfall_run":
                    await _send_to_brain(cfg, "input.text", {"text": str(args.get("text", ""))})
                elif name == "skyfall_stop":
                    await _send_to_brain(cfg, "input.cancel", {"reason": "mcp"})
                res = {"content": [{"type": "text", "text": f"Executed {name}"}]}
            except Exception as exc:
                res = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            if rid is None:
                continue
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}) + "\n")
            sys.stdout.flush()
            continue

        if rid is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
            sys.stdout.flush()
