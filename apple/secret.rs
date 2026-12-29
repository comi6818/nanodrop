//! Replace Windows DPAPI with Freedesktop Secret Service. Disk holds markers only.
use base64::{Engine, engine::general_purpose::STANDARD};
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};

fn command(action: &str, path: &Path) -> Result<Command, String> {
    let id = std::env::var("NANODROP_SESSION").map_err(|_| "missing session ID")?;
    let mut cmd = Command::new("/usr/bin/secret-tool");
    cmd.arg(action);
    if action == "store" {
        cmd.arg("--label=Nanodrop AirDrop session");
    }
    cmd.args(["application", "nanodrop", "session", &id, "item"])
        .arg(path.file_name().ok_or("missing session item")?)
        .stderr(Stdio::null());
    Ok(cmd)
}

pub fn write(path: &Path, data: &[u8]) -> Result<(), String> {
    let mut child = command("store", path)?.stdin(Stdio::piped()).stdout(Stdio::null())
        .spawn().map_err(|_| "keyring unavailable")?;
    let written = child.stdin.take().unwrap().write_all(STANDARD.encode(data).as_bytes());
    if !child.wait().is_ok_and(|s| s.success()) || written.is_err() {
        return Err("keyring locked".into());
    }
    std::fs::write(path, b"Secret Service\n").map_err(|e| e.to_string())
}

pub fn read(path: &Path) -> Result<Vec<u8>, String> {
    if !path.is_file() {
        return Err("no saved session".into());
    }
    let result = command("lookup", path)?.output().map_err(|_| "keyring unavailable")?;
    if !result.status.success() {
        return Err("keyring locked".into());
    }
    STANDARD.decode(String::from_utf8_lossy(&result.stdout).trim())
        .map_err(|_| "invalid session".to_owned())
}
