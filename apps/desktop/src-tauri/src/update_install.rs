use serde::Deserialize;
#[cfg(windows)]
use std::path::Path;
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

#[cfg(windows)]
fn dir_is_writable(dir: &Path) -> bool {
    let probe = dir.join(".skyfall-write-test");
    if fs::write(&probe, b"ok").is_ok() {
        let _ = fs::remove_file(&probe);
        true
    } else {
        false
    }
}

#[cfg(windows)]
const WIN_CAPSULE_SCRIPT: &str = r#"param(
    [int]$ParentPid,
    [string]$StageDir,
    [string]$InstallDir,
    [string]$ExePath,
    [string]$UpdateDir
)
    $ErrorActionPreference = "Stop"
    $LogFile = Join-Path $UpdateDir "capsule-apply.log"
    $InstallPrefix = $InstallDir.TrimEnd('\', '/') + '\'
    function Log($msg) { Add-Content -Path $LogFile -Value ("[" + (Get-Date -Format "HH:mm:ss") + "] " + $msg) }
    function Stop-InstallDirProcesses {
        Get-Process -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                if ($_.Path -and $_.Path.StartsWith($InstallPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                    # Never pass /T to taskkill: user apps launched via cua-driver (e.g. browsers)
                    # can sit under skyfall-brain.exe's process tree and must stay untouched.
                    Log "Stopping install-dir process PID $($_.Id) ($($_.Path))"
                    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
                    & taskkill.exe /F /PID $($_.Id) 2>$null | Out-Null
                }
            } catch {}
        }
    }
    function Invoke-Retry([string]$Label, [scriptblock]$Action, [int]$Attempts = 15, [int]$DelayMs = 400) {
        for ($i = 1; $i -le $Attempts; $i++) {
            try {
                & $Action
                return
            } catch {
                if ($i -eq $Attempts) { throw }
                Log "Retry $i/$Attempts for $Label after: $($_.Exception.Message)"
                Stop-InstallDirProcesses
                Start-Sleep -Milliseconds $DelayMs
            }
        }
    }

    try {
        Log "Applying capsule from $StageDir -> $InstallDir (waiting for PID $ParentPid)"
        $deadline = (Get-Date).AddSeconds(15)
        while ((Get-Date) -lt $deadline) {
            $alive = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
            if (-not $alive) { break }
            Start-Sleep -Milliseconds 150
        }
        # Ensure any child skyfall-brain.exe or cua-driver.exe inside InstallDir releases file locks
        Start-Sleep -Milliseconds 300
        Stop-InstallDirProcesses
        $waitDeadline = (Get-Date).AddSeconds(5)
        while ((Get-Date) -lt $waitDeadline) {
            $remaining = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
                try { $_.Path -and $_.Path.StartsWith($InstallPrefix, [System.StringComparison]::OrdinalIgnoreCase) } catch { $false }
            })
            if ($remaining.Count -eq 0) { break }
            Start-Sleep -Milliseconds 200
        }
        Start-Sleep -Milliseconds 250

        $newExe = Join-Path $StageDir "skyfall-desktop.exe"
        if (-not (Test-Path $newExe)) { throw "Staged capsule missing skyfall-desktop.exe" }

        # 1. Atomically replace skyfall-desktop.exe (preserving models/, uninstall.exe, settings)
        $bakExe = Join-Path $InstallDir "skyfall-desktop.exe.bak"
        if (Test-Path $bakExe) { Remove-Item -Force $bakExe -ErrorAction SilentlyContinue }
        if (Test-Path $ExePath) { Invoke-Retry "move skyfall-desktop.exe" { Move-Item -Force $ExePath $bakExe } }
        try {
            Invoke-Retry "copy skyfall-desktop.exe" { Copy-Item -Force $newExe $ExePath }

            # 2. Replace brain/ and bin/ directories in-place; NEVER touch models/!
            foreach ($sub in @("brain", "bin")) {
                $srcSub = Join-Path $StageDir $sub
                if (Test-Path $srcSub) {
                    $dstSub = Join-Path $InstallDir $sub
                    $bakSub = Join-Path $InstallDir (".$sub.bak")
                    if (Test-Path $bakSub) { Remove-Item -Recurse -Force $bakSub -ErrorAction SilentlyContinue }
                    $moved = $false
                    if (Test-Path $dstSub) {
                        try {
                            Invoke-Retry "move $sub" { Move-Item -Force $dstSub $bakSub } 8 350
                            $moved = $true
                        } catch {
                            Log "Directory move for $sub blocked ($($_.Exception.Message)); falling back to in-place file overwrite"
                        }
                    }
                    if ($moved -or -not (Test-Path $dstSub)) {
                        try {
                            Invoke-Retry "copy $sub" { Copy-Item -Recurse -Force $srcSub $dstSub } 10 350
                            if (Test-Path $bakSub) { Remove-Item -Recurse -Force $bakSub -ErrorAction SilentlyContinue }
                        } catch {
                            if ((Test-Path $bakSub) -and -not (Test-Path $dstSub)) { Move-Item -Force $bakSub $dstSub -ErrorAction SilentlyContinue }
                            throw
                        }
                    } else {
                        # Fallback when an external child only holds a CWD handle on the folder:
                        # overwrite every binary/file inside $dstSub in place (robocopy exit < 8 = success).
                        & robocopy.exe $srcSub $dstSub /E /IS /IT /R:8 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
                        if ($LASTEXITCODE -ge 8) {
                            throw "robocopy failed overwriting $sub (exit $LASTEXITCODE)"
                        }
                    }
                }
            }
        } catch {
            # Roll back skyfall-desktop.exe if brain/ or bin/ failed so desktop + brain never drift out of sync!
            if (Test-Path $bakExe) {
                Remove-Item -Force $ExePath -ErrorAction SilentlyContinue
                Move-Item -Force $bakExe $ExePath -ErrorAction SilentlyContinue
            }
            throw
        }

        if (Test-Path $bakExe) { Remove-Item -Force $bakExe -ErrorAction SilentlyContinue }
        Remove-Item -Force (Join-Path $UpdateDir "pending.json") -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $StageDir -ErrorAction SilentlyContinue
        Log "Capsule applied successfully! Relaunching $ExePath"
        Start-Process -FilePath $ExePath
    } catch {
        Log ("Capsule apply failed: " + $_.Exception.Message)
        Set-Content -Path (Join-Path $UpdateDir "handoff-error.txt") -Value $_.Exception.Message
        if (Test-Path $ExePath) {
            Start-Process -FilePath $ExePath
        }
    }
