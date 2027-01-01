import asyncio
import io
import json
import sys
import struct
import threading
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from skyfall_brain import capture, loop as runtime, mcp_server
from skyfall_brain.capture import MonitorInfo, display_glide_segments
from skyfall_brain.capture_gate import FrameRingBuffer, frame_watch_thumb
from skyfall_brain.commands import Command
from skyfall_brain.config import Config
from skyfall_brain.driver import cua_bridge, desktop_focus
from skyfall_brain.driver.cua_bridge import CuaDriverBridge
from skyfall_brain.providers.base import StreamTiming
from skyfall_brain.providers import antigravity
from skyfall_brain.providers.base import ProviderError
from skyfall_brain.types import ActionResult, ElementInfo, ExecutionMode, FocusedWindow, FocusHandoff, Frame, WindowIdentity


LEFT = MonitorInfo(1, 0, 0, 1000, 700, True, "primary")
RIGHT = MonitorInfo(2, 1000, 0, 1000, 700, False, "right")


@pytest.mark.parametrize(("platform", "app_name"), [("win32", "Fixture.exe"), ("linux", "Fixture"), ("darwin", "Fixture")])
async def test_open_reuses_the_verified_foreground_window(monkeypatch, platform, app_name):
    driver = CuaDriverBridge(dry_fallback=True)
    window = {"pid": 42, "window_id": 12, "app_name": app_name}

    async def windows():
        return [window]

    async def focus(records):
        assert records == [window]
        return FocusedWindow(WindowIdentity(12, 42), center=(500, 350))

    monkeypatch.setattr(cua_bridge, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(driver, "refresh_windows", windows)
    monkeypatch.setattr(driver, "focused_window", focus)

    result = await driver._activate_existing_window("Fixture")
    assert result is not None and result.ok and result.route == "already_focused"
    assert (result.target_x, result.target_y) == (500, 350)
    assert (driver.active_pid, driver.active_window_id) == (42, 12)


class RecordedDriver(CuaDriverBridge):
    def __init__(self):
        super().__init__(dry_fallback=True)
        self.connected = True
        self.actions = []
        self.timeline = []
        self.fail_once = None
        self.block_on_click = None
        self.window_open = False
        self.active_pid = 1
        self.active_window_id = 1

    async def refresh_windows(self):
        left = {"pid": 1, "window_id": 1, "app_name": "Fixture",
                "bounds": {"x": 0, "y": 0, "width": 1000, "height": 700}}
        right = {"pid": 2, "window_id": 2, "app_name": "Player", "focused": True,
                 "bounds": {"x": 1000, "y": 0, "width": 1000, "height": 700}}
        self.windows = [right, left] if self.window_open else [left]
        return self.windows

    async def refresh_elements(self, query=None):
        if not self.window_open:
            return []
        el = ElementInfo(1, "fixture-token", "button", "Open", 1500, 350, 60, 26)
        self.elements = {1: el}
        return [el]

    async def execute(self, cmd, *, delivery_mode):
        x = cmd.args.get("x")
        self.actions.append((cmd.op, x))
        self.timeline.append(cmd.op)
        if cmd.op == "open":
            self.window_open = True
            self.active_pid = self.active_window_id = 2
            return ActionResult(ok=True, target_x=1500, target_y=350)
        if x is not None and x == self.fail_once:
            self.fail_once = None
            return ActionResult(ok=False, message="fixture click failed")
        if self.block_on_click is not None:
            self.block_on_click.set()
            await asyncio.Future()
        return ActionResult(ok=True)


class ImageProvider:
    supports_images = True

    def __init__(self, replies):
        self.replies = replies
        self.displays = []
        self.timing = StreamTiming()

    async def stream(self, messages, *, images):
        self.displays.append(images[0].display_id)
        yield self.replies[len(self.displays) - 1]


def icon_frame(display, shift_pause=False):
    image = Image.new("RGB", (1000, 700), "white")
    draw = ImageDraw.Draw(image)
    draw.polygon([(228, 265), (228, 295), (255, 280)], fill="black")
    x = 790 if shift_pause else 710
    draw.rectangle((x - 10, 267, x - 4, 293), fill="black")
    draw.rectangle((x + 4, 267, x + 10, 293), fill="black")
    data = io.BytesIO()
    image.save(data, format="JPEG")
    return Frame(data.getvalue(), *image.size, display_id=str(display), watch_thumb=frame_watch_thumb(image))


def setup(monkeypatch, replies, *, shifted=False, displays=None):
    driver = RecordedDriver()
    provider = ImageProvider(replies)
    monkeypatch.setattr(runtime, "list_monitors", lambda: displays or [LEFT])
    monkeypatch.setattr(runtime, "_get_os_cursor_pos", lambda: None)
    monkeypatch.setattr(runtime, "create_provider", lambda *_: provider)
    monkeypatch.setattr(runtime, "STEP_SETTLE_SEC", 0.0)
    monkeypatch.setattr(runtime, "capture_frame_now", lambda _edge, mon, **_: (
        icon_frame(mon.index, shifted and bool(driver.actions))
    ))

    async def emit(event, data):
        if event == "cursor.move" and "move_id" in data:
            driver.timeline.append("glide")
            sky.cursor_arrived(data["move_id"])

    sky = runtime.SkyfallLoop(Config(mode=ExecutionMode.DRIVE), emit, driver, FrameRingBuffer())
    return sky, driver, provider


@pytest.mark.asyncio
async def test_icon_only_batch_uses_vision_and_waits_for_each_glide(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ["click 240 400\nclick 710 400\ndone\n"])
    sky.cursor_attached = True
    await sky.handle_utterance("Test the two media buttons")
    assert provider.displays == ["1"]
    assert driver.timeline == ["glide", "click", "glide", "click"]
    assert driver.elements == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["left", "right"])
