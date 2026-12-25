"""Comprehensive unit & integration tests for Skyfall Brain."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from skyfall_brain.capture_gate import FrameRingBuffer
from skyfall_brain.commands import StreamLineParser, parse_line
from skyfall_brain.config import Config
from skyfall_brain.driver.cua_bridge import CuaDriverBridge
from skyfall_brain.instant import InstantMatcher
from skyfall_brain.loop import SkyfallLoop
from skyfall_brain.providers import create_provider
from skyfall_brain.providers.antigravity import ACPTransport, AntigravityProvider
from skyfall_brain.safety import assess
from skyfall_brain.types import ActionResult, ElementInfo, ExecutionMode, Message


def test_instant_matcher_scroll_and_repeat():
    m = InstantMatcher()
    hit = m.match("scroll down", platform="windows", pointer_x=500, pointer_y=400)
    assert hit is not None
    assert hit.lines == ["scroll 500 400 0 -360"]

    again = m.match("a little more", platform="windows", pointer_x=500, pointer_y=400)
    assert again is not None
    assert again.lines == ["scroll 500 400 0 -180"]

    tab_mac = m.match("next tab", platform="macos")
    assert tab_mac and tab_mac.lines == ["press cmd+tab"]

    tab_win = m.match("next tab", platform="windows")
    assert tab_win and tab_win.lines == ["press ctrl+tab"]

    # UI targets like "open orion dm" or "press the send button" must NEVER be hijacked by Tier 0!
    assert m.match("open orion dm", platform="linux") is None
    assert m.match("open discord", platform="linux") is None
    assert m.match("press the send button", platform="linux") is None

    from skyfall_brain.loop import _extract_live_say_preview

    assert _extract_live_say_preview("done") is None
    assert _extract_live_say_preview('say "Hello there"') == "Hello there"


def test_streaming_dsl_parser():
    p = StreamLineParser()
    out = []
    out.extend(p.feed('say "Looking at your screen"\ncl'))
    assert len(out) == 1 and out[0].op == "say" and out[0].args["text"] == "Looking at your screen"
    out.extend(p.feed("ick 320 180 left\npress #4\n"))
    assert len(out) == 3
    assert out[1].op == "click" and out[1].args["x"] == 320
    assert out[2].op == "press_el" and out[2].args["index"] == 4


def test_safety_guide_and_destructive_confirm():
    cmd_click = parse_line("click 100 100 left")
    assert cmd_click is not None
    assert assess(cmd_click, mode=ExecutionMode.GUIDE).decision == "deny"
    assert assess(cmd_click, mode=ExecutionMode.BACKGROUND).decision == "allow"

    pay_btn = ElementInfo(index=1, token="s1:1", role="button", label="Confirm Payment", x=200, y=200, width=80, height=30)
    cmd_el = parse_line("press #1")
    assert cmd_el is not None
    verdict = assess(cmd_el, mode=ExecutionMode.BACKGROUND, element=pay_btn)
    assert verdict.decision == "confirm"
    assert verdict.require_physical_click is True


class _FakeACPTransport(ACPTransport):
    """In-memory mock of `agy acp` JSON-RPC stdio server."""

    def __init__(self) -> None:
        self._in: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def send(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        if method == "initialize":
            await self._in.put({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"agentCapabilities": {"promptCapabilities": {"image": True}}},
            })
        elif method == "session/new":
            await self._in.put({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "sess-1"}})
        elif method == "session/prompt":
            sid = msg["params"]["sessionId"]
            for chunk in ['say "Hello from ', 'Antigravity!"\n', "move 400 300\n"]:
                await self._in.put({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}},
                    },
                })
            await self._in.put({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

    async def recv(self) -> dict[str, Any] | None:
        return await self._in.get()

    async def close(self) -> None:
        await self._in.put(None)


async def test_antigravity_acp_provider_streams_chunks():
    prov = AntigravityProvider(model="hydrogen", transport_factory=lambda _argv: _FakeACPTransport())
    chunks = []
    async for delta in prov.stream([Message("user", "say hi")]):
        chunks.append(delta)
    full = "".join(chunks)
    assert 'say "Hello from Antigravity!"' in full
    assert "move 400 300" in full


class _BackgroundNeedsForegroundDriver(CuaDriverBridge):
    """Simulates a window that returns `background_unavailable` until foreground is granted."""

    def __init__(self) -> None:
        super().__init__(dry_fallback=True)
        self.calls: list[tuple[str, str]] = []

    async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
        self.calls.append((cmd.op, delivery_mode))
        if cmd.op == "click" and delivery_mode == "background":
            return ActionResult(
                ok=False,
                route="background",
                effect="background_unavailable",
                needs_foreground=True,
                message="Window is occluded; allow foreground?",
            )
        return ActionResult(ok=True, route=delivery_mode, effect="confirmed")


async def test_loop_asks_foreground_and_retries_when_approved():
    events: list[tuple[str, dict[str, Any]]] = []
    cfg = Config(provider="fake:demo", mode=ExecutionMode.BACKGROUND, ask_before_foreground=True)
    driver = _BackgroundNeedsForegroundDriver()
    frames = FrameRingBuffer()

    loop_holder: list[SkyfallLoop] = []
    arrived: list[list[tuple[str, str]]] = []

    async def paint(move_id: str) -> None:
        await asyncio.sleep(0)
        arrived.append(driver.calls.copy())
        loop_holder[0].cursor_arrived(move_id)

    async def emit(ev: str, data: dict[str, Any]) -> None:
        events.append((ev, data))
        if ev == "cursor.move" and "move_id" in data:
            asyncio.create_task(paint(data["move_id"]))
        if ev == "foreground.request":
            # Hands-free voice approval: user simply says "Allow" instead of clicking!
            asyncio.create_task(loop_holder[0].handle_utterance("Allow"))

    loop = SkyfallLoop(config=cfg, emit=emit, driver=driver, frames=frames)
    loop_holder.append(loop)
    loop.cursor_attached = True

    await loop.handle_utterance("please test foreground click")

    assert ("click", "background") in driver.calls
    assert ("click", "foreground") in driver.calls
    ev_types = [e[0] for e in events]
    assert "foreground.request" in ev_types
    assert "voice.listen_request" in ev_types
    assert "bubble.stream" in ev_types
    assert "cursor.move" in ev_types
    assert ev_types.count("cursor.click_fx") == 1
    assert arrived == [[], [("click", "background")]]

    # Verify double-Esc / cancel returns straight to idle
    await loop.cancel("double_escape")
    assert events[-1] == ("cursor.state", {"state": "idle", "label": ""})


def test_provider_factory_builds_fake_and_local():
    cfg = Config()
    assert create_provider("fake:demo", cfg).name == "fake:demo"
    assert create_provider("ollama:qwen3-vl:2b", cfg).name == "ollama:qwen3-vl:2b"


def test_updater_semver_and_status():
    from skyfall_brain import __version__
    from skyfall_brain.updater import SkyfallUpdater, _parse_semver

    assert _parse_semver("v0.2.0") > _parse_semver("0.1.0")
    assert _parse_semver("1.0.0") > _parse_semver("0.9.9")
    upd = SkyfallUpdater()
    d = upd.status.to_dict()
    assert d["current_version"] == __version__
    assert d["install_kind"] in ("source", "release")


def test_parse_agy_models_and_catalog_fake():
    from skyfall_brain.providers.catalog import list_models_for_vendor, parse_agy_models_output

    table = """
    Fetching available models...
    gemini-4-hydrogen-low\tGemini Hydrogen (Low)
    gemini-helium-medium\tGemini Helium (Medium)
    gemini-4-neon-high\tGemini Neon (High)
    """
    parsed = parse_agy_models_output(table)
    assert [m.id for m in parsed] == [
        "gemini-4-hydrogen-low",
        "gemini-helium-medium",
        "gemini-4-neon-high",
    ]
    assert parsed[0].label == "Gemini Hydrogen (Low)"

    res = asyncio.run(list_models_for_vendor("fake", Config()))
    assert res.source == "live"
    assert res.models[0].id == "demo"


def test_demo_override_preserves_provider_and_mic_rms():
    from skyfall_brain.audio.mic import _pcm_rms
    from skyfall_brain.settings_store import load_ui_settings

    # Verify default listen shortcut is present
    ui = load_ui_settings(Config())
    assert ui["shortcuts"]["toggle_listen"] == "Control+Shift+L"

    # Verify PCM RMS helper on silence vs loud tone
    assert _pcm_rms(b"\x00\x00" * 160) == 0.0
    assert _pcm_rms((b"\x00\x20") * 160) > 0.2

    # Verify provider_override runs demo without mutating loop.provider_spec
    async def _run():
        cfg = Config(provider="antigravity:hydrogen", mode=ExecutionMode.BACKGROUND)
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()
        events = []

        async def emit(ev, data):
            events.append((ev, data))

        loop = SkyfallLoop(config=cfg, emit=emit, driver=driver, frames=frames)
        await loop.handle_utterance("show me guide mode", provider_override="fake:demo")
        assert loop.provider_spec == "antigravity:hydrogen"
        assert any(ev == "guide.draw" for ev, _ in events)
        assert any(ev == "bubble.stream" for ev, _ in events)

    asyncio.run(_run())


def test_discover_all_providers_covers_every_vendor():
    from skyfall_brain.providers import SUPPORTED_VENDORS
    from skyfall_brain.providers.discovery import discover_all_providers

    cfg = Config()
    cfg.extra_keys["openai"] = "sk-test"
    found = asyncio.run(discover_all_providers(cfg))
    for vendor in SUPPORTED_VENDORS:
        assert vendor in found
        assert "ready" in found[vendor] and "detail" in found[vendor]
    assert found["openai"]["ready"] is True
    assert found["fake"]["ready"] is True


def test_voice_models_discovery_finds_bundled_files(tmp_path):
    from skyfall_brain.audio.models import (
        KOKORO_MODEL_FILENAME,
        KOKORO_VOICES_FILENAME,
        find_kokoro_paths,
        find_stt_model_dir,
        voice_models_status,
    )

    stt_dir = tmp_path / "stt" / "nemo-parakeet-tdt-0.6b-v3"
    stt_dir.mkdir(parents=True)
    (stt_dir / "encoder-model.int8.onnx").write_bytes(b"onnx")

    tts_dir = tmp_path / "tts" / "kokoro"
    tts_dir.mkdir(parents=True)
    (tts_dir / KOKORO_MODEL_FILENAME).write_bytes(b"kokoro")
    (tts_dir / KOKORO_VOICES_FILENAME).write_bytes(b"voices")

    assert find_stt_model_dir("parakeet:v3", models_dir=tmp_path) == stt_dir
    assert find_kokoro_paths(models_dir=tmp_path) == (
        tts_dir / KOKORO_MODEL_FILENAME,
        tts_dir / KOKORO_VOICES_FILENAME,
    )
    status = voice_models_status(models_dir=tmp_path)
    assert status["stt_ready"] is True
    assert status["tts_ready"] is True


def test_codex_and_antigravity_isolate_user_plugins_and_screen_reader(monkeypatch):
    from skyfall_brain.providers import chatgpt
    from skyfall_brain.providers.antigravity import AntigravityProvider

    monkeypatch.setattr(chatgpt, "_detect_codex_exec_flags", lambda _exe: {"--ignore-user-config", "--ignore-rules"})
    p = chatgpt.ChatGPTCodexProvider(model="gpt-5.4", effort="low")
    argv = p._build_argv("/usr/local/bin/codex", ["desktop-1.jpg"])
    assert "--ignore-user-config" in argv
    assert "--ignore-rules" in argv
    assert 'approval_policy="never"' in argv
    assert 'model_reasoning_effort="low"' in argv

    monkeypatch.setattr(chatgpt, "_detect_codex_exec_flags", lambda _exe: set())
    argv_old = p._build_argv("/usr/local/bin/codex")
    assert "mcp_servers={}" in argv_old

    agy = AntigravityProvider("hydrogen", transport_factory=lambda _a: None)  # type: ignore[arg-type]
    assert "--include-default-customizations=false" in agy._build_argv()


def test_collapse_effort_variants_dedupes_only_effort_suffixes():
    from skyfall_brain.providers.catalog import ModelEntry, collapse_effort_variants

    entries = [
        ModelEntry("gemini-4-carbon-high", "Gemini Carbon (High)"),
        ModelEntry("gemini-4-carbon-low", "Gemini Carbon (Low)"),
        ModelEntry("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
        ModelEntry("gemini-helium-medium", "Gemini Helium (Medium)"),
        ModelEntry("orchestrator-neon", "Orchestrator (Neon)"),
        ModelEntry("orchestrator-carbon", "Orchestrator (Carbon)"),
    ]
    collapsed = collapse_effort_variants(entries)
    assert [(m.id, m.label) for m in collapsed] == [
        ("gemini-4-carbon", "Gemini Carbon"),
        ("gemini-helium", "Gemini Helium"),
        ("orchestrator-neon", "Orchestrator (Neon)"),
        ("orchestrator-carbon", "Orchestrator (Carbon)"),
    ]
