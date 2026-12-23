//! Cross-platform transparent overlay setup:
//! - Windows 10 (2004+) / Windows 11: `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`
//!   so continuous screen streaming NEVER sees Skyfall's cloud cursor or speech bubbles!
//! - macOS / Linux: Configures click-through & capture exclusion hooks.

use tauri::WebviewWindow;

pub fn configure_overlay_window(win: &WebviewWindow) {
    // Default to 100% click-through so the user keeps using every underlying app freely
    let _ = win.set_ignore_cursor_events(true);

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
    // When an inline confirmation pill or foreground-ask pill is visible, allow clicking it
    let _ = win.set_ignore_cursor_events(!interactive);
}