@pytest.mark.parametrize("entry_point", ["planner", "direct"])
async def test_move_and_click_share_one_glide_until_the_cursor_arrives(monkeypatch, button, entry_point):
    sky, driver, provider = setup(monkeypatch, [])
    sky.cursor_attached = True
    first_move = asyncio.Event()
    click_ready = asyncio.Event()
    moves = []
    clicks = []
    click_line = f"click 710 400 {button}"
    original_move = sky._move_cursor

    async def emit(event, data):
        if event == "cursor.move":
            moves.append(data)
            first_move.set()

    async def move(x, y, *, wait_for_paint=False):
        if wait_for_paint:
            click_ready.set()
        return await original_move(x, y, wait_for_paint=wait_for_paint)

    async def execute(cmd, *, delivery_mode):
        clicks.append((cmd.op, cmd.args["x"], cmd.args["y"], cmd.args["button"]))
        return ActionResult(ok=True)

    async def stream(_messages, *, images):
        provider.displays.append(images[0].display_id)
        yield "move 710 400\n"
        await first_move.wait()
        yield click_line + "\ndone\n"

    sky.emit = emit
    monkeypatch.setattr(sky, "_move_cursor", move)
    monkeypatch.setattr(driver, "execute", execute)
    if entry_point == "planner":
        monkeypatch.setattr(provider, "stream", stream)
        action = sky.handle_utterance("Use the visible media button")
    else:
        observed = await sky.observe_for_agent(refresh_ax=False)
        action = sky.execute_direct_actions(["move 710 400", click_line], observation_id=observed["observation_id"])

    task = asyncio.create_task(action)
    try:
        await asyncio.wait_for(click_ready.wait(), 1.0)
        assert len(moves) == 1
        assert not clicks
        move_event = moves[0]
        assert (move_event["x"], move_event["y"], move_event["pace"]) == (710, 280, sky.config.cursor_pace)
        sky.cursor_arrived(move_event["move_id"])
        result = await asyncio.wait_for(task, 1.0)
        assert clicks == [("click", 710, 280, button)]
        if entry_point == "planner":
            assert provider.displays == ["1"]
        else:
            assert result["ok"] and [row["op"] for row in result["results"]] == ["move", "click"]
    finally:
        if not task.done():
            await sky.cancel("bar_stop")
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_acknowledgment_from_a_replaced_move_cannot_release_a_click(monkeypatch):
    sky, driver, _ = setup(monkeypatch, [])
    sky.cursor_attached = True
    replacement_started = asyncio.Event()
    moves = []

    async def emit(event, data):
        if event == "cursor.move":
            moves.append(data)
            if len(moves) == 2:
                replacement_started.set()

    sky.emit = emit
    observed = await sky.observe_for_agent(refresh_ax=False)
    task = asyncio.create_task(sky.execute_direct_actions(
        ["move 240 400", "click 710 400 right"], observation_id=observed["observation_id"],
    ))
    try:
        await asyncio.wait_for(replacement_started.wait(), 1.0)
        sky.cursor_arrived(moves[0]["move_id"])
        assert sky._last_painted_x != 240
        assert not driver.actions
        sky.cursor_arrived(moves[1]["move_id"])
        assert (await asyncio.wait_for(task, 1.0))["ok"]
        assert driver.actions == [("click", 710)]
    finally:
        if not task.done():
            await sky.cancel("bar_stop")
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_right_click_waits_for_the_cross_display_glide(monkeypatch):
    sky, driver, _ = setup(monkeypatch, [], displays=[LEFT, RIGHT])
    sky.cursor_attached = True
    sky._cursor_on_screen = True
    sky._last_cursor_x = sky._last_painted_x = LEFT.center[0]
    sky._last_cursor_y = sky._last_painted_y = LEFT.center[1]
    observed = await sky.observe_for_agent(monitor=2, refresh_ax=False)
    result = await sky.execute_direct_actions(["move 710 400", "click 710 400 right"],
                                              observation_id=observed["observation_id"])
    assert result["ok"]
    assert driver.timeline == ["glide", "glide", "click"]
    assert driver.actions == [("click", 1710)]


@pytest.mark.parametrize("resolution", [(1920, 1080), (3840, 2160)])
def test_screen_watch_detects_small_dimmer_popup_on_another_display(monkeypatch, resolution):
    right = MonitorInfo(2, LEFT.width, 0, *resolution)
    background = Image.new("RGB", resolution, (36,) * 3)
    cursor_only = background.copy()
    ImageDraw.Draw(cursor_only).rectangle([170, 110, 171, 133], fill=(236,) * 3)
    popup = cursor_only.copy()
    draw = ImageDraw.Draw(popup)
    draw.rounded_rectangle([967, 441, 1030, 466], 4, fill=(76,) * 3, outline=(103,) * 3)
    draw.text((973, 449), "Open", fill=(212,) * 3)
    video_frames = [Image.new("RGB", (LEFT.width, LEFT.height), (luma,) * 3) for luma in (0, 80, 160, 240)]

    current_time = 0.0
    frame_index = 0

    def sleep(seconds):
        nonlocal current_time
        current_time += seconds

    def grab(mon):
        nonlocal frame_index
        if mon == LEFT:
            image = video_frames[frame_index % len(video_frames)]
            frame_index += 1
            return image
        if current_time >= 0.3:
            return popup
        return cursor_only if current_time else background

    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: current_time, sleep=sleep))
    monkeypatch.setattr(capture, "_grab_pil_sync", grab)
    frame, woke, changed = capture.wait_for_monitors_change_sync(
        LEFT, [LEFT, right], max_edge=320, min_wait_s=0.0, max_wait_s=0.7, poll_s=0.04, stable_change_s=0.1,
    )

    assert frame is not None and woke and changed == right.index
    assert 0.4 <= current_time < 0.7


