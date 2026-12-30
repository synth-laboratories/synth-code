//! Fail-closed offline auto-seal bootstrap and receipt store for `default_on` backend packs.
//!
//! Each private `0o700` daemon state directory records the outcome of offline backend
//! materialization in `default-on-seals.json` (`0o600`, atomic rename, `O_NOFOLLOW | O_CLOEXEC`).
//! Only bundled `default_on` backend packs may appear here; explicit/opt-in packs and symlinked,
//! oversized, or malformed receipts are rejected.

use std::collections::BTreeMap;
use std::fs::{File, OpenOptions, Permissions};
use std::io::{ErrorKind, Read, Write};
#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};

use crate::edition::{EDITION, Edition, PUBLIC_BUNDLED_PACKS};
use crate::pack_activation::{is_hex64, preference_allows_pack_for_state};

pub(crate) const SEALS_FILENAME: &str = "default-on-seals.json";
pub(crate) const SEALS_SCHEMA: &str = "synth.default-on-seals.v1";
/// Bundled `default_on` packs backed by isolated Python backend environments (SYN-6645).
pub(crate) const DEFAULT_ON_BACKEND_PACKS: &[&str] = &["glyph", "pressure", "tanha"];
/// Maximum time daemon startup awaits offline bootstrap before binding sockets (below the 5s
/// client startup deadline); subsequent non-`describe` RPCs await the same task to completion.
pub(crate) const STARTUP_WAIT: Duration = Duration::from_secs(2);
const BOOTSTRAP_TIMEOUT: Duration = Duration::from_secs(120);
const SEALS_MAX_BYTES: u64 = 16_384;
const STDERR_READ_MAX_BYTES: u64 = 65_536;
const STDERR_SNIPPET_BYTES: usize = 256;
const STDERR_LINE_SEPARATOR: &str = " | ";

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum DefaultPackSeal {
    Sealed {
        digest: String,
    },
    Failed {
        code: String,
        stage: String,
        cause: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        detail: Option<String>,
    },
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct DefaultPackSealsFile {
    schema: String,
    packs: BTreeMap<String, DefaultPackSeal>,
}

fn validate_seals_map(packs: &BTreeMap<String, DefaultPackSeal>) -> Result<()> {
    for (pack, entry) in packs {
        ensure!(
            DEFAULT_ON_BACKEND_PACKS.contains(&pack.as_str()),
            "default_on_seals_corrupt: pack '{pack}' is not eligible for default_on auto-seal"
        );
        match entry {
            DefaultPackSeal::Sealed { digest } => {
                ensure!(
                    is_hex64(digest),
                    "default_on_seals_corrupt: invalid backend digest for '{pack}'"
                );
            }
            DefaultPackSeal::Failed {
                code, stage, cause, ..
            } => {
                ensure!(
                    !code.trim().is_empty()
                        && !stage.trim().is_empty()
                        && !cause.trim().is_empty(),
                    "default_on_seals_corrupt: incomplete failure record for '{pack}'"
                );
            }
        }
    }
    Ok(())
}

fn read_seals_in(state_dir: &Path) -> Result<Option<BTreeMap<String, DefaultPackSeal>>> {
    let dir_meta = match std::fs::symlink_metadata(state_dir) {
        Ok(meta) => meta,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(error)
                .with_context(|| format!("default_on_seals_unreadable: {}", state_dir.display()));
        }
    };
    ensure!(
        dir_meta.file_type().is_dir(),
        "default_on_seals_path_invalid: state directory must be a real directory"
    );
    let path = state_dir.join(SEALS_FILENAME);
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    let file = match options.open(&path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        #[cfg(unix)]
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            return Err(error)
                .context("default_on_seals_symlink_refused: seals file must not be a symlink");
        }
        Err(error) => {
            return Err(error)
                .with_context(|| format!("default_on_seals_unreadable: {}", path.display()));
        }
    };
    let meta = file
        .metadata()
        .context("default_on_seals_unreadable: failed to stat seals file")?;
    ensure!(
        meta.file_type().is_file(),
        "default_on_seals_not_regular: seals path must be a regular file"
    );
    ensure!(
        meta.len() <= SEALS_MAX_BYTES,
        "default_on_seals_corrupt: seals file exceeds byte limit"
    );
    let mut raw = Vec::new();
    file.take(SEALS_MAX_BYTES + 1)
        .read_to_end(&mut raw)
        .context("default_on_seals_unreadable: failed to read seals file")?;
    ensure!(
        (raw.len() as u64) <= SEALS_MAX_BYTES,
        "default_on_seals_corrupt: seals file exceeds byte limit"
    );
    let parsed: DefaultPackSealsFile =
        serde_json::from_slice(&raw).context("default_on_seals_corrupt: invalid JSON payload")?;
    ensure!(
        parsed.schema == SEALS_SCHEMA,
        "default_on_seals_schema_invalid: unsupported schema '{}'",
        parsed.schema
    );
    validate_seals_map(&parsed.packs)?;
    Ok(Some(parsed.packs))
}

