import asyncio
import json

import pytest

from skyfall_brain.commands import Command, parse_line
from skyfall_brain.types import ActionResult, FocusedWindow, WindowIdentity

from test_batching import setup


def test_type_decodes_paragraphs_once_and_preserves_literal_paths():
    command = parse_line(r'type #5 "Opening.\n\nNext: \"a quote\"\nClosing."')
    assert command == Command("type_el", {"index": 5, "text": 'Opening.\n\nNext: "a quote"\nClosing.'}, command.raw)
    assert parse_line(r'type "C:\new\test.txt"').args["text"] == r"C:\new\test.txt"
    assert parse_line("type " + json.dumps(r"Show \n literally.")).args["text"] == r"Show \n literally."
    assert parse_line(r'type "unfinished\n').op == "invalid_text"


@pytest.mark.asyncio
async def test_multiline_draft_uses_shift_enter_and_requires_an_observation_before_clicking(monkeypatch):
    sky, driver, _ = setup(monkeypatch, [r'type "Intro.\n\nDetails."' + "\nclick 700 400\ndone\n", "done\n"])
    identity = WindowIdentity(1, 1)
    actions = []

    async def focus(*_):
        return FocusedWindow(identity)

    async def execute(cmd, *, delivery_mode):
        actions.append((cmd.op, cmd.args.get("text") or cmd.args.get("keys"), cmd.args.get("window_target")))
        return ActionResult(ok=True)

    monkeypatch.setattr(driver, "focused_window", focus)
    monkeypatch.setattr(driver, "execute", execute)
    await sky.handle_utterance("Draft these paragraphs in the editor")
    assert actions == [
        ("type", "Intro.", identity), ("press", "shift+return", identity),
        ("press", "shift+return", identity), ("type", "Details.", identity),
    ]
    assert any("Inspect the inserted multiline draft" in action for action in sky.last_run_summary["actions"])


@pytest.mark.asyncio
async def test_invalid_text_does_not_allow_a_later_submit_in_the_same_batch(monkeypatch):
    sky, driver, _ = setup(monkeypatch, ['type "Unfinished\npress Return\ndone\n', "done\n"])
    await sky.handle_utterance("Compose a draft")
    assert driver.actions == []
    assert any("JSON-quoted" in action for action in sky.last_run_summary["actions"])


@pytest.mark.asyncio
async def test_provider_prepares_text_while_navigation_is_waiting(monkeypatch):
    sky, driver, provider = setup(monkeypatch, [])
    in_navigation = asyncio.Event()
    draft_produced = asyncio.Event()
    written = []

    async def stream(messages, *, images):
        provider.displays.append(images[0].display_id)
        if len(provider.displays) == 1:
            yield "click 240 400\n"
            await in_navigation.wait()
            yield 'draft post "A prepared post."\n'
            draft_produced.set()
        else:
            assert "Prepared text names: post." in messages[-1].content
            yield "type_draft post\ndone\n"

    async def execute(cmd, *, delivery_mode):
        if cmd.op == "click":
            in_navigation.set()
            await asyncio.wait_for(draft_produced.wait(), timeout=1)
        elif cmd.op == "type":
            written.append(cmd.args["text"])
        return ActionResult(ok=True)

    monkeypatch.setattr(provider, "stream", stream)
    monkeypatch.setattr(driver, "execute", execute)
    await sky.handle_utterance("Navigate to the editor and draft this post")
    assert written == ["A prepared post."]
    assert provider.displays == ["1", "1"]


def test_say_decodes_newlines_and_preserves_latex_commands():
    cmd = parse_line(r'say "Residuals:\n- $V_{X_i} = X_i - \bar{X}$\n- Check $a \neq b$ and $\nabla f = 0$"')
    assert cmd is not None and cmd.op == "say"
    assert cmd.args["text"] == "Residuals:\n- $V_{X_i} = X_i - \\bar{X}$\n- Check $a \\neq b$ and $\\nabla f = 0$"

    escaped = parse_line(r'say "Quote \"ok\" and \\bar{Y} with \frac{1}{n}"')
    assert escaped is not None and escaped.args["text"] == 'Quote "ok" and \\bar{Y} with \\frac{1}{n}'


@pytest.mark.asyncio
async def test_guide_explanation_preserves_multiple_says_and_ignores_trailing_clear(monkeypatch):
    from skyfall_brain.types import ExecutionMode

    sky, _driver, _provider = setup(
        monkeypatch,
        [
            'point 500 320 "Residuals"\n'
            r'say "The **residuals** measure distance from the mean:\n- $V_{X_i} = X_i - \bar{X}$"' + "\n"
            r'say "And $V_{Y_i} = Y_i - \bar{Y}$ for the second dataset."' + "\n"
            "clear\n"
            "done\n",
        ],
    )
    sky.set_mode(ExecutionMode.GUIDE)
    events: list[tuple[str, dict]] = []
    orig_emit = sky._send_event

    async def record(ev: str, data: dict) -> None:
        events.append((ev, dict(data)))
        await orig_emit(ev, data)

    sky._send_event = record
    await sky.handle_utterance("Explain the residuals on this slide")

    final_bubbles = [d for ev, d in events if ev == "bubble.stream" and not d.get("streaming")]
    assert final_bubbles
    last_bubble = final_bubbles[-1]
    assert last_bubble.get("guide") is True
    assert "V_{X_i} = X_i - \\bar{X}" in last_bubble["text"]
    assert "V_{Y_i} = Y_i - \\bar{Y}" in last_bubble["text"]
    assert "\n" in last_bubble["text"]
    assert not any(ev == "bubble.clear" for ev, _ in events)
    demos = [d for ev, d in events if ev == "guide.demo"]
    assert demos and demos[-1]["duration_ms"] >= 8500


def test_bubble_duration_setting_persists_and_validates(tmp_path, monkeypatch):
    from skyfall_brain import settings_store
    from skyfall_brain.config import Config

    monkeypatch.setattr(settings_store, "settings_json_path", lambda: tmp_path / "settings.json")
    cfg = Config()
    assert settings_store.load_ui_settings(cfg)["bubble_duration"] == "balanced"
    saved = settings_store.save_ui_settings({"bubble_duration": "brief"}, cfg)
    assert saved["bubble_duration"] == "brief"
    assert settings_store.load_ui_settings(cfg)["bubble_duration"] == "brief"
    ignored = settings_store.save_ui_settings({"bubble_duration": "invalid_value"}, cfg)
    assert ignored["bubble_duration"] == "brief"


@pytest.mark.asyncio
async def test_truncated_live_say_stream_is_finalized(monkeypatch):
    """A live `say` preview that ends without a parsed `say` line must still emit streaming=False."""
    sky, _driver, provider = setup(monkeypatch, [])

    async def stream(_messages, *, images):
        yield 'say "The rule for the variance of the weighted mean'
        # Stream ends mid-line before closing quote or newline, then parser.flush runs
        # Simulate an unparsed/partial live preview by ending with an unquoted say line that
        # produces a live preview; verify the final bubble.stream event always sets streaming=False.

    monkeypatch.setattr(provider, "stream", stream)
    events: list[tuple[str, dict]] = []
    orig_emit = sky._send_event

    async def record(ev: str, data: dict) -> None:
        events.append((ev, dict(data)))
        await orig_emit(ev, data)

    sky._send_event = record
    await sky.handle_utterance("Explain the variance of the weighted mean")

    bubble_events = [d for ev, d in events if ev == "bubble.stream"]
    assert bubble_events
    assert bubble_events[-1]["streaming"] is False
    assert "variance of the weighted mean" in bubble_events[-1]["text"]