@pytest.mark.parametrize(("visible_after", "wake_after"), [(0.0, 0.18), (0.16, 0.48)])
def test_wait_change_uses_the_observation_and_confirms_at_the_settle_deadline(monkeypatch, visible_after, wake_after):
    monitor = MonitorInfo(1, 0, 0, 960, 540, True)
    base = Image.new("RGB", (960, 540), "#252525")
    bar_changed = base.copy()
    bar_bounds = (280, 20, 700, 62)
    ImageDraw.Draw(bar_changed).rectangle((280, 20, 699, 61), fill="#e7e7e7")
    popup = bar_changed.copy()
    ImageDraw.Draw(popup).rectangle((220, 190, 283, 215), fill="#808080")
    current_time = 0.0

    def sleep(seconds):
        nonlocal current_time
        current_time += seconds

    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: current_time, sleep=sleep))
    monkeypatch.setattr(capture, "_grab_pil_sync", lambda _mon: popup if current_time >= visible_after else bar_changed)
    frame, woke, changed = capture.wait_for_monitors_change_sync(
        monitor, observed_thumb=frame_watch_thumb(base), bar_bounds=bar_bounds,
        min_wait_s=0, max_wait_s=0.7, poll_s=0.15, stable_change_s=0.18,
    )

    assert frame is not None and frame.watch_thumb is not None and woke and changed == monitor.index
    assert current_time == pytest.approx(wake_after)


@pytest.mark.parametrize("act_first", [False, True])
@pytest.mark.asyncio
async def test_wait_change_holds_locally_and_reobserves_before_acting(monkeypatch, act_first):
    prefix = "click 240 400\n" if act_first else ""
    sky, driver, provider = setup(monkeypatch, [prefix + "wait_change 5000\nclick 900 400\n", "click 710 400\ndone\n"])
    initial_actions = [("click", 240)] if act_first else []
    watching = asyncio.Event()
    changed = threading.Event()
    event_loop = asyncio.get_running_loop()
    fresh = icon_frame(1)
    planning_states = []
    stream = provider.stream

    async def record_phase(*args, **kwargs):
        planning_states.append(sky.cursor_activity["state"])
        async for piece in stream(*args, **kwargs):
            yield piece

    monkeypatch.setattr(provider, "stream", record_phase)

    def watch(mon, monitors, **options):
        assert options["stable_change_s"] > 0
        assert options["max_wait_s"] == 30.0
        assert (options["observed_thumb"] is None) == act_first
        assert options["min_wait_s"] == (0.25 if act_first else 0.0)
        event_loop.call_soon_threadsafe(watching.set)
        assert changed.wait(timeout=2)
        return fresh, True, mon.index

    monkeypatch.setattr(runtime, "wait_for_monitors_change_sync", watch)
    task = asyncio.create_task(sky.handle_utterance("Continue when the screen changes"))
    try:
        await asyncio.wait_for(watching.wait(), 1.0)
        assert provider.displays == ["1"] and driver.actions == initial_actions
        assert (await sky.agent_status())["activity"] == {"state": "waiting", "label": "Waiting for change"}
        changed.set()
        await asyncio.wait_for(task, 1.0)
        assert provider.displays == ["1", "1"]
        assert planning_states == ["thinking", "thinking"]
        assert driver.actions == initial_actions + [("click", 710)]
    finally:
        changed.set()
        if not task.done():
            await sky.cancel("bar_stop")
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_direct_screen_watch_ends_the_batch_and_keeps_the_callers_limit(monkeypatch):
    sky, driver, _ = setup(monkeypatch, [])

    def watch(mon, _monitors, **options):
        assert options["max_wait_s"] == 5.0
        return icon_frame(mon.index), True, mon.index

    monkeypatch.setattr(runtime, "wait_for_monitors_change_sync", watch)
    result = await sky.execute_direct_actions(["wait_change 5000", "move 250 400", "click 710 400"], observe_after=True)

    assert not result["ok"] and len(result["results"]) == 2
    assert result["results"][0]["ok"] and not result["results"][1]["ok"]
    assert result["observation"]["observation_id"]
    assert not driver.timeline


@pytest.mark.asyncio
async def test_wait_change_timeout_reports_static_screen_without_reprompting(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ["wait_change 5000\n"])
    monkeypatch.setattr(runtime, "wait_for_monitors_change_sync", lambda *_args, **_kw: (icon_frame(1), False, None))
    await sky.handle_utterance("Continue when the screen changes")
    assert provider.displays == ["1"]
    assert not driver.actions
    assert sky.last_run_summary["status"] == "error"
    assert sky.last_run_summary["reason"] == "The wait for a visible screen change timed out."


