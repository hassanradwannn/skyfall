"""Comprehensive unit & integration tests for Skyfall Brain."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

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


async def test_loop_asks_foreground_and_retries_when_approved(monkeypatch):
    from skyfall_brain import loop as loop_mod
    monkeypatch.setattr(loop_mod, "_get_os_cursor_pos", lambda: None)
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


def test_demo_override_preserves_provider_and_mic_rms(monkeypatch, tmp_path):
    from skyfall_brain import settings_store
    from skyfall_brain.audio.mic import _pcm_rms

    # Verify default listen shortcut is present regardless of local user overrides
    monkeypatch.setattr(settings_store, "settings_json_path", lambda: tmp_path / "settings.json")
    ui = settings_store.load_ui_settings(Config())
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


def test_parse_bare_done_scroll_variants_and_zoom():
    done_cmd = parse_line("done")
    assert done_cmd is not None and done_cmd.op == "done" and not done_cmd.is_acting

    z_in = parse_line("zoom in")
    assert z_in is not None and z_in.op == "zoom" and z_in.args == {"direction": "in", "steps": 1}
    assert z_in.is_acting is True
    assert assess(z_in, mode=ExecutionMode.GUIDE).decision == "deny"
    assert assess(z_in, mode=ExecutionMode.DRIVE).decision == "allow"

    z_out = parse_line("zoom out 3")
    assert z_out is not None and z_out.args == {"direction": "out", "steps": 3}

    z_xy = parse_line("zoom in 500 400 2")
    assert z_xy is not None and z_xy.args == {"direction": "in", "steps": 2, "x": 500, "y": 400}

    z_steps_xy = parse_line("zoom in 2 500 400")
    assert z_steps_xy is not None and z_steps_xy.args == {"direction": "in", "steps": 2, "x": 500, "y": 400}

    z_xy_only = parse_line("zoom out 500 400")
    assert z_xy_only is not None and z_xy_only.args == {"direction": "out", "steps": 1, "x": 500, "y": 400}

    z_reset = parse_line("zoom reset")
    assert z_reset is not None and z_reset.args == {"direction": "reset", "steps": 1}

    s_dir = parse_line("scroll 500 500 down 4")
    assert s_dir is not None and s_dir.op == "scroll" and s_dir.args["dy"] == -480

    s_bare = parse_line("scroll up 2")
    assert s_bare is not None and s_bare.op == "scroll" and s_bare.args == {"x": None, "y": None, "dx": 0, "dy": 240}

    m_num = parse_line("monitor 2")
    assert m_num is not None and m_num.op == "monitor" and m_num.args == {"index": 2}
    m_hint = parse_line("monitor left")
    assert m_hint is not None and m_hint.op == "monitor" and m_hint.args == {"hint": "left"}
    m_prim = parse_line("monitor primary")
    assert m_prim is not None and m_prim.op == "monitor" and m_prim.args == {"index": 1}

    m = InstantMatcher()
    assert m.match("zoom in") and m.match("zoom in").lines == ["zoom in"]
    assert m.match("zoom out") and m.match("zoom out").lines == ["zoom out"]
    assert m.match("reset zoom") and m.match("reset zoom").lines == ["zoom reset"]


def test_multistep_workflow_loop_reobserves_until_done(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_AFTER_WAIT_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)

    class _ScriptedMultiStepProvider:
        name = "scripted:multi"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls: list[list[Message]] = []
            self._scripts = [
                "click 200 150 left\n",
                'type "demo-folder"\npress enter\n',
                "click 700 600 left\ndone\n",
            ]

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            idx = len(self.calls)
            self.calls.append(list(messages))
            self.timing.mark_headers()
            self.timing.mark_token()
            yield self._scripts[idx]
            self.timing.mark_done()

    prov = _ScriptedMultiStepProvider()
    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: prov)

    async def _run():
        cfg = Config(provider="scripted:multi", mode=ExecutionMode.DRIVE)
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()
        events: list[tuple[str, dict[str, Any]]] = []

        async def emit(ev, data):
            events.append((ev, data))

        sky = SkyfallLoop(config=cfg, emit=emit, driver=driver, frames=frames)
        await sky.handle_utterance("create a new folder and open it")
        assert len(prov.calls) == 3
        assert "Step 1 completed." in prov.calls[1][-1].content
        assert "click 200 150 left -> ok" in prov.calls[1][-1].content
        assert "Step 2 completed." in prov.calls[2][-1].content
        assert [op for op, _ in driver.calls] == ["click", "type", "press", "click"]
        assert len(sky._session_history) == 2

    asyncio.run(_run())


def test_single_step_and_chat_finish_in_one_step(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)

    class _OneShotProvider:
        name = "scripted:one"
        supports_images = False
        supports_audio_in = False

        def __init__(self, reply: str) -> None:
            self.reply = reply
            self.timing = StreamTiming()
            self.count = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.count += 1
            self.timing.mark_headers()
            self.timing.mark_token()
            yield self.reply
            self.timing.mark_done()

    async def _run():
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()

        async def emit(_ev, _data):
            pass

        # 1. Single action with bare `done` runs only once
        p1 = _OneShotProvider("click 100 100 left\ndone\n")
        monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: p1)
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=frames)
        await sky.handle_utterance("click once")
        assert p1.count == 1

        # 2. Conversational `say` without `done` runs only once
        p2 = _OneShotProvider('say "Just answering your question."')
        monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: p2)
        await sky.handle_utterance("what are you?")
        assert p2.count == 1

    asyncio.run(_run())


def test_session_context_persists_until_double_esc_and_resets_warm_acp(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers import antigravity as agy_mod
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)

    class _RecordingProvider:
        name = "scripted:ctx"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.seen: list[list[Message]] = []

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.seen.append(list(messages))
            self.timing.mark_headers()
            self.timing.mark_token()
            yield 'say "Got it."\ndone\n'
            self.timing.mark_done()

    prov = _RecordingProvider()
    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: prov)

    async def _run():
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()

        async def emit(_ev, _data):
            pass

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=frames)
        agy_mod._WARM_SESSIONS[(("agy", "acp"), "hydrogen", "low")] = "warm-sid-1"
        agy_mod._WARM_PROMPTED.add((("agy", "acp"), "warm-sid-1"))

        await sky.handle_utterance("open the reports folder")
        # Regular stop must NOT wipe session history
        await sky.cancel("bar_stop")
        assert len(sky._session_history) == 2

        await sky.handle_utterance("now zoom in on it")
        # Turn 2 sees Turn 1 in history!
        turn2_texts = [m.content for m in prov.seen[1]]
        assert any("open the reports folder" in t for t in turn2_texts)

        # Double-Esc MUST wipe session history AND drop warm ACP session IDs!
        await sky.cancel("double_escape")
        assert sky._session_history == []
        assert agy_mod._WARM_SESSIONS == {}
        assert agy_mod._WARM_PROMPTED == set()

        await sky.handle_utterance("brand new topic")
        turn3_texts = [m.content for m in prov.seen[2]]
        assert not any("open the reports folder" in t for t in turn3_texts)
        assert not any("now zoom in on it" in t for t in turn3_texts)

    asyncio.run(_run())


def test_release_asset_picks_correct_os_capsule():
    from skyfall_brain.updater import _release_asset

    assets = [
        {"name": "Skyfall_0.2.20_amd64.AppImage"},
        {"name": "Skyfall_0.2.20_amd64.deb"},
        {"name": "Skyfall_0.2.20_linux-x64-capsule.tar.gz"},
        {"name": "Skyfall_0.2.20_x64-setup.exe"},
        {"name": "Skyfall_0.2.20_x64_en-US.msi"},
        {"name": "Skyfall_0.2.20_windows-x64-capsule.zip"},
        {"name": "Skyfall_0.2.20_universal.dmg"},
        {"name": "Skyfall_0.2.20_macos-universal-capsule.tar.gz"},
    ]
    kind_win, asset_win = _release_asset(assets, "windows", "AMD64", False)
    assert kind_win == "capsule_win" and asset_win["name"] == "Skyfall_0.2.20_windows-x64-capsule.zip"

    kind_lin, asset_lin = _release_asset(assets, "linux", "x86_64", False)
    assert kind_lin == "capsule_linux" and asset_lin["name"] == "Skyfall_0.2.20_linux-x64-capsule.tar.gz"

    kind_ai, asset_ai = _release_asset(assets, "linux", "x86_64", True)
    assert kind_ai == "appimage" and asset_ai["name"] == "Skyfall_0.2.20_amd64.AppImage"

    kind_mac_arm, asset_mac_arm = _release_asset(assets, "darwin", "arm64", False)
    assert kind_mac_arm == "capsule_macos" and asset_mac_arm["name"] == "Skyfall_0.2.20_macos-universal-capsule.tar.gz"

    kind_mac_x64, asset_mac_x64 = _release_asset(assets, "darwin", "x86_64", False)
    assert kind_mac_x64 == "capsule_macos" and asset_mac_x64["name"] == "Skyfall_0.2.20_macos-universal-capsule.tar.gz"


def test_linux_updater_command_env_never_triggers_orca(monkeypatch):
    from skyfall_brain import updater

    monkeypatch.setattr(updater.sys, "platform", "linux")
    env = updater._command_env()
    assert env.get("CUA_DRIVER_RS_A11Y_ADVERTISE_MODE") == "is_enabled_only"


def test_cua_bridge_supports_both_073_and_086_surfaces(monkeypatch):
    from types import SimpleNamespace
    from skyfall_brain.driver import cua_bridge

    # 0.73.x surface has `hotkey`
    b73 = CuaDriverBridge(dry_fallback=True)
    b73._tools = {"click", "hotkey", "press_key", "scroll", "get_screen_size", "set_agent_cursor_enabled"}
    tool, args = b73._hotkey_call(["ctrl", "="], {"session": "s1"})
    assert tool == "hotkey" and args == {"session": "s1", "keys": ["ctrl", "="]}

    # 0.86.0+ surface merges `hotkey` into `press_key` with `modifiers`
    b86 = CuaDriverBridge(dry_fallback=True)
    b86._tools = {"click", "press_key", "scroll", "set_agent_cursor"}
    tool, args = b86._hotkey_call(["ctrl", "shift", "p"], {"session": "s1"})
    assert tool == "press_key" and args == {"session": "s1", "key": "p", "modifiers": ["ctrl", "shift"]}
    tool_s, args_s = b86._hotkey_call(["enter"], {"session": "s1"})
    assert tool_s == "press_key" and args_s == {"session": "s1", "key": "enter"}

    # Nested 0.86.0+ refusal error parsing & flat 0.73.x error parsing
    code_new, msg_new = cua_bridge._extract_error_info({
        "isError": True,
        "structuredContent": {
            "status": "refused",
            "refusal": {"code": "background_unavailable", "message": "Window blocks background input"},
        },
    })
    assert code_new == "background_unavailable" and "blocks background" in msg_new

    code_old, msg_old = cua_bridge._extract_error_info({
        "isError": True,
        "structuredContent": {"code": "background_unavailable", "suggestion": "Retry in foreground"},
    })
    assert code_old == "background_unavailable" and "foreground" in msg_old

    # Dynamic --legacy-mcp detection
    cua_bridge._CUA_MCP_FLAGS_CACHE.clear()
    monkeypatch.setattr(
        cua_bridge.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(stdout="  --legacy-mcp  List the full registry", stderr=""),
    )
    expected_086 = ["--legacy-mcp"] if cua_bridge.sys.platform == "darwin" else ["--legacy-mcp", "--no-overlay"]
    assert cua_bridge._detect_cua_mcp_flags("/fake/cua-driver-086") == expected_086

    cua_bridge._CUA_MCP_FLAGS_CACHE.clear()
    monkeypatch.setattr(
        cua_bridge.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(stdout="  --no-overlay  Disable overlay", stderr=""),
    )
    assert cua_bridge._detect_cua_mcp_flags("/fake/cua-driver-073") == ["--no-overlay"]


def test_unlimited_steps_and_sliding_5_step_context_trim(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.capture import MonitorInfo
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_AFTER_WAIT_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)
    monkeypatch.setattr(loop_mod, "list_monitors", lambda: [MonitorInfo(1, 0, 0, 1920, 1080, True, "primary")])

    class _LongGameProvider:
        name = "scripted:chess"
        supports_images = False
        supports_audio_in = False

        def __init__(self, total_steps: int = 18) -> None:
            self.timing = StreamTiming()
            self.total_steps = total_steps
            self.calls: list[list[Message]] = []

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            step = len(self.calls) + 1
            self.calls.append(list(messages))
            self.timing.mark_headers()
            self.timing.mark_token()
            if step < self.total_steps:
                yield f"click {100 + step * 20} 500 left\n"
            else:
                yield 'say "Checkmate!"\ndone\n'
            self.timing.mark_done()

    prov = _LongGameProvider(total_steps=18)
    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: prov)

    async def _run():
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()
        bubbles: list[str] = []

        async def emit(ev, data):
            if ev == "bubble.stream" and not data.get("streaming"):
                bubbles.append(data.get("text", ""))

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=frames)
        await sky.handle_utterance("play a full chess game against the bot")
        # Ran all 18 steps without hitting any artificial 12-step timeout!
        assert len(prov.calls) == 18
        assert "Checkmate!" in bubbles
        # On Step 18, context was trimmed to ONLY pinned goal + last 5 steps (never all 18 steps!)
        last_msgs = prov.calls[-1]
        assert len(last_msgs) <= 13  # system + pinned_goal + 5*(assistant+user) + current_user
        joined = "\n".join(m.content for m in last_msgs)
        assert "play a full chess game against the bot" in joined
        assert "Step 17" in joined
        assert "Step 1 actions:" not in joined
        assert "Step 5 actions:" not in joined

    asyncio.run(_run())


def test_live_mid_task_steering_interrupts_and_redirects(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.capture import MonitorInfo
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.05)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_AFTER_WAIT_SEC", 0.05)
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)
    monkeypatch.setattr(loop_mod, "list_monitors", lambda: [MonitorInfo(1, 0, 0, 1920, 1080, True, "primary")])

    step1_started = asyncio.Event()

    class _SteerableProvider:
        name = "scripted:steer"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls: list[list[Message]] = []

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            idx = len(self.calls)
            self.calls.append(list(messages))
            self.timing.mark_headers()
            self.timing.mark_token()
            if idx == 0:
                step1_started.set()
                yield "click 200 200 left\nwait 5000\n"
            else:
                yield 'say "Got it, switching to knight to f3!"\nclick 600 400 left\ndone\n'
            self.timing.mark_done()

    prov = _SteerableProvider()
    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: prov)

    async def _run():
        driver = _BackgroundNeedsForegroundDriver()
        frames = FrameRingBuffer()
        bubbles: list[str] = []

        async def emit(ev, data):
            if ev == "bubble.stream" and not data.get("streaming"):
                bubbles.append(data.get("text", ""))

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=frames)
        main_task = asyncio.create_task(sky.handle_utterance("play chess"))
        await asyncio.wait_for(step1_started.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        # Steer mid-task while Step 1 is waiting 5000ms — should interrupt immediately!
        t0 = asyncio.get_running_loop().time()
        await sky.handle_utterance("no, move the knight to f3 instead")
        await asyncio.wait_for(main_task, timeout=2.5)
        elapsed = asyncio.get_running_loop().time() - t0
        assert elapsed < 2.0, f"Steering did not interrupt 5s wait immediately (took {elapsed:.2f}s)"
        assert len(prov.calls) == 2
        assert "HIGHEST-PRIORITY STEER OVERRIDE" in prov.calls[1][-1].content
        assert "knight to f3" in prov.calls[1][-1].content
        assert any("knight to f3" in b for b in bubbles)

    asyncio.run(_run())


def test_multimonitor_switch_and_negative_x_click(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.capture import MonitorInfo
    from skyfall_brain.providers.base import StreamTiming

    mons = [
        MonitorInfo(1, 0, 0, 1920, 1080, True, "primary"),
        MonitorInfo(2, 1920, 0, 1920, 1080, False, "right"),
        MonitorInfo(3, -1920, 0, 1920, 1080, False, "left"),
    ]
    captured_monitors: list[int] = []

    def _fake_capture(_max=1920, monitor=None, **_kw):
        captured_monitors.append(monitor.index if monitor else 1)
        return None

    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "capture_frame_now", _fake_capture)
    monkeypatch.setattr(loop_mod, "list_monitors", lambda: mons)

    class _MultiMonProvider:
        name = "scripted:multimon"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls: list[list[Message]] = []

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            idx = len(self.calls)
            self.calls.append(list(messages))
            self.timing.mark_headers()
            self.timing.mark_token()
            if idx == 0:
                yield "monitor left\n"
            else:
                yield "click 500 500 left\ndone\n"
            self.timing.mark_done()

    prov = _MultiMonProvider()
    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: prov)

    class _CoordRecordingDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.exec_cmds: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
            self.exec_cmds.append((cmd.op, dict(cmd.args)))
            return ActionResult(ok=True, route=delivery_mode, effect="confirmed")

    async def _run():
        driver = _CoordRecordingDriver()
        frames = FrameRingBuffer()
        events: list[tuple[str, dict[str, Any]]] = []

        async def emit(ev, data):
            events.append((ev, data))

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=frames)
        await sky.handle_utterance("click the middle of my left monitor")
        assert captured_monitors == [1, 3]
        assert any(ev == "monitor.active" and d.get("index") == 3 and d.get("left") == -1920 for ev, d in events)
        assert driver.exec_cmds == [("click", {"x": -960, "y": 540, "button": "left", "count": 1})]
        # Double-Esc resets active monitor back to Monitor 1
        await sky.cancel("double_escape")
        assert sky._active_monitor == 1

    asyncio.run(_run())


def test_warm_acp_rotates_after_5_turns():
    from skyfall_brain.providers import antigravity as agy_mod

    assert agy_mod.MAX_WARM_ACP_TURNS == 5
    agy_mod.reset_warm_sessions()
    assert agy_mod._WARM_TURN_COUNT == {}
    assert agy_mod._PREWARMED_SESSIONS == {}
    agy = AntigravityProvider("hydrogen", transport_factory=lambda _a: None)  # type: ignore[arg-type]
    assert "--disable-telemetry" in agy._build_argv()


def test_windows_mic_resample_and_dead_default_failover(monkeypatch):
    import struct
    from skyfall_brain.audio import mic as mic_mod

    # 48 kHz -> 16 kHz resampling preserves duration and peak amplitude
    src_samples = [int(12000 * ((i % 24) / 24.0 - 0.5)) for i in range(4800)]
    pcm48 = struct.pack(f"<{len(src_samples)}h", *src_samples)
    pcm16 = mic_mod._resample_pcm16(pcm48, 48000, 16000)
    assert len(pcm16) == 1600 * 2
    assert mic_mod._pcm_peak(pcm16) > 2000

    # Dead default input (peak=0) automatically fails over to live USB mic at native 48 kHz
    class _FakeSD:
        default = type("D", (), {"device": (1, 3)})()

        @staticmethod
        def query_devices():
            return [
                {"name": "Output", "max_input_channels": 0, "default_samplerate": 48000.0},
                {"name": "Unplugged Jack", "max_input_channels": 2, "default_samplerate": 44100.0},
                {"name": "Dell USB Mic", "max_input_channels": 1, "default_samplerate": 48000.0},
            ]

        @staticmethod
        def query_hostapis():
            return [{"name": "Windows WASAPI"}]

    def _fake_probe(_sd, dev_idx, sr, duration_s=0.22):
        if dev_idx == 1:
            return (16000, 0)  # unplugged default returns digital zero
        if dev_idx == 2 and sr == 48000:
            return (19200, 85)  # live USB mic at native 48 kHz
        return (0, 0)

    monkeypatch.setattr(mic_mod, "_probe_sd_device_sync", _fake_probe)
    dev_idx, chosen_sr = mic_mod._pick_sounddevice_input_sync(_FakeSD())
    assert dev_idx == 2
    assert chosen_sr == 48000

    # Multi-mic input enumerator puts default first, skips mappers, and deduplicates physical mics
    listed = mic_mod._list_sounddevice_inputs_sync(_FakeSD(), max_devices=3)
    assert listed == [(1, 44100), (2, 48000)]

    # Explicit user-selected microphone resolves by stable name (even across hostAPI truncations)
    resolved = mic_mod._resolve_preferred_sd_device_sync(_FakeSD(), "sd:Dell USB Mic")
    assert resolved == (2, 48000)
    rec = mic_mod.MicRecorder(preferred_device="auto")
    rec.set_preferred_device("sd:Dell USB Mic")
    assert rec.preferred_device == "sd:Dell USB Mic"
    assert rec._sd_device is None and rec._sd_device_proven is False


def test_steer_filter_and_instant_highest_priority_override(monkeypatch):
    import time
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming
    from skyfall_brain.server import _is_meaningful_steer

    assert _is_meaningful_steer("") is False
    assert _is_meaningful_steer("um") is False
    assert _is_meaningful_steer("hmm.") is False
    assert _is_meaningful_steer("nvm close settings") is True
    assert _is_meaningful_steer("scroll down") is True

    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)

    # 1. Slow in-flight TTFT model call is interrupted in <0.5s and steer promoted to highest priority
    seen_prompts: list[str] = []

    class _SlowThenSteeredProvider:
        name = "fake:slow-steer"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            user_txt = messages[-1].content
            seen_prompts.append(user_txt)
            self.timing.mark_headers()
            if len(seen_prompts) == 1:
                await asyncio.sleep(8.0)  # simulate slow TTFT thinking!
                yield 'click 100 100 left\ndone\n'
                return
            self.timing.mark_token()
            yield 'say "Closing settings now"\ndone\n'
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: _SlowThenSteeredProvider())

    async def _run_override():
        events: list[tuple[str, dict[str, Any]]] = []

        async def emit(ev, data):
            events.append((ev, data))

        driver = _BackgroundNeedsForegroundDriver()
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=FrameRingBuffer())

        t0 = time.monotonic()
        task = sky.start_utterance_background("close discord")
        assert task is not None
        await asyncio.sleep(0.08)
        await sky.steer("nvm close settings")
        await asyncio.wait_for(task, timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.2, f"Steer took too long: {elapsed:.2f}s"
        assert len(seen_prompts) == 2
        assert "HIGHEST-PRIORITY STEER OVERRIDE" in seen_prompts[1]
        assert "nvm close settings" in seen_prompts[1]
        assert not driver.calls  # old click never ran!
        assert any(ev == "bubble.stream" and "Closing settings now" in str(d.get("text")) for ev, d in events)

    asyncio.run(_run_override())

    # 2. Tier-0 instant steer executes immediately without a second LLM call
    seen_prompts.clear()

    async def _run_tier0_steer():
        driver = _BackgroundNeedsForegroundDriver()

        async def emit(_ev, _data):
            pass

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=FrameRingBuffer())
        task = sky.start_utterance_background("close discord")
        assert task is not None
        await asyncio.sleep(0.08)
        await sky.steer("scroll down")
        await asyncio.wait_for(task, timeout=1.5)
        assert len(seen_prompts) == 1  # second LLM call skipped!
        assert any(op == "scroll" for op, _ in driver.calls)

    asyncio.run(_run_tier0_steer())


def test_cua_bridge_macos_flags_priming_retries_and_click_payload(monkeypatch):
    from skyfall_brain.driver import cua_bridge as cb

    # 1. On macOS, `--no-overlay` is omitted when not listed in `mcp --help`, while `--legacy-mcp` is preserved
    cb._CUA_MCP_FLAGS_CACHE.clear()
    monkeypatch.setattr(cb.sys, "platform", "darwin")

    class _FakeRun:
        stdout = "Usage: cua-driver mcp [OPTIONS]\n  --legacy-mcp  List full registry\n"
        stderr = ""

    monkeypatch.setattr(cb.subprocess, "run", lambda *a, **kw: _FakeRun())
    flags = cb._detect_cua_mcp_flags("/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
    assert flags == ["--legacy-mcp"]

    # 2. Click payload omits `count` on single/right clicks, includes `count=2` on double left-click,
    #    retries on `screenshot_context_missing` (priming desktop first) & `user_busy`, and scales Retina bounds
    class _FakeBridge(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.scale_factor = 2.0
            self.screen_width = 3420
            self.screen_height = 2214
            self._tools = {"click", "get_desktop_state", "get_window_state", "list_windows"}
            self._tool_props = {"click": {"x", "y", "button", "count", "coordinate_space", "target", "delivery_mode"}}
            self._desktop_primed = True
            self.tool_calls: list[tuple[str, dict[str, Any]]] = []
            self.fail_once: list[str] = ["screenshot_context_missing", "user_busy"]

        async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
            self.tool_calls.append((name, dict(arguments)))
            if name == "list_windows":
                return {
                    "structuredContent": {
                        "windows": [
                            {"app_name": "window_sharing_indicator", "title": "", "pid": 1, "window_id": 1, "bounds": {"x": 0, "y": 0, "width": 100, "height": 50}},
                            {"app_name": "Safari", "title": "Docs", "pid": 42, "window_id": 99, "on_current_space": True, "z_index": 5, "bounds": {"x": 100, "y": 50, "width": 800, "height": 600}},
                        ]
                    }
                }
            if name == "click" and self.fail_once:
                code = self.fail_once.pop(0)
                return {"isError": True, "structuredContent": {"refusal": {"code": code, "message": code}}}
            return {"structuredContent": {"route": "foreground", "effect": "confirmed"}}

    async def _run_bridge():
        monkeypatch.setattr(cb, "_macos_frontmost_pid", lambda: 42)
        b = _FakeBridge()
        wins = await b.refresh_windows()
        assert len(wins) == 1 and wins[0]["app_name"] == "Safari"
        # Logical bounds (100, 50, 800, 600) scaled by Retina 2.0x -> (200, 100, 1600, 1200)
        assert wins[0]["bounds"] == {"x": 200, "y": 100, "width": 1600, "height": 1200}

        # Right-click omits `count`, passes Retina `coordinate_space`, and auto-recovers from screenshot_context_missing
        b.fail_once = ["screenshot_context_missing"]
        res_r = await b.execute(parse_line("click 500 500 right"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res_r.ok is True
        click_calls = [args for name, args in b.tool_calls if name == "click"]
        assert "count" not in click_calls[0]
        assert click_calls[0]["button"] == "right"
        assert click_calls[0]["coordinate_space"] == {"width": 3420, "height": 2214}
        assert any(name == "get_desktop_state" for name, _ in b.tool_calls)

        # Double-click includes `count=2` and auto-recovers from `user_busy`
        b.fail_once = ["user_busy"]
        res_d = await b.execute(parse_line("double 500 500"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res_d.ok is True
        dbl_calls = [args for name, args in b.tool_calls if name == "click" and args.get("count") == 2]
        assert len(dbl_calls) == 2  # initial user_busy + 1 retry

    asyncio.run(_run_bridge())


def test_discovery_checks_google_antigravity_namespace(monkeypatch):
    import importlib.util
    from skyfall_brain.providers import discovery

    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package=None):
        if name == "google.antigravity":
            return object()
        if name == "google_antigravity":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _fake_find_spec)
    cfg = Config()
    cfg.extra_keys["gemini"] = "AIza-test"
    statuses = discovery._discover_sync_providers(cfg)
    assert statuses["antigravity-sdk"].ready is True
    assert "Ready" in statuses["antigravity-sdk"].detail

    # Must NOT raise ModuleNotFoundError when parent `google` package is absent
    def _missing_parent(name: str, package=None):
        if name == "google.antigravity":
            raise ModuleNotFoundError("No module named 'google'")
        return None

    monkeypatch.setattr(importlib.util, "find_spec", _missing_parent)
    statuses_absent = discovery._discover_sync_providers(cfg)
    assert statuses_absent["antigravity-sdk"].ready is False
    assert "not installed" in statuses_absent["antigravity-sdk"].detail.lower()


def test_context_trimming_always_pins_original_request_and_steers(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming

    recorded_batches: list[list[str]] = []

    class _MultiStepProvider:
        name = "fake:multistep-trim"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            recorded_batches.append([m.content for m in messages])
            step_n = len(recorded_batches)
            self.timing.mark_headers()
            self.timing.mark_token()
            if step_n < 7:
                yield "wait 10\n"
            else:
                yield "done\n"
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda _spec, _cfg: _MultiStepProvider())
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_AFTER_WAIT_SEC", 0.01)

    async def _run():
        async def emit(_ev, _data):
            pass

        driver = _BackgroundNeedsForegroundDriver()
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=driver, frames=FrameRingBuffer())

        async def _steer_midway():
            for _ in range(200):
                if len(recorded_batches) >= 2:
                    await sky.steer("defend the queen first")
                    return
                await asyncio.sleep(0.01)

        st = asyncio.create_task(_steer_midway())
        await asyncio.wait_for(sky.handle_utterance("play a full chess game"), timeout=5.0)
        await st

        assert len(recorded_batches) == 7
        final_msgs = recorded_batches[-1]
        # Bounded to system + 1 pinned goal/steer msg + at most 5 recent step pairs (10 msgs) + current user msg = 13 max!
        assert len(final_msgs) <= 13
        joined = "\n".join(final_msgs)
        assert "play a full chess game" in joined
        assert "defend the queen first" in joined

    asyncio.run(_run())


def test_v0224_cached_grid_short_cap_settle_and_1280_escalation(monkeypatch):
    import time
    from PIL import Image
    from skyfall_brain import capture as cap_mod, capture_gate as cg_mod, loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming

    # 1. Cached coordinate grid overlay returns the exact cached RGBA object for identical sizes
    ov1 = cg_mod._cached_grid_overlay(1280, 720)
    ov2 = cg_mod._cached_grid_overlay(1280, 720)
    assert ov1 is ov2

    # 2. Short-cap early-exit settle exits immediately on screen change (~80ms, well under 300ms cap)
    dark = Image.new("RGB", (320, 180), (10, 10, 10))
    bright = Image.new("RGB", (320, 180), (240, 240, 240))
    base_thumb = cg_mod.frame_luma_thumb(dark)

    monkeypatch.setattr(cap_mod, "_grab_pil_sync", lambda _mon=None: bright)
    # Warm up encoder once so cold Pillow init doesn't skew timing on CI runners
    cap_mod.wait_for_screen_change_sync(base_thumb, None, max_edge=1280, min_wait_s=0.0, max_wait_s=0.20, poll_s=0.02)
    t0 = time.monotonic()
    f_changed = cap_mod.wait_for_screen_change_sync(
        base_thumb, None, max_edge=1280, min_wait_s=0.04, max_wait_s=0.45, poll_s=0.03
    )
    dt_changed = time.monotonic() - t0
    assert f_changed is not None and dt_changed < 0.30

    # Static screen caps cleanly at max_wait_s (never stalls forever)
    monkeypatch.setattr(cap_mod, "_grab_pil_sync", lambda _mon=None: dark)
    t1 = time.monotonic()
    f_static = cap_mod.wait_for_screen_change_sync(
        base_thumb, None, max_edge=1280, min_wait_s=0.02, max_wait_s=0.14, poll_s=0.03
    )
    dt_static = time.monotonic() - t1
    assert f_static is not None and 0.11 <= dt_static < 0.35

    # 3. Default 1280px capture auto-escalates to 1920px after an action error, then drops back to 1280px
    seen_edges: list[int] = []

    def _fake_cap(max_edge=1280, monitor=None, **_kw):
        seen_edges.append(max_edge)
        return None

    class _ErrThenOkDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.n = 0

        async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
            self.n += 1
            if self.n == 1:
                return ActionResult(ok=False, route="foreground", effect="error", message="missed target")
            return ActionResult(ok=True, route="foreground", effect="confirmed")

    class _ThreeStepProv:
        name = "fake:res-scale"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.i = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.i += 1
            self.timing.mark_headers()
            self.timing.mark_token()
            if self.i <= 2:
                yield "click 500 500 left\n"
            else:
                yield "done\n"
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "capture_frame_now", _fake_cap)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _ThreeStepProv())

    async def _run_scale():
        async def emit(_e, _d):
            pass

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=_ErrThenOkDriver(), frames=FrameRingBuffer())
        await sky.handle_utterance("click the tiny button")
        assert seen_edges == [loop_mod.DEFAULT_CAPTURE_EDGE, loop_mod.HIGH_RES_CAPTURE_EDGE, loop_mod.DEFAULT_CAPTURE_EDGE]

    asyncio.run(_run_scale())


def test_v0224_stale_safe_bounded_ax_refresh(monkeypatch):
    import time
    from skyfall_brain import loop as loop_mod

    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)

    class _SlowAxDriver(CuaDriverBridge):
        def __init__(self, delay_s: float) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.delay_s = delay_s
            self.elements = {
                1: ElementInfo(1, "stale:1", "button", "Old Button", 10, 10, 50, 20)
            }

        async def refresh_windows(self):
            return []

        async def refresh_elements(self, query=None):
            await asyncio.sleep(self.delay_s)
            fresh = ElementInfo(1, "fresh:1", "button", "New Button", 100, 100, 50, 20)
            self.elements = {1: fresh}
            return [fresh]

    async def _run():
        async def emit(_e, _d):
            pass

        # Slow Chromium/Electron DOM (3s): invalidated elements stay empty and observe finishes in <0.25s!
        slow_drv = _SlowAxDriver(delay_s=3.0)
        slow_drv.invalidate_elements()
        assert slow_drv.elements == {}
        sky_slow = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=slow_drv, frames=FrameRingBuffer())
        t0 = time.monotonic()
        _f, _w, els_slow, _ms, _am = await sky_slow._observe_screen(refresh_ax=True, ax_budget_s=0.10)
        assert time.monotonic() - t0 < 0.35
        assert els_slow == []  # ZERO stale elements leaked!

        # Fast native dialog (10ms): finishes inside budget and returns 100% fresh `#1`!
        fast_drv = _SlowAxDriver(delay_s=0.01)
        fast_drv.invalidate_elements()
        sky_fast = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=fast_drv, frames=FrameRingBuffer())
        _f, _w, els_fast, _ms, _am = await sky_fast._observe_screen(refresh_ax=True, ax_budget_s=0.20)
        assert len(els_fast) == 1 and els_fast[0].token == "fresh:1"

    asyncio.run(_run())


def test_v0224_prewarmed_acp_session_swaps_with_zero_rpc():
    from skyfall_brain.providers import antigravity as agy_mod

    class _CountingTransport(ACPTransport):
        def __init__(self) -> None:
            self.new_calls = 0

        async def send(self, msg):
            if msg.get("method") == "session/new":
                self.new_calls += 1

        async def recv(self):
            return None

        async def close(self):
            pass

    async def _run():
        agy_mod.reset_warm_sessions()
        t = _CountingTransport()
        client = agy_mod.ACPClient(t)
        argv = ["agy", "acp", "--stdio"]
        prov = AntigravityProvider("hydrogen", effort="low")
        sess_key = (tuple(argv), "hydrogen", "low")
        # Simulate current session hit rotation limit while standby was pre-warmed in background
        agy_mod._WARM_SESSIONS[sess_key] = "old-sess"
        agy_mod._WARM_TURN_COUNT[(tuple(argv), "old-sess")] = agy_mod.MAX_WARM_ACP_TURNS
        agy_mod._PREWARMED_SESSIONS[sess_key] = "standby-sess-2"

        sid, is_new = await prov._get_or_create_session(client, argv)
        assert sid == "standby-sess-2"
        assert is_new is True
        assert t.new_calls == 0  # Swapped in 0ms without blocking on session/new!
        agy_mod.reset_warm_sessions()

    asyncio.run(_run())


def test_v0225_coordinate_space_focus_and_webview_guard_recovery(monkeypatch):
    from skyfall_brain.driver import cua_bridge as cb

    class _MultiMonBridge(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.primary_left = 0
            self.primary_top = 0
            self.screen_width = 1920
            self.screen_height = 1080
            self._tools = {"click", "bring_to_front", "get_window_state", "get_desktop_state"}
            self._tool_props = {
                "click": {"x", "y", "button", "count", "coordinate_space", "target", "delivery_mode"},
            }
            self.windows = [
                {
                    "app_name": "Antigravity.exe",
                    "title": "Antigravity",
                    "pid": 2001,
                    "window_id": 5001,
                    "is_on_screen": True,
                    "bounds": {"x": -1920, "y": 0, "width": 1920, "height": 1032},
                },
                {
                    "app_name": "WhatsApp.Root.exe",
                    "title": "WhatsApp",
                    "pid": 3001,
                    "window_id": 6001,
                    "is_on_screen": True,
                    "bounds": {"x": 1920, "y": 0, "width": 1920, "height": 1032},
                },
                {
                    "app_name": "msedgewebview2.exe",
                    "title": "WhatsApp Content",
                    "pid": 3002,
                    "window_id": 6002,
                    "is_on_screen": True,
                    "bounds": {"x": 1920, "y": 40, "width": 1920, "height": 992},
                },
            ]
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.guard_pids: set[int] = set()

        async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
            self.calls.append((name, dict(arguments)))
            if name == "click":
                tgt = arguments.get("target") or {}
                if int(tgt.get("pid") or 0) in self.guard_pids:
                    return {
                        "isError": True,
                        "structuredContent": {
                            "refusal": {
                                "code": "input_interrupted",
                                "message": "input interrupted: focus moved away from the guarded window",
                            }
                        },
                    }
            return {"structuredContent": {"route": "foreground", "effect": "confirmed"}}

    async def _run():
        # Create bridge before patching sys.platform so shutil.which on Linux doesn't invoke _winapi
        b = _MultiMonBridge()
        # Simulate non-macOS (Windows) platform
        monkeypatch.setattr(cb.sys, "platform", "win32")
        front_pid_box = [9999]  # Skyfall bar holds focus initially
        monkeypatch.setattr(cb, "_os_frontmost_pid", lambda: front_pid_box[0])
        # 1. Secondary monitor window click on Windows passes exact window coordinate_space
        #    and brings target window forward when another app holds focus!
        res = await b.execute(parse_line("click -1800 220 left"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res.ok is True
        tool_names = [n for n, _ in b.calls]
        assert "bring_to_front" in tool_names
        assert "get_window_state" in tool_names
        assert tool_names.index("bring_to_front") < tool_names.index("click")
        click_args = next(a for n, a in b.calls if n == "click")
        assert click_args["x"] == 120 and click_args["y"] == 220
        assert click_args["coordinate_space"] == {"width": 1920, "height": 1032}

        # 2. If target is ALREADY OS frontmost, skip bring_to_front (preserves open popups/menus)
        b.calls.clear()
        front_pid_box[0] = 2001
        res2 = await b.execute(parse_line("click -1750 260 left"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res2.ok is True
        assert all(n != "bring_to_front" for n, _ in b.calls)

        # 3. Multi-process WebView guard failure retries overlapping child window at (x, y)
        b.calls.clear()
        front_pid_box[0] = 9999
        b.guard_pids = {3001}
        res3 = await b.execute(parse_line("click 2200 180 left"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res3.ok is True
        wa_clicks = [a for n, a in b.calls if n == "click"]
        assert len(wa_clicks) == 2
        assert wa_clicks[0]["target"]["pid"] == 3001
        assert wa_clicks[1]["target"]["pid"] == 3002
        assert wa_clicks[1]["coordinate_space"] == {"width": 1920, "height": 992}

        # 4. If all overlapping windows guard-fail, falls back cleanly to direct OS foreground click
        b.calls.clear()
        b.guard_pids = {3001, 3002}
        native_calls: list[str] = []
        monkeypatch.setattr(
            cb,
            "_native_foreground_fallback",
            lambda cmd: (
                native_calls.append(cmd.op)
                or ActionResult(ok=True, route="win32_fallback", effect="confirmed", target_x=2200, target_y=180)
            ),
        )
        res4 = await b.execute(parse_line("click 2200 180 left"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res4.ok is True and res4.route == "win32_fallback"
        assert native_calls == ["click"]

    asyncio.run(_run())


def test_v0225_speculative_done_does_not_abort_after_step_error(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers.base import StreamTiming

    seen_edges: list[int] = []
    monkeypatch.setattr(
        loop_mod,
        "capture_frame_now",
        lambda max_edge=1280, monitor=None, **_kw: (seen_edges.append(max_edge) or None),
    )
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)

    class _FailFirstClickDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.ops: list[str] = []

        async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
            self.ops.append(cmd.op)
            if len(self.ops) == 1:
                return ActionResult(ok=False, route="foreground", effect="error", message="focus moved away")
            return ActionResult(ok=True, route="foreground", effect="confirmed")

    class _SpeculativeDoneProvider:
        name = "fake:speculative-done"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.turn = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.turn += 1
            self.timing.mark_headers()
            self.timing.mark_token()
            if self.turn == 1:
                # Speculatively finishes batch with `done` even though click 1 fails!
                yield 'click 400 200 left\ntype "hello"\ndone\n'
            else:
                yield 'click 400 200 left\ntype "hello"\ndone\n'
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _SpeculativeDoneProvider())

    async def _run():
        async def emit(_e, _d):
            pass

        drv = _FailFirstClickDriver()
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=drv, frames=FrameRingBuffer())
        await sky.handle_utterance("search hello")
        # Must NOT have aborted after Step 1's failed click! Must re-observe at high-res and finish on Step 2.
        assert seen_edges == [loop_mod.DEFAULT_CAPTURE_EDGE, loop_mod.HIGH_RES_CAPTURE_EDGE]
        assert drv.ops.count("click") == 2

    asyncio.run(_run())


def test_v0225_mic_downmix_voice_safe_vad_and_stt_normalization(monkeypatch):
    import struct
    from skyfall_brain.audio import mic as mic_mod
    from skyfall_brain.audio.stt import _normalize_quiet_pcm16

    # 1. Single-sided stereo mic preserves the active channel without 50% attenuation
    frames_one_sided = []
    for _ in range(160):
        frames_one_sided.extend((5000, 0))
    raw_one = struct.pack(f"<{len(frames_one_sided)}h", *frames_one_sided)
    mono_one = mic_mod._downmix_to_mono_pcm16(raw_one, 2)
    assert mic_mod._pcm_peak(mono_one) == 5000

    # Balanced stereo averages cleanly
    frames_bal = []
    for _ in range(160):
        frames_bal.extend((4000, 4000))
    raw_bal = struct.pack(f"<{len(frames_bal)}h", *frames_bal)
    mono_bal = mic_mod._downmix_to_mono_pcm16(raw_bal, 2)
    assert mic_mod._pcm_peak(mono_bal) == 4000

    # 2. Gentle STT peak normalization boosts quiet speech without touching silence or loud speech
    quiet_pcm = struct.pack("<1600h", *([1638] * 1600))  # peak = 0.05
    norm_quiet = _normalize_quiet_pcm16(quiet_pcm)
    assert mic_mod._pcm_peak(norm_quiet) > 10000

    silent_pcm = struct.pack("<1600h", *([20] * 1600))  # peak ~ 0.0006 (< 0.015)
    assert _normalize_quiet_pcm16(silent_pcm) == silent_pcm

    loud_pcm = struct.pack("<1600h", *([23000] * 1600))  # peak ~ 0.70 (>= 0.35)
    assert _normalize_quiet_pcm16(loud_pcm) == loud_pcm

    # 3. Immediate speech at t=0 (rms ~ 0.03) is NOT absorbed into noise_floor, and leading dead
    #    silence is trimmed to the 350ms pre-roll window!
    silent_chunk = struct.pack("<1280h", *([0] * 1280))        # 80ms silence
    speech_chunk = struct.pack("<1280h", *([1200] * 1280))     # 80ms speech (rms ~ 0.037)

    class _FakeStdout:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        async def read(self, _n: int) -> bytes:
            await asyncio.sleep(0.002)
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeProc:
        def __init__(self, chunks: list[bytes]) -> None:
            self.stdout = _FakeStdout(chunks)
            self.returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return 0

    async def _run_vad():
        # Case A: immediate speech right at t=0 (would have been eaten by old 160ms calibration!)
        chunks_a = [speech_chunk] * 5 + [silent_chunk] * 4
        monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: asyncio.sleep(0, result=_FakeProc(chunks_a)))
        rec = mic_mod.MicRecorder()
        pcm_a = await rec._record_subprocess(
            ["parecord"],
            on_level=None,
            max_seconds=5.0,
            silence_seconds=1.35,
            no_speech_timeout=8.0,
            speech_threshold=0.008,
            min_speech_ms=100.0,
            require_speech=True,
        )
        assert len(pcm_a) >= len(speech_chunk) * 5

        # Case B: 20 chunks (1.6s) of dead silence followed by 4 chunks of speech -> pre-roll trims
        # leading silence to <= ~400ms instead of passing all 1.6s of dead air to STT!
        chunks_b = [silent_chunk] * 20 + [speech_chunk] * 4
        monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: asyncio.sleep(0, result=_FakeProc(chunks_b)))
        pcm_b = await rec._record_subprocess(
            ["parecord"],
            on_level=None,
            max_seconds=5.0,
            silence_seconds=1.35,
            no_speech_timeout=8.0,
            speech_threshold=0.008,
            min_speech_ms=100.0,
            require_speech=True,
        )
        # 5 chunks pre-roll (~400ms) + 4 speech chunks = <= 10 chunks (far less than 24 chunks!)
        assert len(speech_chunk) * 4 <= len(pcm_b) <= len(speech_chunk) * 10

    asyncio.run(_run_vad())


def test_v0226_auto_mic_uses_os_default_headset_not_noisy_secondary(monkeypatch):
    import struct
    import sys
    import types
    from skyfall_brain.audio import mic as mic_mod

    opened_devices: list[tuple[int | None, int, int]] = []
    fail_dev_ids: set[int] = set()

    fake_hostapis = [
        {"name": "MME", "default_input_device": 0},
        {"name": "Windows WASAPI", "default_input_device": 1},
    ]
    fake_devices = [
        {"name": "Microphone (High Definition Aud", "hostapi": 0, "max_input_channels": 2, "default_samplerate": 44100.0},
        {"name": "Microphone (High Definition Audio Device)", "hostapi": 1, "max_input_channels": 2, "default_samplerate": 48000.0},
        {"name": "Echo Cancelling Speakerphone (DELL UZ2315H)", "hostapi": 1, "max_input_channels": 2, "default_samplerate": 48000.0},
    ]

    speech_stereo = struct.pack("<3840h", *([2400, 2400] * 1920))  # 40ms @ 48kHz stereo

    class _FakeRawInputStream:
        def __init__(self, *, device=None, samplerate=48000, channels=1, dtype="int16", blocksize=0, callback=None):
            if device in fail_dev_ids:
                raise RuntimeError("device unavailable")
            self.device = device
            self.samplerate = samplerate
            self.channels = channels
            self.callback = callback
            opened_devices.append((device, samplerate, channels))

        def start(self) -> None:
            if self.callback is not None:
                # Deliver 4 speech chunks (~160ms) then stop
                for _ in range(4):
                    self.callback(speech_stereo if self.channels == 2 else speech_stereo[: len(speech_stereo) // 2], 1920, None, None)

        def stop(self) -> None:
            pass

        def close(self) -> None:
            pass

    fake_sd = types.ModuleType("sounddevice")
    fake_sd.query_hostapis = lambda: fake_hostapis  # type: ignore[attr-defined]
    fake_sd.query_devices = lambda: fake_devices  # type: ignore[attr-defined]
    fake_sd.default = types.SimpleNamespace(device=(0, 0))  # type: ignore[attr-defined]
    fake_sd.RawInputStream = _FakeRawInputStream  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setattr(mic_mod, "detect_mic_backend", lambda: "sounddevice")

    # 1. OS default input resolves directly to WASAPI headset (dev=1), NOT Dell monitor (dev=2)
    assert mic_mod._os_default_sd_input_sync(fake_sd) == (1, 48000)

    # 2. list_audio_inputs() tags the headset as System default and describes Auto accurately
    listed = mic_mod.list_audio_inputs()
    assert listed[0]["id"] == "auto"
    assert "High Definition Audio Device" in listed[0]["detail"]
    headset_row = next(r for r in listed if "High Definition Audio Device" in r["label"])
    assert "System default" in headset_row["detail"]

    # 3. Auto recording opens ONLY the single OS default headset stream (NEVER opens Dell monitor dev=2!)
    async def _run():
        rec = mic_mod.MicRecorder(preferred_device="auto")
        pcm = await rec.record(max_seconds=0.30, silence_seconds=0.10, no_speech_timeout=1.0, speech_threshold=0.008, min_speech_ms=80.0, require_speech=True)
        assert len(pcm) > 0
        assert [d for d, _sr, _ch in opened_devices] == [1]

        # 4. If WASAPI headset (dev=1) fails, falls back to SAME physical headset via MME (dev=0)
        #    before ever touching the secondary Dell monitor (dev=2)!
        opened_devices.clear()
        fail_dev_ids.add(1)
        rec2 = mic_mod.MicRecorder(preferred_device="auto")
        pcm2 = await rec2.record(max_seconds=0.30, silence_seconds=0.10, no_speech_timeout=1.0, speech_threshold=0.008, min_speech_ms=80.0, require_speech=True)
        assert len(pcm2) > 0
        assert [d for d, _sr, _ch in opened_devices] == [0]

        # 5. Only if ALL host APIs for the headset fail does it fail over to secondary dev=2
        opened_devices.clear()
        fail_dev_ids.add(0)
        rec3 = mic_mod.MicRecorder(preferred_device="auto")
        pcm3 = await rec3.record(max_seconds=0.30, silence_seconds=0.10, no_speech_timeout=1.0, speech_threshold=0.008, min_speech_ms=80.0, require_speech=True)
        assert len(pcm3) > 0
        assert [d for d, _sr, _ch in opened_devices] == [2]

    asyncio.run(_run())


def test_v0227_cursor_context_skip_redundant_glide_and_unprimed_coord_space(monkeypatch):
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.driver import cua_bridge as cb
    from skyfall_brain.esc_watcher import DoubleEscapeWatcher
    from skyfall_brain.providers.base import StreamTiming

    # 1. Model receives `Cursor currently at: (gx, gy)` context and skips redundant cursor.move
    #    glides when already resting within <=14px of the next target button!
    seen_prompts: list[str] = []
    emitted_moves: list[tuple[int, int]] = []
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "_get_os_cursor_pos", lambda: (960, 540))

    class _TwoClickSameSpotProvider:
        name = "fake:cursor-ctx"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            seen_prompts.append(messages[-1].content)
            self.timing.mark_headers()
            self.timing.mark_token()
            # Two clicks on essentially the same button (500,500) -> (502,501)
            yield "click 500 500 left\nclick 502 501 left\ndone\n"
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _TwoClickSameSpotProvider())

    async def _run_cursor_ctx():
        async def emit(ev, data):
            if ev == "cursor.move":
                emitted_moves.append((int(data["x"]), int(data["y"])))

        drv = _BackgroundNeedsForegroundDriver()
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=drv, frames=FrameRingBuffer())
        await sky.handle_utterance("click the button twice")
        assert any("Cursor currently at:" in p for p in seen_prompts)
        # First click moves cursor onto the button; second click (4px away) skips redundant glide!
        assert len(emitted_moves) == 1

    asyncio.run(_run_cursor_ctx())

    # 2. If desktop screenshot priming fails, cua_bridge never attaches coordinate_space (preventing
    #    cua-driver 0.86.0 `screenshot_context_missing` refusals on Linux/headless/locked sessions!)
    class _UnprimableBridge(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.screen_width = 1920
            self.screen_height = 1080
            self._tools = {"click", "get_desktop_state"}
            self._tool_props = {"click": {"x", "y", "button", "coordinate_space", "target", "delivery_mode"}}
            self.click_payloads: list[dict[str, Any]] = []

        async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
            if name == "get_desktop_state":
                return {"isError": True, "structuredContent": {"code": "tool_invocation_failed"}}
            if name == "click":
                self.click_payloads.append(dict(arguments))
                if "coordinate_space" in arguments:
                    return {"isError": True, "structuredContent": {"code": "screenshot_context_missing"}}
                return {"structuredContent": {"route": "global_input", "effect": "confirmed"}}
            return {}

    async def _run_unprimable():
        b = _UnprimableBridge()
        res = await b.execute(parse_line("click 400 400 left"), delivery_mode="foreground")  # type: ignore[arg-type]
        assert res.ok is True
        assert len(b.click_payloads) == 1
        assert "coordinate_space" not in b.click_payloads[0]

    asyncio.run(_run_unprimable())

    # 3. DoubleEscapeWatcher catches ultra-fast Escape taps via Win32 LSB (0x0001) even between polls
    fired: list[bool] = []

    class _FastTapPoller:
        available = True

        def __init__(self) -> None:
            self.seq = [(False, False), (False, True), (False, False), (False, True), (False, False)]

        def poll_escape(self):
            return self.seq.pop(0) if self.seq else (False, False)

        def close(self) -> None:
            pass

    async def _run_esc():
        async def _on_esc():
            fired.append(True)

        w = DoubleEscapeWatcher(_on_esc, window_s=0.70, poll_s=0.005)
        w._poller = _FastTapPoller()  # type: ignore[assignment]
        t = asyncio.create_task(w._run())
        await asyncio.sleep(0.18)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        assert fired == [True]

    asyncio.run(_run_esc())


def test_listen_for_steers_off_by_default_and_manual_shortcut_triggers_steer(monkeypatch, tmp_path):
    """v0.2.28: Auto-listening for mid-task steers is OFF by default, toggleable in settings,
    and pressing the listen shortcut (`input.voice.start`) while a task is running engages
    one-shot voice steering immediately."""
    import json as _json
    from skyfall_brain import loop as loop_mod
    from skyfall_brain import server as server_mod
    from skyfall_brain import settings_store as ss
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(ss, "settings_json_path", lambda: tmp_path / "settings.json")
    cfg = Config()
    assert cfg.listen_for_steers is False

    defaults = ss.load_ui_settings(cfg)
    assert defaults["listen_for_steers"] is False

    updated = ss.save_ui_settings({"listen_for_steers": True}, cfg)
    assert updated["listen_for_steers"] is True
    assert cfg.listen_for_steers is True
    updated_off = ss.save_ui_settings({"listen_for_steers": False}, cfg)
    assert updated_off["listen_for_steers"] is False
    assert cfg.listen_for_steers is False

    # End-to-end handle_session test:
    # 1) Typed task with listen_for_steers=False never auto-opens steering mic.
    # 2) Two manual corrections each pause the old plan before the transcript is ready.
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)
    provider_prompts = []
    drivers = []

    class _FakeDriver(_BackgroundNeedsForegroundDriver):
        connected = True

        async def start(self) -> bool:
            return True

        async def stop(self) -> None:
            pass

    class _SteerableProvider:
        name = "fake:steerable"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.calls += 1
            self.timing.mark_headers()
            provider_prompts.append(messages[-1].content)
            if self.calls <= 2:
                await asyncio.sleep(0.46 if self.calls == 1 else 0.35)
                yield 'click 700 700 left\nsay "Stale plan"\ndone\n'
                return
            self.timing.mark_token()
            yield 'say "Steered!"\ndone\n'
            self.timing.mark_done()

    class _FakeMic:
        backend = "sounddevice"
        preferred_device = "auto"

        def __init__(self, preferred_device: str = "auto") -> None:
            self.active = False
            self.record_calls = 0

        def set_preferred_device(self, dev: str) -> None:
            self.preferred_device = dev

        def request_stop(self) -> None:
            pass

        async def record(self, **_kw) -> bytes:
            self.active = True
            self.record_calls += 1
            try:
                await asyncio.sleep(0.03)
                return b"\x01\x02" * 2000 if self.record_calls <= 2 else b""
            finally:
                self.active = False

    class _FakeSTT:
        spec = "parakeet:v3"

        def __init__(self, spec: str = "parakeet:v3", **_kw) -> None:
            self.spec = spec
            self.calls = 0

        async def prewarm(self) -> bool:
            return True

        async def transcribe(self, _pcm: bytes) -> str:
            self.calls += 1
            await asyncio.sleep(0.22)
            return ["Use the E drive for the export", "Save it in the Projects folder on E"][self.calls - 1]

    class _FakeWS:
        def __init__(self, incoming: list[tuple[float | Callable[[list], bool], dict[str, Any] | bytes]]) -> None:
            self._incoming = list(incoming)
            self.sent: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            self.sent.append(_json.loads(raw))

        def __aiter__(self):
            return self

        async def __anext__(self) -> str | bytes:
            if not self._incoming:
                raise StopAsyncIteration
            delay, payload = self._incoming.pop(0)
            if callable(delay):
                async with asyncio.timeout(4):
                    while not delay(self.sent):
                        await asyncio.sleep(0.01)
            elif delay > 0:
                await asyncio.sleep(delay)
            return payload if isinstance(payload, bytes) else _json.dumps(payload)

    class _FakeUpdater:
        class _Status:
            def to_dict(self) -> dict[str, Any]:
                return {"state": "idle"}

        status = _Status()

        def set_listener(self, _cb) -> None:
            pass

    class _NoopEscWatcher:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self) -> bool:
            return False

        async def stop(self) -> None:
            pass

    def make_driver(**_kw):
        driver = _FakeDriver()
        drivers.append(driver)
        return driver

    monkeypatch.setattr(server_mod, "CuaDriverBridge", make_driver)
    monkeypatch.setattr(server_mod, "MicRecorder", _FakeMic)
    monkeypatch.setattr(server_mod, "SpeechRecognizer", _FakeSTT)
    monkeypatch.setattr(server_mod, "DoubleEscapeWatcher", _NoopEscWatcher)
    monkeypatch.setattr(server_mod, "voice_models_status", lambda: {"stt_ready": True, "tts_ready": True})
    monkeypatch.setattr(server_mod, "discover_all_providers", lambda _c: {})
    monkeypatch.setattr(server_mod, "list_audio_inputs", lambda **_kw: [])
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _SteerableProvider())

    async def _run_session():
        def processing(messages):
            return sum(m["type"] == "voice.listening" and bool(m["data"].get("processing")) for m in messages)

        # Deliver both corrections while an obsolete reply could still commit a click.
        ws = _FakeWS(
            [
                (0.02, {"type": "input.text", "data": {"text": "open settings"}}),
                (lambda _: len(provider_prompts) == 1, {"type": "input.voice.start", "data": {}}),
                (lambda _: len(provider_prompts) == 2, {"type": "input.voice.start", "data": {}}),
                (lambda messages: processing(messages) == 2, {"type": "input.voice.stop", "data": {}}),
                (lambda messages: any(m["type"] == "bubble.stream" and "Steered!" in m["data"].get("text", "")
                                      for m in messages), {"type": "session.sync", "data": {}}),
            ]
        )
        await server_mod.handle_session(ws, Config(mode=ExecutionMode.DRIVE), _FakeUpdater())  # type: ignore[arg-type]

        # Collect voice.listening events BEFORE vs AFTER manual input.voice.start
        voice_events = [m["data"] for m in ws.sent if m.get("type") == "voice.listening"]
        # First active voice event must be the manual steer (steering=True)
        active_voice = [v for v in voice_events if v.get("active") is True]
        assert active_voice, f"Expected manual steer voice.listening event, got: {voice_events}"
        assert active_voice[0].get("steering") is True
        assert "steer" in str(active_voice[0].get("status", "")).lower()
        transcripts = [
            m["data"]["text"]
            for m in ws.sent
            if m.get("type") == "bubble.transcript" and m["data"].get("final")
        ]
        assert transcripts == ["Use the E drive for the export", "Save it in the Projects folder on E"]
        assert "New user command: Use the E drive for the export" in provider_prompts[1]
        assert "New user command: Save it in the Projects folder on E" in provider_prompts[2]
        assert not any("Stale plan" in str(m["data"].get("text")) for m in ws.sent)
        assert drivers[0].calls == []
        assert any(m["type"] == "cursor.state" and m["data"].get("state") == "paused" for m in ws.sent)
        assert any(
            m.get("type") == "bubble.stream" and "Steered!" in str(m["data"].get("text"))
            for m in ws.sent
        )
        # Final voice.listening state is inactive
        assert voice_events[-1].get("active") is False

        # Now verify that WITHOUT input.voice.start, typed task NEVER opens steering mic at all
        ws_quiet = _FakeWS(
            [
                (0.02, {"type": "input.text", "data": {"text": "open settings"}}),
                (0.30, {"type": "input.cancel", "data": {"reason": "test"}}),
            ]
        )
        await server_mod.handle_session(ws_quiet, Config(mode=ExecutionMode.DRIVE), _FakeUpdater())  # type: ignore[arg-type]
        quiet_voice = [
            m["data"]
            for m in ws_quiet.sent
            if m.get("type") == "voice.listening" and m["data"].get("active") is True
        ]
        assert quiet_voice == [], f"Auto-steer mic should stay OFF by default, got: {quiet_voice}"

        # Incoming PCM is transcribed off the control socket, so Stop can abort it immediately.
        payload = server_mod.MEDIA_HEADER.pack(b"SF", 2, 0, 0, 0, 1, 0) + b"\x01\x02" * 2000
        ws_abort = _FakeWS([
            (0.0, payload),
            (0.0, {"type": "input.voice.final", "data": {}}),
            (lambda messages: processing(messages) == 1,
             {"type": "input.cancel", "data": {"reason": "global_double_escape"}}),
            (0.27, {"type": "session.sync", "data": {}}),
        ])
        await server_mod.handle_session(ws_abort, Config(mode=ExecutionMode.DRIVE), _FakeUpdater())  # type: ignore[arg-type]
        assert not any(m["type"] == "bubble.transcript" for m in ws_abort.sent)
        assert any(m["type"] == "cursor.state" and m["data"].get("state") == "idle" for m in ws_abort.sent)

    asyncio.run(_run_session())


def test_mcp_off_by_default_dual_modes_http_auth_and_zero_regression(monkeypatch, tmp_path):
    """v0.2.29: Local MCP server is OFF by default, strictly 127.0.0.1 loopback-only with Bearer auth,
    exposes both Delegation (skyfall_do/steer/status/stop) and Direct CUA (observe/act/guide/say/set_mode),
    never disrupts the desktop UI session on control disconnect, and keeps user commands top priority."""
    import base64 as _b64
    import json as _json
    import socket as _socket
    import httpx
    from PIL import Image as _Image
    from skyfall_brain import loop as loop_mod
    from skyfall_brain import mcp_server as mcp_mod
    from skyfall_brain import server as server_mod
    from skyfall_brain import settings_store as ss
    from skyfall_brain.capture_gate import encode_jpeg
    from skyfall_brain.providers.base import StreamTiming
    from skyfall_brain.types import Frame

    # 0. Regression lock: core Skyfall accuracy/speed constants & defaults untouched
    assert loop_mod.DEFAULT_CAPTURE_EDGE == 1920
    assert loop_mod.HIGH_RES_CAPTURE_EDGE == 2560
    assert loop_mod.AX_REFRESH_BUDGET_SEC == 0.45

    monkeypatch.setattr(ss, "settings_json_path", lambda: tmp_path / "settings.json")
    cfg = Config()
    assert cfg.mcp_http_enabled is False
    assert cfg.mcp_http_port == 8767  # Never collides with 8765 (Brain WS) or 8766 (Desktop single-instance guard!)
    assert cfg.listen_for_steers is False

    # Stale 8766 port in settings.json automatically migrates to 8767
    (tmp_path / "settings.json").write_text(_json.dumps({"mcp_http_port": 8766, "mcp_http_enabled": False}), encoding="utf-8")
    ui_defaults = ss.load_ui_settings(cfg)
    assert ui_defaults["mcp_http_enabled"] is False
    assert ui_defaults["mcp_http_port"] == 8767
    assert ui_defaults["mcp_token"] == ""

    # Enabling local HTTP MCP auto-generates a strong Bearer token; rotating changes it
    saved_on = ss.save_ui_settings({"mcp_http_enabled": True}, cfg)
    tok1 = saved_on["mcp_token"]
    assert isinstance(tok1, str) and len(tok1) >= 24
    assert cfg.mcp_http_enabled is True and cfg.mcp_token == tok1

    saved_rot = ss.save_ui_settings({"regenerate_mcp_token": True}, cfg)
    tok2 = saved_rot["mcp_token"]
    assert tok2 and tok2 != tok1
    assert "regenerate_mcp_token" not in saved_rot

    # Prepare tiny valid JPEG frame for capture_frame_now
    img = _Image.new("RGB", (640, 360), (24, 32, 48))
    jpg, jw, jh = encode_jpeg(img, 640, 75, coord_grid=True)
    fake_frame = Frame(jpeg=jpg, width=jw, height=jh, ts=1.0, seq=1)
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: fake_frame)

    class _MockDelegateProvider:
        name = "fake:delegate"
        supports_images = True
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.calls += 1
            self.timing.mark_headers()
            txt = messages[-1].content
            if "HIGHEST-PRIORITY STEER OVERRIDE" in txt:
                self.timing.mark_token()
                yield 'say "Steered cleanly"\ndone\n'
                self.timing.mark_done()
                return
            if "slow task" in txt.lower() and self.calls == 1:
                await asyncio.sleep(5.0)
                yield 'say "Too slow"\ndone\n'
                return
            self.timing.mark_token()
            yield 'click 500 500 left\nsay "Delegated done"\ndone\n'
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _MockDelegateProvider())

    # Pick an unused ephemeral loopback port for HTTP MCP test
    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    async def _run_all():
        events: list[tuple[str, dict[str, Any]]] = []

        async def emit(ev: str, data: dict[str, Any]) -> None:
            events.append((ev, data))

        drv = _BackgroundNeedsForegroundDriver()
        drv.connected = True
        run_cfg = Config(mode=ExecutionMode.DRIVE, mcp_http_enabled=False, mcp_http_port=free_port, mcp_token=tok2)
        sky = SkyfallLoop(config=run_cfg, emit=emit, driver=drv, frames=FrameRingBuffer())

        # 1. BrainHub opens ZERO sockets when mcp_http_enabled=False
        hub = server_mod.BrainHub(run_cfg)
        hub.register_loop(sky)
        await hub.sync_mcp_http()
        assert hub.mcp_http_running is False
        assert hub.mcp_http is None

        # 2. Turning ON starts strictly 127.0.0.1 HTTP server with Bearer auth
        run_cfg.mcp_http_enabled = True
        await hub.sync_mcp_http()
        assert hub.mcp_http_running is True
        assert hub.mcp_http is not None and hub.mcp_http.host == "127.0.0.1"
        url = hub.mcp_http_url

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                # Health check ok, no auth leaked
                h = await client.get(f"http://127.0.0.1:{free_port}/health")
                assert h.status_code == 200 and h.json()["ok"] is True

                # Missing / bad Bearer token -> 401
                r_unauth = await client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                assert r_unauth.status_code == 401
                r_bad = await client.post(
                    url,
                    headers={"Authorization": "Bearer wrong-token"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_bad.status_code == 401

                auth_h = {"Authorization": f"Bearer {tok2}"}

                # initialize + notification (202) + tools/list (all 9 tools!)
                r_init = await client.post(
                    url,
                    headers=auth_h,
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                )
                assert r_init.status_code == 200
                assert r_init.json()["result"]["serverInfo"]["name"] == "skyfall"

                r_notif = await client.post(
                    url,
                    headers=auth_h,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                assert r_notif.status_code == 202

                r_list = await client.post(
                    url,
                    headers=auth_h,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                )
                names = {t["name"] for t in r_list.json()["result"]["tools"]}
                assert names == {
                    "skyfall_do",
                    "skyfall_steer",
                    "skyfall_status",
                    "skyfall_stop",
                    "skyfall_observe",
                    "skyfall_act",
                    "skyfall_guide",
                    "skyfall_say",
                    "skyfall_set_mode",
                }

                async def _mcp_call(tool_name: str, arguments: dict[str, Any], rid: int = 10) -> dict[str, Any]:
                    resp = await client.post(
                        url,
                        headers=auth_h,
                        json={
                            "jsonrpc": "2.0",
                            "id": rid,
                            "method": "tools/call",
                            "params": {"name": tool_name, "arguments": arguments},
                        },
                    )
                    assert resp.status_code == 200
                    return resp.json()["result"]

                # Direct CUA: skyfall_observe returns clean metadata JSON + native JPEG image block
                obs_res = await _mcp_call("skyfall_observe", {"include_grid": True, "include_image": True})
                assert not obs_res.get("isError")
                assert len(obs_res["content"]) == 2
                obs_meta = _json.loads(obs_res["content"][0]["text"])
                assert "image_jpeg_b64" not in obs_meta
                assert obs_meta["coordinate_grid"] == "0..1000"
                assert obs_res["content"][1]["type"] == "image"
                assert obs_res["content"][1]["mimeType"] == "image/jpeg"
                assert len(_b64.b64decode(obs_res["content"][1]["data"])) > 100

                # Direct CUA: skyfall_act executes batch + temporary mode override restores original mode
                drv.calls.clear()
                act_res = await _mcp_call(
                    "skyfall_act",
                    {"actions": ["click 400 300 left", 'type "hello"', "press Return"], "mode": "drive", "observe_after": True},
                )
                assert not act_res.get("isError")
                act_data = _json.loads(act_res["content"][0]["text"])
                assert act_data["ok"] is True
                assert len(act_data["results"]) == 3
                assert len(act_res["content"]) == 2 and act_res["content"][1]["type"] == "image"
                assert [op for op, _ in drv.calls] == ["click", "type", "press"]
                assert sky.mode == ExecutionMode.DRIVE

                # Guide Mode: draws circle/arrow, refuses click!
                guide_ok = await _mcp_call("skyfall_guide", {"annotations": ["circle 500 500 40", "clear"]})
                assert not guide_ok.get("isError")
                assert any(ev == "guide.draw" for ev, _ in events)
                guide_bad = await _mcp_call("skyfall_guide", {"annotations": ["click 500 500 left"]})
                assert guide_bad.get("isError") is True

                # skyfall_say emits bubble silently by default
                say_res = await _mcp_call("skyfall_say", {"text": "Ready!"})
                assert not say_res.get("isError")
                assert any(ev == "bubble.stream" and d.get("text") == "Ready!" for ev, d in events)

                # Delegation: skyfall_do runs full Skyfall loop and returns replies + actions
                drv.calls.clear()
                do_res = await _mcp_call("skyfall_do", {"goal": "click center", "wait": True})
                assert not do_res.get("isError")
                do_data = _json.loads(do_res["content"][0]["text"])
                assert do_data["status"] == "done"
                assert "Delegated done" in do_data["replies"]
                assert any("click 500 500 left" in a for a in do_data["actions"])

                # Async delegation + mid-task steer via skyfall_steer
                start_res = await _mcp_call("skyfall_do", {"goal": "do a slow task", "wait": False})
                assert _json.loads(start_res["content"][0]["text"])["status"] == "started"
                await asyncio.sleep(0.08)
                steer_res = await _mcp_call("skyfall_steer", {"instruction": "switch to quick finish"})
                assert not steer_res.get("isError")
                if sky.active_task:
                    await asyncio.wait_for(sky.active_task, timeout=2.0)
                st_res = await _mcp_call("skyfall_status", {})
                st_data = _json.loads(st_res["content"][0]["text"])
                assert st_data["busy"] is False
                assert "Steered cleanly" in (st_data["last_run"] or {}).get("replies", [])

                # User priority: user-initiated command ALWAYS blocks MCP from hijacking!
                u_task = sky.start_utterance_background("do a slow task", source="user")
                assert u_task is not None
                await asyncio.sleep(0.05)
                blocked = await _mcp_call("skyfall_act", {"actions": ["click 100 100 left"]})
                assert blocked.get("isError") is True
                assert _json.loads(blocked["content"][0]["text"])["status"] == "busy_with_user"
                await sky.cancel("double_escape")
                await asyncio.sleep(0.05)

            # Control WS disconnect NEVER cancels or disrupts the desktop SkyfallLoop!
            class _FakeControlWS:
                def __init__(self) -> None:
                    self._msgs = [_json.dumps({"type": "mcp.call", "id": "c1", "name": "skyfall_status", "arguments": {}})]
                    self.sent: list[dict[str, Any]] = []

                async def send(self, raw: str) -> None:
                    self.sent.append(_json.loads(raw))

                def __aiter__(self):
                    return self

                async def __anext__(self) -> str:
                    if not self._msgs:
                        raise StopAsyncIteration
                    return self._msgs.pop(0)

            ctrl_ws = _FakeControlWS()
            await server_mod.handle_control(ctrl_ws, hub)
            assert len(ctrl_ws.sent) == 1 and ctrl_ws.sent[0]["type"] == "mcp.result"
            assert hub.active_loop is sky  # desktop session untouched!
        finally:
            await hub.close()
            assert hub.mcp_http_running is False

    asyncio.run(_run_all())


def test_guide_mode_parity_demos_circle_walkthrough_multimonitor_and_cancel(monkeypatch):
    """v0.2.31: Guide Mode parity acceptance checks:
    - Passive mouse-circle detection (geometry, 12s TTL, window-switch clear, negative-offset monitor coords)
    - Read-only DSL (`box`, `drag_demo`, `seq`) with zero OS input
    - Structured MCP `skyfall_guide` (`point`, `box`, `drag`, 3-target `sequence`, stale `#N` error)
    - Secondary mixed-DPI/left-of-primary coordinate mapping & `guide.rendered` paint receipt verification
    - Step-by-step Guide walkthrough progression & double-Esc atomic cancel
    """
    import json as _json
    import math as _math
    from skyfall_brain import loop as loop_mod
    from skyfall_brain import mcp_server as mcp_mod
    from skyfall_brain.capture import MonitorInfo
    from skyfall_brain.gesture_circle import PassiveCircleTracker, circle_from_points
    from skyfall_brain.providers.base import StreamTiming
    from skyfall_brain.types import ElementInfo

    # 1. Passive mouse-circle recognition: deliberate closed loop recognized; straight line rejected
    line_pts = [(100 + i * 10, 200) for i in range(25)]
    assert circle_from_points(line_pts) is None

    cx, cy, radius = -1400, 420, 90  # On a left secondary monitor (negative X!)
    circle_pts = [
        (int(round(cx + radius * _math.cos(2 * _math.pi * i / 28))),
         int(round(cy + radius * _math.sin(2 * _math.pi * i / 28))))
        for i in range(29)
    ]
    rect = circle_from_points(circle_pts)
    assert rect is not None
    assert 150 <= rect[2] <= 210 and 150 <= rect[3] <= 210

    mon1 = MonitorInfo(1, 0, 0, 1920, 1080, is_primary=True, position_hint="primary", scale_factor=1.0)
    mon2 = MonitorInfo(2, -1920, 0, 1920, 1080, is_primary=False, position_hint="left", scale_factor=1.0)
    mons = [mon1, mon2]

    tracker = PassiveCircleTracker(ttl_s=12.0)
    t_base = 1000.0
    found = None
    for idx_p, pt in enumerate(circle_pts):
        res_f = tracker.feed_sample(pt, (4242, 999), mono_now=idx_p * 0.04, wall_now=t_base)
        if res_f is not None:
            found = res_f
    assert found is not None

    # Valid within 12s on same window, mapped to Monitor 2 normalized 0..1000 grid!
    rec = tracker.recent(monitors=mons, current_window=(4242, 999), wall_now=t_base + 5.0)
    assert rec is not None and rec["monitor"] == 2
    assert 200 <= rec["grid_1000"]["x"] <= 260
    # Different foreground window -> rejected!
    assert tracker.recent(monitors=mons, current_window=(4242, 888), wall_now=t_base + 5.0) is None
    # Expired (>12s) -> rejected!
    assert tracker.recent(monitors=mons, current_window=(4242, 999), wall_now=t_base + 13.0) is None

    # 2. New read-only Guide DSL verbs parse cleanly and NEVER act
    c_box = parse_line('box 200 180 400 300 tr "Select these cards"')
    assert c_box is not None and c_box.op == "guide_box" and c_box.is_acting is False
    assert c_box.args["start_corner"] == "tr" and c_box.args["label"] == "Select these cards"

    c_drag = parse_line('drag_demo 100 200 120 40 700 250 150 100 "Move to folder"')
    assert c_drag is not None and c_drag.op == "guide_drag" and c_drag.is_acting is False
    assert c_drag.args["x2"] == 700 and c_drag.args["label"] == "Move to folder"

    c_seq = parse_line('seq 100,200 500,500 850,780 "Three steps"')
    assert c_seq is not None and c_seq.op == "guide_seq" and c_seq.is_acting is False
    assert len(c_seq.args["targets"]) == 3 and c_seq.args["caption"] == "Three steps"

    # 3. Structured MCP `skyfall_guide` (point, box, drag, 3-target sequence, mixed-DPI secondary monitor,
    #    stale #N error, paint receipt verification, read-only invariant, and double-Esc cancel!)
    monkeypatch.setattr(loop_mod, "list_monitors", lambda: mons)
    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *a, **kw: None)

    async def _run_guide_tests():
        emitted: list[tuple[str, dict[str, Any]]] = []
        drv = _BackgroundNeedsForegroundDriver()
        drv.connected = True
        drv.elements = {
            5: ElementInfo(index=5, token="el_5", role="button", label="Export", x=-960, y=540, width=92, height=30),
        }

        sky_holder: dict[str, SkyfallLoop] = {}

        async def emit(ev: str, data: dict[str, Any]) -> None:
            emitted.append((ev, data))
            # Simulate attached OverlayApp committing paint frame & acknowledging `guide.rendered`
            if ev == "guide.demo" and "sky" in sky_holder:
                rid = str(data.get("render_id") or "")
                asyncio.get_running_loop().call_soon(
                    sky_holder["sky"].guide_rendered,
                    rid,
                    {"rendered": True, "monitor": data.get("monitor"), "pixel_ratio": 1.0},
                )

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.GUIDE), emit=emit, driver=drv, frames=FrameRingBuffer())
        sky.cursor_attached = True
        sky_holder["sky"] = sky

        # Box selection on secondary left monitor (Monitor 2, left=-1920): exact physical mapping + paint receipt!
        r_box = await mcp_mod.dispatch_mcp_tool(
            sky,
            "skyfall_guide",
            {"monitor": 2, "box": {"x": 500, "y": 500, "w": 250, "h": 200, "start_corner": "auto", "label": "Select region"}},
        )
        assert not r_box.get("isError")
        b_data = _json.loads(r_box["content"][0]["text"])
        assert b_data["rendered"] is True and b_data["verified_by_overlay"] is True and b_data["monitor"] == 2
        demo_ev = [d for ev, d in emitted if ev == "guide.demo"][-1]
        assert demo_ev["shape"] == "box"
        assert demo_ev["clear_first"] is True
        assert demo_ev["rect"] == {"x": -960, "y": 540, "w": 480, "h": 216}
        # Regression guard (v0.2.32): clear_first is handled atomically inside guide.demo —
        # NEVER emit a separate guide.clear right before guide.demo (avoids Linux X11 map thrash).
        assert not any(ev == "guide.clear" for ev, _ in emitted)

        # Drag demonstration (source -> destination)
        r_drag = await mcp_mod.dispatch_mcp_tool(
            sky,
            "skyfall_guide",
            {
                "monitor": 1,
                "drag": {
                    "from": {"x": 100, "y": 200, "w": 100, "h": 50},
                    "to": {"x": 800, "y": 300, "w": 150, "h": 100},
                    "label": "Drag file here",
                },
            },
        )
        assert not r_drag.get("isError")
        d_ev = [d for ev, d in emitted if ev == "guide.demo"][-1]
        assert d_ev["shape"] == "drag" and d_ev["from"]["x"] == 192 and d_ev["to"]["x"] == 1536

        # Ordered 3-target sequence (mixing #N element ref + 0..1000 coords)
        r_seq = await mcp_mod.dispatch_mcp_tool(
            sky,
            "skyfall_guide",
            {
                "monitor": 2,
                "sequence": {
                    "targets": [
                        {"element": "#5", "label": "First"},
                        {"x": 250, "y": 250, "w": 80, "h": 40, "label": "Second"},
                        {"x": 750, "y": 750, "w": 80, "h": 40, "label": "Third"},
                    ],
                    "caption": "Follow 1-2-3",
                },
            },
        )
        assert not r_seq.get("isError")
        s_data = _json.loads(r_seq["content"][0]["text"])
        assert s_data["target_count"] == 3 and s_data["verified_by_overlay"] is True
        s_ev = [d for ev, d in emitted if ev == "guide.demo"][-1]
        assert [t["number"] for t in s_ev["targets"]] == [1, 2, 3]

        # Stale/missing #N element returns a clear error instead of guessing
        r_stale = await mcp_mod.dispatch_mcp_tool(
            sky,
            "skyfall_guide",
            {"monitor": 1, "point": {"element": "#999", "label": "Missing"}},
        )
        assert r_stale.get("isError") is True
        assert "expired" in r_stale["content"][0]["text"].lower()

        # Unavailable monitor returns a clear error
        r_badmon = await mcp_mod.dispatch_mcp_tool(
            sky,
            "skyfall_guide",
            {"monitor": 9, "point": {"x": 500, "y": 500}},
        )
        assert r_badmon.get("isError") is True

        # Strict read-only check: ZERO OS clicks/keys/drags executed across all Guide demos!
        assert drv.calls == []

        # Walkthrough step 1 -> user says "opened it" -> step 2 receives active walkthrough context!
        seen_sys: list[str] = []

        class _WalkProvider:
            name = "fake:walk"
            supports_images = False
            supports_audio_in = False

            def __init__(self) -> None:
                self.timing = StreamTiming()

            async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
                seen_sys.append(messages[0].content)
                self.timing.mark_headers()
                self.timing.mark_token()
                if len(seen_sys) == 1:
                    yield 'point 80 30 "Open File menu"\nsay "Open the File menu first."\ndone\n'
                else:
                    yield 'point 120 180 "Click Export as PDF"\nsay "Now click Export as PDF."\ndone\n'
                self.timing.mark_done()

        monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _WalkProvider())
        await sky.handle_utterance("walk me through exporting as PDF")
        await sky.handle_utterance("opened it, next")
        assert len(seen_sys) == 2
        assert "Already shown steps:" in seen_sys[1]
        assert "Open the File menu first." in seen_sys[1]
        assert drv.calls == []  # Walkthrough stayed 100% read-only!

        # Double-Esc clears Guide walkthrough, emits guide.clear + idle cleanly
        await sky.cancel("double_escape")
        assert sky._guide_walk == {}
        assert any(ev == "guide.clear" for ev, _ in emitted)
        assert emitted[-1] == ("cursor.state", {"state": "idle", "label": ""})

    asyncio.run(_run_guide_tests())


def test_v0233_wake_on_change_wait_and_bounded_acp_history(monkeypatch):
    """v0.2.33 speedups:
    - Wake-on-change `wait <ms>` ignores tiny blinking cursors/clock ticks, wakes immediately on real
      UI/board changes, reuses the captured frame without redundant AX crawls, and interrupts in <=20ms.
    - ACP counts all planner prompts and prepares a clean standby before the sixth turn.
    """
    import time
    from PIL import Image, ImageDraw
    from skyfall_brain import capture as cap_mod
    from skyfall_brain import capture_gate as cg_mod
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers import antigravity as agy_mod
    from skyfall_brain.providers.base import StreamTiming
    from skyfall_brain.types import ElementInfo, Frame

    # 1. Tiny clock/cursor tick (18x18 px on 960x540) must NOT falsely wake `wait`
    base_img = Image.new("RGB", (960, 540), (32, 36, 42))
    tick_img = base_img.copy()
    ImageDraw.Draw(tick_img).rectangle([900, 10, 918, 28], fill=(240, 240, 240))
    base_thumb = cg_mod.frame_luma_thumb(base_img)

    monkeypatch.setattr(cap_mod, "_grab_pil_sync", lambda _mon=None: tick_img)
    t0 = time.monotonic()
    f_tick, woke_tick = cap_mod.wait_for_screen_change_or_timeout_sync(
        base_thumb, None, max_edge=640, min_wait_s=0.05, max_wait_s=0.18, poll_s=0.04, post_change_settle_s=0.02
    )
    dt_tick = time.monotonic() - t0
    assert f_tick is not None and woke_tick is False
    assert dt_tick >= 0.14

    # 2. Meaningful localized change (two 80x80 squares, like a chess move or popup) wakes immediately!
    moved_img = base_img.copy()
    d = ImageDraw.Draw(moved_img)
    d.rectangle([240, 200, 320, 280], fill=(235, 225, 180))
    d.rectangle([320, 120, 400, 200], fill=(120, 175, 95))

    polls = {"n": 0}

    def _delayed_move(_mon=None):
        polls["n"] += 1
        return base_img if polls["n"] == 1 else moved_img

    monkeypatch.setattr(cap_mod, "_grab_pil_sync", _delayed_move)
    t1 = time.monotonic()
    f_moved, woke_moved = cap_mod.wait_for_screen_change_or_timeout_sync(
        base_thumb, None, max_edge=640, min_wait_s=0.04, max_wait_s=4.0, poll_s=0.04, post_change_settle_s=0.02
    )
    dt_moved = time.monotonic() - t1
    assert f_moved is not None and woke_moved is True
    assert dt_moved < 1.0, f"Wake-on-change wait did not wake early (took {dt_moved:.2f}s)"

    transient_frames = iter((moved_img, base_img))
    monkeypatch.setattr(cap_mod, "_grab_pil_sync", lambda _mon=None: next(transient_frames, base_img))
    _, woke_transient, _ = cap_mod.wait_for_monitors_change_sync(
        None, baseline_thumbs={1: base_thumb}, min_wait_s=0.0, max_wait_s=0.12,
        poll_s=0.025, post_change_settle_s=0.0, stable_change_s=0.06,
    )
    assert woke_transient is False

    # A small, stable control moved on a full-size display. The detailed
    # monitor thumbnail sees it which the ordinary low-res wait can miss.
    before_control = Image.new("RGB", (1920, 1080), (32, 36, 42))
    after_control = before_control.copy()
    ImageDraw.Draw(before_control).rectangle([384, 360, 413, 389], fill=(240, 240, 240))
    ImageDraw.Draw(after_control).rectangle([960, 360, 989, 389], fill=(240, 240, 240))
    assert cg_mod.luma_thumb_change_metrics(
        cg_mod.frame_luma_thumb(before_control), cg_mod.frame_luma_thumb(after_control),
    )[1] < 15
    frames = iter((before_control, after_control))
    monkeypatch.setattr(cap_mod, "_grab_pil_sync", lambda _mon=None: next(frames, after_control))
    _, woke_control, _ = cap_mod.wait_for_monitors_change_sync(
        None, min_wait_s=0.0, max_wait_s=0.20, poll_s=0.025,
        post_change_settle_s=0.0, stable_change_s=0.05,
    )
    assert woke_control is True

    # 3. Headless fallback (baseline_thumb=None) respects stop_check interrupt immediately
    stop_flag = {"hit": False}
    t2 = time.monotonic()

    def _stop_soon():
        if time.monotonic() - t2 >= 0.05:
            stop_flag["hit"] = True
        return stop_flag["hit"]

    f_int, woke_int = cap_mod.wait_for_screen_change_or_timeout_sync(
        None, None, max_edge=640, max_wait_s=5.0, stop_check=_stop_soon
    )
    assert f_int is None and woke_int is False and (time.monotonic() - t2) < 0.5

    # 4. SkyfallLoop end-to-end (including multi-monitor!): `monitor 3` + `wait 5000` polls Monitor 3
    #    (left monitor at x=-1920), wakes early on change, reuses prefetched frame (no 2nd grab),
    #    and static `wait 400` skips AX refresh completely!
    cap_calls: list[int] = []
    ax_calls: list[int] = []
    seen_prompts: list[str] = []
    waited_monitors: list[tuple[int, int]] = []

    mons3 = [
        cap_mod.MonitorInfo(1, 0, 0, 1920, 1080, is_primary=True, position_hint="primary"),
        cap_mod.MonitorInfo(2, 1920, 0, 1920, 1080, is_primary=False, position_hint="right"),
        cap_mod.MonitorInfo(3, -1920, 0, 1920, 1080, is_primary=False, position_hint="left"),
    ]

    class _WaitSpyDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.elements = {1: ElementInfo(1, "el:1", "button", "Keep", 10, 10, 40, 20)}

        async def refresh_windows(self):
            return []

        async def refresh_elements(self, query=None):
            ax_calls.append(1)
            return []

    class _WaitLoopProvider:
        name = "fake:wait-wake"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.turn = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.turn += 1
            seen_prompts.append(messages[-1].content)
            self.timing.mark_headers()
            self.timing.mark_token()
            if self.turn == 1:
                yield "monitor 3\nwait 5000\n"  # switches to left monitor AND wakes early on Monitor 3 change!
            elif self.turn == 2:
                yield "wait 400\n"   # static screen on Monitor 3 -> timeout without AX crawl!
            else:
                yield "done\n"
            self.timing.mark_done()

    wait_stage = {"call": 0}

    def _fake_wait_monitors(active_mon, mons, **kw):
        wait_stage["call"] += 1
        waited_monitors.append((active_mon.index, active_mon.left))
        frame = Frame(jpeg=b"\xff\xd8\xff\xd9", width=640, height=360, ts=time.monotonic(), seq=wait_stage["call"])
        if wait_stage["call"] == 1:
            return frame, True, active_mon.index   # woke early on screen change!
        return frame, False, None      # static timeout

    def _fake_cap(edge=1920, _m=None, **_kw):
        cap_calls.append(edge)
        return Frame(jpeg=b"\xff\xd8\xff\xd9", width=640, height=360, ts=time.monotonic(), seq=0)

    monkeypatch.setattr(loop_mod, "list_monitors", lambda: mons3)
    monkeypatch.setattr(loop_mod, "grab_screen_thumb", lambda _m=None: base_thumb)
    monkeypatch.setattr(loop_mod, "wait_for_monitors_change_sync", _fake_wait_monitors)
    monkeypatch.setattr(loop_mod, "capture_frame_now", _fake_cap)
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _WaitLoopProvider())

    async def _run_wait_loop():
        async def emit(_e, _d):
            pass

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=_WaitSpyDriver(), frames=FrameRingBuffer())
        await sky.handle_utterance("watch for the change on my left monitor")
        # Both wait calls watched Monitor 3 (left monitor at x=-1920)!
        assert waited_monitors == [(3, -1920), (3, -1920)]
        # Only Turn 1 initial observe called capture_frame_now; both wait turns reused wait's prefetched frame!
        assert len(cap_calls) == 1
        # AX refresh ran once (when wait woke on change) and was SKIPPED on the static wait timeout!
        assert len(ax_calls) == 1
        assert len(seen_prompts) == 3
        assert "screen changed after" in seen_prompts[1]

    asyncio.run(_run_wait_loop())

    class _MockACPClient:
        def __init__(self) -> None:
            self.closed = False
            self.supports_images = True
            self.new_sessions: list[str] = []
            self._queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}
            self.responses: list[str] = []
            self.prefills: list[tuple[str, str]] = []
            self.prompts: list[tuple[str, str]] = []

        def subscribe(self, sid: str) -> asyncio.Queue[dict[str, Any] | None]:
            q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            self._queues[sid] = q
            return q

        def unsubscribe(self, sid: str) -> None:
            self._queues.pop(sid, None)

        async def request(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
            if method == "session/new":
                sid = f"sess-{len(self.new_sessions) + 1}"
                self.new_sessions.append(sid)
                return {"sessionId": sid}
            if method == "session/prompt":
                sid = params["sessionId"]
                prompt = params["prompt"][-1]["text"]
                if "This only prepares the session." in prompt:
                    self.prefills.append((sid, prompt))
                    return {"stopReason": "end_turn"}
                self.prompts.append((sid, prompt))
                txt = self.responses.pop(0)
                q = self._queues.get(sid)
                if q is not None:
                    q.put_nowait({
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}},
                    })
                return {"stopReason": "end_turn"}
            return {}

    async def _run_acp_rotation():
        agy_mod.reset_warm_sessions()
        argv = ["agy", "acp", "--stdio", "--include-default-customizations=false", "--disable-telemetry"]
        mock_client = _MockACPClient()
        mock_client.responses = ["wait 5000\n"] * 2 + ["click 300 400\n"] * 4
        prov = AntigravityProvider("hydrogen", effort="low")
        monkeypatch.setattr(prov, "_build_argv", lambda: argv)

        async def _fake_shared(_argv, _tf=None):
            return mock_client

        monkeypatch.setattr(agy_mod, "_shared_client", _fake_shared)

        async def _run_one():
            out = []
            context = [Message("system", "Planner instructions"), Message("assistant", "Prior action"),
                       Message("user", "Current goal and observation")]
            async for ch in prov._stream_turn(mock_client, argv, context, ()):  # type: ignore[arg-type]
                out.append(ch)
            return "".join(out)

        for _ in range(2):
            assert await _run_one() == "wait 5000\n"
        assert mock_client.new_sessions == ["sess-1"]
        assert agy_mod._WARM_TURN_COUNT[(tuple(argv), "sess-1")] == 2
        assert await _run_one() == "click 300 400\n"
        sess_key = (tuple(argv), "hydrogen", "low")
        await agy_mod._PREWARM_TASKS[sess_key]
        assert agy_mod._PREWARMED_SESSIONS[sess_key] == "sess-2"
        assert mock_client.prefills[0][0] == "sess-2"
        assert "Planner instructions" in mock_client.prefills[0][1]
        assert "Current goal and observation" not in mock_client.prefills[0][1]
        for _ in range(3):
            assert await _run_one() == "click 300 400\n"
        assert mock_client.new_sessions == ["sess-1", "sess-2"]
        assert [session for session, _ in mock_client.prompts] == ["sess-1"] * 5 + ["sess-2"]
        assert mock_client.prompts[-1][1] == "[assistant]\nPrior action\n\n[user]\nCurrent goal and observation"

        # A pending prefill for a later rotation must not delay the sixth real turn.
        agy_mod._WARM_TURN_COUNT[(tuple(argv), "sess-2")] = 5
        pending = asyncio.create_task(asyncio.Event().wait())
        agy_mod._PREWARM_TASKS[sess_key] = pending
        assert await asyncio.wait_for(prov._get_or_create_session(mock_client, argv), 0.5) == ("sess-3", True)
        await asyncio.gather(pending, return_exceptions=True)
        assert pending.cancelled()
        agy_mod.reset_warm_sessions()

    asyncio.run(_run_acp_rotation())

    # 6. Double-Esc (including Windows `rust_double_escape`!) resets session AND immediately
    #    pre-warms a fresh session in the background (while `disconnect` does NOT prewarm).
    prewarm_calls: list[str] = []

    class _PrewarmableProvider:
        name = "fake:prewarm"
        supports_images = False
        supports_audio_in = False

        def __init__(self, spec: str) -> None:
            self._spec = spec
            self.timing = StreamTiming()

        async def prewarm(self) -> bool:
            prewarm_calls.append(self._spec)
            return True

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.timing.mark_headers()
            self.timing.mark_token()
            yield "done\n"
            self.timing.mark_done()

    monkeypatch.setattr(loop_mod, "create_provider", lambda spec, _cfg: _PrewarmableProvider(spec))

    async def _run_double_esc_prewarm():
        async def emit(_e, _d):
            pass

        sky = SkyfallLoop(
            config=Config(mode=ExecutionMode.DRIVE, provider="antigravity:hydrogen"),
            emit=emit,
            driver=CuaDriverBridge(dry_fallback=True),
            frames=FrameRingBuffer(),
        )
        sky._session_history.append(Message("user", "old turn"))
        await sky.cancel("rust_double_escape")
        assert sky._session_history == []
        assert sky._prewarm_task is not None
        await asyncio.wait_for(sky._prewarm_task, timeout=1.0)
        assert prewarm_calls == ["antigravity:hydrogen"]

        # Duplicate Esc x 2 within 350ms is debounced (no second redundant prewarm!)
        await sky.cancel("global_double_escape")
        await asyncio.sleep(0.02)
        assert prewarm_calls == ["antigravity:hydrogen"]

        # After debounce window passes, a fresh Esc x 2 triggers a clean prewarm
        sky._last_double_esc_ts = 0.0
        await sky.cancel("double_escape")
        assert sky._prewarm_task is not None
        await asyncio.wait_for(sky._prewarm_task, timeout=1.0)
        assert prewarm_calls == ["antigravity:hydrogen", "antigravity:hydrogen"]

        # Disconnect resets session without spawning a new prewarm!
        await sky.cancel("disconnect")
        await asyncio.sleep(0.02)
        assert len(prewarm_calls) == 2

    asyncio.run(_run_double_esc_prewarm())


def test_v0234_double_esc_never_leaks_turn_lock_and_auto_evicts_wedged_lock(monkeypatch):
    """v0.2.34 regression:
    1. Double-Esc (`_active_task.cancel()` fired twice 20ms apart like rust_double_escape +
       global_double_escape) while a slow provider stream is awaiting tokens MUST cancel
       `next_task`, run `aiter.aclose()` cleanly (no swallowed RuntimeError), release
       `turn_lock`, and allow the very next normal request to finish immediately!
    2. If `client.turn_lock` is ever wedged beyond timeout, `_acquire_turn_lock` automatically
       evicts and respawns a fresh ACP client instead of hanging forever.
    """
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers import antigravity as agy_mod
    from skyfall_brain.providers.base import StreamTiming

    monkeypatch.setattr(loop_mod, "capture_frame_now", lambda *_a, **_kw: None)

    turn_lock = asyncio.Lock()
    stream_entered = asyncio.Event()
    cleanup_ran = {"closed": False}

    class _LockHoldingProvider:
        name = "fake:lock-holder"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.turn = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.turn += 1
            self.timing.mark_headers()
            await turn_lock.acquire()
            try:
                if self.turn == 1:
                    stream_entered.set()
                    await asyncio.sleep(30.0)
                    yield "wait 5000\n"
                else:
                    self.timing.mark_token()
                    yield 'say "Instant response after double-Esc!"\ndone\n'
                    self.timing.mark_done()
            finally:
                cleanup_ran["closed"] = True
                turn_lock.release()

    prov = _LockHoldingProvider()
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: prov)

    async def _run_cancel_lock():
        bubbles: list[str] = []

        async def emit(ev, data):
            if ev == "bubble.stream" and not data.get("streaming"):
                bubbles.append(str(data.get("text") or ""))

        sky = SkyfallLoop(
            config=Config(mode=ExecutionMode.DRIVE),
            emit=emit,
            driver=CuaDriverBridge(dry_fallback=True),
            frames=FrameRingBuffer(),
        )
        t1 = sky.start_utterance_background("play chess")
        assert t1 is not None
        await asyncio.wait_for(stream_entered.wait(), timeout=2.0)

        # Simulate Windows double-fire: rust_double_escape followed 15ms later by global_double_escape!
        await sky.cancel("rust_double_escape")
        await asyncio.sleep(0.015)
        await sky.cancel("global_double_escape")
        await asyncio.sleep(0.05)

        assert cleanup_ran["closed"] is True
        assert not turn_lock.locked(), "turn_lock leaked after double-Esc!"

        # Next normal request must NOT hang — must complete in < 1.0s!
        await asyncio.wait_for(sky.handle_utterance("normal quick request"), timeout=1.5)
        assert any("Instant response" in b for b in bubbles)

    asyncio.run(_run_cancel_lock())

    # Defense in depth: wedged turn_lock auto-evicts & respawns a fresh ACP client
    async def _run_auto_evict():
        agy_mod.reset_warm_sessions()
        argv = ["agy", "acp", "--stdio"]
        evicted: list[list[str]] = []

        class _StubClient:
            def __init__(self, tag: str) -> None:
                self.tag = tag
                self.closed = False
                self.turn_lock = asyncio.Lock()

        wedged = _StubClient("wedged")
        fresh = _StubClient("fresh")
        await wedged.turn_lock.acquire()  # permanently held!

        async def _fake_evict(a):
            evicted.append(list(a))

        async def _fake_shared(_a, _tf=None):
            return fresh

        monkeypatch.setattr(agy_mod, "_evict_client", _fake_evict)
        monkeypatch.setattr(agy_mod, "_shared_client", _fake_shared)

        p = AntigravityProvider("hydrogen", effort="low")
        got = await p._acquire_turn_lock(wedged, argv, timeout=0.05)  # type: ignore[arg-type]
        try:
            assert got is fresh
            assert len(evicted) == 1
        finally:
            got.turn_lock.release()

    asyncio.run(_run_auto_evict())


def test_v0235_all_monitor_wait_open_autofollow_preroute_ttft_and_debounce(monkeypatch):
    """v0.2.35 speedups:
    1. All-monitor wake-on-change `wait` wakes immediately when a non-active display changes
       while ignoring continuous ambient video playback on another side display.
    2. Cold-launch `open "<App>"` polls `refresh_windows()` until the window appears and
       automatically switches `active_mon` to that window's monitor (cutting 4 turns -> 2!).
    3. Dynamic Turn-1 active-monitor pre-routing routes onto the monitor hosting a mentioned
       already-open app (zero hardcoded app names; cuts 2 turns -> 1!).
    4. First-token (TTFT) stall watchdog cancels a silent upstream stall and retries once on a
       fresh ACP session instead of hanging for 57s.
    """
    import time
    from PIL import Image, ImageDraw
    from skyfall_brain import capture as cap_mod
    from skyfall_brain import loop as loop_mod
    from skyfall_brain.providers import antigravity as agy_mod
    from skyfall_brain.providers.base import StreamTiming
    from skyfall_brain.types import ActionResult, Frame

    m1 = cap_mod.MonitorInfo(1, 0, 0, 1920, 1080, is_primary=True, position_hint="primary")
    m2 = cap_mod.MonitorInfo(2, 1920, 0, 1920, 1080, is_primary=False, position_hint="right")
    m3 = cap_mod.MonitorInfo(3, -1920, 0, 1920, 1080, is_primary=False, position_hint="left")
    mons3 = [m1, m2, m3]

    # 1. All-monitor `wait`: Monitor 3 plays continuous ambient video (changes every frame),
    #    Monitor 1 stays static, Monitor 2 opens a popup on poll #2 -> wakes immediately with changed_mon=2!
    img_static = Image.new("RGB", (640, 360), (30, 34, 40))
    img_popup = img_static.copy()
    ImageDraw.Draw(img_popup).rectangle([120, 80, 420, 260], fill=(230, 230, 235))
    video_frames = [
        Image.new("RGB", (640, 360), (20, 20, 20)),
        Image.new("RGB", (640, 360), (160, 40, 40)),
        Image.new("RGB", (640, 360), (40, 180, 90)),
        Image.new("RGB", (640, 360), (60, 80, 220)),
    ]
    grab_counts = {1: 0, 2: 0, 3: 0}

    def _fake_grab_multi(mon=None):
        idx = mon.index if mon is not None else 1
        grab_counts[idx] += 1
        if idx == 3:
            return video_frames[grab_counts[3] % len(video_frames)]
        if idx == 2:
            # Quiet at baseline (1) and mid-check (2) and first poll (3), then popup appears on grab 4!
            return img_popup if grab_counts[2] >= 4 else img_static
        return img_static

    monkeypatch.setattr(cap_mod, "_grab_pil_sync", _fake_grab_multi)
    t0 = time.monotonic()
    f_all, woke_all, changed_idx = cap_mod.wait_for_monitors_change_sync(
        m1, mons3, max_edge=640, min_wait_s=0.18, max_wait_s=4.0, poll_s=0.04, post_change_settle_s=0.02
    )
    dt_all = time.monotonic() - t0
    assert f_all is not None and woke_all is True
    assert changed_idx == 2, f"Expected Monitor 2 wakeup (ignoring Monitor 3 video), got {changed_idx}"
    assert dt_all < 1.2

    # 2. Cold-launch `open "Spotify"` waits briefly for window on Monitor 2 and auto-follows
    #    -> Turn 2 immediately captures Monitor 2 without wasting `wait` or `monitor 2` turns!
    captured_mons_open: list[int] = []

    class _ColdLaunchDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.refreshes = 0
            self.windows = [
                {"window_id": 10, "pid": 100, "app_name": "WhatsApp.Root.exe", "title": "WhatsApp",
                 "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1030}},
            ]

        async def refresh_windows(self):
            self.refreshes += 1
            if self.refreshes >= 3:
                self.windows = [
                    {"window_id": 10, "pid": 100, "app_name": "WhatsApp.Root.exe", "title": "WhatsApp",
                     "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1030}},
                    {"window_id": 22, "pid": 222, "app_name": "Spotify.exe", "title": "Spotify Premium",
                     "bounds": {"x": 1920, "y": 0, "width": 1920, "height": 1030}},
                ]
            return list(self.windows)

        async def refresh_elements(self, query=None):
            return []

        async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
            if cmd.op == "open":
                # Cold launch returns ok with target_x=None before window appears!
                return ActionResult(ok=True, route="foreground", effect="confirmed", detail={"pid": 222})
            return ActionResult(ok=True, route=delivery_mode, effect="confirmed")

    class _TwoTurnSpotifyProvider:
        name = "fake:open-follow"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.turn = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.turn += 1
            self.timing.mark_headers()
            self.timing.mark_token()
            if self.turn == 1:
                yield 'open "Spotify"\n'
            else:
                assert "Active Monitor: 2" in messages[-1].content
                yield "click 500 905 left\ndone\n"
            self.timing.mark_done()

    def _cap_track(edge=1920, mon=None, **_kw):
        captured_mons_open.append(mon.index if mon else 1)
        jpeg, w, h = cap_mod.encode_jpeg(img_static, max_edge=edge)
        return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0)

    monkeypatch.setattr(loop_mod, "list_monitors", lambda: mons3)
    monkeypatch.setattr(loop_mod, "capture_frame_now", _cap_track)
    monkeypatch.setattr(loop_mod, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: _TwoTurnSpotifyProvider())

    async def _run_open_follow():
        async def emit(_e, _d):
            pass

        drv = _ColdLaunchDriver()
        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=drv, frames=FrameRingBuffer())
        await sky.handle_utterance("open Spotify and unpause my music")
        # Turn 1 captured Monitor 1, `open "Spotify"` waited for window & auto-followed to Monitor 2,
        # and Turn 2 immediately captured Monitor 2 (only 2 turns total instead of 4!)
        assert captured_mons_open == [1, 2, 2]  # Last capture verifies the click on display 2.
        assert sky._active_monitor == 2

    asyncio.run(_run_open_follow())

    # 3. Dynamic Turn-1 pre-routing: Spotify is ALREADY open on Monitor 2 while active_mon=1 ->
    #    "unpause Spotify" immediately captures Monitor 2 on Turn 1 (1 turn instead of 2)!
    captured_mons_pre: list[int] = []

    class _AlreadyOpenDriver(CuaDriverBridge):
        def __init__(self) -> None:
            super().__init__(dry_fallback=True)
            self.connected = True
            self.windows = [
                {"window_id": 10, "pid": 100, "app_name": "WhatsApp.Root.exe", "title": "WhatsApp",
                 "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1030}},
                {"window_id": 22, "pid": 222, "app_name": "Spotify.exe", "title": "Spotify Premium",
                 "bounds": {"x": 1920, "y": 0, "width": 1920, "height": 1030}},
            ]

        async def refresh_windows(self):
            return list(self.windows)

        async def refresh_elements(self, query=None):
            return []

        async def execute(self, cmd, *, delivery_mode: str = "background") -> ActionResult:
            return ActionResult(ok=True, route=delivery_mode, effect="confirmed")

    class _OneTurnProvider:
        name = "fake:preroute"
        supports_images = False
        supports_audio_in = False

        def __init__(self) -> None:
            self.timing = StreamTiming()
            self.calls = 0

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            self.calls += 1
            self.timing.mark_headers()
            self.timing.mark_token()
            assert "Active Monitor: 2" in messages[-1].content
            yield "click 500 905 left\ndone\n"
            self.timing.mark_done()

    p_one = _OneTurnProvider()
    def _cap_pre(edge=1920, mon=None, **_kw):
        captured_mons_pre.append(mon.index if mon else 1)
        jpeg, w, h = cap_mod.encode_jpeg(img_static, max_edge=edge)
        return Frame(jpeg=jpeg, width=w, height=h, ts=time.monotonic(), seq=0)

    monkeypatch.setattr(loop_mod, "capture_frame_now", _cap_pre)
    monkeypatch.setattr(loop_mod, "create_provider", lambda _s, _c: p_one)

    async def _run_preroute():
        async def emit(_e, _d):
            pass

        sky = SkyfallLoop(config=Config(mode=ExecutionMode.DRIVE), emit=emit, driver=_AlreadyOpenDriver(), frames=FrameRingBuffer())
        assert sky._active_monitor == 1
        await sky.handle_utterance("unpause Spotify")
        assert captured_mons_pre == [2, 2]
        assert p_one.calls == 1

    asyncio.run(_run_preroute())

    # 4. TTFT stall watchdog: Attempt 1 stalls with 0 tokens -> cancels stalled session and
    #    automatically retries on a fresh session (sess-2) and succeeds!
    monkeypatch.setitem(agy_mod._TTFT_TIMEOUT_BY_EFFORT, "low", 0.12)

    class _StallThenFastClient:
        def __init__(self) -> None:
            self.closed = False
            self.supports_images = True
            self.turn_lock = asyncio.Lock()
            self.sessions: list[str] = []
            self.cancelled_sessions: list[str] = []
            self._queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}

            class _T:
                def __init__(self, outer):
                    self._outer = outer

                async def send(self, msg):
                    if msg.get("method") == "session/cancel":
                        self._outer.cancelled_sessions.append(str((msg.get("params") or {}).get("sessionId")))

            self.t = _T(self)

        def subscribe(self, sid: str):
            q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            self._queues[sid] = q
            return q

        def unsubscribe(self, sid: str):
            self._queues.pop(sid, None)

        async def request(self, method: str, params: dict[str, Any], timeout: float = 30.0):
            if method == "session/new":
                sid = f"ttft-sess-{len(self.sessions) + 1}"
                self.sessions.append(sid)
                return {"sessionId": sid}
            if method == "session/prompt":
                sid = params["sessionId"]
                if sid == "ttft-sess-1":
                    # Simulate 57s silent upstream stall!
                    await asyncio.sleep(5.0)
                    return {"stopReason": "end_turn"}
                q = self._queues.get(sid)
                if q is not None:
                    q.put_nowait({
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "click 935 915\ndone\n"}},
                    })
                return {"stopReason": "end_turn"}
            return {}

    async def _run_ttft_watchdog():
        agy_mod.reset_warm_sessions()
        argv = ["agy", "acp", "--stdio", "--include-default-customizations=false", "--disable-telemetry"]
        cli = _StallThenFastClient()
        prov = AntigravityProvider("hydrogen", effort="low")
        monkeypatch.setattr(prov, "_build_argv", lambda: argv)

        async def _fake_shared(_a, _tf=None):
            return cli

        monkeypatch.setattr(agy_mod, "_shared_client", _fake_shared)

        chunks = []
        async for ch in prov.stream([Message("system", "sys"), Message("user", "decrease volume")]):
            chunks.append(ch)
        assert "".join(chunks) == "click 935 915\ndone\n"
        assert cli.sessions == ["ttft-sess-1", "ttft-sess-2"]
        assert cli.cancelled_sessions == ["ttft-sess-1"]
        agy_mod.reset_warm_sessions()

    asyncio.run(_run_ttft_watchdog())


def test_launch_provider_login_runs_plain_agy_across_platforms(monkeypatch, tmp_path):
    from skyfall_brain.providers import installer as inst

    cfg = Config()
    launched: list[tuple[list[str], dict[str, Any]]] = []
    bin_dir = tmp_path / "agy-bin"
    bin_dir.mkdir()
    fake_agy = bin_dir / ("agy.exe" if inst.os.name == "nt" else "agy")
    fake_agy.write_text("", encoding="utf-8")

    def fake_popen(argv, **kwargs):
        launched.append((list(argv), dict(kwargs)))
        return object()

    monkeypatch.setattr(inst, "add_dir_to_user_path", lambda _p: True)
    monkeypatch.setattr(inst, "find_agy", lambda _b="": str(fake_agy))
    monkeypatch.setattr(inst.subprocess, "Popen", fake_popen)

    # 1. Windows: opens a fresh console running plain `agy` (no quoted exe path or `login` arg!)
    monkeypatch.setattr(inst.sys, "platform", "win32")
    ok, msg = inst.launch_provider_login("antigravity", cfg)
    assert ok is True
    assert "`agy`" in msg
    assert launched[-1][0] == ["cmd.exe", "/k", "agy"]
    assert str(bin_dir) in launched[-1][1]["env"]["PATH"]

    # 2. macOS: Terminal.app runs plain `agy`
    launched.clear()
    monkeypatch.setattr(inst.sys, "platform", "darwin")
    ok_mac, _ = inst.launch_provider_login("antigravity", cfg)
    assert ok_mac is True
    assert launched[-1][0][0] == "osascript"
    assert any('do script "agy"' in arg for arg in launched[-1][0])

    # 3. Linux: terminal emulator runs plain `agy` with its bin dir on PATH
    launched.clear()
    monkeypatch.setattr(inst.sys, "platform", "linux")
    monkeypatch.setattr(inst.shutil, "which", lambda name: "/usr/bin/gnome-terminal" if name == "gnome-terminal" else None)
    ok_lin, _ = inst.launch_provider_login("antigravity", cfg)
    assert ok_lin is True
    assert launched[-1][0][0] == "gnome-terminal"
    assert any(arg.startswith("agy;") for arg in launched[-1][0])
    assert str(bin_dir) in launched[-1][1]["env"]["PATH"]
