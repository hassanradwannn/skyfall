mod autostart;
mod brain_sidecar;
mod update_install;
mod overlay_platform;
#[cfg(target_os = "linux")]
mod linux_launcher;

use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

static OVERLAY_GEN: AtomicU64 = AtomicU64::new(0);
use tauri::image::Image;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, LogicalSize, Manager, PhysicalPosition};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, Shortcut, ShortcutState};
use tokio::sync::mpsc;
use tokio_tungstenite::{connect_async, tungstenite::Message};

struct BrainState {
    tx: Mutex<Option<mpsc::UnboundedSender<String>>>,
    _sidecar: Mutex<Option<brain_sidecar::BrainSidecar>>,
    current_mode: Mutex<String>,
    last_listen_toggle: Mutex<Option<std::time::Instant>>,
    voice_listening: Mutex<bool>,
    work_bar: Mutex<WorkBar>,
}

#[derive(Default)]
struct WorkBar {
    anchor: Option<(i32, i32)>,
    working: bool,
    auto_shown: bool,
}

fn default_toggle_listen() -> String {
    "Control+Shift+L".into()
}

#[derive(Debug, Deserialize)]
struct ShortcutConfig {
    toggle_bar: String,
    #[serde(default = "default_toggle_listen")]
    toggle_listen: String,
    emergency_stop: String,
    toggle_guide: String,
    toggle_mode: String,
}

fn dispatch_brain_json(app: &AppHandle, event_type: &str, data: Value) -> Result<(), String> {
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let payload = json!({
        "type": event_type,
        "ts": ts,
        "data": data,
    })
    .to_string();

    let state = app.state::<BrainState>();
    let guard = state.tx.lock().map_err(|_| "lock poisoned")?;
    if let Some(tx) = guard.as_ref() {
        tx.send(payload).map_err(|e| e.to_string())?;
        Ok(())
    } else {
        Err("Brain WebSocket not connected yet".into())
    }
}

#[tauri::command]
fn send_brain_event(app: AppHandle, event_type: String, data: Value) -> Result<(), String> {
    if event_type == "mode.set" {
        if let Some(m) = data.get("mode").and_then(|v| v.as_str()) {
            if let Ok(mut guard) = app.state::<BrainState>().current_mode.lock() {
                *guard = m.to_string();
            }
        }
    } else if event_type == "input.voice.start" {
        if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
            *guard = true;
        }
        ensure_overlay_visible_sized(&app, None);
    } else if event_type == "input.voice.stop" || event_type == "input.cancel" {
        if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
            *guard = false;
        }
    }
    dispatch_brain_json(&app, &event_type, data)
}

#[tauri::command]
fn set_overlay_interactive(app: AppHandle, interactive: bool) {
    if let Some(win) = app.get_webview_window("overlay") {
        overlay_platform::set_overlay_clickthrough(&win, interactive);
    }
}

fn find_monitor_for_point(
    win: &tauri::WebviewWindow,
    target_pt: Option<(i32, i32)>,
) -> Option<tauri::Monitor> {
    if let Some((px, py)) = target_pt {
        if let Ok(mons) = win.available_monitors() {
            for mon in mons {
                let pos = mon.position();
                let sz = mon.size();
                if px >= pos.x
                    && px < pos.x + sz.width as i32
                    && py >= pos.y
                    && py < pos.y + sz.height as i32
                {
                    return Some(mon);
                }
            }
        }
    }
    win.primary_monitor()
        .ok()
        .flatten()
        .or_else(|| win.current_monitor().ok().flatten())
}

fn ensure_overlay_visible_sized(app: &AppHandle, target_pt: Option<(i32, i32)>) {
    position_overlay(app, target_pt, true);
}

