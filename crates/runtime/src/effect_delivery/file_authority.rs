//! Filesystem delivery and lookup within the bound workspace.

use crate::child_deadline;
use crate::domain_refusal::DomainRefusalCode;
use crate::extra_folder::Landing;
use crate::files::{self, Action};
use anyhow::{Context, Result, ensure};
use engine_core::effect_delivery::Attempt;
use serde::{Deserialize, Serialize};
use std::ffi::{CStr, CString};
use std::fs::File;
use std::io::{self, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct FileWitness {
    device: u64,
    inode: u64,
}

impl FileWitness {
    fn new(file: &File) -> io::Result<Self> {
        let metadata = file.metadata()?;
        Ok(Self {
            device: metadata.dev(),
            inode: metadata.ino(),
        })
    }

    fn matches(&self, file: &File) -> io::Result<bool> {
        let file = Self::new(file)?;
        Ok(self.device == file.device && self.inode == file.inode)
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CountReceipt {
    pub bytes: u64,
    program: CountProgram,
    args: [CountArgument; 1],
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
enum CountProgram {
    #[serde(rename = "/usr/bin/wc")]
    WordCount,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
enum CountArgument {
    #[serde(rename = "-c")]
    Bytes,
}

/// What an applied create or replace answers: the revision that the next edit names as `before`.
/// It is the digest of the bytes this effect wrote, never of what the file holds afterwards, so an
/// edit by somebody else in between is still a conflict.
#[derive(Serialize)]
pub(super) struct WriteReceipt {
    sha256: String,
}

impl WriteReceipt {
    pub fn of(body: &str) -> Self {
        Self { sha256: crate::file_restore::sha256_hex(body) }
    }
}

pub(super) enum Prepared {
    Count(CountReceipt),
    Write(StagedWrite),
}

#[derive(Debug)]
pub(crate) enum ApplyFailure {
    Refused(anyhow::Error),
    InDoubt(anyhow::Error),
}

#[derive(Clone, Copy, Debug)]
pub(super) enum FileLookup {
    Applied,
    Unknown,
}

struct ScratchNames {
    witness: CString,
    replacement: CString,
}

impl ScratchNames {
    fn new(attempt: &Attempt) -> Result<Self> {
        let operation = &attempt.operation.0;
        ensure!(
            operation.len() == 64
                && operation
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)),
            "invalid_file_operation_id"
        );
        let dispatch = attempt.dispatch_seq;
        Ok(Self {
            witness: CString::new(format!(".synth-effect-{operation}-{dispatch}.witness"))?,
            replacement: CString::new(format!(".synth-effect-{operation}-{dispatch}.replacement"))?,
        })
    }
}

pub(super) struct StagedWrite {
    directory: File,
    file: File,
    names: ScratchNames,
    leaf: CString,
    publication: Publication,
    receipt: WriteReceipt,
}

enum Publication {
    Create,
    Replace { before: String },
}

impl StagedWrite {
    pub fn witness(&self) -> Result<FileWitness> {
        Ok(FileWitness::new(&self.file)?)
    }

    /// Removes the unpublished stage when the writer refused its witness.
    pub fn abandon(self) -> Result<()> {
        unlink(&self.directory, &self.names.witness).context("remove_abandoned_file_stage")?;
        Ok(())
    }

    pub fn publish(self) -> Result<WriteReceipt, ApplyFailure> {
        let witness = self.witness().map_err(ApplyFailure::Refused)?;
        let source = same_file(&self.directory, &self.names.witness, &witness)
            .context("verify_staged_inode")
            .map_err(ApplyFailure::Refused)?;
        if !source {
            return Err(ApplyFailure::Refused(anyhow::anyhow!(
                "staged_inode_changed"
            )));
        }
        if let Publication::Replace { before } = self.publication {
            files::ensure_revision(&self.directory, &self.leaf, &before)
                .map_err(ApplyFailure::Refused)?;
            link(
                &self.directory,
                &self.names.witness,
                &self.names.replacement,
            )
            .context("link_file_replacement")
            .map_err(ApplyFailure::Refused)?;
            // The replacement's inode stays pinned by the witness after rename.
            rename(&self.directory, &self.names.replacement, &self.leaf)
                .map_err(|error| ApplyFailure::Refused(error.into()))?;
        } else {
            // linkat creates the target atomically and refuses a pre-existing path.
            // SYN-6407: an existing target is a typed refusal, not a generic command failure.
            link(&self.directory, &self.names.witness, &self.leaf).map_err(|error| {
                ApplyFailure::Refused(if error.kind() == io::ErrorKind::AlreadyExists {
                    DomainRefusalCode::TargetAlreadyExists
                        .required(None, "target_absent")
                        .into()
                } else {
                    anyhow::Error::new(error).context("file_create")
                })
            })?;
        }
        let published = same_file(&self.directory, &self.leaf, &witness)
            .context("verify_published_inode")
            .map_err(ApplyFailure::InDoubt)?;
        if !published {
            return Err(ApplyFailure::InDoubt(anyhow::anyhow!(
                "published_inode_changed"
            )));
        }
        self.directory
            .sync_all()
            .context("sync_published_target")
            .map_err(ApplyFailure::InDoubt)?;
        Ok(self.receipt)
    }
}

pub(super) fn prepare(
    action: &Action,
    target: &Landing<'_>,
    body: &str,
    before: Option<&str>,
    attempt: &Attempt,
) -> Result<Prepared> {
    let (directory, leaf) = target.open(matches!(action, Action::Create))?;
    let expected_revision = || -> Result<&str> {
        before.ok_or_else(|| {
            DomainRefusalCode::ExpectedRevision
                .required(None, "expected_revision_provided")
                .into()
        })
    };
    let publication = match action {
        Action::HillclimbLaunch
        | Action::GlyphMount
        | Action::WorkspaceEvaluate
        | Action::WorkspaceCompare
        | Action::EnablePack
        | Action::ScriptLaunch => anyhow::bail!("research_effect_requires_research_authority"),
        Action::AgentProfile | Action::MonitorProbe | Action::Automation | Action::MemoryAdopt | Action::ExpandCapacity => anyhow::bail!("journal_effect_requires_journal_authority"),
        Action::PluginRead => anyhow::bail!("plugin_effect_requires_plugin_host"),
        Action::McpCall => anyhow::bail!("mcp_effect_requires_mcp_host"), // lane:mcpbridge
        // SYN-6712: delivered by the command launcher through the retained effect root.
        Action::CommandRun => anyhow::bail!(crate::command_run::NOT_A_FILE_EFFECT),
        Action::SecurityChange => anyhow::bail!("security_effect_requires_security_authority"),
        Action::OutsideWrite => anyhow::bail!("outside_write_requires_its_own_authority"),
        Action::SwarmLaunch => anyhow::bail!("swarm_effect_requires_swarm_launcher"),
        Action::BoxAgentLaunch => anyhow::bail!("box_agent_effect_requires_box_authority"),
        Action::ReadExternal => anyhow::bail!("external_read_requires_external_read_authority"),
        Action::Create => Publication::Create,
        Action::Replace => {
            let expected = expected_revision()?;
            files::ensure_revision(&directory, &leaf, expected)?;
            Publication::Replace {
                before: expected.to_owned(),
            }
        }
        Action::CountBytes => {
            files::ensure_revision(&directory, &leaf, expected_revision()?)?;
            return Ok(Prepared::Count(count(files::regular(&directory, &leaf)?)?));
        }
    };
    let names = ScratchNames::new(attempt)?;
    let mut file = files::open_at(
        &directory,
        &names.witness,
        libc::O_CREAT | libc::O_EXCL | libc::O_WRONLY,
    )
    .context("create_effect_witness")?;
    let prepare = (|| -> Result<()> {
        file.write_all(body.as_bytes())?;
        if action == &Action::Replace {
            let current = files::regular(&directory, &leaf)?;
            file.set_permissions(current.metadata()?.permissions())?;
        }
        file.sync_all()?;
        directory.sync_all()?;
        Ok(())
    })();
    if let Err(error) = prepare {
        unlink(&directory, &names.witness).context("remove_failed_file_stage")?;
        return Err(error);
    }
    Ok(Prepared::Write(StagedWrite {
        directory,
        file,
        names,
        leaf,
        publication,
        receipt: WriteReceipt::of(body),
    }))
}

/// Matching contents are insufficient. The target must be the exact journaled inode,
/// pinned by the still-present witness. Missing evidence leaves the attempt unresolved.
pub(super) fn lookup(
    target: &Landing<'_>,
    expected: &FileWitness,
    attempt: &Attempt,
) -> Result<FileLookup> {
    let (directory, leaf) = target.revisit()?;
    let names = ScratchNames::new(attempt)?;
    let Some(witness) = open_observed(&directory, &names.witness)? else {
        return Ok(FileLookup::Unknown);
    };
    if !expected.matches(&witness)? {
        return Ok(FileLookup::Unknown);
    }
    // Hold this descriptor while reading the destination so unlinking the
    // witness concurrently cannot free the journaled inode for reuse.
    if !same_file(&directory, &leaf, expected)? {
        return Ok(FileLookup::Unknown);
    }
    directory.sync_all()?;
    Ok(FileLookup::Applied)
}

pub(super) fn cleanup(target: &Landing<'_>, expected: &FileWitness, attempt: &Attempt) -> Result<()> {
    let (directory, _) = target.revisit()?;
    let names = ScratchNames::new(attempt)?;
    for name in [&names.replacement, &names.witness] {
        if same_file(&directory, name, expected)? {
            unlink(&directory, name)?;
        }
    }
    directory.sync_all()?;
    Ok(())
}

fn same_file(directory: &File, leaf: &CStr, witness: &FileWitness) -> io::Result<bool> {
    match open_observed(directory, leaf)? {
        Some(file) => witness.matches(&file),
        None => Ok(false),
    }
}

fn open_observed(directory: &File, leaf: &CStr) -> io::Result<Option<File>> {
    match files::open_at(directory, leaf, libc::O_RDONLY | libc::O_NONBLOCK) {
        Ok(file) => Ok(Some(file)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

/// Put SOURCE in the place of DESTINATION, whatever stands there.
pub(crate) fn rename(directory: &File, source: &CStr, destination: &CStr) -> io::Result<()> {
    // SAFETY: both names are NUL terminated under the same live descriptor.
    let result = unsafe {
        libc::renameat(directory.as_raw_fd(), source.as_ptr(), directory.as_raw_fd(), destination.as_ptr())
    };
    if result == 0 { Ok(()) } else { Err(io::Error::last_os_error()) }
}

pub(crate) fn link(directory: &File, source: &CStr, destination: &CStr) -> io::Result<()> {
    // SAFETY: both C strings and the directory descriptor are live through linkat.
    let result = unsafe {
        libc::linkat(
            directory.as_raw_fd(),
            source.as_ptr(),
            directory.as_raw_fd(),
            destination.as_ptr(),
            0,
        )
    };
    if result == 0 {
        return Ok(());
    }
    Err(io::Error::last_os_error())
}

pub(crate) fn unlink(directory: &File, name: &CStr) -> io::Result<()> {
    // SAFETY: name is NUL terminated and the directory descriptor is live through unlinkat.
    let result = unsafe { libc::unlinkat(directory.as_raw_fd(), name.as_ptr(), 0) };
    if result == 0 {
        return Ok(());
    }
    let error = io::Error::last_os_error();
    if error.kind() == io::ErrorKind::NotFound {
        return Ok(());
    }
    Err(error)
}

fn count(input: File) -> Result<CountReceipt> {
    const DEADLINE_MILLIS: u64 = 2_000;
    const WC_STDOUT_MAX: usize = engine_core::limits::WC_STDOUT_MAX;
    let mut child = Command::new("/usr/bin/wc")
        .arg("-c")
        .env_clear()
        .stdin(Stdio::from(input))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let started = Instant::now();
    let deadline = started + Duration::from_millis(DEADLINE_MILLIS);
    // Drain stdout concurrently before waiting for exit so the pipe can never deadlock,
    // and always kill + reap the child on any error or timeout path.
    let result = (|| -> Result<(std::process::ExitStatus, Vec<u8>)> {
        let stdout = child.stdout.take().context("wc_stdout_missing")?;
        let stdout_bytes = match child_deadline::read_output(stdout, WC_STDOUT_MAX, deadline)? {
            child_deadline::Output::Complete(bytes) => bytes,
            child_deadline::Output::DeadlinePassed => {
                anyhow::bail!(DomainRefusalCode::CommandDeadline.limit(
                    None,
                    "command_elapsed_ms_lt",
                    DEADLINE_MILLIS,
                    u64::try_from(started.elapsed().as_millis())?
                ));
            }
            child_deadline::Output::Oversize => anyhow::bail!("wc_output_oversize"),
        };
        if let child_deadline::Exit::DeadlinePassed = child_deadline::wait_exit(&child, deadline)? {
            anyhow::bail!(DomainRefusalCode::CommandDeadline.limit(
                None,
                "command_elapsed_ms_lt",
                DEADLINE_MILLIS,
                u64::try_from(started.elapsed().as_millis())?
            ));
        }
        Ok((child.wait()?, stdout_bytes))
    })();
    let (status, stdout_bytes) = match result {
        Ok(output) => output,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    };
    ensure!(status.success(), "wc_failed");
    let bytes = std::str::from_utf8(&stdout_bytes)?.trim().parse()?;
    Ok(CountReceipt {
        bytes,
        program: CountProgram::WordCount,
        args: [CountArgument::Bytes],
    })
}