@pytest.mark.asyncio
async def test_cancelled_screen_watch_stops_even_after_another_task_clears_cancel(monkeypatch):
    sky, _, _ = setup(monkeypatch, ["wait_change 5000\n"])
    started = asyncio.Event()
    stopped = asyncio.Event()
    resume = threading.Event()
    event_loop = asyncio.get_running_loop()

    def watch(*_args, **options):
        event_loop.call_soon_threadsafe(started.set)
        if resume.wait(timeout=2) and options["stop_check"]():
            event_loop.call_soon_threadsafe(stopped.set)
        return None, False, None

    monkeypatch.setattr(runtime, "wait_for_monitors_change_sync", watch)
    task = asyncio.create_task(sky.handle_utterance("Wait for a new notification"))
    try:
        await asyncio.wait_for(started.wait(), 1.0)
        await sky.cancel("rust_double_escape")
        await asyncio.wait_for(task, 1.0)
        sky._cancel_event.clear()
        sky._step_interrupt.clear()
        resume.set()
        await asyncio.wait_for(stopped.wait(), 1.0)
    finally:
        resume.set()
        if not task.done():
            await sky.cancel("bar_stop")
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failure_stops_batch_and_only_unfinished_actions_retry(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ["click 240 400\nclick 710 400\nclick 900 400\ndone\n",
                                              "click 710 400\nclick 900 400\ndone\n"])
    driver.fail_once = 710
    await sky.handle_utterance("Run this sequence")
    assert provider.displays == ["1", "1"]
    assert driver.actions == [("click", 240), ("click", 710), ("click", 710), ("click", 900)]
    assert sky.last_run_summary["status"] == "done"


@pytest.mark.asyncio
async def test_changed_icon_is_reobserved_before_clicking(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ["click 240 400\nclick 710 400\ndone\n", "click 790 400\ndone\n"],
                                  shifted=True)
    await sky.handle_utterance("Use the two controls")
    assert provider.displays == ["1", "1"]
    assert driver.actions == [("click", 240), ("click", 790)]


@pytest.mark.asyncio
async def test_open_on_another_display_rejects_old_pixels_and_accepts_live_label(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ['open "Player"\nclick 710 400\ndone\n',
                                              'click_label "Open"\ndone\n'], displays=[LEFT, RIGHT])
    await sky.handle_utterance("Open the player and use its Open button")
    assert provider.displays == ["1", "2"]
    assert driver.actions == [("open", None), ("press_el", None)]
    assert sky.last_run_summary["status"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["confirmed", "unwrapped", "success", "preflight", "still_open", "wrong_hwnd",
                                  "wrong_pid", "wrong_report", "unfocused", "background"])
async def test_windows_click_accepts_only_a_proven_owner_handoff(monkeypatch, case):
    bridge = CuaDriverBridge(dry_fallback=True)
    bridge.connected = True
    bridge.screen_width = 1000
    bridge.windows = [{"window_id": 0x20, "pid": 2, "x": 1000, "y": 0, "width": 800, "height": 600}]
    dialog = WindowIdentity(0x20, 2)
    owner = WindowIdentity(0x10, 1)
    foreground = owner if case == "unfocused" else dialog
    shown = True
    clicks = []

    async def call(tool, args, **kwargs):
        nonlocal foreground, shown
        if tool == "bring_to_front":
            return {"structuredContent": {}}
        assert tool == "click"
        clicks.append(args["target"])
        shown = case == "still_open"
        foreground = {"wrong_hwnd": WindowIdentity(0x11, owner.pid),
                      "wrong_pid": WindowIdentity(owner.window_id, 42)}.get(case, owner)
        if case == "success":
            return {"structuredContent": {"route": "foreground"}}
        message = (
            "exact target HWND 0x20 or a verified same-process post-action window was not foreground "
            f"after the click (actual foreground HWND {0x11 if case == 'wrong_report' else 0x10:#x})"
        )
        if case == "preflight":
            message = "exact target HWND 0x20 could not be foregrounded before the click"
        code = "foreground_unavailable" if case == "unwrapped" else "tool_invocation_failed"
        if code == "tool_invocation_failed":
            message = f"foreground_unavailable: {message}"
        return {"isError": True, "structuredContent": {"code": code, "message": message}}

    async def focus(*_):
        return FocusedWindow(foreground, owner if foreground == dialog else None)

    async def is_visible(identity):
        return shown if identity == dialog else True

    monkeypatch.setattr(cua_bridge, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_focus, "focused_window", focus)
    monkeypatch.setattr(desktop_focus, "is_visible", is_visible)
    monkeypatch.setattr(bridge, "call_tool", call)

    delivery = "background" if case == "background" else "foreground"
    result = await bridge.execute(Command("click", {"x": 1500, "y": 350}), delivery_mode=delivery)
    assert clicks == [{"kind": "window", "pid": 2, "window_id": 0x20}]
    if case in ("confirmed", "unwrapped", "success"):
        assert result.ok and result.focus_handoff == FocusHandoff("closed", FocusedWindow(owner))
        assert (bridge.active_window_id, bridge.active_pid) == owner
        assert (result.target_x, result.target_y) == (1500, 350)
    else:
        assert not result.ok and result.focus_handoff is None


