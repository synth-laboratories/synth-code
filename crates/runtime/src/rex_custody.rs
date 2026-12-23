//! Rex delivery authority for a committed engine effect. The gateway owns source validation
//! and the journal owns claim, dispatch, and reconciliation. This adapter never resends.

use crate::child_deadline;
use crate::journal::identifier;
use anyhow::{Context, Result, ensure};
use engine_core::effect_delivery::Attempt;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::ffi::OsStr;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

// Real `rex block inspect --json` (0.1.0-preview.25) includes the terminal `.api`
// schema (~100 KiB); keep a strict 256 KiB bound with headroom.
const MAX_OUTPUT_BYTES: usize = 262_144;
const DEADLINE: Duration = Duration::from_millis(1_800);

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceView {
    pub(crate) source_id: String,
    pub(crate) view_id: String,
    pub(crate) session_id: String,
    pub(crate) parent_block_id: String,
    pub(crate) expected_label: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) revision: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) trial: Option<String>,
}

impl SourceView {
    pub(crate) fn validate(&self) -> Result<()> {
        ensure!(self.revision.is_none_or(|seq| seq > 0 && seq <= i64::MAX as u64), "invalid_rex_revision");
        if let Some(trial) = &self.trial {
            ensure!(
                self.revision.is_some()
                    && !trial.is_empty()
                    && trial.len() <= 95
                    && trial.as_bytes()[0].is_ascii_alphanumeric()
                    && trial.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b)),
                "invalid_rex_trial"
            );
        }
        ensure!(
            identifier(&self.source_id) && identifier(&self.view_id),
            "invalid_rex_source_view"
        );
        ensure!(
            full_id(&self.session_id, "session:") && full_id(&self.parent_block_id, "block:"),
            "invalid_rex_target"
        );
        ensure!(
            !self.expected_label.trim().is_empty()
                && self.expected_label.len() <= 80
                && !self.expected_label.chars().any(char::is_control),
            "invalid_rex_label"
        );
        Ok(())
    }

    fn label(&self, attempt: &Attempt) -> Result<String> {
        let operation = &attempt.operation.0;
        ensure!(
            operation.len() == 64
                && operation
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)),
            "invalid_rex_operation"
        );
        let marker = operation.get(..32).context("invalid_rex_operation")?;
        Ok(format!("{} [synth-{}]", self.expected_label, marker))
    }
}

fn full_id(value: &str, prefix: &str) -> bool {
    value.strip_prefix(prefix).is_some_and(identifier)
}

pub(crate) struct ViewerLaunch {
    state: PathBuf,
    run: String,
    source_id: String,
    view_id: String,
    key: PathBuf,
}

/// Create a private, replay-stable key file before granting the scoped viewer.
/// Callers only pass a source and view pair already resolved from the run's authority.
pub(crate) struct ScopedGrant<'a> {
    pub(crate) id: &'a str,
    pub(crate) digest: &'a str,
    pub(crate) source: &'a str,
    pub(crate) view_id: &'a str,
}

fn view_instance_id(attempt: &Attempt) -> Result<String> {
    let digest_prefix = attempt
        .operation
        .0
        .get(..32)
        .context("invalid_rex_operation")?;
    Ok(format!("rex-{digest_prefix}"))
}

fn source_view_args(viewer: &ViewerLaunch, target: &SourceView, instance_id: &str) -> Vec<std::ffi::OsString> {
    let mut args: Vec<std::ffi::OsString> = vec![
        "--state".into(),
        viewer.state.as_os_str().to_owned(),
        "--run".into(),
        viewer.run.clone().into(),
        "--viewer-key".into(),
        viewer.key.as_os_str().to_owned(),
        "source-view".into(),
        "--source".into(),
        viewer.source_id.clone().into(),
        "--view".into(),
        viewer.view_id.clone().into(),
        "--instance".into(),
        instance_id.into(),
    ];
    if let Some(revision) = target.revision {
        args.push("--revision".into());
        args.push(revision.to_string().into());
    }
    if let Some(trial) = &target.trial {
        args.push("--trial".into());
        args.push(trial.into());
    }
    args
}

