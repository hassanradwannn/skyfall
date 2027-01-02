"""Loopback WebSocket Brain Server (`ws://127.0.0.1:8765/v1/session`).

Receives JSON protocol envelopes and 13-byte binary desktop/audio frames from
the Tauri v2 desktop host, persists UI settings/providers/shortcuts, runs
continuous ChangeGate background screen capture, and streams cursor poses,
live typed response bubbles, foreground prompts, and Guide drawings back.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import sys
import time
import uuid
from typing import Any

import websockets

from .audio.mic import MicRecorder, detect_mic_backend, list_audio_inputs
from .audio.models import download_all_voice_models, voice_models_status
from .audio.stt import SpeechRecognizer
from .capture import list_monitors
from .capture_gate import FrameRingBuffer
from .config import Config
from .driver.cua_bridge import CuaDriverBridge, find_cua_driver
from .esc_watcher import DoubleEscapeWatcher
from .loop import SkyfallLoop
from .memory import LocalMemory
from .mcp_server import LocalMCPHttpServer, dispatch_mcp_tool
from .providers import create_provider
from .providers.antigravity import find_agy
from .providers.catalog import list_models_for_vendor
from .providers.chatgpt import find_codex
from .providers.discovery import discover_all_providers
from .providers.installer import (
    AUTO_INSTALLABLE_VENDORS,
    find_provider_cli,
    install_provider_cli,
    launch_provider_login,
)
from .settings_store import load_ui_settings, redact_settings_for_ui, save_ui_settings
from .types import CursorState, ExecutionMode, Frame
from .updater import SkyfallUpdater

MEDIA_HEADER = struct.Struct("<2sBBHHIB")

_FILLER_NOISE = {"uh", "um", "umm", "hm", "hmm", "ah", "oh", "eh", "mm", "mhm"}


def _is_meaningful_steer(text: str) -> bool:
    """Reject empty, punctuation-only, or tiny ambient noise transcripts so background
    sound never loops Skyfall into false steering interruptions."""
    cleaned = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in text).strip().lower()
    words = [w for w in cleaned.split() if w]
    if not words or len(cleaned) < 2:
        return False
    if len(words) == 1 and words[0] in _FILLER_NOISE:
        return False
    return True


def _resolve_brain_cli_path() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    return shutil.which("skyfall-brain") or "skyfall-brain"


class BrainHub:
    """Shared registry linking the live desktop SkyfallLoop to optional local MCP clients.

    When `mcp_http_enabled` is False (default), zero extra ports or tasks are created.
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self.memory = LocalMemory()
        self.active_loop: SkyfallLoop | None = None
        self.mcp_http: LocalMCPHttpServer | None = None
        self.mcp_error: str = ""

    def register_loop(self, loop: SkyfallLoop) -> None:
        self.active_loop = loop

    def unregister_loop(self, loop: SkyfallLoop) -> None:
        if self.active_loop is loop:
            self.active_loop = None

    @property
    def mcp_http_running(self) -> bool:
        return bool(self.mcp_http and self.mcp_http.running)

    @property
    def mcp_http_url(self) -> str:
        if self.mcp_http and self.mcp_http.running:
            return self.mcp_http.url
        default_port = int(self.config.port or 8765) + 2
        p = int(self.config.mcp_http_port or default_port)
        if p in (self.config.port, self.config.port + 1):
            p = default_port
        return f"http://127.0.0.1:{p}/mcp"

    async def sync_mcp_http(self) -> None:
        self.mcp_error = ""
        want = bool(self.config.mcp_http_enabled)
        default_port = int(self.config.port or 8765) + 2
        want_port = int(self.config.mcp_http_port or default_port)
        if want_port in (self.config.port, self.config.port + 1):
            want_port = default_port
            self.config.mcp_http_port = want_port
        want_token = str(self.config.mcp_token or "").strip()

        if not want:
            if self.mcp_http is not None:
                await self.mcp_http.stop()
                self.mcp_http = None
            return

        if (
            self.mcp_http is not None
            and self.mcp_http.running
            and self.mcp_http.port == want_port
        ):
            self.mcp_http.token = want_token
            return

        if self.mcp_http is not None:
            await self.mcp_http.stop()
            self.mcp_http = None

        srv = LocalMCPHttpServer(
            port=want_port,
            token=want_token,
            get_loop=lambda: self.active_loop,
        )
        try:
            await srv.start()
            self.mcp_http = srv
            print(f"skyfall-mcp listening on {srv.url} (loopback-only)", flush=True)
        except Exception as exc:
            self.mcp_error = str(exc)
            print(f"[skyfall-mcp] Failed to start on 127.0.0.1:{want_port}: {exc}", flush=True)

    async def close(self) -> None:
        if self.mcp_http is not None:
            await self.mcp_http.stop()
            self.mcp_http = None


