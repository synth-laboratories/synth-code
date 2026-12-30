//! A box: a closed place where an agent's commands and file tools work on a copy of a package.
//!
//! Actor: an agent of a session that runs in a box. Operation: run a command; read, write, list or
//! search files; copy out a patch. Resource: the box's own copy of one package folder. Authority:
//! the person, who chose the package. The step loop and the model key stay in the runtime.
//!
//! A box has no network, no folder of the Mac, no key and no Docker socket. A box that cannot be
//! made, differs from what was asked, or ends early gives a [`BoxRefusal`]: nothing here can run a
//! command on the Mac instead. What comes out of a box is not trusted.
//!
//! [`AgentBox`] is the one interface. [`docker`] is its first backend.
pub(crate) mod agent_run;
mod approved;
mod archive;
mod copy_back;
mod docker;
mod docker_cli;
mod docker_settings;
mod package;
mod patch;
mod saved;
pub(crate) mod session;
#[cfg(test)]
mod tests;
pub(crate) mod tools;

use std::{
    collections::BTreeMap,
    fmt,
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use engine_core::limits::BOX_PATH_BYTES_MAX;
use serde::Serialize;

pub(crate) use docker::remove_leftovers;
use {package::LeftOut, patch::{BoxPatch, PatchEntry}};

use crate::effect_refusal::{EffectRefusal, bounded_cause};

/// Makes boxes of one kind.
pub(crate) trait BoxBackend {
    fn create(&self, request: &BoxRequest, stop: &Stop) -> Result<Box<dyn AgentBox>, BoxRefusal>;
}

/// One box. It does one thing at a time, and nothing that a command started outlives the command.
pub(crate) trait AgentBox: Send {
    fn name(&self) -> &str;
    /// What of the package folder did not go in, and why.
    fn left_out(&self) -> &[LeftOut];
    fn run(&mut self, command: &BoxCommand, stop: &Stop) -> Result<BoxRun, BoxRefusal>;
    fn read(&mut self, path: &BoxPath, stop: &Stop) -> Result<Vec<u8>, BoxRefusal>;
    fn write(&mut self, path: &BoxPath, bytes: &[u8], stop: &Stop) -> Result<(), BoxRefusal>;
    fn list(&mut self, folder: Option<&BoxPath>, stop: &Stop) -> Result<Vec<BoxFile>, BoxRefusal>;
    /// Lines that hold TEXT exactly, in files that are text.
    fn search(&mut self, text: &str, folder: Option<&BoxPath>, stop: &Stop) -> Result<BoxMatches, BoxRefusal>;
    /// What changed since the package went in.
    fn patch(&mut self, stop: &Stop) -> Result<BoxPatch, BoxRefusal>;
    /// DONE is on the Mac now: the next patch is measured from it.
    fn copied_back(&mut self, done: &[PatchEntry]);
    /// End everything in the box and remove it. Dropping a box does the same, without an answer.
    fn destroy(self: Box<Self>) -> Result<(), BoxRefusal>;
}

pub(crate) struct BoxRequest {
    pub(crate) contents: BoxContents,
    pub(crate) image: BoxImage,
}

/// What is copied in. The box never sees a folder of the Mac itself.
pub(crate) enum BoxContents {
    /// All of a folder that may go in.
    Folder(PathBuf),
    /// These files of a folder, which the person approved one by one.
    Exact(PathBuf, Vec<approved::ExactFile>),
    /// Files that the runtime holds.
    Held(BTreeMap<BoxPath, package::HeldFile>),
}

/// An image by its digest: a tag can come to name another image.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct BoxImage {
    digest: String,
    /// Where it comes from. Docker without the containerd store finds a downloaded image by `repository@digest` alone.
    repository: Option<String>,
}

impl BoxImage {
    fn own(image: &session::DefaultImage) -> Result<Self, BoxRefusal> {
        Ok(Self { repository: Some(image.repository.clone()), ..Self::parse(&image.digest)? })
    }

    pub(crate) fn parse(digest: &str) -> Result<Self, BoxRefusal> {
        let valid = digest.strip_prefix("sha256:").is_some_and(|hex| {
            hex.len() == 64 && hex.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        });
        if !valid {
            return Err(BoxRefusal::new(BoxFault::ImageNotPinned, BoxStage::Prepare, "name the image by its sha256 digest"));
        }
        Ok(Self { digest: digest.to_owned(), repository: None })
    }

    fn as_str(&self) -> &str {
        &self.digest
    }
}

/// A path below the box's work folder: relative, without `.` or `..`.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub(crate) struct BoxPath(String);

impl BoxPath {
    pub(crate) fn parse(path: &str) -> Result<Self, BoxRefusal> {
        let valid = path.len() <= BOX_PATH_BYTES_MAX
            && !path.contains(char::is_control)
            && path.split('/').all(|part| !matches!(part, "" | "." | ".."));
        if !valid {
            return Err(BoxRefusal::new(
                BoxFault::PathInvalid,
                BoxStage::Files,
                &format!("give a path inside the package, relative to its root. Not {path}"),
            ));
        }
        Ok(Self(path.to_owned()))
    }

