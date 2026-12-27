import os
import sys
import time

import pytest

from skyfall_brain.types import WindowIdentity


@pytest.mark.skipif(sys.platform != "darwin", reason="uses public macOS frameworks")
def test_macos_focus_framework_and_geometry():
    import ApplicationServices as AX
    import Quartz

    from skyfall_brain.driver import macos_focus

    point = Quartz.CGPointMake(125, 260)
    value = AX.AXValueCreate(AX.kAXValueCGPointType, point)
    success, restored = AX.AXValueGetValue(value, AX.kAXValueCGPointType, None)
    assert success and tuple(restored) == (125, 260)
    assert callable(AX.AXUIElementCopyAttributeValue) and callable(AX.AXUIElementSetMessagingTimeout)

    # Quartz bounds are in desktop points, including negative display offsets.
    focus = macos_focus._focus({"kCGWindowNumber": 81, "kCGWindowOwnerPID": 22,
                               "kCGWindowBounds": {"X": -810, "Y": 35, "Width": 280, "Height": 300}}, 2)
    assert focus.identity == WindowIdentity(81, 22) and focus.center == (-1340, 370)


@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("CI") != "true",
                    reason="creates a disposable native window on a macOS runner")
def test_macos_quartz_reports_a_real_window_dismissal():
    import Quartz
    from AppKit import NSApplication, NSBackingStoreBuffered, NSWindow, NSWindowStyleMaskTitled
    from Foundation import NSDate, NSMakeRect, NSRunLoop

    from skyfall_brain.driver import macos_focus

    if Quartz.CGSessionCopyCurrentDictionary() is None:
        pytest.skip("The macOS runner has no WindowServer session")
    NSApplication.sharedApplication()
    rect = NSMakeRect(60, 60, 280, 155)
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, NSWindowStyleMaskTitled, NSBackingStoreBuffered, False,
    )
    window.setReleasedWhenClosed_(False)
    try:
        window.orderFrontRegardless()
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.12))
        identity = WindowIdentity(window.windowNumber(), os.getpid())
        assert macos_focus.is_visible(identity) is True
        window.orderOut_(None)
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.12))
        assert macos_focus.is_visible(identity) is False
    finally:
        window.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("CI") != "true",
                    reason="exercises a disposable AppKit window on a macOS runner")
async def test_macos_lesson_replays_a_moved_renamed_native_control(tmp_path, monkeypatch):
    import Quartz
    from AppKit import NSApplication, NSBackingStoreBuffered, NSButton, NSWindow, NSWindowStyleMaskTitled
    from Foundation import NSDate, NSMakePoint, NSMakeRect, NSRunLoop

    from skyfall_brain import workflow_runtime
    from skyfall_brain.capture import MonitorInfo
    from skyfall_brain.capture_gate import FrameRingBuffer
    from skyfall_brain.config import Config
    from skyfall_brain.driver import macos_focus
    from skyfall_brain.driver.cua_bridge import CuaDriverBridge
    from skyfall_brain.learning import LessonView, PointerButtons, WorkflowLesson
    from skyfall_brain.loop import SkyfallLoop
    from skyfall_brain.memory import LocalMemory
    from skyfall_brain.types import ActionResult, ElementInfo, ExecutionMode

    NSApplication.sharedApplication()
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(60, 90, 350, 220), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False,
    )
    window.setReleasedWhenClosed_(False)
    window.setTitle_("Workflow fixture")
    button = NSButton.alloc().initWithFrame_(NSMakeRect(45, 60, 140, 30))
    button.setTitle_("Confirm fixture")
    button.setAccessibilityIdentifier_("workflow-confirm")
    button.setTarget_(window)
    button.setAction_("orderOut:")
    window.contentView().addSubview_(button)
    window.orderFrontRegardless()
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.08))
    identity = WindowIdentity(window.windowNumber(), os.getpid())

    def observe_native():
        records = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, identity.window_id)
        record = next(v for v in records if v["kCGWindowNumber"] == identity.window_id)
        rect = record["kCGWindowBounds"]
        bounds = tuple(int(rect[key]) for key in ("X", "Y", "Width", "Height"))
        frame = button.frame()
        x = round(bounds[0] + frame.origin.x + frame.size.width / 2)
        y = round(bounds[1] + bounds[3] - frame.origin.y - frame.size.height / 2)
        element = ElementInfo(1, "live-appkit", "AXButton", str(button.title()), x, y, 140, 30,
                              automation_id=str(button.accessibilityIdentifier()))
        return bounds, element

    class NativeFixture(CuaDriverBridge):
        async def refresh_windows(self):
            bounds, _ = observe_native()
            self.active_window_id, self.active_pid = identity
            self.windows = [dict(zip(("x", "y", "width", "height"), bounds)) |
                            {"window_id": identity.window_id, "pid": identity.pid,
                             "app_name": "Fixture", "title": "Workflow fixture"}]
            return self.windows

        async def refresh_elements(self, query=None):
            _, element = observe_native()
            self.elements = {1: element}
            return [element]

        async def execute(self, cmd, *, delivery_mode):
            assert cmd.op == "press_el" and self.elements[int(cmd.args["index"])].label == str(button.title())
            button.performClick_(None)
            return ActionResult(ok=not window.isVisible())

    events = []

    async def emit(event, data):
        events.append((event, data))

    driver = NativeFixture(dry_fallback=True)
    driver.connected = True
    monitor = MonitorInfo(1, 0, 0, 1920, 1080, True, "primary")
    monkeypatch.setattr(workflow_runtime, "list_monitors", lambda: [monitor])
    memory = LocalMemory(tmp_path / "memory.sqlite3")
    sky = SkyfallLoop(Config(mode=ExecutionMode.DRIVE), emit, driver, FrameRingBuffer(), memory=memory)
    lesson = WorkflowLesson(driver, "Confirm the native fixture", lambda: True, emit)
    try:
        pointer = PointerButtons()
        try:
            sample = pointer.read()
            if getattr(Quartz, "CGPreflightListenEventAccess", lambda: False)():
                assert sample is not None and isinstance(sample[2], bool)
        finally:
            pointer.close()
        bounds, element = observe_native()
        lesson.view = LessonView(identity, "Fixture", "Workflow fixture", [element], {identity}, bounds, time.monotonic())
        lesson._clicked(element.x, element.y, time.monotonic())
        assert len(lesson.steps) == 1 and lesson.steps[0]["automation_id"] == "workflow-confirm"
        await memory.save("confirm workflow", "workflow", {"goal": lesson.goal, "steps": lesson.steps})
        button.setTitle_("Accept fixture")
        window.setFrameOrigin_(NSMakePoint(290, 190))
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.08))
        _, current = observe_native()
        assert (current.x, current.y) != (element.x, element.y)
        await sky.handle_utterance("run confirm workflow")
        assert sky.last_run_summary["status"] == "done" and sky.last_run_summary["model_turns"] == 0
        assert any(name == "cursor.move" and data["x"] == current.x and data["y"] == current.y for name, data in events)
        assert not window.isVisible()
        sky._cancel_idle_cursor_timer()
    finally:
        window.close()
