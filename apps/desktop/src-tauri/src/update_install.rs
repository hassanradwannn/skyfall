use serde::Deserialize;
use std::{env, fs, path::PathBuf, process::Command};

#[derive(Deserialize)]
struct PendingUpdate {
    kind: String,
    executable: PathBuf,
    python: PathBuf,
}

pub fn start() -> Result<bool, String> {
    let dir = if let Some(path) = env::var_os("SKYFALL_UPDATE_DIR") {
        PathBuf::from(path)
    } else {
        let key = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
        PathBuf::from(env::var_os(key).ok_or("Could not locate Skyfall's update folder.")?)
            .join(".cache/skyfall/updates")
    };
    let bytes = fs::read(dir.join("pending.json")).map_err(|_| "The staged update could not be found.")?;
    let pending: PendingUpdate = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let executable = match env::var_os("APPIMAGE") {
        Some(path) => PathBuf::from(path),
        None => env::current_exe().map_err(|e| e.to_string())?,
    };
    if executable != pending.executable {
        return Err("This update belongs to a different installation of Skyfall.".into());
    }
    let close_app = match pending.kind.as_str() {
        "source" | "appimage" | "nsis" | "msi" => true,
        "dmg" | "deb" => false,
        _ => return Err("The staged update has an unknown installer type.".into()),
    };
    let mut command = Command::new(pending.python);
    command
        .arg("-m")
        .arg("skyfall_brain.update_handoff")
        .arg(std::process::id().to_string())
        .arg(executable)
        .env("SKYFALL_UPDATE_DIR", dir);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    command.spawn().map_err(|e| e.to_string())?;
    Ok(close_app)
}
