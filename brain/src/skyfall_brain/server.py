"""Loopback WebSocket Brain Server (`ws://127.0.0.1:8765/v1/session`).

Receives JSON protocol envelopes and 13-byte binary desktop/audio frames from
the Tauri v2 desktop host, persists UI settings/providers/shortcuts, runs
continuous ChangeGate background screen capture, and streams cursor poses,
live typed response bubbles, foreground prompts, and Guide drawings back.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time
import uuid
from typing import Any

import websockets

from .audio.stt import SpeechRecognizer
from .capture import BackgroundCapturer
from .capture_gate import FrameRingBuffer
from .config import Config
from .driver.cua_bridge import CuaDriverBridge, find_cua_driver
from .loop import SkyfallLoop
from .providers.antigravity import find_agy
from .settings_store import load_ui_settings, redact_settings_for_ui, save_ui_settings
from .types import CursorState, ExecutionMode, Frame
from .updater import SkyfallUpdater

MEDIA_HEADER = struct.Struct("<2sBBHHIB")


async def handle_session(ws: Any, config: Config) -> None:
    session_id = uuid.uuid4().hex[:10]

    # Load persisted UI settings & apply saved API keys to runtime config
    ui_settings = load_ui_settings(config)
    for vendor, key_val in (ui_settings.get("api_keys") or {}).items():
        if isinstance(key_val, str) and key_val.strip():
            config.extra_keys[vendor] = key_val.strip()

    frames = FrameRingBuffer(maxlen=6)
    capturer = BackgroundCapturer(frames, fps=1.5)
    capturer.start()

    driver = CuaDriverBridge(
        binary=config.cua_driver_bin,
        socket_path=config.cua_socket,
        session_label=f"skyfall-{session_id[:6]}",
    )
    driver_ok = await driver.start()
    stt = SpeechRecognizer(
        spec=config.stt,
        api_key=config.api_key("openai"),
        language=config.stt_language,
    )
    pcm_buffer = bytearray()

    async def emit(event_type: str, data: dict[str, Any]) -> None:
        envelope = {
            "type": event_type,
            "id": uuid.uuid4().hex[:8],
            "session": session_id,
            "ts": time.time(),
            "data": data,
        }
        try:
            await ws.send(json.dumps(envelope, separators=(",", ":")))
        except Exception:
            pass

    loop = SkyfallLoop(config=config, emit=emit, driver=driver, frames=frames)
    updater = SkyfallUpdater()

    async def emit_updater(payload: dict[str, Any]) -> None:
        await emit("updater.state", payload)

    async def auto_update_worker() -> None:
        await asyncio.sleep(6.0)
        while True:
            cur_settings = load_ui_settings(config)
            if cur_settings.get("auto_check_updates", True):
                await updater.check(on_progress=emit_updater)
            await asyncio.sleep(12 * 3600)

    update_task = asyncio.create_task(auto_update_worker())

    def build_diagnostics() -> dict[str, Any]:
        return {
            "platform": config.platform,
            "provider": loop.provider_spec,
            "effort": config.effort,
            "mode": loop.mode.value,
            "driver_connected": driver_ok,
            "cua_driver_path": find_cua_driver(config.cua_driver_bin) or "",
            "agy_cli_path": find_agy(config.agy_bin) or "",
            "keys_present": {
                v: bool(config.api_key(v))
                for v in ("gemini", "openai", "anthropic", "openrouter", "deepseek", "vercel", "cartesia")
            },
        }

    await emit(
        "session.created",
        {
            "session": session_id,
            "platform": config.platform,
            "mode": loop.mode.value,
            "provider": loop.provider_spec,
            "effort": config.effort,
            "driver_connected": driver_ok,
        },
    )
    await emit("settings.state", redact_settings_for_ui(ui_settings))
    await emit("diagnostics.state", build_diagnostics())
    await emit("updater.state", updater.status.to_dict())
    await emit("cursor.state", {"state": CursorState.IDLE.value, "label": ""})

    try:
        async for raw in ws:
            if isinstance(raw, (bytes, bytearray)):
                if len(raw) >= MEDIA_HEADER.size:
                    magic, kind, _flags, w, h, seq, _res = MEDIA_HEADER.unpack_from(raw, 0)
                    payload = bytes(raw[MEDIA_HEADER.size :])
                    if magic == b"SF" and kind == 1:
                        frames.push(Frame(jpeg=payload, width=w, height=h, seq=seq))
                    elif magic == b"SF" and kind == 2:
                        pcm_buffer.extend(payload)
                continue

            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            mtype = msg.get("type")
            data = msg.get("data") or {}

            if mtype == "input.text":
                text = str(data.get("text") or "").strip()
                if text:
                    asyncio.create_task(
                        loop.handle_utterance(
                            text,
                            pointer_x=data.get("pointer_x"),
                            pointer_y=data.get("pointer_y"),
                        )
                    )
            elif mtype == "input.voice.partial":
                await emit("cursor.state", {"state": CursorState.LISTENING.value, "label": "Listening"})
                if txt := data.get("text"):
                    await emit("bubble.transcript", {"text": str(txt), "final": False})
            elif mtype == "input.voice.final":
                text = str(data.get("text") or "").strip()
                if not text and pcm_buffer:
                    clip = bytes(pcm_buffer)
                    pcm_buffer.clear()
                    try:
                        text = await stt.transcribe(clip)
                    except Exception as exc:
                        await emit("bubble.stream", {"text": f"Speech error: {exc}", "streaming": False})
                        continue
                pcm_buffer.clear()
                if text:
                    await emit("bubble.transcript", {"text": text, "final": True})
                    asyncio.create_task(
                        loop.handle_utterance(
                            text,
                            pointer_x=data.get("pointer_x"),
                            pointer_y=data.get("pointer_y"),
                        )
                    )
            elif mtype == "input.cancel":
                pcm_buffer.clear()
                await loop.cancel(reason=str(data.get("reason") or "escape"))
            elif mtype == "mode.set":
                try:
                    new_mode = ExecutionMode(str(data.get("mode") or "background"))
                    loop.set_mode(new_mode)
                    save_ui_settings({"mode": new_mode.value}, config)
                    await emit("task.status", {"mode": new_mode.value})
                except ValueError:
                    pass
            elif mtype == "provider.set":
                if spec := str(data.get("provider") or "").strip():
                    loop.set_provider(spec)
                    save_ui_settings({"provider": spec}, config)
                    await emit("task.status", {"provider": spec})
            elif mtype == "settings.update":
                updated = save_ui_settings(data, config)
                if isinstance(updated.get("provider"), str):
                    loop.set_provider(updated["provider"])
                if isinstance(updated.get("mode"), str):
                    try:
                        loop.set_mode(ExecutionMode(updated["mode"]))
                    except ValueError:
                        pass
                loop.tts.backend = config.tts if config.speak_replies else "none"
                stt.spec = config.stt
                stt.language = config.stt_language
                await emit("settings.state", redact_settings_for_ui(updated))
                await emit("diagnostics.state", build_diagnostics())
            elif mtype == "diagnostics.get":
                await emit("diagnostics.state", build_diagnostics())
            elif mtype == "updater.check":
                asyncio.create_task(updater.check(on_progress=emit_updater))
            elif mtype == "updater.apply":
                asyncio.create_task(updater.apply(on_progress=emit_updater))
            elif mtype == "confirm.reply":
                loop.resolve_confirm(str(data.get("id") or ""), bool(data.get("approved")))
            elif mtype == "foreground.reply":
                loop.resolve_foreground(str(data.get("id") or ""), str(data.get("scope") or "deny"))
    finally:
        update_task.cancel()
        await capturer.stop()
        await loop.cancel("disconnect")
        await driver.close()


async def serve(config: Config) -> None:
    print(
        f"skyfall-brain listening on ws://{config.host}:{config.port}/v1/session "
        f"provider={config.provider} mode={config.mode.value}",
        flush=True,
    )
    async with websockets.serve(
        lambda ws: handle_session(ws, config),
        config.host,
        config.port,
        max_size=16 * 1024 * 1024,
    ):
        await asyncio.Future()
