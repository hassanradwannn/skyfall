//! Auto-spawns and supervises the local loopback Skyfall Python Brain sidecar.

use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub struct BrainSidecar {
    child: Option<Child>,
}

impl BrainSidecar {
    pub fn ensure_running(port: u16, desktop_version: &str) -> Self {
        // If user already started `skyfall-brain serve`, attach to it directly
        if TcpStream::connect_timeout(
            &format!("127.0.0.1:{}", port).parse().unwrap(),
            Duration::from_millis(200),
        )
        .is_ok()
        {
            return Self { child: None };
        }

        let child = locate_brain_dir()
            .and_then(|dir| spawn_brain_from_dir(&dir, port, desktop_version))
            .or_else(|| spawn_brain_from_path(port, desktop_version));
        Self { child }
    }
}

impl Drop for BrainSidecar {
    fn drop(&mut self) {
        if let Some(ref mut c) = self.child {
            if c.kill().is_ok() {
                let _ = c.wait();
            }
        }
    }
}

fn locate_brain_dir() -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("SKYFALL_BRAIN_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("pyproject.toml").is_file() || p.is_dir() {
            return Some(p);
        }
    }

    let mut candidates: Vec<PathBuf> = Vec::new();

    // 1. Relative to the installed desktop executable (NSIS, MSI, AppImage, .app bundle)
    if let Ok(exe) = std::env::current_exe() {
        if let Some(exe_dir) = exe.parent() {
            candidates.push(exe_dir.join("brain"));
            candidates.push(exe_dir.join("resources").join("brain"));
            candidates.push(exe_dir.join("../Resources/brain"));
            candidates.push(exe_dir.join("../../../brain"));
            candidates.push(exe_dir.join("../../../../brain"));
        }
    }

    // 2. Relative to current working directory (dev runs)
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("brain"));
        candidates.push(cwd.join("../../brain"));
        candidates.push(cwd.join("../../../brain"));
    }

    // 3. Standard user-level Skyfall install / source directories
    #[cfg(target_os = "windows")]
    {
        if let Ok(local_app) = std::env::var("LOCALAPPDATA") {
            candidates.push(PathBuf::from(&local_app).join("Skyfall").join("brain"));
        }
        if let Ok(profile) = std::env::var("USERPROFILE") {
            let home = PathBuf::from(profile);
            candidates.push(home.join("skyfall").join("brain"));
            candidates.push(
                home.join(".gemini")
                    .join("antigravity")
                    .join("scratch")
                    .join("skyfall")
                    .join("brain"),
            );
        }
    }

    #[cfg(not(target_os = "windows"))]
    {
        if let Ok(home_str) = std::env::var("HOME") {
            let home = PathBuf::from(home_str);
            candidates.push(home.join(".local").join("share").join("skyfall").join("brain"));
            candidates.push(
                home.join("Library")
                    .join("Application Support")
                    .join("Skyfall")
                    .join("brain"),
            );
            candidates.push(home.join("skyfall").join("brain"));
            candidates.push(
                home.join(".gemini")
                    .join("antigravity")
                    .join("scratch")
                    .join("skyfall")
                    .join("brain"),
            );
        }
    }

    for candidate in candidates {
        if candidate.join("pyproject.toml").is_file() {
            return Some(candidate);
        }
    }
    None
}

fn locate_bundled_models_dir() -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("SKYFALL_MODELS_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("stt").is_dir() || p.join("tts").is_dir() {
            return Some(p);
        }
    }
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(exe_dir) = exe.parent() {
            candidates.push(exe_dir.join("models"));
            candidates.push(exe_dir.join("resources").join("models"));
            candidates.push(exe_dir.join("../Resources/models"));
            candidates.push(exe_dir.join("../lib/Skyfall/models"));
            candidates.push(exe_dir.join("../share/skyfall/models"));
        }
    }
    #[cfg(target_os = "linux")]
    {
        candidates.push(PathBuf::from("/usr/lib/Skyfall/models"));
        candidates.push(PathBuf::from("/usr/share/skyfall/models"));
    }
    for cand in candidates {
        if cand.join("stt").is_dir() || cand.join("tts").is_dir() {
            return Some(cand);
        }
    }
    None
}

fn configure_cmd(cmd: &mut Command, desktop_version: &str) {
    cmd.env("SKYFALL_DESKTOP_VERSION", desktop_version);
    if let Ok(exe) = std::env::current_exe() {
        cmd.env("SKYFALL_UPDATE_BIN", exe);
    }
    if let Some(models_dir) = locate_bundled_models_dir() {
        cmd.env("SKYFALL_MODELS_DIR", models_dir);
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

fn spawn_brain_from_dir(dir: &PathBuf, port: u16, desktop_version: &str) -> Option<Child> {
    #[cfg(target_os = "windows")]
    let venv_py = dir.join(".venv").join("Scripts").join("python.exe");
    #[cfg(not(target_os = "windows"))]
    let venv_py = dir.join(".venv").join("bin").join("python");

    let provider =
        std::env::var("SKYFALL_PROVIDER").unwrap_or_else(|_| "antigravity:hydrogen".into());

    let mut cmd = if venv_py.is_file() {
        let mut c = Command::new(venv_py);
        c.args([
            "-m",
            "skyfall_brain",
            "serve",
            "--port",
            &port.to_string(),
            "--provider",
            &provider,
        ]);
        c
    } else {
        let mut c = Command::new("uv");
        c.args([
            "run",
            "skyfall-brain",
            "serve",
            "--port",
            &port.to_string(),
            "--provider",
            &provider,
        ]);
        c
    };

    cmd.current_dir(dir);
    configure_cmd(&mut cmd, desktop_version);
    cmd.spawn().ok()
}

fn spawn_brain_from_path(port: u16, desktop_version: &str) -> Option<Child> {
    let provider =
        std::env::var("SKYFALL_PROVIDER").unwrap_or_else(|_| "antigravity:hydrogen".into());
    let mut cmd = Command::new("skyfall-brain");
    cmd.args([
        "serve",
        "--port",
        &port.to_string(),
        "--provider",
        &provider,
    ]);
    configure_cmd(&mut cmd, desktop_version);
    cmd.spawn().ok()
}
