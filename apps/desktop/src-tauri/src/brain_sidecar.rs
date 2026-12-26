//! Auto-spawns and supervises the local loopback Skyfall Python Brain sidecar.
//!
//! Priority order:
//! 1. Self-contained frozen `skyfall-brain` executable bundled inside the installer's
//!    Tauri `resource_dir/brain/` (works on clean end-user machines with zero Python/uv).
//! 2. Source-tree `brain/.venv` or `uv run skyfall-brain` (for source/dev installs).
//! 3. `skyfall-brain` on `PATH`.

use std::net::TcpStream;
use std::path::{Path, PathBuf};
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
    pub fn ensure_running(
        port: u16,
        desktop_version: &str,
        resource_dir: Option<PathBuf>,
    ) -> Self {
        // If user already started `skyfall-brain serve`, attach to it directly
        if TcpStream::connect_timeout(
            &format!("127.0.0.1:{}", port).parse().unwrap(),
            Duration::from_millis(200),
        )
        .is_ok()
        {
            return Self { child: None };
        }

        let res_ref = resource_dir.as_deref();
        let child = locate_bundled_brain_exe(res_ref)
            .and_then(|exe| spawn_frozen_brain(&exe, port, desktop_version, res_ref))
            .or_else(|| {
                locate_brain_dir(res_ref)
                    .and_then(|dir| spawn_brain_from_dir(&dir, port, desktop_version, res_ref))
            })
            .or_else(|| spawn_brain_from_path(port, desktop_version, res_ref));
        Self { child }
    }
}

impl Drop for BrainSidecar {
    fn drop(&mut self) {
        if let Some(ref mut c) = self.child {
            #[cfg(target_os = "windows")]
            {
                // Terminate the entire brain process tree (including warm `agy acp` / `cua-driver mcp`
                // children) so no orphaned child holds file or directory locks during exit/updates.
                let pid = c.id().to_string();
                let mut tk = Command::new("taskkill.exe");
                tk.args(["/F", "/T", "/PID", &pid])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .creation_flags(CREATE_NO_WINDOW);
                let _ = tk.status();
            }
            if c.kill().is_ok() {
                let _ = c.wait();
            }
        }
    }
}

fn resource_roots(resource_dir: Option<&Path>) -> Vec<PathBuf> {
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Some(rd) = resource_dir {
        roots.push(rd.to_path_buf());
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(exe_dir) = exe.parent() {
            roots.push(exe_dir.to_path_buf());
            roots.push(exe_dir.join("resources"));
            roots.push(exe_dir.join("../Resources"));
            roots.push(exe_dir.join("../lib/Skyfall"));
            roots.push(exe_dir.join("../share/skyfall"));
        }
    }
    #[cfg(target_os = "linux")]
    {
        roots.push(PathBuf::from("/usr/lib/Skyfall"));
        roots.push(PathBuf::from("/usr/share/skyfall"));
    }
    roots
}

fn locate_bundled_brain_exe(resource_dir: Option<&Path>) -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    let bin_name = "skyfall-brain.exe";
    #[cfg(not(target_os = "windows"))]
    let bin_name = "skyfall-brain";

    for root in resource_roots(resource_dir) {
        let cand = root.join("brain").join(bin_name);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

fn locate_bundled_models_dir(resource_dir: Option<&Path>) -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("SKYFALL_MODELS_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("stt").is_dir() || p.join("tts").is_dir() {
            return Some(p);
        }
    }
    for root in resource_roots(resource_dir) {
        let cand = root.join("models");
        if cand.join("stt").is_dir() || cand.join("tts").is_dir() {
            return Some(cand);
        }
    }
    None
}

fn locate_bundled_cua_driver(resource_dir: Option<&Path>) -> Option<PathBuf> {
    if let Ok(env_bin) = std::env::var("SKYFALL_CUA_DRIVER_BIN") {
        let p = PathBuf::from(env_bin);
        if p.is_file() {
            return Some(p);
        }
    }
    #[cfg(target_os = "windows")]
    let bin_name = "cua-driver.exe";
    #[cfg(not(target_os = "windows"))]
    let bin_name = "cua-driver";

    for root in resource_roots(resource_dir) {
        let cand = root.join("bin").join(bin_name);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

fn locate_brain_dir(resource_dir: Option<&Path>) -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("SKYFALL_BRAIN_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("pyproject.toml").is_file() || p.is_dir() {
            return Some(p);
        }
    }

    let mut candidates: Vec<PathBuf> = Vec::new();
    for root in resource_roots(resource_dir) {
        candidates.push(root.join("brain"));
    }

    if let Ok(exe) = std::env::current_exe() {
        // Walk up to 10 ancestor levels so nested `.app/Contents/MacOS/` builds still locate `brain/`
        let mut cur = exe.parent();
        for _ in 0..10 {
            if let Some(dir) = cur {
                candidates.push(dir.join("brain"));
                cur = dir.parent();
            } else {
                break;
            }
        }
    }

    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("brain"));
        candidates.push(cwd.join("../../brain"));
        candidates.push(cwd.join("../../../brain"));
    }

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

