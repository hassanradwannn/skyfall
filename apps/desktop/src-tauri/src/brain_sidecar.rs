//! Auto-spawns and supervises the local loopback Skyfall Python Brain sidecar.

use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

pub struct BrainSidecar {
    child: Option<Child>,
}

impl BrainSidecar {
    pub fn ensure_running(port: u16) -> Self {
        // If user already started `skyfall-brain serve`, attach to it directly
        if TcpStream::connect_timeout(
            &format!("127.0.0.1:{}", port).parse().unwrap(),
            Duration::from_millis(200),
        )
        .is_ok()
        {
            return Self { child: None };
        }

        let brain_dir = locate_brain_dir();
        let child = brain_dir.and_then(|dir| spawn_brain(&dir, port));
        Self { child }
    }
}

impl Drop for BrainSidecar {
    fn drop(&mut self) {
        if let Some(ref mut c) = self.child {
            let _ = c.kill();
        }
    }
}

fn locate_brain_dir() -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("SKYFALL_BRAIN_DIR") {
        let p = PathBuf::from(env_dir);
        if p.is_dir() {
            return Some(p);
        }
    }
    let cwd = std::env::current_dir().ok()?;
    for candidate in [
        cwd.join("brain"),
        cwd.join("../../brain"),
        cwd.join("../../../brain"),
    ] {
        if candidate.join("pyproject.toml").is_file() {
            return Some(candidate);
        }
    }
    None
}

fn spawn_brain(dir: &PathBuf, port: u16) -> Option<Child> {
    #[cfg(target_os = "windows")]
    let venv_py = dir.join(".venv").join("Scripts").join("python.exe");
    #[cfg(not(target_os = "windows"))]
    let venv_py = dir.join(".venv").join("bin").join("python");

    let provider = std::env::var("SKYFALL_PROVIDER").unwrap_or_else(|_| "antigravity:hydrogen".into());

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

    cmd.current_dir(dir)
        .stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .spawn()
        .ok()
}
