//! Cross-platform transparent overlay setup:
//! - Windows 10 (2004+) / Windows 11: `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`
//!   so continuous screen streaming NEVER sees Skyfall's cloud cursor or speech bubbles!
//! - macOS: `NSWindowSharingType::None` + `set_content_protected(true)` for capture exclusion,
//!   `CanJoinAllSpaces | FullScreenAuxiliary` across fullscreen Spaces, and `NSStatusWindowLevel + 1`
//!   so the overlay floats above the macOS menu bar.
//! - Linux: X11 override-redirect + click-through hooks.

use tauri::WebviewWindow;

#[cfg(target_os = "macos")]
fn configure_macos_window(win: &WebviewWindow, is_overlay: bool) {
    use objc2_app_kit::{
        NSStatusWindowLevel, NSWindow, NSWindowCollectionBehavior, NSWindowSharingType,
    };

    let _ = win.set_content_protected(true);
    let win_clone = win.clone();
    let _ = win.run_on_main_thread(move || {
        if let Ok(ptr) = win_clone.ns_window() {
            if !ptr.is_null() {
                let ns_win = unsafe { &*(ptr as *const NSWindow) };
                ns_win.setSharingType(NSWindowSharingType::None);
                let behavior = if is_overlay {
                    NSWindowCollectionBehavior::CanJoinAllSpaces
                        | NSWindowCollectionBehavior::FullScreenAuxiliary
                        | NSWindowCollectionBehavior::Stationary
                        | NSWindowCollectionBehavior::IgnoresCycle
                } else {
                    NSWindowCollectionBehavior::CanJoinAllSpaces
                        | NSWindowCollectionBehavior::FullScreenAuxiliary
                };
                ns_win.setCollectionBehavior(behavior);
                if is_overlay {
                    ns_win.setLevel(NSStatusWindowLevel + 1);
                }
            }
        }
    });
}

pub fn configure_main_window(win: &WebviewWindow) {
    #[cfg(target_os = "macos")]
    configure_macos_window(win, false);
    #[cfg(not(target_os = "macos"))]
    let _ = win;
}

#[cfg(target_os = "linux")]
pub fn prepare_overlay_window(win: &WebviewWindow) {
    let win_clone = win.clone();
    let _ = win.run_on_main_thread(move || {
        use gtk::prelude::*;

        if let Ok(window) = win_clone.gtk_window() {
            if window.display().type_().name() != "GdkX11Display" {
                return;
            }
            // A managed X11 window is constrained to the work area, which excludes
            // panels and docks. Set override-redirect ONCE before first map on the GTK main thread.
            window.realize();
            if let Some(surface) = window.window() {
                surface.set_override_redirect(true);
                surface.set_pass_through(true);
            }
        }
    });
}

pub fn configure_overlay_window(win: &WebviewWindow) {
    // CRITICAL on Linux GTK3 (X11):
    // 1. ALL direct GTK/GDK calls MUST run on the GTK main thread (`run_on_main_thread`),
    //    never from a Tokio worker thread (which corrupts Xlib/GDK and freezes the desktop app!).
    // 2. Never call `set_override_redirect(true)` again on an already-mapped X11 window;
    //    only re-apply click-through (`set_ignore_cursor_events` + `set_pass_through`).
    #[cfg(target_os = "linux")]
    {
        let win_clone = win.clone();
        let _ = win.run_on_main_thread(move || {
            use gtk::prelude::*;

            if !win_clone.is_visible().unwrap_or(false) {
                return;
            }
            let _ = win_clone.set_ignore_cursor_events(true);
            if let Ok(window) = win_clone.gtk_window() {
                if window.display().type_().name() == "GdkX11Display" {
                    if let Some(surface) = window.window() {
                        surface.set_pass_through(true);
                    }
                }
            }
        });
    }

    #[cfg(not(target_os = "linux"))]
    {
        let _ = win.set_ignore_cursor_events(true);
    }

    #[cfg(target_os = "macos")]
    configure_macos_window(win, true);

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
    {
        let win_clone = win.clone();
        let _ = win.run_on_main_thread(move || {
            if !win_clone.is_visible().unwrap_or(false) {
                return;
            }
            let _ = win_clone.set_ignore_cursor_events(!interactive);
        });
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = win.set_ignore_cursor_events(!interactive);
    }
}