fn position_overlay(app: &AppHandle, target_pt: Option<(i32, i32)>, show: bool) {
    if let Some(win) = app.get_webview_window("overlay") {
        #[cfg(not(target_os = "windows"))]
        let app_clone = app.clone();
        let w_main = win.clone();
        let _ = win.run_on_main_thread(move || {
            let already_visible = w_main.is_visible().unwrap_or(false);
            let is_minimized = w_main.is_minimized().unwrap_or(false);
            let bad_geom = match (w_main.outer_position(), w_main.outer_size()) {
                (Ok(pos), Ok(sz)) => {
                    pos.x <= -16000 || pos.y <= -16000 || sz.width < 200 || sz.height < 200
                }
                _ => true,
            };
            let mon_opt = match target_pt {
                Some(_) => find_monitor_for_point(&w_main, target_pt),
                None if is_minimized || bad_geom => find_monitor_for_point(&w_main, None),
                None => w_main
                    .current_monitor()
                    .ok()
                    .flatten()
                    .or_else(|| find_monitor_for_point(&w_main, None)),
            };
            let needs_move = if let Some(ref mon) = mon_opt {
                if let (Ok(cur_pos), Ok(cur_sz)) = (w_main.outer_position(), w_main.outer_size()) {
                    let mp = mon.position();
                    let ms = mon.size();
                    // Reposition whenever switching to a different monitor or recovering collapsed bounds
                    (cur_pos.x - mp.x).abs() > 40
                        || (cur_pos.y - mp.y).abs() > 80
                        || (cur_sz.width as i32 - ms.width as i32).abs() > 40
                        || (cur_sz.height as i32 - ms.height as i32).abs() > 80
                } else {
                    true
                }
            } else {
                false
            };
            if !already_visible || is_minimized || bad_geom || (target_pt.is_some() && needs_move) {
                #[cfg(target_os = "windows")]
                {
                    if let Some(ref mon) = mon_opt {
                        let mp = mon.position();
                        let ms = mon.size();
                        overlay_platform::ensure_windows_overlay_bounds(
                            &w_main,
                            mp.x,
                            mp.y,
                            ms.width as i32,
                            ms.height as i32,
                            show || already_visible,
                        );
                        overlay_platform::configure_overlay_window(&w_main);
                        let _ = w_main.emit("skyfall://overlay-bounds", (mp.x, mp.y));
                    }
                    if !already_visible && show {
                        OVERLAY_GEN.fetch_add(1, Ordering::SeqCst);
                    }
                }
                #[cfg(not(target_os = "windows"))]
                {
                    if is_minimized {
                        let _ = w_main.unminimize();
                    }
                    if let Some(ref mon) = mon_opt {
                        let _ = w_main.set_position(*mon.position());
                        let _ = w_main.set_size(*mon.size());
                    }
                    if !already_visible && show {
                        let gen = OVERLAY_GEN.fetch_add(1, Ordering::SeqCst) + 1;
                        let _ = w_main.show();
                        if let Some(ref mon) = mon_opt {
                            let _ = w_main.set_position(*mon.position());
                            let _ = w_main.set_size(*mon.size());
                        }
                        let _ = w_main.set_always_on_top(true);
                        // Re-apply click-through on the GTK main thread once mapped; skip if hidden since!
                        let app_async = app_clone.clone();
                        tauri::async_runtime::spawn(async move {
                            tokio::time::sleep(Duration::from_millis(60)).await;
                            if OVERLAY_GEN.load(Ordering::SeqCst) != gen {
                                return;
                            }
                            if let Some(w) = app_async.get_webview_window("overlay") {
                                overlay_platform::configure_overlay_window(&w);
                            }
                        });
                    } else if already_visible {
                        let _ = w_main.set_always_on_top(true);
                    }
                    if let Some(ref mon) = mon_opt {
                        let mp = mon.position();
                        let _ = w_main.emit("skyfall://overlay-bounds", (mp.x, mp.y));
                    }
                }
            } else if already_visible {
                #[cfg(target_os = "windows")]
                {
                    if let Some(ref mon) = mon_opt {
                        let mp = mon.position();
                        let ms = mon.size();
                        overlay_platform::ensure_windows_overlay_bounds(
                            &w_main,
                            mp.x,
                            mp.y,
                            ms.width as i32,
                            ms.height as i32,
                            show,
                        );
                    }
                }
                #[cfg(not(target_os = "windows"))]
                {
                    let _ = w_main.set_always_on_top(true);
                }
            }
        });
    }
}

#[tauri::command]
fn set_overlay_visible(app: AppHandle, visible: bool) {
    if visible {
        ensure_overlay_visible_sized(&app, None);
    } else {
        OVERLAY_GEN.fetch_add(1, Ordering::SeqCst);
        // On Windows, hiding a fullscreen transparent WebView2 triggers Chromium window
        // occlusion + DX11 swapchain teardown (adding 300-700ms lag on every shortcut press).
        // Keep the 100% click-through, capture-excluded overlay warm & empty on Windows!
        #[cfg(not(target_os = "windows"))]
        if let Some(win) = app.get_webview_window("overlay") {
            let w_main = win.clone();
            let _ = win.run_on_main_thread(move || {
                if w_main.is_visible().unwrap_or(false) {
                    let _ = w_main.hide();
                }
            });
        }
    }
}