pub(crate) fn grant_viewer(
    activate: impl FnOnce(ScopedGrant<'_>) -> Result<()>,
    state: &Path,
    run: &str,
    target: &SourceView,
    attempt: &Attempt,
) -> Result<ViewerLaunch> {
    target.validate()?;
    target.label(attempt)?;
    let grant_id = view_instance_id(attempt)?;
    let key = state.join(format!(".{grant_id}.viewer-key"));
    let token = private_viewer_token(state, &key)?;
    let digest = format!("{:x}", Sha256::digest(token.as_bytes()));
    activate(ScopedGrant {
        id: &grant_id,
        digest: &digest,
        source: &target.source_id,
        view_id: &target.view_id,
    })?;
    Ok(ViewerLaunch {
        state: state.to_owned(),
        run: run.to_owned(),
        source_id: target.source_id.clone(),
        view_id: target.view_id.clone(),
        key,
    })
}

fn private_viewer_token(state: &Path, path: &Path) -> Result<String> {
    match OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)
    {
        Ok(mut file) => {
            let mut secret = [0; 32];
            File::open("/dev/urandom")?.read_exact(&mut secret)?;
            let mut token = String::with_capacity(64);
            for byte in secret {
                use std::fmt::Write as _;
                write!(&mut token, "{byte:02x}")?;
            }
            file.write_all(token.as_bytes())?;
            file.sync_all()?;
            File::open(state)?.sync_all()?;
            Ok(token)
        }
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
            let file = OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
                .open(path)?;
            let metadata = file.metadata()?;
            ensure!(
                metadata.is_file() && metadata.nlink() == 1 && metadata.mode() & 0o077 == 0,
                "invalid_rex_viewer_key_file"
            );
            let mut token = String::new();
            file.take(65).read_to_string(&mut token)?;
            ensure!(
                token.len() == 64 && token.bytes().all(|byte| byte.is_ascii_hexdigit()),
                "invalid_rex_viewer_key"
            );
            Ok(token)
        }
        Err(error) => Err(error.into()),
    }
}