@pytest.mark.asyncio
async def test_delegated_batch_follows_owned_dialog_and_returns_to_owner(monkeypatch):
    sky, driver, provider = setup(monkeypatch, ["click 240 400\n", "click 240 400\nclick 710 400\n", "done\n"],
                                  displays=[LEFT, RIGHT])
    original_execute = driver.execute
    original_refresh = driver.refresh_windows

    async def execute(cmd, *, delivery_mode):
        result = await original_execute(cmd, delivery_mode=delivery_mode)
        if cmd.args.get("x") == 240:
            driver.window_open = True
        elif cmd.args.get("x") == 1710:
            driver.window_open = False
            driver.active_pid = driver.active_window_id = 1
            result.focus_handoff = FocusHandoff("closed", FocusedWindow(WindowIdentity(1, 1), center=LEFT.center))
        return result

    async def refresh():
        windows = await original_refresh()
        if driver.window_open:
            windows[0].update(owner_window_id=1, owner_pid=1)
            driver.active_pid = driver.active_window_id = 2
        return windows

    monkeypatch.setattr(driver, "execute", execute)
    monkeypatch.setattr(driver, "refresh_windows", refresh)
    await sky.handle_utterance("Select the two visible controls in the dialog and verify the owner again")
    assert provider.displays == ["1", "2", "1"]
    assert driver.actions == [("click", 240), ("click", 1240), ("click", 1710)]
    assert sky.last_run_summary["status"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_display", [LEFT, RIGHT])
async def test_direct_batch_stops_using_closed_dialog_observation(monkeypatch, owner_display):
    sky, driver, _ = setup(monkeypatch, [], displays=[LEFT, RIGHT])
    original_execute = driver.execute

    async def execute(cmd, *, delivery_mode):
        result = await original_execute(cmd, delivery_mode=delivery_mode)
        if cmd.args.get("x") == 1710:
            result.focus_handoff = FocusHandoff("closed", FocusedWindow(WindowIdentity(1, 1), center=owner_display.center))
        return result

    monkeypatch.setattr(driver, "execute", execute)
    obs = await sky.observe_for_agent(monitor=2, refresh_ax=False)
    outcome = await sky.execute_direct_actions(["click 240 400", "click 710 400", "click 900 400"],
                                               observation_id=obs["observation_id"], observe_after=True)
    assert [result["ok"] for result in outcome["results"]] == [True, True, False]
    assert "The active dialog changed" in outcome["results"][-1]["detail"]
    assert outcome["active_monitor"] == outcome["observation"]["active_monitor"] == owner_display.index
    assert driver.actions == [("click", 1240), ("click", 1710)]
    stale = await sky.execute_direct_actions(["click 900 400"], observation_id=obs["observation_id"])
    assert stale["status"] == "stale_observation"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
@pytest.mark.parametrize("delayed", [False, True])
async def test_native_dialog_sequence_finishes_in_one_turn_on_each_platform(monkeypatch, platform, delayed):
    sky, driver, provider = setup(monkeypatch, ['click 240 400\nclick_label "Open"\ndone\n'], displays=[LEFT, RIGHT])
    owner = FocusedWindow(WindowIdentity(1, 1), center=LEFT.center)
    dialog = FocusedWindow(WindowIdentity(2, 2), owner=owner.identity, center=RIGHT.center)
    focus = owner
    driver.screen_width = LEFT.phys_width
    actions = []
    start_dialog = None
    original_refresh = driver.refresh_windows

    async def native_focus(*_):
        return focus

    async def is_visible(identity):
        return identity == owner.identity or driver.window_open

    async def refresh():
        windows = await original_refresh()
        driver.active_window_id, driver.active_pid = focus.identity
        if focus == dialog:
            windows[0].update(owner_window_id=owner.identity.window_id, owner_pid=owner.identity.pid)
        return windows

    async def show_dialog():
        nonlocal focus
        if delayed:
            await asyncio.sleep(0.05)
        driver.window_open = True
        focus = dialog

    async def call_tool(tool, args, **kwargs):
        nonlocal focus, start_dialog
        assert tool == "click"
        actions.append(args)
        if len(actions) == 1:
            if delayed:
                start_dialog = asyncio.create_task(show_dialog())
            else:
                await show_dialog()
            return {"structuredContent": {"effect": "confirmed"}}
        assert args["element_token"] == "fixture-token"
        driver.window_open = False
        focus = owner
        if platform == "win32":
            return {"isError": True, "structuredContent": {"code": "tool_invocation_failed", "message":
                "foreground_unavailable: exact target HWND 0x2 or a verified same-process post-action window "
                "was not foreground after the click (actual foreground HWND 0x1)"}}
        if platform == "linux":
            return {"structuredContent": {"effect": "confirmed", "foreground": {"window_change": "closed: window 2"}}}
        return {"structuredContent": {"effect": "unverifiable", "path": "ax"}}

    monkeypatch.setattr(cua_bridge, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(cua_bridge, "_macos_frontmost_pid", lambda: focus.identity.pid)
    monkeypatch.setattr(desktop_focus, "focused_window", native_focus)
    monkeypatch.setattr(desktop_focus, "is_visible", is_visible)
    monkeypatch.setattr(driver, "call_tool", call_tool)
    monkeypatch.setattr(driver, "refresh_windows", refresh)
    monkeypatch.setattr(driver, "execute", CuaDriverBridge.execute.__get__(driver))
    try:
        await sky.handle_utterance("Open the dialog and press its Open button")
    finally:
        if start_dialog is not None:
            await start_dialog
    assert sky.last_run_summary["status"] == "done"
    assert provider.displays == ["1"]
    assert len(actions) == 2
    assert focus == owner and sky._active_monitor == 1


@pytest.mark.asyncio
async def test_attached_sheet_can_close_with_return_on_the_same_window(monkeypatch):
    bridge = CuaDriverBridge(dry_fallback=True)
    bridge.connected = True
    window = WindowIdentity(42, 11)
    focus = FocusedWindow(window, center=LEFT.center, sheet=True)

    async def native_focus(*_):
        return focus

    async def call_tool(tool, _args):
        nonlocal focus
        assert tool == "press_key"
        focus = FocusedWindow(window, center=LEFT.center, sheet=False)
        return {"structuredContent": {"effect": "unverifiable"}}

    monkeypatch.setattr(desktop_focus, "focused_window", native_focus)
    monkeypatch.setattr(bridge, "call_tool", call_tool)
    result = await bridge.execute(Command("press", {"keys": "Return"}), delivery_mode="foreground")
    assert result.ok and result.effect == "confirmed"
    assert result.focus_handoff == FocusHandoff("closed", focus)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_compositor_receipt_can_confirm_a_close_without_a_global_focus_query(monkeypatch, legacy):
    bridge = CuaDriverBridge(dry_fallback=True)
    bridge.connected = True
    bridge.elements[1] = ElementInfo(1, "token", "button", "OK", 200, 200, 50, 30)
    bridge.active_window_id = 42
    bridge.active_pid = 11
    bridge.windows = [{"window_id": 42, "pid": 11, "is_on_screen": True}]

    async def unavailable(*_):
        return None

    async def call_tool(tool, _args, **_kwargs):
        if tool == "list_windows":
            assert not legacy
            return {"structuredContent": {"windows": [{"window_id": 15, "pid": 11, "is_focused": True,
                                                       "bounds": {"x": 0, "y": 0, "width": 1000, "height": 700}}]}}
        assert tool == "click"
        if legacy:
            return {"structuredContent": {"focus_window_closed": 42, "focus_outcome": "window_closed"}}
        return {"structuredContent": {"effect": "confirmed", "evidence": [{"kind": "window_change"}]}}

    monkeypatch.setattr(desktop_focus, "focused_window", unavailable)
    monkeypatch.setattr(bridge, "call_tool", call_tool)
    result = await bridge.execute(Command("press_el", {"index": 1}), delivery_mode="foreground")
    follow = None if legacy else FocusedWindow(WindowIdentity(15, 11), center=LEFT.center)
    assert result.ok and result.focus_handoff == FocusHandoff("closed", follow)
    assert bridge.active_window_id == (None if legacy else 15)


def test_glide_uses_both_displays_and_starts_at_the_current_pointer():
    assert display_glide_segments((500, 350), (1510, 350), [LEFT, RIGHT]) == [
        ((500, 350), (999, 350)), ((1000, 350), (1510, 350)),
    ]
    assert display_glide_segments((1510, 350), (500, 350), [LEFT, RIGHT]) == [
        ((1510, 350), (1000, 350)), ((999, 350), (500, 350)),
    ]


@pytest.mark.asyncio
async def test_double_escape_cancels_direct_mcp_batch(monkeypatch):
    sky, driver, _ = setup(monkeypatch, [])
    obs = await sky.observe_for_agent(refresh_ax=False)
    driver.block_on_click = asyncio.Event()
    action = asyncio.create_task(sky.execute_direct_actions(["click 240 400", "click 710 400"],
                                                            observation_id=obs["observation_id"]))
    await asyncio.wait_for(driver.block_on_click.wait(), 1)
    assert sky.is_busy
    await sky.cancel("rust_double_escape")
    assert (await asyncio.wait_for(action, 1))["status"] == "cancelled_by_user"
    assert not sky.is_busy
    assert driver.actions == [("click", 240)]


@pytest.mark.asyncio
async def test_stdio_status_and_stop_can_overtake_delegated_task(monkeypatch):
    release = asyncio.Event()
    order = []

    async def control(_url, name, _args):
        order.append(name)
        if name == "skyfall_do":
            await release.wait()
        if name == "skyfall_stop":
            release.set()
        return {"content": []}

    frames = (json.dumps({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {"name": name}})
              for number, name in enumerate(("skyfall_do", "skyfall_status", "skyfall_stop")))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(frames)))
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(mcp_server, "_call_brain_control", control)
    await asyncio.wait_for(mcp_server.run_mcp_stdio(Config()), 1)
    assert order == ["skyfall_do", "skyfall_status", "skyfall_stop"]
    assert [json.loads(line)["id"] for line in output.getvalue().splitlines()] == [1, 2, 0]