#[tauri::command]
fn get_autostart() -> bool {
    autostart::is_enabled()
}

#[tauri::command]
fn set_autostart(enabled: bool) -> Result<bool, String> {
    autostart::set_enabled(enabled)
}

#[tauri::command]
fn cursor_overlay_offset(app: AppHandle) -> Result<(i32, i32), String> {
    let win = app.get_webview_window("overlay").ok_or("Overlay is closed")?;
    let origin = win.inner_position().map_err(|e| e.to_string())?;
    if win.is_minimized().unwrap_or(false) || origin.x <= -16000 || origin.y <= -16000 {
        position_overlay(&app, None, true);
        if let Some(mon) = find_monitor_for_point(&win, None) {
            let mp = mon.position();
            return Ok((-mp.x, -mp.y));
        }
        return Ok((0, 0));
    }
    // Maps global physical desktop coordinates (including negative-X left monitors and
    // positive-X right monitors) into overlay-window-local physical pixels!
    Ok((-origin.x, -origin.y))
}

#[tauri::command]
fn resize_main_window(app: AppHandle, width: f64, height: f64, dock_top: Option<bool>) {
    if let Some(win) = app.get_webview_window("main") {
        let size = LogicalSize::new(width, height);
        let _ = win.set_min_size(None::<LogicalSize<f64>>);
        let _ = win.set_max_size(None::<LogicalSize<f64>>);
        let _ = win.set_size(size);
        let _ = win.set_min_size(Some(size));
        let _ = win.set_max_size(Some(size));
        if dock_top.unwrap_or(false) {
            if let Ok(Some(mon)) = win.current_monitor().or_else(|_| win.primary_monitor()) {
                let sf = mon.scale_factor();
                let mon_pos = mon.position();
                let mon_size = mon.size();
                let phys_w = (width * sf).round() as i32;
                let x = mon_pos.x + ((mon_size.width as i32 - phys_w) / 2).max(12);
                #[cfg(target_os = "windows")]
                let top_offset = (18.0 * sf).round() as i32;
                #[cfg(not(target_os = "windows"))]
                let top_offset = (40.0 * sf).round() as i32;
                let _ = win.set_position(PhysicalPosition::new(x, mon_pos.y + top_offset));
            }
        } else {
            let _ = win.center();
        }
    }
}

#[tauri::command]
fn hide_main_window(app: AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.hide();
    }
}

#[derive(Debug, Serialize)]
struct ShortcutUpdateResult {
    ok: bool,
    errors: HashMap<String, String>,
}

#[tauri::command]
fn pause_shortcuts(app: AppHandle) {
    let _ = app.global_shortcut().unregister_all();
}

#[tauri::command]
fn update_shortcuts(app: AppHandle, shortcuts: ShortcutConfig) -> ShortcutUpdateResult {
    register_shortcuts_from_config(&app, &shortcuts)
}

#[tauri::command]
fn restart_skyfall(app: AppHandle) -> Result<(), String> {
    if update_install::start()? {
        if let Ok(mut sidecar) = app.state::<BrainState>()._sidecar.lock() {
            sidecar.take();
        }
        app.exit(0);
    }
    Ok(())
}

fn apply_shortcut<F>(app: &AppHandle, spec: &str, handler: F) -> Result<(), String>
where
    F: Fn(&AppHandle) + Send + Sync + 'static,
{
    let cleaned = spec.trim();
    if cleaned.is_empty() {
        return Ok(());
    }
    let sc = Shortcut::from_str(cleaned)
        .map_err(|e| format!("Invalid shortcut '{}': {}", cleaned, e))?;
    let h = app.clone();
    app.global_shortcut()
        .on_shortcut(sc, move |_app, _sc, ev| {
            if ev.state() == ShortcutState::Pressed {
                handler(&h);
            }
        })
        .map_err(|e| format!("Could not bind '{}': {}", cleaned, e))
}

