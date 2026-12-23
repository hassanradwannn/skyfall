"""Core Skyfall Brain Loop:
- Tier 0: Instant local command reflex (<25ms, zero LLM)
- Tier 1/2: Streaming line-by-line DSL execution + real-time typed response bubbles
- Background-first via embedded cua-driver with inline Ask-Before-Foreground escalation!
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable

from .audio.tts import SpeechSynthesizer
from .capture_gate import FrameRingBuffer
from .clock import ActionClock
from .commands import Command, StreamLineParser
from .config import Config
from .driver.cua_bridge import CuaDriverBridge
from .instant import InstantMatcher
from .providers import ProviderError, create_provider
from .safety import assess
from .types import CursorState, ElementInfo, ExecutionMode, ForegroundGrant, Message

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]

SYSTEM_PROMPT_TEMPLATE = """You are Skyfall, an ultra-fast desktop AI agent running on {platform}.
You control the computer by emitting ONE command per line using this exact grammar:

  say "short conversational reply shown in the cursor speech bubble"
  move X Y
  click X Y [left|right|middle]
  double X Y
  drag X1 Y1 X2 Y2
  scroll X Y DX DY
  type "text"
  press KEY[+KEY]
  press #N
  type #N "text"
  open "App or URL"
  point X Y "label"
  circle X Y R
  arrow X1 Y1 X2 Y2
  highlight X Y W H
  clear
  wait MS
  done "brief completion summary"