/// Verified 64-hex backend digest written by offline bootstrap for `default_on` `pack`.
///
/// Returns `Ok(None)` when `pack` is not a `default_on` backend pack, when bootstrap has not
/// written a receipt, or when bootstrap recorded a structured failure. Fails closed on symlinks,
/// non-regular files, oversized payloads, unknown packs, or corrupt JSON.
pub(crate) fn read_sealed_digest_in(state_dir: &Path, pack: &str) -> Result<Option<String>> {
    if !DEFAULT_ON_BACKEND_PACKS.contains(&pack) {
        return Ok(None);
    }
    let Some(mut packs) = read_seals_in(state_dir)? else {
        return Ok(None);
    };
    match packs.remove(pack) {
        Some(DefaultPackSeal::Sealed { digest }) => Ok(Some(digest)),
        Some(DefaultPackSeal::Failed { .. }) | None => Ok(None),
    }
}

fn ensure_target_not_special(path: &Path) -> Result<()> {
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() => {
            bail!("default_on_seals_symlink_refused: seals file must not be a symlink");
        }
        Ok(meta) if !meta.file_type().is_file() => {
            bail!("default_on_seals_not_regular: seals path must be a regular file");
        }
        Ok(_) => Ok(()),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(()),
        Err(error) => {
            Err(error).with_context(|| format!("default_on_seals_unreadable: {}", path.display()))
        }
    }
}

fn fsync_dir(directory: &Path) -> Result<()> {
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_DIRECTORY | libc::O_CLOEXEC);
    let dir = options
        .open(directory)
        .with_context(|| format!("default_on_seals_sync_open: {}", directory.display()))?;
    dir.sync_all()
        .with_context(|| format!("default_on_seals_sync: {}", directory.display()))
}

pub(crate) fn write_seals_in(
    state_dir: &Path,
    packs: &BTreeMap<String, DefaultPackSeal>,
) -> Result<()> {
    validate_seals_map(packs)?;
    let dir_meta = std::fs::symlink_metadata(state_dir)
        .with_context(|| format!("default_on_seals_unreadable: {}", state_dir.display()))?;
    ensure!(
        dir_meta.file_type().is_dir(),
        "default_on_seals_path_invalid: state directory must be a real directory"
    );
    let target = state_dir.join(SEALS_FILENAME);
    ensure_target_not_special(&target)?;
    let document = DefaultPackSealsFile {
        schema: SEALS_SCHEMA.to_owned(),
        packs: packs.clone(),
    };
    let mut encoded = serde_json::to_vec_pretty(&document)?;
    encoded.push(b'\n');
    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |duration| duration.as_nanos());
    let tmp_path = state_dir.join(format!(".{SEALS_FILENAME}.{}-{nonce}.tmp", std::process::id()));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    options
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    let mut file: File = options
        .open(&tmp_path)
        .with_context(|| format!("default_on_seals_create_tmp: {}", tmp_path.display()))?;
    let outcome = (|| -> Result<()> {
        #[cfg(unix)]
        file.set_permissions(Permissions::from_mode(0o600))?;
        file.write_all(&encoded)?;
        file.sync_all()?;
        drop(file);
        std::fs::rename(&tmp_path, &target)?;
        fsync_dir(state_dir)?;
        Ok(())
    })();
    if outcome.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    outcome
}