fn register_shortcuts_from_config(app: &AppHandle, cfg: &ShortcutConfig) -> ShortcutUpdateResult {
    let _ = app.global_shortcut().unregister_all();
    let mut errors: HashMap<String, String> = HashMap::new();

    if let Err(e) = apply_shortcut(app, &cfg.toggle_bar, |h| {
        if let Some(win) = h.get_webview_window("main") {
            if win.is_visible().unwrap_or(false) && win.is_focused().unwrap_or(false) {
                let _ = win.hide();
            } else {
                let _ = win.show();
                let _ = win.set_focus();
                let _ = h.emit("skyfall://focus-bar", ());
            }
        }
    }) {
        errors.insert("toggle_bar".into(), e);
    }

    if let Err(e) = apply_shortcut(app, &cfg.toggle_listen, |h| {
        // 400ms debounce prevents OS key-repeat (Windows WM_HOTKEY / X11 / macOS) from
        // double-firing on a single press and immediately toggling listening back off!
        let should_fire = {
            let state = h.state::<BrainState>();
            let now = std::time::Instant::now();
            let ok = if let Ok(mut guard) = state.last_listen_toggle.lock() {
                if let Some(prev) = *guard {
                    if now.duration_since(prev) < Duration::from_millis(400) {
                        false
                    } else {
                        *guard = Some(now);
                        true
                    }
                } else {
                    *guard = Some(now);
                    true
                }
            } else {
                true
            };
            ok
        };
        if !should_fire {
            return;
        }
        let start_listening = {
            let state = h.state::<BrainState>();
            let next = if let Ok(mut guard) = state.voice_listening.lock() {
                let val = !*guard;
                *guard = val;
                val
            } else {
                true
            };
            next
        };
        if start_listening {
            ensure_overlay_visible_sized(h, None);
            if let Some(win) = h.get_webview_window("main") {
                let _ = win.show();
            }
            if dispatch_brain_json(h, "input.voice.start", json!({})).is_ok() {
                let _ = h.emit("skyfall://voice-intent", true);
            } else {
                if let Ok(mut guard) = h.state::<BrainState>().voice_listening.lock() {
                    *guard = false;
                }
                emit_to_main(h, "skyfall://toggle-listen");
            }
        } else {
            let _ = dispatch_brain_json(h, "input.voice.stop", json!({}));
            let _ = h.emit("skyfall://voice-intent", false);
        }
    }) {
        errors.insert("toggle_listen".into(), e);
    }

    if let Err(e) = apply_shortcut(app, &cfg.emergency_stop, |h| {
        trigger_force_idle(h, "global_emergency_stop", false);
    }) {
        errors.insert("emergency_stop".into(), e);
    }

    if let Err(e) = apply_shortcut(app, &cfg.toggle_guide, |h| {
        if let Some(win) = h.get_webview_window("main") {
            let _ = win.show();
            let _ = win.set_focus();
        }
        let _ = h.emit("skyfall://focus-bar", ());
        let _ = dispatch_brain_json(h, "mode.set", json!({ "mode": "guide" }));
    }) {
        errors.insert("toggle_guide".into(), e);
    }

    if let Err(e) = apply_shortcut(app, &cfg.toggle_mode, |h| {
        if let Some(win) = h.get_webview_window("main") {
            let _ = win.show();
        }
        let _ = h.emit("skyfall://show-bar", ());
        let next = {
            let state = h.state::<BrainState>();
            let cur = state
                .current_mode
                .lock()
                .map(|g| g.clone())
                .unwrap_or_else(|_| "drive".into());
            let target = if cur == "drive" { "background" } else { "drive" };
            if let Ok(mut g) = state.current_mode.lock() {
                *g = target.to_string();
            }
            target.to_string()
        };
        let _ = dispatch_brain_json(h, "mode.set", json!({ "mode": next }));
    }) {
        errors.insert("toggle_mode".into(), e);
    }

    ShortcutUpdateResult {
        ok: errors.is_empty(),
        errors,
    }
}

fn focus_main_window(app: &AppHandle, focus: bool) {
    if let Some(win) = app.get_webview_window("main") {
        let w_main = win.clone();
        let _ = win.run_on_main_thread(move || {
            let _ = w_main.unminimize();
            let _ = w_main.show();
            let _ = w_main.set_always_on_top(true);
            if focus {
                let _ = w_main.set_focus();
            }
        });
    }
}