    pub(crate) fn as_str(&self) -> &str {
        &self.0
    }
}

pub(crate) struct BoxCommand {
    pub(crate) argv: Vec<String>,
    /// `None` is the root of the package.
    pub(crate) cwd: Option<BoxPath>,
    pub(crate) timeout: Duration,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum BoxEnding {
    Exited { code: i32 },
    TimedOut,
    Stopped,
}

#[derive(Debug)]
pub(crate) struct BoxRun {
    pub(crate) ending: BoxEnding,
    pub(crate) stdout: Capture,
    pub(crate) stderr: Capture,
}

/// The start of an output, and how long all of it was.
#[derive(Debug, Default)]
pub(crate) struct Capture {
    pub(crate) bytes: Vec<u8>,
    /// Its last bytes, when it is longer than `bytes`.
    pub(crate) end: Vec<u8>,
    pub(crate) total: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct BoxFile {
    pub(crate) path: BoxPath,
    pub(crate) bytes: u64,
}

#[derive(Debug, Default)]
pub(crate) struct BoxMatches {
    pub(crate) lines: Vec<BoxMatch>,
    /// More lines matched than were kept.
    pub(crate) cut: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct BoxMatch {
    pub(crate) path: BoxPath,
    /// Counted from 1.
    pub(crate) line: u64,
    pub(crate) text: String,
}

/// Ends what a box does now. The holder of a clone can use it from any thread.
#[derive(Clone, Debug, Default)]
pub(crate) struct Stop(Arc<AtomicBool>);

impl Stop {
    pub(crate) fn stop(&self) {
        self.0.store(true, Ordering::Release);
    }

    fn asked(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BoxFault {
    DockerMissing,
    DockerUnreachable,
    ImageNotPinned,
    ImageMissing,
    PackageRefused,
    CreateFailed,
    SettingsDiffer,
    StartFailed,
    /// The box is gone. Its files are gone too.
    Ended,
    Stopped,
    TimedOut,
    PathInvalid,
    FileNotFound,
    FileRefused,
    AnswerInvalid,
    NotRemoved,
    /// This session cannot have a box.
    SessionRefused,
    /// The box does something else now.
    Busy,
    /// What the person saw is no longer what would be copied.
    ChangesDiffer,
    NotCopied,
}

impl BoxFault {
    pub(crate) fn code(self) -> &'static str {
        match self {
            Self::DockerMissing => "box_docker_missing",
            Self::DockerUnreachable => "box_docker_unreachable",
            Self::ImageNotPinned => "box_image_not_pinned",
            Self::ImageMissing => "box_image_missing",
            Self::PackageRefused => "box_package_refused",
            Self::CreateFailed => "box_create_failed",
            Self::SettingsDiffer => "box_settings_differ",
            Self::StartFailed => "box_start_failed",
            Self::Ended => "box_ended",
            Self::Stopped => "box_stopped",
            Self::TimedOut => "box_timed_out",
            Self::PathInvalid => "box_path_invalid",
            Self::FileNotFound => "box_file_not_found",
            Self::FileRefused => "box_file_refused",
            Self::AnswerInvalid => "box_answer_invalid",
            Self::NotRemoved => "box_not_removed",
            Self::SessionRefused => "box_session_refused",
            Self::Busy => "box_busy",
            Self::ChangesDiffer => "box_changes_differ",
            Self::NotCopied => "box_not_copied",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BoxStage {
    Prepare,
    Create,
    Start,
    Command,
    Files,
    Remove,
    CopyBack,
}

impl BoxStage {
    fn name(self) -> &'static str {
        match self {
            Self::Prepare => "prepare",
            Self::Create => "create",
            Self::Start => "start",
            Self::Command => "command",
            Self::Files => "files",
            Self::Remove => "remove",
            Self::CopyBack => "copy_back",
        }
    }
}

/// Why a box did not do what was asked. Nothing ran on the Mac in its place.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct BoxRefusal {
    pub(crate) fault: BoxFault,
    pub(crate) stage: BoxStage,
    pub(crate) cause: String,
}

impl BoxRefusal {
    fn new(fault: BoxFault, stage: BoxStage, cause: &str) -> Self {
        Self { fault, stage, cause: bounded_cause(cause) }
    }
}

impl fmt::Display for BoxRefusal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} at {}: {}", self.fault.code(), self.stage.name(), self.cause)
    }
}

impl std::error::Error for BoxRefusal {}

impl From<BoxRefusal> for EffectRefusal {
    fn from(refusal: BoxRefusal) -> Self {
        Self { code: refusal.fault.code().to_owned(), stage: refusal.stage.name().to_owned(), cause: refusal.cause }
    }
}
