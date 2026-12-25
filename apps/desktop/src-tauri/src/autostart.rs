//! Cross-platform native "Start on login" registration (Windows, Linux, macOS)
//! with zero external crate dependencies:
//! - Windows: `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` (`Skyfall`)
//! - Linux: XDG Autostart (`~/.config/autostart/skyfall.desktop`)
//! - macOS: LaunchAgent (`~/Library/LaunchAgents/app.skyfall.desktop.plist`)

#[cfg(any(target_os = "linux", target_os = "macos"))]
use std::path::PathBuf;

fn resolve_launch_exe() -> Result<String, String> {
    let cur = std::env::current_exe().map_err(|e| format!("Could not resolve executable path: {}", e))?;
    #[cfg(target_os = "linux")]
    {
        if let Ok(home) = std::env::var("HOME") {
            let wrapper = PathBuf::from(&home).join(".local/bin/skyfall");
            if wrapper.is_file() {
                return Ok(wrapper.to_string_lossy().into_owned());
            }
        }
    }
    #[cfg(target_os = "macos")]
    {
        let app_bin = PathBuf::from("/Applications/Skyfall.app/Contents/MacOS/skyfall-desktop");
        if cur == app_bin || app_bin.is_file() {
            return Ok(app_bin.to_string_lossy().into_owned());
        }
    }
    let raw = cur.to_string_lossy().into_owned();
    #[cfg(target_os = "windows")]
    let raw = raw.strip_prefix(r"\\?\").unwrap_or(&raw).to_string();
    Ok(raw)
}

#[cfg(target_os = "windows")]
pub fn is_enabled() -> bool {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    const RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
    Command::new("reg")
        .args(["query", RUN_KEY, "/v", "Skyfall"])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

#[cfg(target_os = "windows")]
pub fn set_enabled(enabled: bool) -> Result<bool, String> {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    const RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";

    if enabled {
        let exe = resolve_launch_exe()?;
        let quoted = format!("\"{}\"", exe);
        let out = Command::new("reg")
            .args(["add", RUN_KEY, "/v", "Skyfall", "/t", "REG_SZ", "/d", &quoted, "/f"])
            .creation_flags(CREATE_NO_WINDOW)
            .output()
            .map_err(|e| format!("Failed to update Windows login startup: {}", e))?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
            return Err(if err.is_empty() {
                "Windows registry update failed".into()
            } else {
                err
            });
        }
        Ok(true)
    } else {
        let _ = Command::new("reg")
            .args(["delete", RUN_KEY, "/v", "Skyfall", "/f"])
            .creation_flags(CREATE_NO_WINDOW)
            .output();
        Ok(false)
    }
}

#[cfg(target_os = "linux")]
fn linux_desktop_path() -> Result<PathBuf, String> {
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        if !xdg.trim().is_empty() {
            return Ok(PathBuf::from(xdg).join("autostart/skyfall.desktop"));
        }
    }
    let home = std::env::var("HOME").map_err(|_| "HOME is not set".to_string())?;
    Ok(PathBuf::from(home).join(".config/autostart/skyfall.desktop"))
}

#[cfg(target_os = "linux")]
pub fn is_enabled() -> bool {
    linux_desktop_path().map(|p| p.is_file()).unwrap_or(false)
}

#[cfg(target_os = "linux")]
pub fn set_enabled(enabled: bool) -> Result<bool, String> {
    let path = linux_desktop_path()?;
    if enabled {
        let exe = resolve_launch_exe()?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| format!("Could not create autostart dir: {}", e))?;
        }
        let escaped = exe.replace('\\', "\\\\").replace('"', "\\\"");
        let content = format!(
            "[Desktop Entry]\nType=Application\nVersion=1.0\nName=Skyfall\nComment=Cross-platform desktop AI agent\nExec=\"{}\"\nTerminal=false\nX-GNOME-Autostart-enabled=true\n",
            escaped
        );
        std::fs::write(&path, content).map_err(|e| format!("Could not write autostart file: {}", e))?;
        Ok(true)
    } else {
        if path.exists() {
            std::fs::remove_file(&path).map_err(|e| format!("Could not remove autostart file: {}", e))?;
        }
        Ok(false)
    }
}

#[cfg(target_os = "macos")]
fn macos_plist_path() -> Result<PathBuf, String> {
    let home = std::env::var("HOME").map_err(|_| "HOME is not set".to_string())?;
    Ok(PathBuf::from(home).join("Library/LaunchAgents/app.skyfall.desktop.plist"))
}

#[cfg(target_os = "macos")]
pub fn is_enabled() -> bool {
    macos_plist_path().map(|p| p.is_file()).unwrap_or(false)
}

#[cfg(target_os = "macos")]
pub fn set_enabled(enabled: bool) -> Result<bool, String> {
    let path = macos_plist_path()?;
    if enabled {
        let exe = resolve_launch_exe()?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| format!("Could not create LaunchAgents dir: {}", e))?;
        }
        let xml_exe = exe
            .replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;");
        let content = format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n<plist version=\"1.0\">\n<dict>\n  <key>Label</key>\n  <string>app.skyfall.desktop</string>\n  <key>ProgramArguments</key>\n  <array>\n    <string>{}</string>\n  </array>\n  <key>RunAtLoad</key>\n  <true/>\n</dict>\n</plist>\n",
            xml_exe
        );
        std::fs::write(&path, content).map_err(|e| format!("Could not write LaunchAgent plist: {}", e))?;
        Ok(true)
    } else {
        if path.exists() {
            std::fs::remove_file(&path).map_err(|e| format!("Could not remove LaunchAgent plist: {}", e))?;
        }
        Ok(false)
    }
}

#[cfg(not(any(target_os = "windows", target_os = "linux", target_os = "macos")))]
pub fn is_enabled() -> bool {
    false
}

#[cfg(not(any(target_os = "windows", target_os = "linux", target_os = "macos")))]
pub fn set_enabled(_enabled: bool) -> Result<bool, String> {
    Err("Start on login is not supported on this platform".into())
}
