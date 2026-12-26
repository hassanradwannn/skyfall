"""CLI entrypoint for `skyfall-brain` (`serve`, `doctor`, `models`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .audio.models import download_all_voice_models, voice_models_status
from .config import Config
from .driver.cua_bridge import find_cua_driver
from .mcp_server import run_mcp_stdio
from .providers import SUPPORTED_VENDORS
from .providers.antigravity import find_agy
from .server import serve
from .types import ExecutionMode


def cmd_doctor(cfg: Config) -> int:
    report = {
        "platform": cfg.platform,
        "provider": cfg.provider,
        "mode": cfg.mode.value,
        "agy_cli": find_agy(cfg.agy_bin) or "not found (install Antigravity CLI for zero-key `antigravity:` mode)",
        "cua_driver": find_cua_driver(cfg.cua_driver_bin) or "not found (install cua-driver for background control)",
        "voice_models": voice_models_status(),
        "keys_present": {
            v: bool(cfg.api_key(v))
            for v in ("gemini", "openai", "anthropic", "openrouter", "deepseek", "vercel", "cartesia")
        },
        "supported_vendors": list(SUPPORTED_VENDORS),
    }
    print(json.dumps(report, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skyfall-brain", description="Skyfall cross-platform desktop agent brain")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the loopback WebSocket brain server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--provider", default=None, help="e.g. antigravity:hydrogen, gemini:gemini-3.1-flash-lite, fake:demo")
    p_serve.add_argument("--mode", choices=[m.value for m in ExecutionMode], default=None)
    p_serve.add_argument("--cua-socket", default=None)

    sub.add_parser("doctor", help="Inspect providers, Antigravity CLI, cua-driver, and API keys")
    sub.add_parser("models", help="List supported vendor:model families")
    p_mcp = sub.add_parser("mcp", help="Run Skyfall MCP server over stdio (connects to running Skyfall on 127.0.0.1)")
    p_mcp.add_argument("--port", type=int, default=None, help="Skyfall Brain loopback port (default 8765)")
    p_mcp.add_argument("--url", default=None, help="Explicit loopback control WS URL (default ws://127.0.0.1:<port>/v1/control)")

    p_dl = sub.add_parser("download-models", help="Download offline STT (Parakeet v3) and TTS (Kokoro-82M) models")
    p_dl.add_argument("--dest", default=None, help="Destination directory (defaults to Skyfall user models dir)")
    p_dl.add_argument("--stt", default="parakeet:v3", help="STT model spec to download (default: parakeet:v3)")
    p_dl.add_argument("--skip-stt", action="store_true")
    p_dl.add_argument("--skip-tts", action="store_true")

    p_upd = sub.add_parser("apply-update", help="Internal handoff helper to activate a staged Skyfall update")
    p_upd.add_argument("pid", type=int)
    p_upd.add_argument("executable")

    args = parser.parse_args(argv)
    cfg = Config.load()

    if args.cmd == "doctor":
        return cmd_doctor(cfg)
    if args.cmd == "apply-update":
        from .update_handoff import run_handoff

        run_handoff(args.pid, args.executable)
        return 0
    if args.cmd == "download-models":
        res = download_all_voice_models(
            args.dest,
            stt_spec=args.stt,
            include_stt=not args.skip_stt,
            include_tts=not args.skip_tts,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "models":
        for v in SUPPORTED_VENDORS:
            print(v)
        return 0
    if args.cmd == "mcp":
        if args.port:
            cfg.port = args.port
        asyncio.run(run_mcp_stdio(cfg, control_url=args.url))
        return 0
    if args.cmd == "serve":
        if args.host:
            cfg.host = args.host
        if args.port:
            cfg.port = args.port
        if args.provider:
            cfg.provider = args.provider
        if args.mode:
            cfg.mode = ExecutionMode(args.mode)
        if args.cua_socket:
            cfg.cua_socket = args.cua_socket
        try:
            asyncio.run(serve(cfg))
        except KeyboardInterrupt:
            pass
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