fn update_work_bar(app: &AppHandle, anchor: Option<(i32, i32)>, working: Option<bool>) {
    let changed = if let Ok(mut bar) = app.state::<BrainState>().work_bar.lock() {
        let next_anchor = anchor.or(bar.anchor);
        let next_working = working.unwrap_or(bar.working);
        let changed = bar.working != next_working || (next_working && bar.anchor != next_anchor);
        bar.anchor = next_anchor;
        bar.working = next_working;
        changed
    } else {
        false
    };
    if !changed {
        return;
    }
    if let Some(win) = app.get_webview_window("main") {
        let window = win.clone();
        let owner = app.clone();
        let _ = win.run_on_main_thread(move || {
            let state = owner.state::<BrainState>();
            let Ok(mut bar) = state.work_bar.lock() else { return };
            if !bar.working {
                if std::mem::take(&mut bar.auto_shown) && !window.is_focused().unwrap_or(false) {
                    let _ = window.hide();
                }
                return;
            }
            if let Some(monitor) = find_monitor_for_point(&window, bar.anchor) {
                let origin = monitor.position();
                let width = window.outer_size().map(|size| size.width as i32).unwrap_or(420);
                let x = origin.x + ((monitor.size().width as i32 - width) / 2).max(0);
                let top = if cfg!(target_os = "windows") { 18.0 } else { 40.0 };
                let y = origin.y + (top * monitor.scale_factor()).round() as i32;
                let _ = window.set_position(PhysicalPosition::new(x, y));
            }
            if !window.is_visible().unwrap_or(false) || window.is_minimized().unwrap_or(false) {
                bar.auto_shown = true;
                let _ = window.unminimize();
                let _ = window.show();
            }
            let _ = window.set_always_on_top(true);
        });
    }
}

fn emit_to_main(app: &AppHandle, event: &str) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.emit(event, ());
    } else {
        let _ = app.emit(event, ());
    }
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let show_item = MenuItem::with_id(app, "show", "Open Skyfall Bar", true, None::<&str>)?;
    let listen_item =
        MenuItem::with_id(app, "listen", "Start / Stop Listening", true, None::<&str>)?;
    let settings_item =
        MenuItem::with_id(app, "settings", "Settings & Providers…", true, None::<&str>)?;
    let onboard_item =
        MenuItem::with_id(app, "onboarding", "Run Setup Onboarding…", true, None::<&str>)?;
    let updates_item =
        MenuItem::with_id(app, "updates", "Check for Updates…", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let mode_drive =
        MenuItem::with_id(app, "mode_drive", "Mode: Visible Drive (Default)", true, None::<&str>)?;
    let mode_bg =
        MenuItem::with_id(app, "mode_bg", "Mode: Background", true, None::<&str>)?;
    let mode_guide =
        MenuItem::with_id(app, "mode_guide", "Mode: Guide (Draw Only)", true, None::<&str>)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let stop_item = MenuItem::with_id(app, "stop", "Emergency Stop", true, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit Skyfall", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &show_item,
            &listen_item,
            &settings_item,
            &onboard_item,
            &updates_item,
            &sep1,
            &mode_bg,
            &mode_drive,
            &mode_guide,
            &sep2,
            &stop_item,
            &quit_item,
        ],
    )?;

    #[cfg(target_os = "linux")]
    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray-icon-linux.png"))?;
    #[cfg(not(target_os = "linux"))]
    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray-icon.png"))?;

    let mut builder = TrayIconBuilder::with_id("skyfall-tray")
        .icon(tray_icon)
        .tooltip("Skyfall — Desktop AI Agent (Background Mode)")
        .menu(&menu)
        // Ubuntu GNOME AppIndicator (SNI) opens the attached menu on top-bar click
        .show_menu_on_left_click(cfg!(target_os = "linux"));

    // Keep tray icon PNG in a persistent user cache dir on Linux so /tmp cleanup never blanks Ubuntu's top bar icon
    #[cfg(target_os = "linux")]
    {
        if let Ok(home) = std::env::var("HOME") {
            let tray_dir = std::path::PathBuf::from(home).join(".cache").join("skyfall").join("tray");
            let _ = std::fs::create_dir_all(&tray_dir);
            builder = builder.temp_dir_path(tray_dir);
        }
    }

    builder
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let h = tray.app_handle();
                focus_main_window(h, true);
                emit_to_main(h, "skyfall://focus-bar");
            }
        })
        .on_menu_event(|app, event| match event.id().as_ref() {
            "show" => {
                if let Some(ov) = app.get_webview_window("overlay") {
                    overlay_platform::configure_overlay_window(&ov);
                }
                focus_main_window(app, true);
                emit_to_main(app, "skyfall://focus-bar");
            }
            "listen" => {
                focus_main_window(app, false);
                emit_to_main(app, "skyfall://toggle-listen");
            }
            "settings" => {
                if let Some(ov) = app.get_webview_window("overlay") {
                    let _ = ov.hide();
                }
                focus_main_window(app, true);
                emit_to_main(app, "skyfall://open-settings");
            }
            "onboarding" => {
                if let Some(ov) = app.get_webview_window("overlay") {
                    let _ = ov.hide();
                }
                focus_main_window(app, true);
                emit_to_main(app, "skyfall://open-onboarding");
            }
            "updates" => {
                if let Some(ov) = app.get_webview_window("overlay") {
                    let _ = ov.hide();
                }
                focus_main_window(app, true);
                emit_to_main(app, "skyfall://check-updates");
            }
            "mode_bg" => {
                let _ = dispatch_brain_json(app, "mode.set", json!({ "mode": "background" }));
            }
            "mode_drive" => {
                let _ = dispatch_brain_json(app, "mode.set", json!({ "mode": "drive" }));
            }
            "mode_guide" => {
                let _ = dispatch_brain_json(app, "mode.set", json!({ "mode": "guide" }));
            }
            "stop" => {
                trigger_force_idle(app, "tray_stop", false);
            }
            "quit" => {
                if let Ok(mut sidecar) = app.state::<BrainState>()._sidecar.lock() {
                    sidecar.take();
                }
                app.exit(0);
            }
            _ => {}
        })
        .build(app)?;

    Ok(())
}

