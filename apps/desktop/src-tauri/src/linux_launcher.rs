//! Upgrade the legacy source-installer wrapper without replacing custom launchers.

use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::PathBuf;

const RESTART_BLOCK: &str = "pkill -x \"skyfall-desktop\" 2>/dev/null || true\n\
pkill -f \"[s]kyfall_brain serve\" 2>/dev/null || true\n\
sleep 0.2\n";

fn updated_wrapper(old: &str) -> Option<String> {
    if old.starts_with("#!/usr/bin/env bash\nexport SKYFALL_BRAIN_DIR=\"")
        && old.contains("/apps/desktop/src-tauri/target/release/skyfall-desktop\"")
        && old.contains(RESTART_BLOCK)
    {
        Some(old.replacen(RESTART_BLOCK, "", 1))
    } else {
        None
    }
}

pub fn migrate_installed_launcher() -> io::Result<()> {
    let Some(home) = std::env::var_os("HOME") else { return Ok(()) };
    let target = PathBuf::from(home).join(".local/bin/skyfall");
    let Ok(metadata) = fs::symlink_metadata(&target) else { return Ok(()) };
    if !metadata.is_file() || metadata.len() > 8192 {
        return Ok(());
    }
    let old = fs::read_to_string(&target)?;
    let Some(updated) = updated_wrapper(&old) else { return Ok(()) };
    let temp = target.with_file_name(format!(".skyfall-launcher-{}.tmp", std::process::id()));
    let mut file = OpenOptions::new().write(true).create_new(true).open(&temp)?;
    let result = (|| {
        file.write_all(updated.as_bytes())?;
        file.set_permissions(metadata.permissions())?;
        if fs::read_to_string(&target)? == old {
            fs::rename(&temp, &target)?;
        }
        Ok(())
    })();
    let _ = fs::remove_file(&temp);
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_old_managed_wrapper_loses_its_restart_block() {
        let prefix = "#!/usr/bin/env bash\nexport SKYFALL_BRAIN_DIR=\"/opt/skyfall/brain\"\n";
        let tail = "exec \"/opt/skyfall/apps/desktop/src-tauri/target/release/skyfall-desktop\" \"$@\"\n";
        let next = updated_wrapper(&format!("{prefix}{RESTART_BLOCK}{tail}")).unwrap();
        assert_eq!(next, format!("{prefix}{tail}"));
        assert!(updated_wrapper(&next).is_none());
        assert!(updated_wrapper(&format!("#!/bin/bash\n{RESTART_BLOCK}exec skyfall\n")).is_none());
    }
}
