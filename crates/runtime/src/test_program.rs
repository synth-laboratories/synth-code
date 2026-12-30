//! Programs that a test writes and starts.

use std::io::Write as _;
use std::path::Path;
use std::process::{Command, Stdio};

use anyhow::{Context as _, Result};

/// Write TEXT to PATH as a program.
///
/// Another program writes the file. Linux refuses to start a file (`ETXTBSY`) that any process still has open for
/// writing, and a child that another test starts meanwhile holds each descriptor of this process until its own `exec`.
pub(crate) fn write_program(path: &Path, text: &str) -> Result<()> {
    let mut writer = Command::new("/bin/sh")
        .args(["-c", r#"cat > "$0" && chmod 755 "$0""#])
        .arg(path)
        .stdin(Stdio::piped())
        .spawn()?;
    writer.stdin.take().context("the writer has no input")?.write_all(text.as_bytes())?;
    let ended = writer.wait()?;
    anyhow::ensure!(ended.success(), "{} not written: {ended}", path.display());
    Ok(())
}
