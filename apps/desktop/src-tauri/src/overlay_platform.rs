//! Cross-platform transparent overlay setup:
//! - Windows 10 (2004+) / Windows 11: `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`
//!   so continuous screen streaming NEVER sees Skyfall's cloud cursor or speech bubbles!
//! - macOS / Linux: Configures click-through & capture exclusion hooks.

use tauri::WebviewWindow;

#[cfg(target_os = "linux")]
pub fn prepare_overlay_window(win: &WebviewWindow) {
    use gtk::prelude::*;

    if let Ok(window) = win.gtk_window() {
        if window.display().type_().name() != "GdkX11Display" {
            return;
        }
        // A managed X11 window is constrained to the work area, which excludes
        // panels and docks. The input-transparent overlay needs the whole monitor.
        window.realize();
        if let Some(surface) = window.window() {
            surface.set_override_redirect(true);
            surface.set_pass_through(true);
        }
    }
}

pub fn configure_overlay_window(win: &WebviewWindow) {
    // CRITICAL on Linux GTK3 (tao): calling `set_ignore_cursor_events(true)` on a
    // hidden/unrealized window panics inside `gtk::WidgetExt::window().unwrap()`!
    // Only apply click-through when the window is visible (or on non-Linux).
    #[cfg(target_os = "linux")]
    let can_set_clickthrough = win.is_visible().unwrap_or(false);
    #[cfg(not(target_os = "linux"))]
    let can_set_clickthrough = true;

    if can_set_clickthrough {
        let _ = win.set_ignore_cursor_events(true);
    }

    #[cfg(target_os = "windows")]
    {
        if let Ok(hwnd) = win.hwnd() {
            // WDA_EXCLUDEFROMCAPTURE = 0x00000011 (Windows 10 2004+ & Windows 11)
            const WDA_EXCLUDEFROMCAPTURE: u32 = 0x00000011;
            unsafe {
                let _ = windows_sys::Win32::UI::WindowsAndMessaging::SetWindowDisplayAffinity(
                    hwnd.0 as _,
                    WDA_EXCLUDEFROMCAPTURE,
                );
            }
        }
    }
}

pub fn set_overlay_clickthrough(win: &WebviewWindow, interactive: bool) {
    #[cfg(target_os = "linux")]
    if !win.is_visible().unwrap_or(false) {
        return;
    }
    let _ = win.set_ignore_cursor_events(!interactive);
}