fn remove_seals_if_regular(state_dir: &Path) -> Result<()> {
    let target = state_dir.join(SEALS_FILENAME);
    ensure_target_not_special(&target)?;
    match std::fs::remove_file(&target) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(()),
        Err(error) => {
            Err(error).with_context(|| format!("default_on_seals_remove: {}", target.display()))
        }
    }
}

fn record_all_failed(
    state_dir: &Path,
    packs: &[&str],
    code: &str,
    cause: &str,
    detail: Option<String>,
) -> Result<()> {
    let entries = packs
        .iter()
        .map(|pack| {
            (
                (*pack).to_owned(),
                DefaultPackSeal::Failed {
                    code: code.to_owned(),
                    stage: "bootstrap".to_owned(),
                    cause: cause.to_owned(),
                    detail: detail.clone(),
                },
            )
        })
        .collect();
    write_seals_in(state_dir, &entries)
}

fn tail_utf8_slice(text: &str, max_bytes: usize) -> &str {
    if text.len() <= max_bytes {
        return text;
    }
    let mut start = text.len() - max_bytes;
    while start < text.len() && !text.is_char_boundary(start) {
        start += 1;
    }
    &text[start..]
}

fn format_stderr_tail(bytes: &[u8], max_bytes: usize) -> Option<String> {
    if max_bytes == 0 {
        return None;
    }
    let text = String::from_utf8_lossy(bytes);
    let mut lines = Vec::new();
    let mut used = 0usize;
    for line in text
        .lines()
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .rev()
    {
        let added = if lines.is_empty() {
            line.len()
        } else {
            STDERR_LINE_SEPARATOR.len() + line.len()
        };
        if used.saturating_add(added) > max_bytes {
            if lines.is_empty() {
                let tail = tail_utf8_slice(line, max_bytes).trim();
                return (!tail.is_empty()).then(|| tail.to_owned());
            }
            break;
        }
        lines.push(line);
        used += added;
    }
    if lines.is_empty() {
        return None;
    }
    lines.reverse();
    let joined = lines.join(STDERR_LINE_SEPARATOR);
    debug_assert!(joined.len() <= max_bytes);
    Some(joined)
}

#[cfg(test)]
fn read_stderr_snippet(child: &mut std::process::Child) -> Option<String> {
    let stderr = child.stderr.take()?;
    let mut bytes = Vec::new();
    let _ = stderr.take(STDERR_READ_MAX_BYTES).read_to_end(&mut bytes);
    format_stderr_tail(&bytes, STDERR_SNIPPET_BYTES)
}

/// Drains `child.stderr` concurrently to EOF while retaining the trailing `STDERR_READ_MAX_BYTES`
/// so >16 KiB of bootstrap output never pipe-deadlocks ahead of `wait_exit`.
fn spawn_stderr_drain(
    child: &mut std::process::Child,
) -> std::io::Result<std::sync::mpsc::Receiver<Vec<u8>>> {
    let mut stderr = child
        .stderr
        .take()
        .ok_or_else(|| std::io::Error::other("bootstrap_stderr_missing"))?;
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    let limit = usize::try_from(STDERR_READ_MAX_BYTES).unwrap_or(65_536);
    std::thread::Builder::new()
        .name("default-pack-stderr".into())
        .spawn(move || {
            let mut bytes = Vec::new();
            let mut chunk = [0u8; 4096];
            loop {
                match stderr.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(count) => {
                        bytes.extend_from_slice(&chunk[..count]);
                        if bytes.len() > limit.saturating_mul(2) {
                            let drop_count = bytes.len() - limit;
                            bytes.drain(..drop_count);
                        }
                    }
                    Err(error) if error.kind() == ErrorKind::Interrupted => continue,
                    Err(_) => break,
                }
            }
            if bytes.len() > limit {
                let drop_count = bytes.len() - limit;
                bytes.drain(..drop_count);
            }
            let _ = sender.send(bytes);
        })?;
    Ok(receiver)
}

