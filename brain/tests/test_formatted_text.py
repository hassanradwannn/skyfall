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
