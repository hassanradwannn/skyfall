import asyncio
import json
import sys
from pathlib import Path

import pytest

from skyfall_brain import screen_context
from skyfall_brain.config import Config
from skyfall_brain.providers import create_provider
from skyfall_brain.providers import chatgpt
from skyfall_brain.providers.antigravity import _evict_client
from skyfall_brain.providers.base import ProviderError
from skyfall_brain.providers import realtime
from skyfall_brain.types import Frame, Message


async def test_chatgpt_attaches_the_captured_image(monkeypatch):
    screenshot = Frame(b"jpeg data", 100, 100)

    class Input:
        def write(self, data):
            assert data == b"Read the screen"

        async def drain(self):
            pass

        def close(self):
            pass

    class Process:
        stdin = Input()
        returncode = 0

        async def wait(self):
            return self.returncode

    async def launch(*args, cwd, **kwargs):
        assert (Path(cwd) / args[args.index("--image") + 1]).read_bytes() == screenshot.jpeg
        process = Process()
        process.stdout = asyncio.StreamReader()
        process.stdout.feed_data(
            b'{"type":"item.completed","item":{"type":"reasoning","text":"ignored"}}\n'
            b'{"type":"item.completed","item":{"type":"agent_message","text":"Seen"}}\n'
        )
        process.stdout.feed_eof()
        process.stderr = asyncio.StreamReader()
        process.stderr.feed_eof()
        return process

    monkeypatch.setattr(chatgpt.shutil, "which", lambda _: sys.executable)
    monkeypatch.setattr(chatgpt.asyncio, "create_subprocess_exec", launch)
    provider = chatgpt.ChatGPTCodexProvider()
    assert [token async for token in provider.stream(
        [Message("user", "Read the screen")], images=[screenshot],
    )] == ["Seen\n"]


@pytest.mark.parametrize("vision", [True, False])
async def test_custom_acp_sends_an_image_or_local_observations(tmp_path, monkeypatch, vision):
    agent = tmp_path / "test agent.py"
    agent.write_text("""
import json, sys
visual = sys.argv[1] == "vision"
session_started = False
for line in sys.stdin:
    event = json.loads(line)
    method = event.get("method")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {"image": visual}}}
    elif method == "session/new":
        assert not session_started, "The warm ACP session was opened again"
        session_started = True
        assert event["params"]["mcpServers"] == []
        result = {"sessionId": "test"}
    elif method == "session/prompt":
        blocks = event["params"]["prompt"]
        if visual:
            assert blocks[0] == {"type": "image", "mimeType": "image/jpeg", "data": "anBlZw=="}
        else:
            assert len(blocks) == 1 and "(42, 87) Open downloads" in blocks[0]["text"]
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "test", "update": {"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "click 42 87"}}
        }}), flush=True)
        result = {"stopReason": "end_turn"}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": event["id"], "result": result}), flush=True)
""", encoding="utf-8")
    cfg = Config(acp_command=[sys.executable, str(agent), "vision" if vision else "text"])
    provider = create_provider("acp:default", cfg)
    monkeypatch.setattr(screen_context, "screen_text", lambda _: "- (42, 87) Open downloads")
    try:
        assert await provider.prewarm()
        for _ in range(2):
            turn_provider = create_provider("acp:default", cfg)
            chunks = [chunk async for chunk in screen_context.stream_with_screen(
                turn_provider, [Message("user", "Open downloads")], Frame(b"jpeg", 800, 600),
            )]
            assert "".join(chunks) == "click 42 87"
    finally:
        await _evict_client(provider._build_argv())


async def test_image_retry_cannot_repeat_started_actions(monkeypatch):
    class Interrupted:
        supports_images = True

        async def stream(self, messages, *, images=()):
            assert images
            yield "click 42 87\n"
            raise ProviderError("Image input is not supported.")

    monkeypatch.setattr(screen_context, "screen_text", lambda _: pytest.fail("Unexpected retry"))
    stream = screen_context.stream_with_screen(
        Interrupted(), [Message("user", "Open downloads")], Frame(b"jpeg", 800, 600),
    )
    assert await anext(stream) == "click 42 87\n"
    with pytest.raises(ProviderError, match="not supported"):
        await anext(stream)


async def test_openai_realtime_sends_image_in_the_user_message(monkeypatch):
    frames = []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, raw):
            frames.append(json.loads(raw))

        async def __aiter__(self):
            yield '{"type":"response.output_text.delta","delta":"done"}'
            yield '{"type":"response.done","response":{"status":"completed"}}'

    monkeypatch.setattr(realtime.websockets, "connect", lambda *args, **kwargs: Socket())
    provider = create_provider("openai-realtime:default", Config(extra_keys={"openai": "test"}))
    frame = Frame(b"jpeg", 800, 600)
    output = [chunk async for chunk in provider.stream(
        [Message("system", "Skyfall"), Message("user", "Read it")], images=[frame],
    )]
    assert frames[0]["item"]["content"][-1] == {
        "type": "input_image", "image_url": frame.data_url(),
    }
    assert frames[1]["response"]["output_modalities"] == ["text"]
    assert output == ["done"]


async def test_gemini_live_sends_image_before_the_planner_request(monkeypatch):
    from skyfall_brain.providers.gemini_live import LiveEvent

    frame = Frame(b"jpeg", 800, 600)
    sent = []

    class Session:
        def __init__(self, model, *, api_key):
            assert api_key == "test"

        async def connect(self, system, tools):
            assert tools[0].name == "submit_plan"

        async def send_frame(self, image):
            sent.append(image)

        async def send_text(self, text):
            sent.append(text)

        async def events(self):
            yield LiveEvent("tool_call", name="submit_plan", args={"lines": "done"})

        async def close(self):
            pass

    monkeypatch.setattr(realtime, "GeminiLiveSession", Session)
    provider = create_provider("gemini-live:default", Config(extra_keys={"gemini": "test"}))
    assert [chunk async for chunk in provider.stream(
        [Message("user", "Read it")], images=[frame],
    )] == ["done\n"]
    assert sent == [frame, "Read it"]