async def handle_control(ws: Any, hub: BrainHub) -> None:
    """Loopback control WebSocket (`/v1/control`) for `skyfall-brain mcp` stdio bridges.

    Never spawns a duplicate cua-driver, never opens the mic, and never cancels tasks
    when the MCP bridge disconnects.
    """
    async for raw in ws:
        if isinstance(raw, (bytes, bytearray)):
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("type") == "mcp.call":
            req_id = msg.get("id")
            name = str(msg.get("name") or "")
            args = msg.get("arguments") if isinstance(msg.get("arguments"), dict) else {}
            res = await dispatch_mcp_tool(hub.active_loop, name, args)
            try:
                await ws.send(
                    json.dumps({"type": "mcp.result", "id": req_id, "result": res}, ensure_ascii=False)
                )
            except Exception:
                break


async def handle_session(
    ws: Any,
    config: Config,
    updater: SkyfallUpdater,
    hub: BrainHub | None = None,
) -> None:
    session_id = uuid.uuid4().hex[:10]

    # Load persisted UI settings & apply saved values to runtime config
    ui_settings = load_ui_settings(config)
    if isinstance(ui_settings.get("acp_command"), list):
        config.acp_command = ui_settings["acp_command"]
    for vendor, key_val in (ui_settings.get("api_keys") or {}).items():
        if isinstance(key_val, str) and key_val.strip():
            config.extra_keys[vendor] = key_val.strip()
    if isinstance(ui_settings.get("provider"), str) and ui_settings["provider"]:
        config.provider = ui_settings["provider"]
    if isinstance(ui_settings.get("mode"), str):
        try:
            config.mode = ExecutionMode(ui_settings["mode"])
        except ValueError:
            pass
    if isinstance(ui_settings.get("effort"), str) and ui_settings["effort"] in ("low", "medium", "high", "max"):
        config.effort = ui_settings["effort"]
    if isinstance(ui_settings.get("cursor_pace"), str):
        config.cursor_pace = ui_settings["cursor_pace"]
    if isinstance(ui_settings.get("ask_before_foreground"), bool):
        config.ask_before_foreground = ui_settings["ask_before_foreground"]
    if isinstance(ui_settings.get("speak_replies"), bool):
        config.speak_replies = ui_settings["speak_replies"]
    if isinstance(ui_settings.get("listen_for_steers"), bool):
        config.listen_for_steers = ui_settings["listen_for_steers"]
    if isinstance(ui_settings.get("mcp_http_enabled"), bool):
        config.mcp_http_enabled = ui_settings["mcp_http_enabled"]
    if isinstance(ui_settings.get("mcp_http_port"), int):
        config.mcp_http_port = ui_settings["mcp_http_port"]
    if isinstance(ui_settings.get("mcp_token"), str):
        config.mcp_token = ui_settings["mcp_token"]
    # Self-heal: if mcp_http_enabled was toggled on without a token (or with reserved port 8766),
    # generate & persist a Bearer token + valid port immediately so it starts cleanly!
    if config.mcp_http_enabled and not config.mcp_token.strip():
        ui_settings = save_ui_settings({"mcp_http_enabled": True, "mcp_http_port": config.mcp_http_port}, config)
    if isinstance(ui_settings.get("stt"), str):
        config.stt = ui_settings["stt"]
    if isinstance(ui_settings.get("stt_language"), str):
        config.stt_language = ui_settings["stt_language"]
    if isinstance(ui_settings.get("mic_device"), str):
        config.mic_device = ui_settings["mic_device"]
    if isinstance(ui_settings.get("tts"), str):
        config.tts = ui_settings["tts"]

    frames = FrameRingBuffer(maxlen=6)
    # Screen frames are captured fresh on demand per turn (`capture_frame_now`), avoiding
    # continuous idle screen grabbing (which burned ~15-25% CPU + Windows DWM locks at 1.5 FPS).

    memory = hub.memory if hub is not None else LocalMemory()
    memory.prime()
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
    mic = MicRecorder(preferred_device=config.mic_device)
    mic_task: asyncio.Task[None] | None = None
    approval_mic = MicRecorder(preferred_device=config.mic_device)
    approval_mic_task: asyncio.Task[None] | None = None
    incoming_voice_task: asyncio.Task[None] | None = None
    voice_session_active = False
    voice_finish_requested = False
    manual_steer_requested = False
    external_voice_listening = False
    steer_capture: asyncio.Future[None] | None = None
    steer_wake_event = asyncio.Event()
    installing_vendors: set[str] = set()
    login_watch_task: asyncio.Task[None] | None = None
    pcm_buffer = bytearray()

    async def emit(event_type: str, data: dict[str, Any]) -> None:
        if event_type == "voice.listening":
            loop.update_voice_listening(bool(data.get("active")))
            if not loop.voice_listening:
                loop.mic_level = 0.0
        elif event_type == "voice.level" and loop.voice_listening:
            loop.mic_level = float(data.get("level") or 0.0)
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

    loop = SkyfallLoop(config=config, emit=emit, driver=driver, frames=frames, memory=memory)
    loop.circle_tracker.start()
    loop.schedule_idle_cursor()
    if hub is not None:
        hub.register_loop(loop)
        await hub.sync_mcp_http()

    def stop_voice_capture() -> None:
        nonlocal voice_session_active, voice_finish_requested, manual_steer_requested, external_voice_listening
        voice_session_active = False
        voice_finish_requested = False
        manual_steer_requested = False
        external_voice_listening = False
        steer_wake_event.set()
        mic.request_stop()
        approval_mic.request_stop()
        pcm_buffer.clear()
        current = asyncio.current_task()
        for pending in (mic_task, approval_mic_task, incoming_voice_task):
            if pending is not None and pending is not current and not pending.done():
                pending.cancel()

    loop.on_cancel = stop_voice_capture

    async def pause_for_steer() -> None:
        nonlocal steer_capture
        if steer_capture is None or steer_capture.done():
            steer_capture = await loop.pause_for_voice_steer()

    async def finish_steer_capture() -> None:
        nonlocal steer_capture
        capture, steer_capture = steer_capture, None
        await loop.finish_voice_steer(capture)

    async def _on_global_double_esc() -> None:
        await loop.cancel(reason="global_double_escape")
        await emit("ui.hide_bar", {"reason": "global_double_escape"})

    esc_watcher = DoubleEscapeWatcher(_on_global_double_esc)
    # On Windows, the Tauri desktop host owns a passive WH_KEYBOARD_LL double-Escape hook.
    # Avoid running a second GetAsyncKeyState poller in Python when hosted by Tauri so
    # the two processes never race on Win32's globally-cleared GetAsyncKeyState LSB!
    if not (sys.platform == "win32" and os.environ.get("SKYFALL_DESKTOP_VERSION")):
        esc_watcher.start()

    async def prewarm_provider(spec: str) -> None:
        try:
            provider = create_provider(spec, config)
            if prewarm := getattr(provider, "prewarm", None):
                await prewarm()
        except Exception:
            pass

    async def ensure_provider_cli_task(vendor: str) -> None:
        v = vendor.strip().lower()
        if v not in AUTO_INSTALLABLE_VENDORS or v in installing_vendors:
            return
        installing_vendors.add(v)
        try:
            async def _on_cli_prog(payload: dict[str, Any]) -> None:
                await emit("provider.cli.progress", payload)

            res = await install_provider_cli(v, config, on_progress=_on_cli_prog)
            await emit("diagnostics.state", await build_diagnostics())
            if res.get("stage") == "done":
                cat = await list_models_for_vendor(v, config)
                await emit("models.state", cat.to_dict())
                asyncio.create_task(prewarm_provider(loop.provider_spec))
        finally:
            installing_vendors.discard(v)

    async def _deferred_stt_prewarm() -> None:
        # Let the initial WS handshake & any immediate shortcut settle before loading ~150MB ONNX DLLs
        await asyncio.sleep(0.5)
        await stt.prewarm()

    asyncio.create_task(prewarm_provider(config.provider))
    asyncio.create_task(_deferred_stt_prewarm())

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

    diag_cache: dict[str, Any] | None = None
    diag_cache_ts: float = 0.0
    diag_task: asyncio.Task[None] | None = None

    async def build_diagnostics(*, refresh_audio: bool = False) -> dict[str, Any]:
        nonlocal diag_cache, diag_cache_ts
        providers_map = await discover_all_providers(config)
        monitors = await asyncio.to_thread(list_monitors)
        payload = {
            "platform": config.platform,
            "provider": loop.provider_spec,
            "effort": config.effort,
            "mode": loop.mode.value,
            "driver_connected": driver_ok,
            "cua_permissions_pending": driver.permissions_pending,
            "monitors": [
                {
                    "index": m.index,
                    "left": m.left,
                    "top": m.top,
                    "width": m.width,
                    "height": m.height,
                    "is_primary": m.is_primary,
                    "position_hint": m.position_hint,
                }
                for m in monitors
            ],
            "cua_driver_path": find_cua_driver(config.cua_driver_bin) or "",
            "agy_cli_path": find_agy(config.agy_bin) or "",
            "codex_cli_path": find_codex(config.codex_bin) or "",
            "skyfall_brain_path": _resolve_brain_cli_path(),
            "mcp_http_running": hub.mcp_http_running if hub is not None else False,
            "mcp_http_url": hub.mcp_http_url if hub is not None else f"http://127.0.0.1:{int(config.mcp_http_port or 8767)}/mcp",
            "mcp_http_error": hub.mcp_error if hub is not None else "",
            "mic_backend": detect_mic_backend() or "",
            "mic_devices": await asyncio.to_thread(list_audio_inputs, refresh=refresh_audio),
            "voice_models": voice_models_status(),
            "providers": providers_map,
            "keys_present": {
                v: bool(config.api_key(v))
                for v in ("gemini", "openai", "anthropic", "openrouter", "deepseek", "vercel", "cartesia")
            },
        }
        diag_cache = payload
        diag_cache_ts = time.monotonic()
        return payload

    def schedule_diagnostics(*, force: bool = False, refresh_audio: bool = False) -> None:
        """Emit diagnostics asynchronously so slow CLI probes (~900ms on Windows) NEVER block
        the WebSocket message loop (delaying shortcuts/voice start or tripping keepalive pings)."""
        nonlocal diag_task
        now = time.monotonic()
        if not force and not refresh_audio and diag_cache is not None and (now - diag_cache_ts) < 4.0:
            asyncio.create_task(emit("diagnostics.state", diag_cache))
            return
        if diag_task is not None and not diag_task.done() and not refresh_audio:
            return

        async def _run_diag() -> None:
            try:
                await emit("diagnostics.state", await build_diagnostics(refresh_audio=refresh_audio))
            except Exception:
                pass

        diag_task = asyncio.create_task(_run_diag())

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
    schedule_diagnostics(force=True)
    await emit("updater.state", updater.status.to_dict())
    await loop.emit("cursor.state", {"state": CursorState.IDLE.value, "label": ""})

    def _can_auto_steer_voice() -> bool:
        if not config.listen_for_steers:
            return False
        if not mic.backend:
            return False
        spec = (stt.spec or "").lower()
        if spec.startswith("openai:"):
            return bool(config.api_key("openai"))
        if spec == "whisper-local":
            return True
        vm = voice_models_status()
        return bool(vm.get("stt_ready"))

    async def _start_native_mic_session(*, start_turn: int = 0, manual_steer: bool = False) -> None:
        nonlocal voice_session_active, voice_finish_requested, manual_steer_requested, mic_task
        if mic_task and not mic_task.done() and not voice_session_active:
            await emit("voice.listening", {"active": False, "status": ""})
            return
        if voice_finish_requested:
            return
        if manual_steer:
            manual_steer_requested = True
            steer_wake_event.set()
            await pause_for_steer()
        if mic_task and not mic_task.done():
            return
        voice_session_active = True

        async def _run_native_mic() -> None:
            nonlocal voice_session_active, voice_finish_requested, manual_steer_requested
            turn = start_turn
            empty_initial_retries = 0
            try:
                while voice_session_active and not voice_finish_requested:
                    active_task = loop.active_task
                    if active_task is not None and not active_task.done():
                        # Only keep the mic open while working if auto-steer is enabled in Settings
                        # OR the user explicitly pressed the listen shortcut/button to steer!
                        if not config.listen_for_steers and not manual_steer_requested:
                            steer_wake_event.clear()
                            wake_task = asyncio.create_task(steer_wake_event.wait())
                            try:
                                await asyncio.wait(
                                    {active_task, wake_task},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                            finally:
                                if not wake_task.done():
                                    wake_task.cancel()
                            if not voice_session_active:
                                break
                            if active_task.done() and not manual_steer_requested:
                                await loop.tts.wait_until_done()
                                if not voice_session_active:
                                    break
                                await asyncio.sleep(0.25)
                                turn += 1
                            continue

                        # CONCURRENT STEERING MODE (auto-steer ON or user pressed shortcut while working!)
                        is_manual = manual_steer_requested
                        await loop.tts.wait_until_done()
                        if not voice_session_active or voice_finish_requested:
                            break
                        await emit(
                            "voice.listening",
                            {"active": True, "status": "Listening to steer…", "steering": True},
                        )
                        if voice_finish_requested:
                            break

                        def _wake_on_task_done(_t: asyncio.Task[None]) -> None:
                            if steer_capture is None and not manual_steer_requested:
                                mic.request_stop()

                        if not is_manual:
                            active_task.add_done_callback(_wake_on_task_done)
                        try:
                            async def _on_lvl_steer(lvl: float) -> None:
                                await emit("voice.level", {"level": lvl})

                            pcm = await mic.record(
                                on_level=_on_lvl_steer,
                                on_speech=pause_for_steer,
                                max_seconds=15.0 if is_manual else 45.0,
                                silence_seconds=0.80 if is_manual else 0.75,
                                no_speech_timeout=8.0 if is_manual else 0.0,
                                speech_threshold=0.0055 if is_manual else 0.018,
                                min_speech_ms=100.0 if is_manual else 180.0,
                                require_speech=True,
                            )
                        except Exception as exc:
                            await emit("bubble.transcript", {"text": f"Microphone error: {exc}", "final": True})
                            pcm = b""
                        finally:
                            active_task.remove_done_callback(_wake_on_task_done)
                            if is_manual:
                                manual_steer_requested = False

                        if not voice_session_active:
                            break
                        has_audio = len(pcm) >= 3200
                        await emit("voice.listening", {"active": False, "steering": True, "processing": has_audio,
                                                       "status": "Transcribing…" if has_audio else ""})
                        if has_audio:
                            await pause_for_steer()
                            try:
                                async with asyncio.timeout(18.0):
                                    heard = (await stt.transcribe(pcm)).strip()
                            except Exception as exc:
                                heard = ""
                                await emit("bubble.transcript",
                                           {"text": f"Speech error: {exc or 'Transcription timed out'}", "final": True})
                            if voice_session_active and heard:
                                if is_manual or _is_meaningful_steer(heard):
                                    await loop.accept_voice_transcript(heard)
                                else:
                                    await emit("bubble.transcript", {"text": heard, "final": True})
                        await finish_steer_capture()
                        await emit("voice.listening", {"active": False, "status": ""})
                        if active_task.done():
                            # Task finished -> wait for TTS, then open 3s follow-up listening!
                            await loop.tts.wait_until_done()
                            if not voice_session_active:
                                break
                            await asyncio.sleep(0.25)
                            turn += 1
                        elif has_audio:
                            await asyncio.sleep(0.25)
                        continue

                    # IDLE / FOLLOW-UP MODE (8s initial wait, 3.0s follow-up silence timeout)
                    is_followup = turn > 0
                    status_label = "Listening for follow-up…" if is_followup else "Listening…"
                    await emit(
                        "voice.listening",
                        {"active": True, "status": status_label, "followup": is_followup},
                    )
                    await loop.emit("cursor.state", {"state": CursorState.LISTENING.value, "label": "Listening"})
                    if voice_finish_requested:
                        break
                    preview: asyncio.Task[str] | None = None

                    async def preview_transcript(audio: bytes, sample_rate: int) -> str:
                        text = (await stt.transcribe(audio, sample_rate)).strip()
                        if voice_session_active and text and preview is asyncio.current_task():
                            await emit("bubble.transcript", {"text": text, "final": False})
                        return text

                    def on_pause(audio: bytes, sample_rate: int) -> None:
                        nonlocal preview
                        if preview is not None:
                            if not preview.done():
                                preview.cancel()
                            elif not preview.cancelled():
                                preview.exception()  # Discard the result from an interrupted pause.
                        preview = asyncio.create_task(preview_transcript(audio, sample_rate)) if audio else None

                    async def read_voice() -> str | None:
                        async def on_level(lvl: float) -> None:
                            await emit("voice.level", {"level": lvl})

                        try:
                            pcm = await mic.record(
                                on_level=on_level,
                                on_pause=on_pause if stt.spec.startswith(("parakeet:", "canary:", "whisper:")) else None,
                                max_seconds=15.0,
                                silence_seconds=1.35,
                                no_speech_timeout=3.0 if is_followup else 8.0,
                                speech_threshold=0.0055,
                                min_speech_ms=80.0,
                                require_speech=True,
                            )
                            if not voice_session_active or len(pcm) < 3200:
                                return None
                            await emit("voice.listening", {"active": False, "processing": True, "status": "Transcribing…"})
                            async with asyncio.timeout(18.0):
                                if preview is not None:
                                    try:
                                        if text := await preview:
                                            return text
                                    except Exception:
                                        pass  # Fall back to the final clip if the local preview was unavailable.
                                return (await stt.transcribe(pcm)).strip()
                        finally:
                            if preview is not None:
                                if not preview.done():
                                    preview.cancel()
                                elif not preview.cancelled():
                                    preview.exception()

                    try:
                        heard = await read_voice()
                    except ModuleNotFoundError:
                        msg_note = (
                            "Voice captured — install offline voice models in Settings → Voice "
                            "or choose OpenAI STT."
                        )
                        await emit("bubble.transcript", {"text": msg_note, "final": True})
                        await emit("bubble.stream", {"text": msg_note, "streaming": False})
                        break
                    except Exception as exc:
                        await emit("bubble.transcript", {"text": f"Speech error: {exc}", "final": True})
                        break

                    if not voice_session_active or heard is None:
                        break
                    if not heard:
                        # On the initial listen turn, don't abruptly drop the session if a brief
                        # tap/breath produced an empty transcript — keep listening cleanly!
                        if not is_followup and empty_initial_retries < 2:
                            empty_initial_retries += 1
                            continue
                        break
                    empty_initial_retries = 0

                    await emit("voice.listening", {"active": False, "status": ""})
                    # Start utterance non-blocking and debounce 250ms before opening steering mic
                    # so trailing breath/room reverb from this utterance never triggers a phantom steer!
                    await loop.accept_voice_transcript(heard)
                    await finish_steer_capture()
                    await asyncio.sleep(0.25)
                    turn += 1
            finally:
                voice_session_active = False
                voice_finish_requested = False
                manual_steer_requested = False
                await finish_steer_capture()
                await emit("voice.listening", {"active": False, "status": ""})
                if not loop.is_busy:
                    await loop.emit("cursor.state", {"state": CursorState.IDLE.value, "label": ""})

        mic_task = asyncio.create_task(_run_native_mic())

    async def _maybe_auto_listen_for_steer(task: asyncio.Task[None] | None) -> None:
        if task is None or not _can_auto_steer_voice():
            return
        await asyncio.sleep(0.18)
        if not task.done() and not (mic_task and not mic_task.done()):
            await _start_native_mic_session(start_turn=1)

    async def accept_external_voice(text: str, clip: bytes, pointer_x: int | None, pointer_y: int | None) -> None:
        try:
            if clip:
                await emit("voice.listening", {"active": False, "processing": True, "status": "Transcribing…"})
                async with asyncio.timeout(18.0):
                    text = await stt.transcribe(clip)
            if text.strip():
                await loop.accept_voice_transcript(text, pointer_x=pointer_x, pointer_y=pointer_y)
            elif clip:
                await emit("bubble.transcript", {"text": "No speech recognized.", "final": True})
        except Exception as exc:
            await emit("bubble.transcript", {"text": f"Speech error: {exc or 'Transcription timed out'}", "final": True})
        finally:
            await finish_steer_capture()
            await emit("voice.listening", {"active": False, "status": ""})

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

            if mtype == "cursor.attach":
                loop.cursor_attached = True
            elif mtype == "cursor.arrived":
                loop.cursor_arrived(str(data.get("move_id") or ""))
            elif mtype == "guide.rendered":
                loop.guide_rendered(str(data.get("render_id") or ""), data)
            elif mtype == "input.text":
                text = str(data.get("text") or "").strip()
                if text:
                    prov_ov = str(data.get("provider_override") or "") or None
                    task = loop.start_utterance_background(
                        text,
                        pointer_x=data.get("pointer_x"),
                        pointer_y=data.get("pointer_y"),
                        provider_override=prov_ov,
                    )
                    if steer_capture is not None or external_voice_listening:
                        stop_voice_capture()
                        await finish_steer_capture()
                    if not prov_ov:
                        asyncio.create_task(_maybe_auto_listen_for_steer(task))
            elif mtype == "demo.run":
                text = str(data.get("text") or "How are you doing?").strip()
                asyncio.create_task(
                    loop.handle_utterance(
                        text,
                        provider_override="fake:demo",
                    )
                )
            elif mtype == "input.voice.start":
                listen_reason = str(data.get("reason") or "").strip().lower()
                if data.get("external"):
                    external_voice_listening = True
                    await pause_for_steer()
                    await emit("voice.listening", {"active": True, "steering": loop.is_busy,
                                                   "status": "Listening to steer…" if loop.is_busy else "Listening…"})
                elif listen_reason in ("confirm", "foreground") and mic_task and not mic_task.done():
                    # Concurrent steering mic is already listening (or will pick up the reply) when active!
                    if not mic.active:
                        if approval_mic_task and not approval_mic_task.done():
                            approval_mic.request_stop()

                        async def _run_approval_mic() -> None:
                            await emit("voice.listening", {"active": True, "status": "Say Allow or Cancel…", "followup": True})
                            try:
                                async def _on_lvl(lvl: float) -> None:
                                    await emit("voice.level", {"level": lvl})

                                pcm = await approval_mic.record(
                                    on_level=_on_lvl,
                                    max_seconds=8.0,
                                    silence_seconds=1.0,
                                    no_speech_timeout=6.0,
                                    speech_threshold=0.014,
                                    require_speech=True,
                                )
                                if pcm and len(pcm) >= 3200:
                                    heard = await stt.transcribe(pcm)
                                    if heard:
                                        if loop.has_pending_prompt:
                                            await loop.accept_voice_transcript(heard)
                                        else:
                                            await emit("bubble.transcript", {"text": heard, "final": True})
                            except Exception:
                                pass
                            finally:
                                await emit("voice.listening", {"active": False, "status": ""})

                        approval_mic_task = asyncio.create_task(_run_approval_mic())
                elif incoming_voice_task is None or incoming_voice_task.done():
                    external_voice_listening = False
                    await _start_native_mic_session(
                        start_turn=1 if loop.is_busy else 0,
                        manual_steer=loop.is_busy,
                    )
            elif mtype == "input.voice.stop":
                if data.get("discard"):
                    stop_voice_capture()
                    await finish_steer_capture()
                    await emit("voice.listening", {"active": False, "status": ""})
                elif voice_session_active:
                    # Finish the current utterance even if capture or transcription is still in progress.
                    voice_finish_requested = True
                    steer_wake_event.set()
                    mic.request_stop()
                    approval_mic.request_stop()
                elif approval_mic_task is not None and not approval_mic_task.done():
                    approval_mic.request_stop()
                elif incoming_voice_task is None or incoming_voice_task.done():
                    external_voice_listening = False
                    await finish_steer_capture()
                    await emit("voice.listening", {"active": False, "status": ""})
            elif mtype == "input.voice.partial":
                if not loop.is_busy:
                    await loop.emit("cursor.state", {"state": CursorState.LISTENING.value, "label": "Listening"})
                if txt := data.get("text"):
                    await emit("bubble.transcript", {"text": str(txt), "final": False})
            elif mtype == "input.voice.final":
                if incoming_voice_task is None or incoming_voice_task.done():
                    external_voice_listening = False
                    text = str(data.get("text") or "").strip()
                    clip = bytes(pcm_buffer) if not text else b""
                    pcm_buffer.clear()
                    await pause_for_steer()
                    incoming_voice_task = asyncio.create_task(
                        accept_external_voice(text, clip, data.get("pointer_x"), data.get("pointer_y"))
                    )
            elif mtype == "input.cancel":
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
                    asyncio.create_task(prewarm_provider(spec))
                    await emit("task.status", {"provider": spec})
            elif mtype == "settings.update":
                updated = save_ui_settings(data, config)
                if isinstance(updated.get("provider"), str):
                    loop.set_provider(updated["provider"])
                    if {"provider", "effort", "acp_command"} & data.keys():
                        chosen_vendor = updated["provider"].split(":", 1)[0].strip().lower()
                        if (
                            "provider" in data
                            and chosen_vendor in AUTO_INSTALLABLE_VENDORS
                            and not find_provider_cli(chosen_vendor, config)
                        ):
                            asyncio.create_task(ensure_provider_cli_task(chosen_vendor))
                        else:
                            asyncio.create_task(prewarm_provider(updated["provider"]))
                if isinstance(updated.get("mode"), str):
                    try:
                        loop.set_mode(ExecutionMode(updated["mode"]))
                    except ValueError:
                        pass
                loop.tts.backend = config.tts if config.speak_replies else "none"
                stt.spec = config.stt
                stt.language = config.stt_language
                if "stt" in data:
                    asyncio.create_task(stt.prewarm())
                mic.set_preferred_device(config.mic_device)
                approval_mic.set_preferred_device(config.mic_device)
                if "listen_for_steers" in data and config.listen_for_steers and loop.is_busy:
                    steer_wake_event.set()
                mcp_changed = bool({"mcp_http_enabled", "mcp_http_port", "regenerate_mcp_token"} & data.keys())
                if mcp_changed and hub is not None:
                    await hub.sync_mcp_http()
                await emit("settings.state", redact_settings_for_ui(updated))
                schedule_diagnostics(
                    force=bool(
                        {"provider", "api_keys", "stt", "tts", "mic_device", "mcp_http_enabled", "mcp_http_port", "regenerate_mcp_token"}
                        & data.keys()
                    )
                )
            elif mtype == "diagnostics.get":
                schedule_diagnostics(force=True, refresh_audio=True)
            elif mtype == "session.sync":
                cur_ui = load_ui_settings(config)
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
                await emit("settings.state", redact_settings_for_ui(cur_ui))
                await emit("task.status", {"activity": loop.cursor_activity})
                schedule_diagnostics(force=False)
                await emit("updater.state", updater.status.to_dict())
            elif mtype == "models.list":
                vendor = str(data.get("vendor") or "").strip().lower()
                if vendor:
                    async def _fetch_models(v: str) -> None:
                        res = await list_models_for_vendor(v, config)
                        await emit("models.state", res.to_dict())

                    asyncio.create_task(_fetch_models(vendor))
            elif mtype == "updater.check":
                asyncio.create_task(updater.check(on_progress=emit_updater))
            elif mtype == "updater.apply":
                asyncio.create_task(updater.apply(on_progress=emit_updater))
            elif mtype == "provider.install_cli":
                v = str(data.get("vendor") or "").strip().lower()
                if v:
                    asyncio.create_task(ensure_provider_cli_task(v))
            elif mtype == "provider.login_cli":
                v = str(data.get("vendor") or "").strip().lower()
                if v:
                    ok, msg_txt = launch_provider_login(v, config)
                    await emit(
                        "provider.cli.progress",
                        {"vendor": v, "active": False, "stage": "login" if ok else "error", "message": msg_txt},
                    )
                    if ok and v == "antigravity":
                        if login_watch_task and not login_watch_task.done():
                            login_watch_task.cancel()

                        async def _watch_agy_signin() -> None:
                            try:
                                for _ in range(72):
                                    await asyncio.sleep(2.5)
                                    res = await list_models_for_vendor("antigravity", config)
                                    if res.source == "live" and res.models:
                                        await emit("models.state", res.to_dict())
                                        await emit(
                                            "provider.cli.progress",
                                            {
                                                "vendor": "antigravity",
                                                "active": False,
                                                "stage": "signed_in",
                                                "message": f"Signed in to Google Antigravity ({res.note}).",
                                            },
                                        )
                                        schedule_diagnostics(force=True)
                                        asyncio.create_task(prewarm_provider(loop.provider_spec))
                                        return
                            except asyncio.CancelledError:
                                return
                            except Exception:
                                return

                        login_watch_task = asyncio.create_task(_watch_agy_signin())
            elif mtype == "voice.models.install":
                async def _install_voice_models() -> None:
                    ev_loop = asyncio.get_running_loop()
                    await emit("voice.models.progress", {"active": True, "stage": "start", "message": "Preparing offline STT & TTS models…"})

                    def _cb(stage: str, msg: str) -> None:
                        ev_loop.call_soon_threadsafe(
                            asyncio.create_task,
                            emit("voice.models.progress", {"active": stage != "done", "stage": stage, "message": msg}),
                        )

                    try:
                        await asyncio.to_thread(download_all_voice_models, stt_spec=config.stt or "parakeet:v3", on_progress=_cb)
                        await emit("voice.models.progress", {"active": False, "stage": "done", "message": "Offline STT & TTS models ready."})
                        asyncio.create_task(stt.prewarm())
                    except Exception as exc:
                        await emit("voice.models.progress", {"active": False, "stage": "error", "message": f"Download failed: {exc}"})
                    await emit("diagnostics.state", await build_diagnostics())

                asyncio.create_task(_install_voice_models())
            elif mtype == "confirm.reply":
                loop.resolve_confirm(str(data.get("id") or ""), bool(data.get("approved")))
            elif mtype == "foreground.reply":
                loop.resolve_foreground(str(data.get("id") or ""), str(data.get("scope") or "deny"))
    finally:
        if login_watch_task and not login_watch_task.done():
            login_watch_task.cancel()
        if hub is not None:
            hub.unregister_loop(loop)
        loop.workflows.cancel_lesson()
        loop.circle_tracker.stop()
        await esc_watcher.stop()
        mic.request_stop()
        approval_mic.request_stop()
        if mic_task and not mic_task.done():
            mic_task.cancel()
        if approval_mic_task and not approval_mic_task.done():
            approval_mic_task.cancel()
        if diag_task and not diag_task.done():
            diag_task.cancel()
        update_task.cancel()
        await loop.cancel("disconnect")
        await driver.close()


async def serve(config: Config) -> None:
    if sys.platform.startswith("linux"):
        # Keep AT-SPI IsEnabled active for CUA without ever flipping ScreenReaderEnabled/Orca.
        os.environ["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
    saved_ui = load_ui_settings(config)
    if isinstance(saved_ui.get("mcp_http_enabled"), bool):
        config.mcp_http_enabled = saved_ui["mcp_http_enabled"]
    if isinstance(saved_ui.get("mcp_http_port"), int):
        config.mcp_http_port = saved_ui["mcp_http_port"]
    if isinstance(saved_ui.get("mcp_token"), str):
        config.mcp_token = saved_ui["mcp_token"]
    if config.mcp_http_enabled and not config.mcp_token.strip():
        saved_ui = save_ui_settings({"mcp_http_enabled": True, "mcp_http_port": config.mcp_http_port}, config)

    updater = SkyfallUpdater()
    hub = BrainHub(config)
    await hub.sync_mcp_http()

    async def _route(ws: Any) -> None:
        req = getattr(ws, "request", None)
        path = str(getattr(req, "path", None) or getattr(ws, "path", "/v1/session") or "/v1/session").split("?", 1)[0]
        if path == "/v1/control":
            await handle_control(ws, hub)
        else:
            await handle_session(ws, config, updater, hub=hub)

    print(
        f"skyfall-brain listening on ws://{config.host}:{config.port}/v1/session "
        f"provider={config.provider} mode={config.mode.value}",
        flush=True,
    )
    try:
        async with websockets.serve(
            _route,
            config.host,
            config.port,
            max_size=16 * 1024 * 1024,
        ):
            await asyncio.Future()
    finally:
        await hub.close()
