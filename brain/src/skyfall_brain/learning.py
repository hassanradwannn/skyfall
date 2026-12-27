"""Collect semantic evidence during an explicitly armed workflow lesson."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .driver import desktop_focus
from .driver.cua_bridge import CuaDriverBridge
from .memory import name_key
from .types import ElementInfo, FocusedWindow, WindowIdentity

_CLICKABLE = ("button", "link", "menuitem", "listitem", "tab", "checkbox", "radio", "toggle", "row", "treeitem",
              "checkbutton", "pushbutton", "pagetab", "option")
_MAX_STEPS = 32


def role_key(role: str) -> str:
    return "".join(name_key(role).split()).removeprefix("controltype").removeprefix("ax")


class PointerButtons:
    """Read the left mouse button and pointer only while a lesson is armed."""

    def __init__(self) -> None:
        self._read: Callable[[], tuple[int, int, bool] | None] | None = None
        self._close: Callable[[], None] | None = None
        if sys.platform == "win32":
            from ctypes import wintypes

            api = ctypes.WinDLL("user32", use_last_error=True)
            api.GetAsyncKeyState.argtypes = (ctypes.c_int,)
            api.GetAsyncKeyState.restype = ctypes.c_short
            api.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
            button = 2 if api.GetSystemMetrics(23) else 1  # SM_SWAPBUTTON

            def windows():
                point = wintypes.POINT()
                if api.GetCursorPos(ctypes.byref(point)):
                    return point.x, point.y, api.GetAsyncKeyState(button) < 0
                return None

            self._read = windows
        elif desktop_focus.is_x11():
            from Xlib import X, display

            connection = display.Display()
            root = connection.screen().root

            def x11():
                sample = root.query_pointer()
                return sample.root_x, sample.root_y, bool(sample.mask & X.Button1Mask)

            self._close = connection.close
            self._read = x11
        elif sys.platform == "darwin":
            import Quartz
            import objc

            listen_access = getattr(Quartz, "CGPreflightListenEventAccess", None)
            if listen_access is not None and not listen_access():
                return

            def macos():
                with objc.autorelease_pool():
                    event = Quartz.CGEventCreate(None)
                    if event is None:
                        return None
                    point = Quartz.CGEventGetLocation(event)
                    down = Quartz.CGEventSourceButtonState(Quartz.kCGEventSourceStateCombinedSessionState,
                                                           Quartz.kCGMouseButtonLeft)
                    return round(point.x), round(point.y), bool(down)

            self._read = macos

    def read(self) -> tuple[int, int, bool] | None:
        return self._read() if self._read is not None else None

    def close(self) -> None:
        if self._close is not None:
            self._close()


@dataclass(slots=True)
class LessonView:
    identity: WindowIdentity
    app: str
    title: str
    elements: list[ElementInfo]
    visible: set[WindowIdentity]
    bounds: tuple[int, int, int, int]
    observed: float
    owner: WindowIdentity | None = None


def control_at(view: LessonView, x: int, y: int) -> ElementInfo | None:
    hits = [el for el in view.elements if el.enabled and el.label.strip() and not el.is_password
            and (el.edit_fingerprint is not None or any(role_key(el.role).endswith(r) for r in _CLICKABLE))
            and abs(x - el.x) <= el.width / 2 and abs(y - el.y) <= el.height / 2]
    if not hits:
        return None
    target = min(hits, key=lambda el: el.width * el.height)
    matches = [el for el in view.elements if el.enabled and not el.is_password
               and role_key(el.role) == role_key(target.role) and name_key(el.label) == name_key(target.label)]
    if target.automation_id and not target.automation_id.isdecimal():
        ids = [el for el in view.elements if el.enabled and el.automation_id == target.automation_id]
        if len(ids) == 1:
            return target
    return target if len(matches) == 1 else None


class WorkflowLesson:
    def __init__(self, driver: CuaDriverBridge, goal: str, recording_allowed: Callable[[], bool],
                 emit: Callable[[str, dict[str, Any]], Any]) -> None:
        self.driver = driver
        self.goal = goal
        self.recording_allowed = recording_allowed
        self.emit = emit
        self.steps: list[dict[str, Any]] = []
        self.view: LessonView | None = None
        self.guided = True
        self.unresolved = 0
        self._stop = threading.Event()
        self._stop_sampling = threading.Event()
        self._pointer_task: asyncio.Task[None] | None = None
        self._observer: asyncio.Task[None] | None = None
        self._snap_lock = asyncio.Lock()
        self._pending: tuple[int, LessonView, float] | None = None
        self._edit: tuple[LessonView, ElementInfo, float] | None = None

    async def start(self, *, passive: bool = True) -> None:
        if not await self.driver.start():
            return
        try:
            await self.inspect()
        except TimeoutError:
            pass
        if not passive:
            return
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[bool] = loop.create_future()
        self._pointer_task = asyncio.create_task(asyncio.to_thread(self._sample_buttons, loop, ready))
        try:
            self.guided = not await asyncio.wait_for(asyncio.shield(ready), 0.5)
        except TimeoutError:
            self._stop_sampling.set()
        if not self.guided:
            self._observer = asyncio.create_task(self._observe_until_stopped())

    def _sample_buttons(self, loop: asyncio.AbstractEventLoop, ready: asyncio.Future[bool]) -> None:
        def announce(available: bool) -> None:
            if not ready.done():
                ready.set_result(available)

        sampler = None
        try:
            sampler = PointerButtons()
            initial = sampler.read()
            loop.call_soon_threadsafe(announce, initial is not None)
            if initial is None:
                return
            down = initial[2]
            while not self._stop_sampling.wait(0.012):
                sample = sampler.read()
                if sample is None:
                    continue
                x, y, pressed = sample
                if pressed and not down:
                    loop.call_soon_threadsafe(self._clicked, x, y, time.monotonic())
                down = pressed
        except Exception:
            loop.call_soon_threadsafe(announce, False)
        finally:
            if sampler is not None:
                sampler.close()

    async def inspect(self) -> LessonView | None:
        async with self._snap_lock:
            async with asyncio.timeout(0.65):
                windows = await self.driver.refresh_windows()
                focus: FocusedWindow | None = await self.driver.focused_window(windows)
                if focus is None and self.guided and windows:
                    identity = desktop_focus.window_identity(windows[0])
                    if identity is not None:
                        focus = FocusedWindow(identity)
                if focus is None:
                    return None
                target = next((w for w in windows if desktop_focus.window_identity(w) == focus.identity
                               and desktop_focus.on_screen(w)), None)
                if target is None:
                    return None
                self.driver.active_window_id, self.driver.active_pid = focus.identity
                self.driver.invalidate_elements()
                elements = await self.driver.refresh_elements(track_edits=True)
                bounds = target.get("bounds") or target
                view = LessonView(focus.identity, str(target.get("app_name") or ""), str(target.get("title") or ""),
                                  elements, {i for w in windows if desktop_focus.on_screen(w)
                                             and (i := desktop_focus.window_identity(w)) is not None},
                                  tuple(int(bounds.get(key) or 0) for key in ("x", "y", "width", "height")),
                                  time.monotonic(), focus.owner)
                self.view = view
                self._check_transition(view)
                self._check_edit(view)
                return view

    async def _observe_until_stopped(self) -> None:
        while not self._stop.is_set():
            if self.recording_allowed():
                try:
                    await self.inspect()
                except TimeoutError:
                    pass
            await asyncio.sleep(0.23)

    def _clicked(self, x: int, y: int, now: float) -> None:
        if self._stop.is_set() or not self.recording_allowed() or len(self.steps) >= _MAX_STEPS:
            return
        view = self.view
        if view is None or not view.app or now - view.observed > 1.0:
            self.unresolved += 1
            return
        if sys.platform == "darwin":
            x, y = round(x * self.driver.scale_factor), round(y * self.driver.scale_factor)
        left, top, width, height = view.bounds
        if not (left <= x < left + width and top <= y < top + height):
            return  # Switching applications is represented by the next verified application step.
        target = control_at(view, x, y)
        if target is None:
            self.unresolved += 1
            return
        if target.edit_fingerprint is not None:
            self._edit = view, target, now
            return
        self.steps.append({"action": "click", "label": target.label.strip()[:128], "role": target.role[:40],
                           "app": view.app[:128], "window": view.title[:128]})
        if target.automation_id and not target.automation_id.isdecimal():
            self.steps[-1]["automation_id"] = target.automation_id[:160]
        self._pending = len(self.steps) - 1, view, now
        asyncio.create_task(self.emit("learning.state", self.status()))

    def _check_edit(self, after: LessonView) -> None:
        if self._edit is None:
            return
        before, field, at = self._edit
        if after.identity != before.identity or time.monotonic() - at > 15:
            self._edit = None
            return
        matches = [el for el in after.elements if el.enabled and not el.is_password
                   and el.edit_fingerprint is not None and role_key(el.role) == role_key(field.role)
                   and (el.automation_id == field.automation_id if field.automation_id else name_key(el.label) == name_key(field.label))]
        if len(matches) != 1 or matches[0].edit_fingerprint == field.edit_fingerprint:
            return
        self._edit = None
        if len(self.steps) >= _MAX_STEPS:
            return
        # The typed value stays private. Replay takes a named parameter for the field.
        self.steps.append({"action": "input", "label": field.label.strip()[:128], "role": field.role[:40],
                           "app": before.app[:128], "window": before.title[:128], "input": name_key(field.label)[:64],
                           "automation_id": field.automation_id[:160] if not field.automation_id.isdecimal() else ""})
        asyncio.create_task(self.emit("learning.state", self.status()))

    def _check_transition(self, after: LessonView) -> None:
        if self._pending is None:
            return
        index, before, at = self._pending
        if time.monotonic() - at > 5:
            self._pending = None
            return
        if after.identity != before.identity:
            if after.owner == before.identity and after.identity not in before.visible:
                self.steps[index]["expect"] = "owned_dialog"
                self._pending = None
            elif before.owner == after.identity and before.identity not in after.visible:
                self.steps[index]["expect"] = "dialog_closed"
                self._pending = None

    async def mark(self, label: str, field: str = "") -> bool:
        if len(self.steps) >= _MAX_STEPS:
            return False
        try:
            view = await self.inspect()
        except TimeoutError:
            return False
        if view is None or not view.app:
            return False
        step = {"action": "input" if field else "click", "label": label[:128],
                "app": view.app[:128], "window": view.title[:128]}
        if field:
            step["input"] = field[:64]
        self.steps.append(step)
        self.unresolved = max(0, self.unresolved - 1)
        await self.emit("learning.state", self.status())
        return True

    def status(self) -> dict[str, Any]:
        return {"active": not self._stop.is_set(), "guided": self.guided,
                "steps": len(self.steps), "unresolved": self.unresolved}

    def stop(self) -> None:
        self._stop.set()
        self._stop_sampling.set()
        if self._observer is not None:
            self._observer.cancel()

    async def close(self) -> None:
        self.stop()
        if self._observer is not None:
            await asyncio.gather(self._observer, return_exceptions=True)
        if self._pointer_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._pointer_task), 0.2)
            except TimeoutError:
                pass
        await self.driver.close()