@pytest.mark.asyncio
async def test_second_silent_provider_attempt_has_a_deadline(monkeypatch):
    class SilentClient:
        closed = False
        supports_images = True
        def __init__(self):
            self.turn_lock = asyncio.Lock()
            self.sessions = []
            self.waiting = {}
            self.cancelled = []
            self.t = SimpleNamespace(send=self.send)

        async def send(self, message):
            if message.get("method") == "session/cancel":
                sid = message["params"]["sessionId"]
                self.cancelled.append(sid)
                self.waiting[sid].set()

        def subscribe(self, _sid):
            return asyncio.Queue()

        def unsubscribe(self, _sid):
            pass

        async def request(self, method, params, timeout=0):
            if method == "session/new":
                sid = f"silent-{len(self.sessions)}"
                self.sessions.append(sid)
                self.waiting[sid] = asyncio.Event()
                return {"sessionId": sid}
            if method == "session/prompt":
                await self.waiting[params["sessionId"]].wait()
            return {}

    client = SilentClient()
    async def shared(*_):
        return client

    monkeypatch.setattr(antigravity, "_shared_client", shared)
    monkeypatch.setitem(antigravity._TTFT_TIMEOUT_BY_EFFORT, "low", 0.08)
    monkeypatch.setattr(antigravity, "_RETRY_RESPONSE_SECONDS", 0.08)
    provider = antigravity.AntigravityProvider(transport_factory=lambda _: None)
    with pytest.raises(ProviderError, match="timed out"):
        async with asyncio.timeout(1):
            async for _ in provider.stream([]):
                pytest.fail("Silent fixture produced text")
    assert len(client.sessions) == 2
    assert client.cancelled == client.sessions