fn spawn_ws_bridge(app: AppHandle, port: u16) {
    let url = format!("ws://127.0.0.1:{}/v1/session", port);
    tauri::async_runtime::spawn(async move {
        loop {
            match connect_async(&url).await {
                Ok((ws_stream, _)) => {
                    let _ = app.emit("skyfall://brain-connected", true);
                    let (mut write, mut read) = ws_stream.split();
                    let (tx, mut rx) = mpsc::unbounded_channel::<String>();

                    if let Ok(mut guard) = app.state::<BrainState>().tx.lock() {
                        *guard = Some(tx);
                    }

                    let writer = tokio::spawn(async move {
                        while let Some(msg) = rx.recv().await {
                            if write.send(Message::Text(msg.into())).await.is_err() {
                                break;
                            }
                        }
                    });

                    while let Some(Ok(msg)) = read.next().await {
                        if let Message::Text(txt) = msg {
                            if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                                // Show & size the fullscreen overlay directly from Rust on active visual events
                                // so hidden Linux WebKit2GTK windows wake up immediately with full monitor bounds!
                                if let Some(ev_type) = val.get("type").and_then(|t| t.as_str()) {
                                    let data = val.get("data");
                                    let pt = data.and_then(|d| {
                                        let x = d
                                            .get("x")
                                            .or_else(|| d.get("x1"))
                                            .or_else(|| d.get("center_x"))
                                            .and_then(|v| v.as_f64());
                                        let y = d
                                            .get("y")
                                            .or_else(|| d.get("y1"))
                                            .or_else(|| d.get("center_y"))
                                            .and_then(|v| v.as_f64());
                                        match (x, y) {
                                            (Some(xv), Some(yv)) => Some((xv.round() as i32, yv.round() as i32)),
                                            _ => None,
                                        }
                                    });
                                    match ev_type {
                                        "cursor.move"
                                        | "cursor.click_fx"
                                        | "guide.draw"
                                        | "guide.demo" => {
                                            ensure_overlay_visible_sized(&app, pt);
                                        }
                                        "cursor.anchor" => position_overlay(&app, pt, false),
                                        "monitor.active" => {
                                            update_work_bar(&app, pt, None);
                                            position_overlay(&app, pt, false);
                                        }
                                        "bubble.stream"
                                        | "bubble.transcript"
                                        | "som.numbers" => {
                                            ensure_overlay_visible_sized(&app, None);
                                        }
                                        "cursor.state" => {
                                            let st = data
                                                .and_then(|d| d.get("state"))
                                                .and_then(|s| s.as_str())
                                                .unwrap_or("idle");
                                            update_work_bar(&app, None, Some(matches!(st, "thinking" | "working" | "waiting" | "paused")));
                                            if st != "idle" {
                                                ensure_overlay_visible_sized(&app, None);
                                            }
                                        }
                                        "voice.listening" => {
                                            let active = data
                                                .and_then(|d| d.get("active"))
                                                .and_then(|v| v.as_bool())
                                                .unwrap_or(false);
                                            if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
                                                let processing = data
                                                    .and_then(|d| d.get("processing"))
                                                    .and_then(|v| v.as_bool())
                                                    .unwrap_or(false);
                                                *guard = active || processing;
                                            }
                                            if active {
                                                ensure_overlay_visible_sized(&app, None);
                                            }
                                        }
                                        "ui.hide_bar" => {
                                            update_work_bar(&app, None, Some(false));
                                            if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
                                                *guard = false;
                                            }
                                            let _ = app.emit("skyfall://force-idle", ());
                                            if let Some(win) = app.get_webview_window("main") {
                                                let _ = win.hide();
                                            }
                                        }
                                        _ => {}
                                    }
                                }
                                let _ = app.emit("skyfall://brain-event", val);
                            }
                        }
                    }

                    writer.abort();
                    update_work_bar(&app, None, Some(false));
                    if let Ok(mut guard) = app.state::<BrainState>().tx.lock() {
                        *guard = None;
                    }
                    if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
                        *guard = false;
                    }
                    let _ = app.emit("skyfall://brain-connected", false);
                }
                Err(_) => {
                    let _ = app.emit("skyfall://brain-connected", false);
                }
            }
            tokio::time::sleep(Duration::from_millis(750)).await;
        }
    });
}