/// Offline-seal every edition-eligible `default_on` backend pack permitted by user preference.
///
/// Opted-out packs are skipped without spawning Python or touching the backend env cache.
/// Missing interpreters, timeouts, and sealing errors are persisted as structured `failed`
/// records in `state_dir/default-on-seals.json` so `core` still runs without faking readiness.
pub(crate) fn bootstrap_in(state_dir: &Path) -> Result<()> {
    bootstrap_with_python(state_dir, std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").as_deref())
}

fn bootstrap_with_python(state_dir: &Path, python: Option<&std::ffi::OsStr>) -> Result<()> {
    let mut allowed = Vec::with_capacity(DEFAULT_ON_BACKEND_PACKS.len());
    for &pack in DEFAULT_ON_BACKEND_PACKS {
        if EDITION != Edition::Beta && !PUBLIC_BUNDLED_PACKS.contains(&pack) {
            continue;
        }
        match preference_allows_pack_for_state(state_dir, pack) {
            Ok(true) => allowed.push(pack),
            Ok(false) => (),
            Err(error) => {
                remove_seals_if_regular(state_dir)?;
                return Err(error);
            }
        }
    }
    if allowed.is_empty() {
        return remove_seals_if_regular(state_dir);
    }
    let Some(program) = python.filter(|value| !value.is_empty()) else {
        return record_all_failed(
            state_dir,
            &allowed,
            "plugin_backend_unavailable",
            "provider_python_missing",
            None,
        );
    };
    ensure_target_not_special(&state_dir.join(SEALS_FILENAME))?;
    let mut child = match Command::new(program)
        .args(["-I", "-m", "synth_code.research_actions", "bootstrap-default-packs"])
        .arg(state_dir)
        .args(&allowed)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(error) => {
            return record_all_failed(
                state_dir,
                &allowed,
                "plugin_backend_unavailable",
                "bootstrap_spawn_failed",
                Some(error.kind().to_string()),
            );
        }
    };
    let deadline = Instant::now() + BOOTSTRAP_TIMEOUT;
    let stderr_rx = match spawn_stderr_drain(&mut child) {
        Ok(receiver) => receiver,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error.into());
        }
    };
    let exit = match crate::child_deadline::wait_exit(&child, deadline) {
        Ok(exit) => exit,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error.into());
        }
    };
    match exit {
        crate::child_deadline::Exit::Exited => {
            let status = child.wait()?;
            if !status.success() {
                let detail = stderr_rx
                    .recv_timeout(Duration::from_secs(1))
                    .ok()
                    .and_then(|bytes| format_stderr_tail(&bytes, STDERR_SNIPPET_BYTES));
                return record_all_failed(
                    state_dir,
                    &allowed,
                    "plugin_backend_unavailable",
                    "bootstrap_failed",
                    detail,
                );
            }
            match read_seals_in(state_dir) {
                Ok(Some(_)) => Ok(()),
                Ok(None) | Err(_) => record_all_failed(
                    state_dir,
                    &allowed,
                    "default_on_seals_corrupt",
                    "bootstrap_receipt_invalid",
                    None,
                ),
            }
        }
        crate::child_deadline::Exit::DeadlinePassed => {
            let _ = child.kill();
            let _ = child.wait();
            record_all_failed(
                state_dir,
                &allowed,
                "plugin_backend_unavailable",
                "bootstrap_timeout",
                None,
            )
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pack_activation::{PREFERENCE_FILENAME, PREFERENCE_SCHEMA, TEST_PREFERENCE_DIR};
    use std::path::PathBuf;

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(label: &str) -> Result<Self> {
            let path = std::env::temp_dir().join(format!(
                "default-pack-seals-{label}-{}-{}",
                std::process::id(),
                SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
            ));
            std::fs::create_dir_all(&path)?;
            #[cfg(unix)]
            std::fs::set_permissions(&path, Permissions::from_mode(0o700))?;
            TEST_PREFERENCE_DIR.with(|cell| *cell.borrow_mut() = Some(path.join("user-state")));
            Ok(Self(path))
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            TEST_PREFERENCE_DIR.with(|cell| cell.borrow_mut().take());
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn write_and_read_validates_schema_packs_and_symlinks() -> Result<()> {
        let dir = TempDir::new("roundtrip")?;
        let digest = "a".repeat(64);
        let mut packs = BTreeMap::new();
        packs.insert(
            "glyph".to_owned(),
            DefaultPackSeal::Sealed {
                digest: digest.clone(),
            },
        );
        packs.insert(
            "tanha".to_owned(),
            DefaultPackSeal::Failed {
                code: "plugin_backend_absent".to_owned(),
                stage: "build".to_owned(),
                cause: "locked_companion_missing".to_owned(),
                detail: None,
            },
        );
        write_seals_in(&dir.0, &packs)?;
        let path = dir.0.join(SEALS_FILENAME);
        #[cfg(unix)]
        assert_eq!(std::fs::symlink_metadata(&path)?.permissions().mode() & 0o777, 0o600);
        assert_eq!(read_sealed_digest_in(&dir.0, "glyph")?, Some(digest));
        assert_eq!(read_sealed_digest_in(&dir.0, "tanha")?, None);
        assert_eq!(read_sealed_digest_in(&dir.0, "pressure")?, None);
        assert_eq!(read_sealed_digest_in(&dir.0, "hillclimb")?, None);

        // Explicit pack inside the seals file fails closed on read.
        std::fs::write(
            &path,
            format!(
                r#"{{"schema":"{SEALS_SCHEMA}","packs":{{"hillclimb":{{"status":"sealed","digest":"{}"}}}}}}"#,
                "b".repeat(64)
            ),
        )?;
        assert!(read_sealed_digest_in(&dir.0, "glyph").is_err());

        // Symlinked seals file fails closed on both read and write.
        let target = dir.0.join("elsewhere.json");
        std::fs::write(&target, "{}")?;
        std::fs::remove_file(&path)?;
        #[cfg(unix)]
        std::os::unix::fs::symlink(&target, &path)?;
        assert!(read_sealed_digest_in(&dir.0, "glyph").is_err());
        assert!(write_seals_in(&dir.0, &packs).is_err());
        Ok(())
    }

    #[test]
    fn bootstrap_records_structured_failure_and_keeps_glyph_with_side_agents_off() -> Result<()> {
        let dir = TempDir::new("bootstrap")?;
        bootstrap_with_python(&dir.0, None)?;
        let recorded = read_seals_in(&dir.0)?.context("expected failure receipt")?;
        assert_eq!(
            recorded.get("glyph"),
            Some(&DefaultPackSeal::Failed {
                code: "plugin_backend_unavailable".to_owned(),
                stage: "bootstrap".to_owned(),
                cause: "provider_python_missing".to_owned(),
                detail: None,
            })
        );

        // The role toggle leaves the standalone Glyph bootstrap active.
        std::fs::write(
            dir.0.join(PREFERENCE_FILENAME),
            format!(
                r#"{{"schema":"{PREFERENCE_SCHEMA}","enabled":false,"disabled_packs":["subagents"],"updated_at":"2026-12-09T14:00:00Z","app_version":"0.0.4","updated_by":"owner"}}"#
            ),
        )?;
        bootstrap_with_python(&dir.0, Some(std::ffi::OsStr::new("/nonexistent-python")))?;
        let with_side_agents_off = read_seals_in(&dir.0)?.context("expected failure receipt")?;
        assert!(matches!(with_side_agents_off.get("glyph"), Some(DefaultPackSeal::Failed { .. })));
        assert!(!with_side_agents_off.contains_key("subagents"));
        Ok(())
    }

    #[test]
    fn stderr_snippet_keeps_python_traceback_tail_within_byte_cap() -> Result<()> {
        let traceback = concat!(
            "Traceback (most recent call last):\n",
            "  File \"<frozen runpy>\", line 198, in _run_module_as_main\n",
            "  File \"<frozen runpy>\", line 88, in _run_code\n",
            "  File \"/opt/synth/lib/python3.12/site-packages/synth_code/research_actions.py\", line 42, in <module>\n",
            "    from synth_code_plugins._sdk import missing_symbol\n",
            "  File \"/opt/synth/lib/python3.12/site-packages/synth_code_plugins/_sdk/__init__.py\", line 17, in <module>\n",
            "    import nonexistent_backend\n",
            "ImportError: No module named 'nonexistent_backend'\n",
        );
        assert!(traceback.len() > STDERR_SNIPPET_BYTES);

        let snippet = format_stderr_tail(traceback.as_bytes(), STDERR_SNIPPET_BYTES)
            .context("expected traceback tail snippet")?;
        assert!(snippet.len() <= STDERR_SNIPPET_BYTES);
        assert!(snippet.ends_with("ImportError: No module named 'nonexistent_backend'"));
        assert!(snippet.contains("import nonexistent_backend"));
        assert!(!snippet.contains("Traceback (most recent call last):"));

        // Overlong single line trims onto a UTF-8 char boundary while keeping the trailing cause.
        let overlong = format!("x{}ImportError: tail_marker", "é".repeat(STDERR_SNIPPET_BYTES));
        let clipped = format_stderr_tail(overlong.as_bytes(), STDERR_SNIPPET_BYTES)
            .context("expected clipped tail snippet")?;
        assert!(clipped.len() <= STDERR_SNIPPET_BYTES);
        assert!(clipped.ends_with("ImportError: tail_marker"));
        assert_eq!(format_stderr_tail(b"  \n\t\r\n", STDERR_SNIPPET_BYTES), None);

        #[cfg(unix)]
        {
            let mut child = Command::new("/bin/sh")
                .args(["-c", "printf '%s' \"$1\" >&2; exit 1", "sh", traceback])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::piped())
                .spawn()?;
            let status = child.wait()?;
            assert!(!status.success());
            assert_eq!(read_stderr_snippet(&mut child).as_deref(), Some(snippet.as_str()));
        }
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn stderr_drain_handles_output_larger_than_pipe_buffer_without_deadlock() -> Result<()> {
        let mut child = Command::new("/bin/sh")
            .args([
                "-c",
                "head -c 32768 /dev/zero | tr '\\0' 'x' >&2; printf '\\nImportError: tail_after_flood\\n' >&2; exit 1",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()?;
        let deadline = Instant::now() + Duration::from_secs(5);
        let stderr_rx = spawn_stderr_drain(&mut child)?;
        let exit = crate::child_deadline::wait_exit(&child, deadline)?;
        assert!(matches!(exit, crate::child_deadline::Exit::Exited));
        let status = child.wait()?;
        assert!(!status.success());
        let bytes = stderr_rx
            .recv_timeout(Duration::from_secs(2))
            .context("stderr drain did not finish")?;
        let snippet = format_stderr_tail(&bytes, STDERR_SNIPPET_BYTES)
            .context("expected tail snippet after large stderr")?;
        assert!(snippet.ends_with("ImportError: tail_after_flood"), "{snippet}");
        Ok(())
    }
}