@pytest.mark.asyncio
async def test_voice_pause_preview_preserves_following_speech(monkeypatch):
    from skyfall_brain.audio import mic as mic_module

    speech = struct.pack("<1280h", *([1800] * 1280))
    silence = bytes(len(speech))
    chunks = iter([speech] * 6 + [silence] * 11 + [speech] * 6 + [silence] * 25)
    clock = 0.0

    async def read(_count):
        nonlocal clock
        clock += 0.08
        return next(chunks, b"")

    async def start(*_args, **_kwargs):
        return SimpleNamespace(stdout=SimpleNamespace(read=read))

    monkeypatch.setattr(mic_module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    seen = []
    pcm = await mic_module.MicRecorder()._record_subprocess(
        ["parecord"], on_level=None, on_pause=lambda data, rate: seen.append((bool(data), rate)),
        max_seconds=15, silence_seconds=1.35, no_speech_timeout=8, speech_threshold=0.0055,
        min_speech_ms=80, require_speech=True,
    )
    assert seen == [(True, 16000), (False, 16000), (True, 16000)]
    assert pcm.count(speech) == 12


def test_modifier_click_parsing_supports_range_and_multi_select():
    from skyfall_brain.commands import parse_line

    c1 = parse_line("click 320 410 left shift")
    assert c1 is not None and c1.op == "click"
    assert c1.args == {"x": 320, "y": 410, "button": "left", "count": 1, "modifiers": ["shift"]}

    c2 = parse_line("shift+click 320 410")
    assert c2 is not None and c2.args["modifiers"] == ["shift"] and c2.args["button"] == "left"

    c3 = parse_line("click 400 220 ctrl+shift")
    assert c3 is not None and c3.args["modifiers"] == ["ctrl", "shift"] and c3.args["button"] == "left"

    c4 = parse_line("click 250 300 middle")
    assert c4 is not None and c4.args == {"x": 250, "y": 300, "button": "middle", "count": 1}


@pytest.mark.asyncio
async def test_cua_bridge_forwards_click_modifiers_and_recovers_desktop_not_active():
    from skyfall_brain.commands import parse_line
    from skyfall_brain.driver.cua_bridge import CuaDriverBridge

    bridge = CuaDriverBridge(dry_fallback=True)
    bridge.connected = True
    bridge._tools = {"click", "bring_to_front", "press_key", "get_window_state"}
    bridge._tool_props = {
        "click": {"button", "modifier", "target", "x", "y", "delivery_mode", "coordinate_space"},
        "press_key": {"key", "modifiers", "target", "delivery_mode"},
    }
    bridge.screen_width = 1920
    bridge.screen_height = 1080
    bridge.windows = [
        {"pid": 4242, "window_id": 9001, "is_on_screen": True, "bounds": {"x": 100, "y": 80, "width": 1200, "height": 800}},
    ]
    bridge._primed_windows.add((4242, 9001))
    bridge._desktop_primed = True

    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(name: str, args: dict, timeout: float = 20.0):
        calls.append((name, dict(args)))
        if name == "click" and args.get("target", {}).get("kind") == "desktop":
            return {
                "isError": True,
                "structuredContent": {"code": "foreground_unavailable", "message": "desktop target not active"},
            }
        return {"isError": False, "structuredContent": {"route": "foreground", "effect": "confirmed"}}

    bridge.call_tool = fake_call_tool  # type: ignore[method-assign]

    cmd = parse_line("click 300 280 left shift")
    assert cmd is not None
    res = await bridge.execute(cmd, delivery_mode="foreground")
    assert res.ok is True
    # First click attempted desktop click with modifier=["shift"], then recovered by bringing window 9001 forward & window-clicking!
    click_calls = [a for name, a in calls if name == "click"]
    assert len(click_calls) >= 2
    assert click_calls[0]["target"] == {"kind": "desktop", "display_id": "primary"}
    assert click_calls[0]["modifier"] == ["shift"]
    assert any(name == "bring_to_front" and a.get("window_id") == 9001 for name, a in calls)
    final_click = click_calls[-1]
    assert final_click["target"] == {"kind": "window", "pid": 4242, "window_id": 9001}
    assert final_click["modifier"] == ["shift"]
    assert final_click["x"] == 200 and final_click["y"] == 200

    # Verify hotkey alias normalization (`control` -> `ctrl`, `esc` -> `escape`)
    t_name, t_args = bridge._hotkey_call(["control", "shift", "esc"], {"delivery_mode": "foreground"})
    assert t_name == "press_key"
    assert t_args["key"] == "escape"
    assert t_args["modifiers"] == ["ctrl", "shift"]


@pytest.mark.asyncio
async def test_multi_target_middle_click_and_shift_select_batch_in_one_turn(monkeypatch):
    sky, driver, _provider = setup(
        monkeypatch,
        [
            "click 200 300 left\n"
            "click 200 500 left shift\n"
            "press Return\n"
            "done\n",
        ],
    )
    recorded = []

    async def execute(cmd, *, delivery_mode):
        recorded.append((cmd.op, cmd.args.get("button"), cmd.args.get("modifiers"), cmd.args.get("keys")))
        return ActionResult(ok=True)

    monkeypatch.setattr(driver, "execute", execute)
    await sky.handle_utterance("Select these files and open them")
    assert recorded == [
        ("click", "left", None, None),
        ("click", "left", ["shift"], None),
        ("press", None, None, "Return"),
    ]


@pytest.mark.asyncio
async def test_long_foreground_type_chunks_below_chromium_stall_threshold():
    from skyfall_brain.commands import Command
    from skyfall_brain.driver.cua_bridge import CuaDriverBridge

    bridge = CuaDriverBridge(dry_fallback=True)
    bridge.connected = True
    bridge._tools = {"type_text"}
    sent: list[str] = []

    async def fake_call_tool(name: str, args: dict, timeout: float = 20.0):
        assert name == "type_text"
        sent.append(args["text"])
        return {"isError": False, "structuredContent": {"route": "foreground", "effect": "confirmed"}}

    bridge.call_tool = fake_call_tool  # type: ignore[method-assign]
    long_url = "file:///E:/UNI/Fall%2026/Selected/" + ("Lecture_Notes_Long_Name_" * 6) + ".pdf"
    assert len(long_url) > 150
    res = await bridge.execute(Command("type", {"text": long_url}), delivery_mode="foreground")
    assert res.ok is True
    assert len(sent) >= 3
    assert all(len(chunk) <= 64 for chunk in sent)
    assert "".join(sent) == long_url


def test_wait_change_does_not_starve_on_continuous_animation(monkeypatch):
    """A continuously animating screen (video, playback scrubber, spinner, live clock) must wake
    once the continuous-change settle cap is reached rather than stalling for the full 30s timeout."""
    monitor = MonitorInfo(1, 0, 0, 960, 540, True)
    base = Image.new("RGB", (960, 540), "#202020")
    current_time = 0.0
    frame_idx = 0

    def sleep(seconds):
        nonlocal current_time
        current_time += seconds

    def grab(_mon):
        nonlocal frame_idx
        frame_idx += 1
        img = base.copy()
        # Move a bright animated region on every single poll so consecutive frames always differ!
        x = (frame_idx * 40) % 700
        ImageDraw.Draw(img).rectangle((x, 200, x + 180, 320), fill="#ffffff")
        return img

    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: current_time, sleep=sleep))
    monkeypatch.setattr(capture, "_grab_pil_sync", grab)

    frame, woke, changed_mon = capture.wait_for_monitors_change_sync(
        monitor,
        [monitor],
        observed_thumb=capture.frame_watch_thumb(base),
        min_wait_s=0.0,
        max_wait_s=30.0,
        stable_change_s=0.18,
    )
    assert frame is not None and woke is True and changed_mon == 1
    assert current_time < 3.0