fn trigger_force_idle(app: &AppHandle, reason: &str, hide_bar: bool) {
    update_work_bar(app, None, Some(false));
    if let Ok(mut guard) = app.state::<BrainState>().voice_listening.lock() {
        *guard = false;
    }
    let _ = app.emit("skyfall://force-idle", ());
    if hide_bar {
        if let Some(win) = app.get_webview_window("main") {
            let _ = win.hide();
        }
    }
    let _ = dispatch_brain_json(app, "input.cancel", json!({ "reason": reason }));
}

#[cfg(target_os = "windows")]
mod win_esc_hook {
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::OnceLock;
    use tokio::sync::mpsc;
    use windows_sys::Win32::Foundation::{LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CallNextHookEx, GetMessageW, SetWindowsHookExW, UnhookWindowsHookEx, KBDLLHOOKSTRUCT, MSG,
        WH_KEYBOARD_LL, WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
    };

    const VK_ESCAPE: u32 = 0x1B;
    static ESC_TX: OnceLock<mpsc::UnboundedSender<()>> = OnceLock::new();
    static ESC_DOWN: AtomicBool = AtomicBool::new(false);
    static LAST_ESC_TIME_MS: AtomicU32 = AtomicU32::new(0);
    static LAST_KEYDOWN_MS: AtomicU32 = AtomicU32::new(0);

    unsafe extern "system" fn hook_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        if code >= 0 && lparam != 0 {
            let kbd = &*(lparam as *const KBDLLHOOKSTRUCT);
            if kbd.vkCode == VK_ESCAPE {
                let msg = wparam as u32;
                if msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN {
                    let now_ms = kbd.time;
                    let prev_down_ms = LAST_KEYDOWN_MS.swap(now_ms, Ordering::SeqCst);
                    // Self-heal if a WM_KEYUP was missed across a UAC/elevated window boundary
                    let stale_down = prev_down_ms != 0 && now_ms.wrapping_sub(prev_down_ms) > 1500;
                    let was_down = ESC_DOWN.swap(true, Ordering::SeqCst);
                    if !was_down || stale_down {
                        let prev_ms = LAST_ESC_TIME_MS.load(Ordering::SeqCst);
                        let delta = now_ms.wrapping_sub(prev_ms);
                        if prev_ms != 0 && delta <= 700 {
                            LAST_ESC_TIME_MS.store(0, Ordering::SeqCst);
                            if let Some(tx) = ESC_TX.get() {
                                let _ = tx.send(());
                            }
                        } else {
                            // Store non-zero timestamp (avoid 0 sentinel)
                            LAST_ESC_TIME_MS.store(if now_ms == 0 { 1 } else { now_ms }, Ordering::SeqCst);
                        }
                    }
                } else if msg == WM_KEYUP || msg == WM_SYSKEYUP {
                    ESC_DOWN.store(false, Ordering::SeqCst);
                }
            }
        }
        CallNextHookEx(std::ptr::null_mut(), code, wparam, lparam)
    }

    pub fn spawn(app: tauri::AppHandle) {
        let (tx, mut rx) = mpsc::unbounded_channel::<()>();
        let _ = ESC_TX.set(tx);

        let app_for_rx = app.clone();
        tauri::async_runtime::spawn(async move {
            while rx.recv().await.is_some() {
                super::trigger_force_idle(&app_for_rx, "rust_double_escape", true);
            }
        });

        // Dedicated message-loop thread for the passive WH_KEYBOARD_LL hook.
        // Never blocks or swallows Escape, and never races with GetAsyncKeyState LSB resets.
        std::thread::spawn(move || unsafe {
            let hook = SetWindowsHookExW(WH_KEYBOARD_LL, Some(hook_proc), std::ptr::null_mut(), 0);
            if hook.is_null() {
                return;
            }
            let mut msg: MSG = std::mem::zeroed();
            while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {}
            let _ = UnhookWindowsHookEx(hook);
        });
    }
}

