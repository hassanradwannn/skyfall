import os
import sys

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