#[derive(Debug, Eq, PartialEq, Serialize)]
#[serde(tag = "phase", rename_all = "snake_case")]
pub(crate) enum Observation {
    Succeeded { block_id: String },
    InDoubt,
    Refused { fault: Refusal },
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Refusal {
    CloseCapabilityUnsupported,
    RexLaunchFailed,
    RexViewerGrantFailed,
    EffectWorkerUnavailable,

    RexTargetUnavailable,
}

pub(crate) fn open(
    target: &SourceView,
    viewer: &ViewerLaunch,
    attempt: &Attempt,
) -> Result<Observation> {
    target.validate()?;
    ensure!(
        target.source_id == viewer.source_id && target.view_id == viewer.view_id,
        "rex_viewer_scope_mismatch"
    );
    let label = target.label(attempt)?;
    let instance_id = view_instance_id(attempt)?;
    if !local_anchor(target) {
        return Ok(Observation::Refused {
            fault: Refusal::RexTargetUnavailable,
        });
    }
    let cli = viewer_cli()?;
    let mut command = rex();
    command
        .args([
            "split",
            "-s",
            &target.session_id,
            "-b",
            &target.parent_block_id,
            "--focus=false",
            "--shell=none",
            "--json",
            "--label",
            &label,
            "--",
        ])
        .arg(&cli)
        .args(source_view_args(viewer, target, &instance_id));
    let observed = match read_reply(&mut command) {
        Reply::LocalSpawnFailed => Observation::Refused {
            fault: Refusal::RexLaunchFailed,
        },
        Reply::Uncertain => Observation::InDoubt,
        Reply::Received(bytes) => split_receipt(&bytes),
    };
    Ok(observed)
}

pub(crate) fn lookup(
    target: &SourceView,
    attempt: &Attempt,
    known_block: Option<&str>,
) -> Result<Observation> {
    target.validate()?;
    let label = target.label(attempt)?;
    if let Some(id) = known_block {
        ensure!(full_id(id, "block:"), "invalid_rex_block_id");
    }
    let discovered;
    let block = if let Some(id) = known_block {
        id
    } else {
        let mut list = rex();
        list.args([
            "api",
            "call",
            "-s",
            &target.session_id,
            "session.list_blocks",
            "{}",
        ]);
        let Reply::Received(output) = read_reply(&mut list) else {
            return Ok(Observation::InDoubt);
        };
        let Some(id) = unique_label(&output, &label) else {
            return Ok(Observation::InDoubt);
        };
        discovered = id;
        &discovered
    };
    let mut command = rex();
    command.args([
        "block",
        "inspect",
        block,
        "-s",
        &target.session_id,
        "--json",
    ]);
    let Reply::Received(bytes) = read_reply(&mut command) else {
        return Ok(Observation::InDoubt);
    };
    Ok(inspect_receipt(&bytes, &label, Some(block)))
}

/// This Rex profile exposes only unconditional close. No inspection can turn it
/// into an atomic compare-label-and-close operation.
pub(crate) fn close() -> Observation {
    Observation::Refused {
        fault: Refusal::CloseCapabilityUnsupported,
    }
}

#[derive(Deserialize)]
struct ServerIdentity {
    host_id: String,
}

fn local_anchor(target: &SourceView) -> bool {
    let mut server = rex();
    server.args(["whoami", "--json"]);
    let Reply::Received(identity) = read_reply(&mut server) else {
        return false;
    };
    let Ok(identity) = serde_json::from_slice::<ServerIdentity>(&identity) else {
        return false;
    };
    let mut anchor = rex();
    anchor.args([
        "block",
        "inspect",
        &target.parent_block_id,
        "-s",
        &target.session_id,
        "--json",
    ]);
    let Reply::Received(anchor) = read_reply(&mut anchor) else {
        return false;
    };
    let Ok(anchor) = serde_json::from_slice::<InspectReceipt>(&anchor) else {
        return false;
    };
    anchor.block.block_id == target.parent_block_id
        && anchor.block.placement == "placed"
        && anchor.block.host_id.as_deref() == Some(identity.host_id.as_str())
}

fn viewer_cli_from(configured: Option<std::ffi::OsString>) -> Result<std::ffi::OsString> {
    match configured {
        None => Ok(std::ffi::OsString::from("synth-code")),
        Some(path) => {
            let text = path.to_str().context("invalid_rex_viewer_cli")?;
            ensure!(
                !text.trim().is_empty() && !text.chars().any(char::is_control),
                "invalid_rex_viewer_cli"
            );
            Ok(path)
        }
    }
}

fn viewer_cli() -> Result<std::ffi::OsString> {
    viewer_cli_from(std::env::var_os("SYNTH_CODE_CLI"))
}

fn rex() -> Command {
    let mut command = Command::new(OsStr::new("rex"));
    command
        .env_remove("REX_SERVER")
        .env_remove("REX_BLOCK")
        .args(["--autostart=false", "--timeout=2s"]);
    command
}

#[derive(Deserialize)]
struct SplitReceipt {
    block_ids: Vec<String>,
}

fn split_receipt(bytes: &[u8]) -> Observation {
    let Ok(receipt) = serde_json::from_slice::<SplitReceipt>(bytes) else {
        return Observation::InDoubt;
    };
    match &receipt.block_ids[..] {
        [id] if full_id(id, "block:") => Observation::Succeeded {
            block_id: id.clone(),
        },
        _ => Observation::InDoubt,
    }
}

#[derive(Deserialize)]
struct BlockList {
    blocks: Vec<ObservedBlock>,
}

fn unique_label(bytes: &[u8], label: &str) -> Option<String> {
    let list = serde_json::from_slice::<BlockList>(bytes).ok()?;
    let mut matching = list.blocks.into_iter().filter(|block| block.label == label);
    let block = matching.next()?;
    if matching.next().is_none()
        && block.placement == "placed"
        && full_id(&block.block_id, "block:")
    {
        Some(block.block_id)
    } else {
        None
    }
}

#[derive(Deserialize)]
struct InspectReceipt {
    block: ObservedBlock,
}

#[derive(Deserialize)]
struct ObservedBlock {
    block_id: String,
    label: String,
    placement: String,
    host_id: Option<String>,
}

fn inspect_receipt(bytes: &[u8], expected_label: &str, known_block: Option<&str>) -> Observation {
    let Ok(receipt) = serde_json::from_slice::<InspectReceipt>(bytes) else {
        return Observation::InDoubt;
    };
    let block = receipt.block;
    if block.label == expected_label
        && block.placement == "placed"
        && full_id(&block.block_id, "block:")
        && known_block.is_none_or(|expected| expected == block.block_id)
    {
        return Observation::Succeeded {
            block_id: block.block_id,
        };
    }
    Observation::InDoubt
}

enum Reply {
    Received(Vec<u8>),
    LocalSpawnFailed,
    Uncertain,
}

fn read_reply(command: &mut Command) -> Reply {
    let Ok(mut child) = command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    else {
        return Reply::LocalSpawnFailed;
    };
    let received = (|| -> Result<Vec<u8>> {
        let output = child.stdout.take().context("missing_rex_stdout")?;
        let deadline = Instant::now() + DEADLINE;
        // Blocking waits run on the effect worker; the deadline bounds both.
        let bytes = match child_deadline::read_output(output, MAX_OUTPUT_BYTES, deadline)? {
            child_deadline::Output::Complete(bytes) => bytes,
            child_deadline::Output::Oversize => anyhow::bail!("rex_reply_oversize"),
            child_deadline::Output::DeadlinePassed => anyhow::bail!("rex_reply_deadline"),
        };
        match child_deadline::wait_exit(&child, deadline)? {
            child_deadline::Exit::Exited => (),
            child_deadline::Exit::DeadlinePassed => anyhow::bail!("rex_reply_deadline"),
        }
        ensure!(child.wait()?.success(), "rex_reply_refused");
        Ok(bytes)
    })();
    match received {
        Ok(bytes) => Reply::Received(bytes),
        Err(error) => {
            // Exiting or killing the client provides no server-side cancellation fence.
            if !matches!(child.try_wait(), Ok(Some(_)))
                && let Err(kill) = child.kill()
            {
                eprintln!("rex_client_kill_failed error={kill}");
            }
            if let Err(wait) = child.wait() {
                eprintln!("rex_client_wait_failed error={wait}");
            }
            eprintln!("rex_observation_uncertain error={error:#}");
            Reply::Uncertain
        }
    }
}

pub(crate) mod delivery;
pub(crate) mod job;

#[cfg(test)]
mod tests;