@pytest.mark.asyncio
async def test_windows_primary_click_activates_unfocused_background_window(monkeypatch):
    """Clicking an unfocused/background window on the Windows primary monitor brings it forward
    before sending the click so activation does not eat the click."""
    from skyfall_brain.commands import parse_line
    from skyfall_brain.driver import cua_bridge as cb_mod
    from skyfall_brain.driver.cua_bridge import CuaDriverBridge
    from skyfall_brain.types import WindowIdentity

    bridge = CuaDriverBridge(binary="cua-driver", dry_fallback=True)
    monkeypatch.setattr(cb_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        cb_mod.windows_focus,
        "foreground_window",
        lambda: WindowIdentity(pid=1111, window_id=2222),
    )
    bridge.connected = True
    bridge._tools = {"click", "bring_to_front"}
    bridge._tool_props = {
        "click": {"button", "target", "x", "y", "delivery_mode", "coordinate_space"},
    }
    bridge.screen_width = 1920
    bridge.screen_height = 1080
    bridge.windows = [
        {"pid": 5555, "window_id": 6666, "is_on_screen": True, "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}},
    ]
    bridge._desktop_primed = True

    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(name: str, args: dict, timeout: float = 20.0):
        calls.append((name, dict(args)))
        return {"isError": False, "structuredContent": {"route": "foreground", "effect": "confirmed"}}

    bridge.call_tool = fake_call_tool  # type: ignore[method-assign]
    cmd = parse_line("click 600 950 left")
    assert cmd is not None
    res = await bridge.execute(cmd, delivery_mode="foreground")
    assert res.ok is True
    assert [name for name, _ in calls] == ["bring_to_front", "click"]
    assert calls[0][1]["pid"] == 5555 and calls[0][1]["window_id"] == 6666


@pytest.mark.asyncio
async def test_linux_primary_click_activates_unfocused_background_window(monkeypatch):
    """Clicking an unfocused/background window on Ubuntu/Linux brings it forward before clicking."""
    from skyfall_brain.commands import parse_line
    from skyfall_brain.driver import cua_bridge as cb_mod
    from skyfall_brain.driver.cua_bridge import CuaDriverBridge
    from skyfall_brain.types import FocusedWindow, WindowIdentity

    bridge = CuaDriverBridge(binary="cua-driver", dry_fallback=True)
    monkeypatch.setattr(cb_mod.sys, "platform", "linux")

    async def fake_focused_window(_fresh=None):
        return FocusedWindow(WindowIdentity(window_id=2222, pid=1111))

    bridge.focused_window = fake_focused_window  # type: ignore[method-assign]
    bridge.connected = True
    bridge._tools = {"click", "bring_to_front"}
    bridge._tool_props = {
        "click": {"button", "target", "x", "y", "delivery_mode", "coordinate_space"},
    }
    bridge.screen_width = 1920
    bridge.screen_height = 1080
    bridge.windows = [
        {"pid": 5555, "window_id": 6666, "is_on_screen": True, "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}},
    ]
    bridge._desktop_primed = True

    calls: list[tuple[str, dict]] = []

    async def fake_call_tool(name: str, args: dict, timeout: float = 20.0):
        calls.append((name, dict(args)))
        return {"isError": False, "structuredContent": {"route": "foreground", "effect": "confirmed"}}

    bridge.call_tool = fake_call_tool  # type: ignore[method-assign]
    cmd = parse_line("click 600 950 left")
    assert cmd is not None
    res = await bridge.execute(cmd, delivery_mode="foreground")
    assert res.ok is True
    assert [name for name, _ in calls] == ["bring_to_front", "click"]
    assert calls[0][1]["pid"] == 5555 and calls[0][1]["window_id"] == 6666