#[cfg(target_os = "windows")]
fn spawn_windows_double_esc_watcher(app: AppHandle) {
    win_esc_hook::spawn(app);
}

fn spawn_single_instance_listener(app: AppHandle, listener: TcpListener) {
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            if let Ok(mut conn) = stream {
                let _ = conn.set_read_timeout(Some(Duration::from_millis(220)));
                let mut command = [0u8; 5];
                if conn.read_exact(&mut command).is_ok() && &command == b"SHOW\n" {
                    focus_main_window(&app, true);
                    emit_to_main(&app, "skyfall://focus-bar");
                }
            }
        }
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    #[cfg(target_os = "linux")]
    if let Err(err) = linux_launcher::migrate_installed_launcher() {
        eprintln!("Skyfall could not refresh its source-install launcher: {err}");
    }
    let port: u16 = std::env::var("SKYFALL_PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8765);

    // Single-instance guard: if Skyfall is already running, focus the existing bar and exit cleanly.
    let instance_port = port.saturating_add(1);
    let instance_listener = match TcpListener::bind(("127.0.0.1", instance_port)) {
        Ok(l) => Some(l),
        Err(_) => {
            if let Ok(mut stream) = TcpStream::connect_timeout(
                &format!("127.0.0.1:{}", instance_port).parse().unwrap(),
                Duration::from_millis(400),
            ) {
                let _ = stream.write_all(b"SHOW\n");
                return;
            }
            None
        }
    };
    let listener_slot = Mutex::new(instance_listener);

    tauri::Builder::default()
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(BrainState {
            tx: Mutex::new(None),
            _sidecar: Mutex::new(None),
            current_mode: Mutex::new("drive".into()),
            last_listen_toggle: Mutex::new(None),
            voice_listening: Mutex::new(false),
            work_bar: Mutex::new(WorkBar::default()),
        })
        .setup(move |app| {
            if let Ok(mut guard) = listener_slot.lock() {
                if let Some(listener) = guard.take() {
                    spawn_single_instance_listener(app.handle().clone(), listener);
                }
            }

            if let Some(main_win) = app.get_webview_window("main") {
                overlay_platform::configure_main_window(&main_win);
            }

            if let Some(overlay) = app.get_webview_window("overlay") {
                #[cfg(target_os = "linux")]
                overlay_platform::prepare_overlay_window(&overlay);
                #[cfg(not(target_os = "linux"))]
                overlay_platform::configure_overlay_window(&overlay);
                // Keep the Windows transparent click-through overlay warm from startup so
                // the very first Ctrl+Shift+L shows the listening cursor in <20ms!
                #[cfg(target_os = "windows")]
                ensure_overlay_visible_sized(app.handle(), None);
            }

            let resource_dir = app.path().resource_dir().ok();
            let sidecar = brain_sidecar::BrainSidecar::ensure_running(
                port,
                &app.package_info().version.to_string(),
                resource_dir,
            );
            if let Ok(mut guard) = app.state::<BrainState>()._sidecar.lock() {
                *guard = Some(sidecar);
            }

            let _ = setup_tray(app);

            let default_sc = ShortcutConfig {
                toggle_bar: "Control+Space".into(),
                toggle_listen: "Control+Shift+L".into(),
                emergency_stop: "Control+Shift+X".into(),
                toggle_guide: "Control+Shift+G".into(),
                toggle_mode: "Control+Shift+M".into(),
            };
            let _ = register_shortcuts_from_config(app.handle(), &default_sc);
            spawn_ws_bridge(app.handle().clone(), port);
            #[cfg(target_os = "windows")]
            spawn_windows_double_esc_watcher(app.handle().clone());
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            send_brain_event,
            set_overlay_interactive,
            set_overlay_visible,
            cursor_overlay_offset,
            resize_main_window,
            hide_main_window,
            pause_shortcuts,
            update_shortcuts,
            get_autostart,
            set_autostart,
            restart_skyfall
        ])
        .run(tauri::generate_context!())
        .expect("error while running Skyfall");
}