Rules:
- Always start with a short, friendly `say "..."` line so the user sees your live typed response bubble right next to your cursor immediately.
- Prefer accessibility element indices `#N` (e.g. `press #4`, `type #2 "hello"`) when an element matches, because they run cleanly in Background Mode without stealing mouse focus.
- Use `{primary}` as the primary modifier key on {platform}.
- In Guide mode, NEVER emit click/type/press/open; only use `say`, `move`, `point`, `circle`, `arrow`, `highlight`, and `done`.
- Emit ONLY command lines, no markdown fences or extra prose.
"""


class SkyfallLoop:
    """Manages one interactive Skyfall session."""

    def __init__(
        self,
        config: Config,
        emit: EmitFn,
        driver: CuaDriverBridge,
        frames: FrameRingBuffer,
    ) -> None:
        self.config = config
        self.emit = emit
        self.driver = driver
        self.frames = frames
        self.instant = InstantMatcher()
        self.tts = SpeechSynthesizer(
            backend=config.tts if config.speak_replies else "none",
            api_key=config.api_key("cartesia"),
        )
        self.mode: ExecutionMode = config.mode
        self.provider_spec: str = config.provider
        self._cancel_event = asyncio.Event()
        self._active_task: asyncio.Task[None] | None = None
        self._pending_confirms: dict[str, asyncio.Future[bool]] = {}
        self._pending_fg: dict[str, asyncio.Future[ForegroundGrant]] = {}
        self._session_fg_grant = False
        self._task_fg_grant = False

    def set_mode(self, mode: ExecutionMode) -> None:
        self.mode = mode

    def set_provider(self, spec: str) -> None:
        self.provider_spec = spec

    def resolve_confirm(self, req_id: str, approved: bool) -> None:
        fut = self._pending_confirms.pop(req_id, None)
        if fut and not fut.done():
            fut.set_result(approved)

    def resolve_foreground(self, req_id: str, scope: str) -> None:
        fut = self._pending_fg.pop(req_id, None)
        if fut and not fut.done():
            try:
                grant = ForegroundGrant(scope)
            except ValueError:
                grant = ForegroundGrant.DENY
            fut.set_result(grant)

    async def cancel(self, reason: str = "user") -> None:
        """Emergency stop (Esc x2, Stop button, or physical takeover)."""
        self._cancel_event.set()
        self.tts.stop()
        for fut in list(self._pending_confirms.values()):
            if not fut.done():
                fut.set_result(False)
        for fut in list(self._pending_fg.values()):
            if not fut.done():
                fut.set_result(ForegroundGrant.DENY)
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
        await self.emit("cursor.state", {"state": CursorState.PAUSED.value, "label": f"Stopped ({reason})"})
        await self.emit("guide.clear", {})

    async def handle_utterance(
        self,
        text: str,
        *,
        pointer_x: int | None = None,
        pointer_y: int | None = None,
    ) -> None:
        if self._active_task and not self._active_task.done():
            await self.cancel("replaced")
        self._cancel_event.clear()
        self._task_fg_grant = False
        self._active_task = asyncio.create_task(
            self._run_utterance(text, pointer_x=pointer_x, pointer_y=pointer_y)
        )
        try:
            await self._active_task
        except asyncio.CancelledError:
            pass

    async def _run_utterance(
        self,
        text: str,
        *,
        pointer_x: int | None = None,
        pointer_y: int | None = None,
    ) -> None:
        task_id = uuid.uuid4().hex[:8]
        clock = ActionClock(task_id=task_id, command=text[:80], provider=self.provider_spec)

        # Tier 0: Instant local command reflex (<25 ms, zero LLM!)
        match = self.instant.match(
            text,
            platform=self.config.platform,
            pointer_x=pointer_x,
            pointer_y=pointer_y,
        )
        if match is not None:
            clock.tier = 0
            await self.emit("cursor.state", {"state": CursorState.WORKING.value, "label": "Working"})
            parser = StreamLineParser()
            for line in match.lines:
                for cmd in parser.feed(line + "\n"):
                    await self._dispatch_command(cmd)
            await self.emit("bubble.stream", {"text": match.summary, "streaming": False})
            await self.emit("cursor.state", {"state": CursorState.DONE.value, "label": "Done"})
            await self.emit("telemetry.clock", clock.to_payload())
            return

        # Tier 1/2: Read hot cached AX elements immediately (0 ms wait!) and refresh asynchronously
        await self.emit("cursor.state", {"state": CursorState.THINKING.value, "label": "Thinking"})
        t_obs = time.monotonic()
        elements = list(self.driver.elements.values())
        if not elements and self.driver.connected:
            # First-ever turn: kick off a non-blocking warm refresh so subsequent turns are 0 ms
            asyncio.create_task(self.driver.refresh_elements())
        latest_frame = self.frames.latest
        clock.observe_ms = round((time.monotonic() - t_obs) * 1000.0, 2)

        primary = "cmd" if self.config.platform == "macos" else "ctrl"
        sys_prompt = SYSTEM_PROMPT_TEMPLATE.format(platform=self.config.platform, primary=primary)
        if self.mode == ExecutionMode.GUIDE:
            sys_prompt += "\nCURRENT MODE: GUIDE (read-only! Do NOT click or type; only draw and explain).\n"

        el_lines = "\n".join(
            f"#{e.index} [{e.role}] \"{e.label}\" @ ({e.x}, {e.y})"
            for e in elements[:40]
            if not e.is_password
        )
        user_msg = f"User request: {text}\nMode: {self.mode.value}\n"
        if el_lines:
            user_msg += f"Visible accessibility elements:\n{el_lines}\n"

        try:
            provider = create_provider(self.provider_spec, self.config)
        except ProviderError as exc:
            await self.emit("cursor.state", {"state": CursorState.ERROR.value, "label": "Provider error"})
            await self.emit("bubble.stream", {"text": str(exc), "streaming": False})
            return

        parser = StreamLineParser()
        raw_accum = ""
        executed_any_command = False
        first_line_dispatched = False

        await self.emit("cursor.state", {"state": CursorState.WORKING.value, "label": "Working"})
        try:
            images = [latest_frame] if latest_frame is not None else []
            async for delta in provider.stream(
                [Message("system", sys_prompt), Message("user", user_msg)],
                images=images,
            ):
                if self._cancel_event.is_set():
                    return
                raw_accum += delta
                # Live-stream conversational text into the floating black speech bubble
                # even before a newline completes if the model is writing a `say "..."` or plain reply!
                live_say = _extract_live_say_preview(raw_accum)
                if live_say is not None:
                    await self.emit("bubble.stream", {"text": live_say, "streaming": True})

                for cmd in parser.feed(delta):
                    if not first_line_dispatched:
                        first_line_dispatched = True
                        clock.transport_ms = provider.timing.transport_ms
                        clock.inference_ms = provider.timing.ttft_ms
                    executed_any_command = True
                    await self._dispatch_command(cmd)

            for cmd in parser.flush():
                executed_any_command = True
                await self._dispatch_command(cmd)

            # If a model replied with natural conversational prose instead of DSL lines,
            # still present it cleanly inside the floating response bubble!
            if not executed_any_command and raw_accum.strip():
                clean = raw_accum.strip()
                await self.emit("bubble.stream", {"text": clean, "streaming": False})
                await self.tts.speak(clean)

            await self.emit("cursor.state", {"state": CursorState.DONE.value, "label": "Done"})
            await self.emit("telemetry.clock", clock.to_payload())

        except ProviderError as exc:
            await self.emit("cursor.state", {"state": CursorState.ERROR.value, "label": "Error"})
            await self.emit("bubble.stream", {"text": str(exc), "streaming": False})
        except Exception as exc:
            await self.emit("cursor.state", {"state": CursorState.ERROR.value, "label": "Error"})
            await self.emit("bubble.stream", {"text": f"Unexpected error: {exc}", "streaming": False})

    async def _dispatch_command(self, cmd: Command) -> None:
        if self._cancel_event.is_set():
            return

        # Overlay / conversational commands
        if cmd.op == "say":
            msg = str(cmd.args.get("text") or "")
            await self.emit("bubble.stream", {"text": msg, "streaming": False})
            await self.tts.speak(msg)
            return

        if cmd.op == "done":
            summary = str(cmd.args.get("text") or "")
            if summary:
                await self.emit("bubble.stream", {"text": summary, "streaming": False})
            return

        if cmd.op == "wait":
            await asyncio.sleep(int(cmd.args.get("ms", 0)) / 1000.0)
            return

        if cmd.op == "clear":
            await self.emit("guide.clear", {})
            await self.emit("bubble.clear", {})
            return

        if cmd.op == "numbers":
            els = await self.driver.refresh_elements()
            await self.emit(
                "som.numbers",
                {"points": [{"index": e.index, "x": e.x, "y": e.y, "label": e.label} for e in els]},
            )
            return

        if cmd.op in ("move", "point", "point_el", "circle", "arrow", "highlight"):
            if cmd.op == "point_el":
                el = self.driver.elements.get(int(cmd.args["index"]))
                if el:
                    await self.emit("cursor.move", {"x": el.x, "y": el.y, "pace": self.config.cursor_pace})
                    if lbl := cmd.args.get("label"):
                        await self.emit("bubble.stream", {"text": lbl, "streaming": False})
                return
            if cmd.op == "move":
                await self.emit("cursor.move", {"x": cmd.args["x"], "y": cmd.args["y"], "pace": self.config.cursor_pace})
                return
            if cmd.op == "point":
                await self.emit("cursor.move", {"x": cmd.args["x"], "y": cmd.args["y"], "pace": self.config.cursor_pace})
                if lbl := cmd.args.get("label"):
                    await self.emit("bubble.stream", {"text": lbl, "streaming": False})
                return
            await self.emit("guide.draw", {"shape": cmd.op, **cmd.args})
            return

        # Acting commands: resolve element & run Safety Gate
        el: ElementInfo | None = None
        if cmd.op in ("press_el", "type_el", "focus_el"):
            el = self.driver.elements.get(int(cmd.args["index"]))

        verdict = assess(cmd, mode=self.mode, element=el)
        if verdict.decision == "deny":
            await self.emit("bubble.stream", {"text": verdict.reason, "streaming": False})
            return

        if verdict.decision == "confirm":
            approved = await self._ask_confirm(
                summary=verdict.summary or verdict.reason,
                require_physical=verdict.require_physical_click,
            )
            if not approved:
                await self.emit("bubble.stream", {"text": "Cancelled.", "streaming": False})
                return

        # Animate the Skyfall Cloud Cursor to the target point BEFORE executing!
        tx = el.x if el else cmd.args.get("x")
        ty = el.y if el else cmd.args.get("y")
        if isinstance(tx, int) and isinstance(ty, int) and tx >= 0 and ty >= 0:
            await self.emit(
                "cursor.move",
                {
                    "x": tx,
                    "y": ty,
                    "pace": self.config.cursor_pace,
                    "drive_physical": self.mode == ExecutionMode.DRIVE,
                },
            )
            if cmd.op in ("click", "double", "press_el"):
                await self.emit("cursor.click_fx", {"x": tx, "y": ty})

        if self.mode == ExecutionMode.DRY_RUN:
            return

        # Background-first delivery, with explicit Ask-Before-Foreground escalation!
        delivery = "foreground" if (self.mode == ExecutionMode.DRIVE or self._session_fg_grant or self._task_fg_grant) else "background"
        result = await self.driver.execute(cmd, delivery_mode=delivery)

        if not result.ok and result.needs_foreground:
            grant = await self._ask_foreground(
                reason=result.message or "This window requires foreground access to receive clicks or typing.",
                x=tx if isinstance(tx, int) else None,
                y=ty if isinstance(ty, int) else None,
            )
            if grant == ForegroundGrant.DENY:
                await self.emit("bubble.stream", {"text": "Kept in background. Action skipped.", "streaming": False})
                return
            if grant == ForegroundGrant.TASK:
                self._task_fg_grant = True
            elif grant == ForegroundGrant.SESSION:
                self._session_fg_grant = True
            # Retry ONLY this action in foreground mode
            await self.emit("cursor.state", {"state": CursorState.WORKING.value, "label": "Working"})
            await self.driver.execute(cmd, delivery_mode="foreground")

    async def _ask_confirm(self, *, summary: str, require_physical: bool = False) -> bool:
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_confirms[req_id] = fut
        await self.emit("cursor.state", {"state": CursorState.WAITING.value, "label": "Confirm"})
        await self.emit(
            "confirm.request",
            {"id": req_id, "summary": summary, "timeout_s": 24, "require_physical": require_physical},
        )
        try:
            async with asyncio.timeout(25.0):
                return await fut
        except TimeoutError:
            self._pending_confirms.pop(req_id, None)
            return False

    async def _ask_foreground(self, *, reason: str, x: int | None, y: int | None) -> ForegroundGrant:
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[ForegroundGrant] = asyncio.get_running_loop().create_future()
        self._pending_fg[req_id] = fut
        await self.emit("cursor.state", {"state": CursorState.WAITING.value, "label": "Foreground?"})
        await self.emit(
            "foreground.request",
            {"id": req_id, "reason": reason, "x": x, "y": y, "timeout_s": 24},
        )
        try:
            async with asyncio.timeout(25.0):
                return await fut
        except TimeoutError:
            self._pending_fg.pop(req_id, None)
            return ForegroundGrant.DENY


def _extract_live_say_preview(raw_accum: str) -> str | None:
    """Extract live partial text for the floating speech bubble while streaming."""
    last_line = raw_accum.rsplit("\n", 1)[-1].lstrip()
    if last_line.lower().startswith("say "):
        content = last_line[4:].lstrip()
        if content.startswith('"'):
            content = content[1:]
        if content.endswith('"'):
            content = content[:-1]
        return content
    # If the model is answering directly in prose (doesn't start with a DSL verb)
    verbs = ("move ", "click ", "double ", "drag ", "scroll ", "type ", "press ", "open ", "wait ", "done ", "circle ", "arrow ", "highlight ", "point ", "clear", "numbers")
    if last_line and not last_line.lower().startswith(verbs) and not last_line.startswith("```"):
        if len(last_line) >= 3:
            return last_line
    return None
