use serde::Deserialize;
use std::{env, fs, path::PathBuf, process::Command};

#[derive(Deserialize)]
struct PendingUpdate {
    kind: String,
    payload: PathBuf,
    executable: PathBuf,
    python: PathBuf,
    #[serde(default)]
    frozen: bool,
}

pub fn start() -> Result<bool, String> {
    let dir = if let Some(path) = env::var_os("SKYFALL_UPDATE_DIR") {
        PathBuf::from(path)
    } else {
        let key = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
        PathBuf::from(env::var_os(key).ok_or("Could not locate Skyfall's update folder.")?)
            .join(".cache/skyfall/updates")
    };
    let pending_path = dir.join("pending.json");
    let bytes = fs::read(&pending_path).map_err(|_| "The staged update could not be found.")?;
    let pending: PendingUpdate = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let executable = match env::var_os("APPIMAGE") {
        Some(path) => PathBuf::from(path),
        None => env::current_exe().map_err(|e| e.to_string())?,
    };
    if executable != pending.executable {
        return Err("This update belongs to a different installation of Skyfall.".into());
    }
    if !pending.payload.is_file() {
        return Err("The downloaded Skyfall installer is missing.".into());
    }

    match pending.kind.as_str() {
        // Windows NSIS / MSI installers overwrite files inside the install dir (including
        // bundled brain/skyfall-brain.exe, bin/cua-driver.exe, and models/). Launch them
        // detached via cmd after Skyfall and its frozen Brain exit so zero files stay locked.
        "nsis" => {
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                let payload_str = pending.payload.to_string_lossy();
                let mut cmd = Command::new("cmd.exe");
                cmd.args([
                    "/C",
                    &format!("ping 127.0.0.1 -n 3 >nul & start \"\" \"{}\"", payload_str),
                ]);
                cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
                cmd.spawn().map_err(|e| e.to_string())?;
                let _ = fs::remove_file(&pending_path);
                return Ok(true);
            }
            #[cfg(not(windows))]
            return Err("NSIS installers are only supported on Windows.".into());
        }
        "msi" => {
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                let payload_str = pending.payload.to_string_lossy();
                let mut cmd = Command::new("cmd.exe");
                cmd.args([
                    "/C",
                    &format!("ping 127.0.0.1 -n 3 >nul & msiexec.exe /i \"{}\"", payload_str),
                ]);
                cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
                cmd.spawn().map_err(|e| e.to_string())?;
                let _ = fs::remove_file(&pending_path);
                return Ok(true);
            }
            #[cfg(not(windows))]
            return Err("MSI installers are only supported on Windows.".into());
        }
        "dmg" => {
            Command::new("/usr/bin/open")
                .arg(&pending.payload)
                .spawn()
                .map_err(|e| e.to_string())?;
            return Ok(false);
        }
        "deb" => {
            Command::new("xdg-open")
                .arg(&pending.payload)
                .spawn()
                .map_err(|e| e.to_string())?;
            return Ok(false);
        }
        "source" | "appimage" => {
            let mut command = Command::new(&pending.python);
            if pending.frozen {
                command
                    .arg("apply-update")
                    .arg(std::process::id().to_string())
                    .arg(&executable);
            } else {
                command
                    .arg("-m")
                    .arg("skyfall_brain.update_handoff")
                    .arg(std::process::id().to_string())
                    .arg(&executable);
            }
            command.env("SKYFALL_UPDATE_DIR", dir);
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                command.creation_flags(0x08000000); // CREATE_NO_WINDOW
            }
            command.spawn().map_err(|e| e.to_string())?;
            return Ok(true);
        }
        _ => Err("The staged update has an unknown installer type.".into()),
    }
}