"#;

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
    if !pending.payload.exists() {
        return Err("The downloaded Skyfall update payload is missing.".into());
    }

    match pending.kind.as_str() {
        // Windows in-place update capsule: replaces skyfall-desktop.exe, brain/, and bin/
        // in-place without uninstalling, without touching models/ or settings, and relaunches!
        "capsule_win" => {
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                let install_dir = executable
                    .parent()
                    .ok_or("Could not determine Skyfall installation folder.")?;
                let script_path = dir.join("apply-capsule.ps1");
                fs::write(&script_path, WIN_CAPSULE_SCRIPT).map_err(|e| e.to_string())?;
                let pid_str = std::process::id().to_string();

                if dir_is_writable(install_dir) {
                    let mut cmd = Command::new("powershell.exe");
                    cmd.args([
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-WindowStyle",
                        "Hidden",
                        "-File",
                        &script_path.to_string_lossy(),
                        "-ParentPid",
                        &pid_str,
                        "-StageDir",
                        &pending.payload.to_string_lossy(),
                        "-InstallDir",
                        &install_dir.to_string_lossy(),
                        "-ExePath",
                        &executable.to_string_lossy(),
                        "-UpdateDir",
                        &dir.to_string_lossy(),
                    ]);
                    cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
                    cmd.spawn().map_err(|e| e.to_string())?;
                } else {
                    // Program Files install: request single UAC elevation for the in-place swap
                    let arg_list = format!(
                        "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{}\" -ParentPid {} -StageDir \"{}\" -InstallDir \"{}\" -ExePath \"{}\" -UpdateDir \"{}\"",
                        script_path.to_string_lossy(),
                        pid_str,
                        pending.payload.to_string_lossy(),
                        install_dir.to_string_lossy(),
                        executable.to_string_lossy(),
                        dir.to_string_lossy(),
                    );
                    let mut cmd = Command::new("powershell.exe");
                    cmd.args([
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-WindowStyle",
                        "Hidden",
                        "-Command",
                        &format!(
                            "Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList '{}'",
                            arg_list.replace('\'', "''")
                        ),
                    ]);
                    cmd.creation_flags(0x08000000);
                    cmd.spawn().map_err(|e| e.to_string())?;
                }
                return Ok(true);
            }
            #[cfg(not(windows))]
            return Err("Windows capsule updates are only supported on Windows.".into());
        }
        "nsis" => {
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                let payload_str = pending.payload.to_string_lossy();
                let exe_str = executable.to_string_lossy();
                let mut cmd = Command::new("cmd.exe");
                cmd.args([
                    "/C",
                    &format!(
                        "ping 127.0.0.1 -n 3 >nul & \"{}\" /S & start \"\" \"{}\"",
                        payload_str, exe_str
                    ),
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
                let exe_str = executable.to_string_lossy();
                let mut cmd = Command::new("cmd.exe");
                cmd.args([
                    "/C",
                    &format!(
                        "ping 127.0.0.1 -n 3 >nul & msiexec.exe /i \"{}\" /passive /norestart & start \"\" \"{}\"",
                        payload_str, exe_str
                    ),
                ]);
                cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
                cmd.spawn().map_err(|e| e.to_string())?;
                let _ = fs::remove_file(&pending_path);
                return Ok(true);
            }
            #[cfg(not(windows))]
            return Err("MSI installers are only supported on Windows.".into());
        }
        "source" | "appimage" | "capsule_macos" | "capsule_linux" | "dmg" | "deb" => {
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

#[cfg(all(test, windows))]
mod tests {
    use super::WIN_CAPSULE_SCRIPT;

    #[test]
    fn windows_capsule_script_never_kills_process_trees() {
        assert!(!WIN_CAPSULE_SCRIPT.contains(" /T "));
        assert!(!WIN_CAPSULE_SCRIPT.contains(" /T\r"));
        assert!(!WIN_CAPSULE_SCRIPT.contains(" /T\n"));
        assert!(WIN_CAPSULE_SCRIPT.contains("taskkill.exe /F /PID"));
        assert!(WIN_CAPSULE_SCRIPT.contains("InstallPrefix"));
    }
}