fn brain_log_file() -> Option<std::fs::File> {
    #[cfg(target_os = "windows")]
    let dir = std::env::var_os("LOCALAPPDATA").map(|p| PathBuf::from(p).join("Skyfall"));
    #[cfg(not(target_os = "windows"))]
    let dir = std::env::var_os("HOME").map(|p| PathBuf::from(p).join(".cache").join("skyfall"));

    let log_dir = dir?;
    let _ = std::fs::create_dir_all(&log_dir);
    std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_dir.join("brain.log"))
        .ok()
}

#[cfg(not(target_os = "windows"))]
fn augmented_unix_path() -> String {
    let mut entries: Vec<String> = Vec::new();
    if let Ok(home) = std::env::var("HOME") {
        entries.push(format!("{}/.local/bin", home));
        entries.push(format!("{}/.cargo/bin", home));
    }
    entries.push("/opt/homebrew/bin".into());
    entries.push("/opt/homebrew/sbin".into());
    entries.push("/usr/local/bin".into());
    if let Ok(cur) = std::env::var("PATH") {
        if !cur.is_empty() {
            entries.push(cur);
        }
    }
    entries.join(":")
}

#[cfg(not(target_os = "windows"))]
fn resolve_unix_tool(name: &str) -> PathBuf {
    let path_str = augmented_unix_path();
    for dir in path_str.split(':') {
        if dir.is_empty() {
            continue;
        }
        let cand = PathBuf::from(dir).join(name);
        if cand.is_file() {
            return cand;
        }
    }
    PathBuf::from(name)
}

fn configure_cmd(cmd: &mut Command, desktop_version: &str, resource_dir: Option<&Path>) {
    cmd.env("SKYFALL_DESKTOP_VERSION", desktop_version);
    #[cfg(not(target_os = "windows"))]
    {
        cmd.env("PATH", augmented_unix_path());
    }
    if let Ok(exe) = std::env::current_exe() {
        cmd.env("SKYFALL_UPDATE_BIN", exe);
    }
    if let Some(models_dir) = locate_bundled_models_dir(resource_dir) {
        cmd.env("SKYFALL_MODELS_DIR", models_dir);
    }
    if let Some(cua_bin) = locate_bundled_cua_driver(resource_dir) {
        cmd.env("SKYFALL_BUNDLED_CUA_DRIVER_BIN", cua_bin);
    }
    #[cfg(target_os = "linux")]
    {
        cmd.env("CUA_DRIVER_RS_A11Y_ADVERTISE_MODE", "is_enabled_only");
    }
    cmd.stdin(Stdio::null());
    if let Some(log) = brain_log_file() {
        if let Ok(err_log) = log.try_clone() {
            cmd.stdout(Stdio::from(log)).stderr(Stdio::from(err_log));
        } else {
            cmd.stdout(Stdio::null()).stderr(Stdio::from(log));
        }
    } else {
        cmd.stdout(Stdio::inherit()).stderr(Stdio::inherit());
    }
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

fn spawn_frozen_brain(
    exe: &Path,
    port: u16,
    desktop_version: &str,
    resource_dir: Option<&Path>,
) -> Option<Child> {
    let provider =
        std::env::var("SKYFALL_PROVIDER").unwrap_or_else(|_| "antigravity:hydrogen".into());
    let mut cmd = Command::new(exe);
    cmd.args([
        "serve",
        "--port",
        &port.to_string(),
        "--provider",
        &provider,
    ]);
    // Never set cwd to `brain/`: child processes (`agy`, `cua-driver`, `codex`) would inherit
    // a Windows directory handle on `brain/` and block in-place capsule upgrades!
    cmd.current_dir(std::env::temp_dir());
    configure_cmd(&mut cmd, desktop_version, resource_dir);
    cmd.spawn().ok()
}

fn spawn_brain_from_dir(
    dir: &Path,
    port: u16,
    desktop_version: &str,
    resource_dir: Option<&Path>,
) -> Option<Child> {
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
        #[cfg(not(target_os = "windows"))]
        let mut c = Command::new(resolve_unix_tool("uv"));
        #[cfg(target_os = "windows")]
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
    configure_cmd(&mut cmd, desktop_version, resource_dir);
    cmd.spawn().ok()
}

fn spawn_brain_from_path(
    port: u16,
    desktop_version: &str,
    resource_dir: Option<&Path>,
) -> Option<Child> {
    let provider =
        std::env::var("SKYFALL_PROVIDER").unwrap_or_else(|_| "antigravity:hydrogen".into());
    #[cfg(not(target_os = "windows"))]
    let mut cmd = Command::new(resolve_unix_tool("skyfall-brain"));
    #[cfg(target_os = "windows")]
    let mut cmd = Command::new("skyfall-brain");
    cmd.args([
        "serve",
        "--port",
        &port.to_string(),
        "--provider",
        &provider,
    ]);
    configure_cmd(&mut cmd, desktop_version, resource_dir);
    cmd.spawn().ok()
}
