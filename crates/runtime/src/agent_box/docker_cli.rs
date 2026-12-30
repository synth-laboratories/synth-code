//! One call of the Docker program: found once, given no variable of the runtime, always with an end.
use std::{
    collections::HashMap,
    ffi::OsString,
    io::{self, Read, Write},
    os::unix::{
        fs::{DirBuilderExt, FileTypeExt},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::{Child, Command, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant},
};

use engine_core::limits::{BOX_OUTPUT_BYTES_MAX, BOX_START_SECONDS};
use serde_json::Value;

use super::{BoxFault, BoxRefusal, BoxStage, Capture, Stop};

const LOOK_AGAIN: Duration = Duration::from_millis(10);
/// Kept of the end of an output that is too long to keep whole.
const END_BYTES: usize = 16_384;
/// Where Docker puts its program; an app started from the Dock has a short PATH.
const USUAL: [&str; 3] = ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin"];

pub(super) struct Cli {
    program: PathBuf,
    /// An empty folder in place of the person's Docker settings, which can add variables to every box.
    settings: PathBuf,
    socket: String,
}

pub(super) enum Ended {
    Exited(ExitStatus),
    TimedOut,
    Stopped,
}

pub(super) struct Answer<R> {
    pub(super) ended: Ended,
    pub(super) taken: R,
    pub(super) stderr: Capture,
}

impl<R> Answer<R> {
    pub(super) fn succeeded(&self) -> bool {
        matches!(&self.ended, Ended::Exited(status) if status.success())
    }

    /// This answer as a refusal: stopped, out of time, or FAULT with what Docker said.
    pub(super) fn refusal(&self, fault: BoxFault, stage: BoxStage) -> BoxRefusal {
        match self.ended {
            Ended::Stopped => BoxRefusal::new(BoxFault::Stopped, stage, "stopped"),
            Ended::TimedOut => BoxRefusal::new(BoxFault::TimedOut, stage, "it took too long"),
            Ended::Exited(status) => {
                let said = String::from_utf8_lossy(&self.stderr.bytes);
                BoxRefusal::new(fault, stage, if said.trim().is_empty() { format!("{status}") } else { said.into_owned() }.as_str())
            }
        }
    }
}

pub(super) fn start_deadline() -> Instant {
    Instant::now() + Duration::from_secs(BOX_START_SECONDS)
}

/// The start of INPUT and its last bytes; the rest is read and counted, so that its writer does not wait.
pub(super) fn capture(input: &mut dyn Read) -> Capture {
    let mut kept = Capture::default();
    let mut chunk = [0_u8; 8_192];
    loop {
        match input.read(&mut chunk) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Ok(0) | Err(_) => return kept,
            Ok(count) => {
                let room = BOX_OUTPUT_BYTES_MAX.saturating_sub(kept.bytes.len()).min(count);
                kept.bytes.extend_from_slice(&chunk[..room]);
                if room < count {
                    if kept.end.is_empty() {
                        kept.end = kept.bytes[kept.bytes.len().saturating_sub(END_BYTES)..].to_vec();
                    }
                    kept.end.extend_from_slice(&chunk[room..count]);
                    kept.end.drain(..kept.end.len().saturating_sub(END_BYTES));
                }
                kept.total += count as u64;
            }
        }
    }
}

impl Cli {
    /// The person's Docker, reached through its Unix socket only: another computer is not this box.
    pub(super) fn find(folder: &Path) -> Result<Self, BoxRefusal> {
        let path = std::env::var_os("PATH").unwrap_or_default();
        Self::find_in(folder, &std::env::split_paths(&path).chain(USUAL.map(PathBuf::from)).collect::<Vec<_>>())
    }

    pub(super) fn find_in(folder: &Path, places: &[PathBuf]) -> Result<Self, BoxRefusal> {
        let program = places
            .iter()
            .filter(|place| place.is_absolute())
            .map(|place| place.join("docker"))
            .find(|program| program.is_file())
            .ok_or_else(|| BoxRefusal::new(BoxFault::DockerMissing, BoxStage::Prepare, "Docker is not installed on this Mac"))?;
        let unreachable = |cause: &str| BoxRefusal::new(BoxFault::DockerUnreachable, BoxStage::Prepare, cause);
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(folder)
            .map_err(|error| unreachable(&format!("the folder for Docker's settings cannot be made: {error}")))?;
        let mut cli = Self { program, settings: folder.to_owned(), socket: String::new() };
        // The one call that reads the person's own Docker settings: which engine do they use?
        let mut asked = Command::new(&cli.program);
        asked.args(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]).env_clear().envs(own_settings());
        let answer = cli.finish(asked, start_deadline(), &Stop::default(), |_| Ok(()), capture)?;
        if !answer.succeeded() {
            return Err(answer.refusal(BoxFault::DockerUnreachable, BoxStage::Prepare));
        }
        let endpoint = String::from_utf8_lossy(&answer.taken.bytes).trim().to_owned();
        let Some(socket) = endpoint.strip_prefix("unix://") else {
            return Err(unreachable("Docker's current context is not a socket on this Mac"));
        };
        if !std::fs::metadata(socket).is_ok_and(|facts| facts.file_type().is_socket()) {
            return Err(unreachable("Docker is not running"));
        }
        cli.socket = endpoint;
        Ok(cli)
    }

    /// A Docker command. It gets no variable, so none can reach a box.
    pub(super) fn command(&self, arguments: &[String]) -> Command {
        let mut command = Command::new(&self.program);
        command.arg("--config").arg(&self.settings).args(["--host", &self.socket]).args(arguments);
        command.env_clear().process_group(0); // Ctrl-C in the terminal is for the runtime to answer
        command
    }

    /// Run Docker with ARGUMENTS. FEED writes its input, TAKE reads its output.
    pub(super) fn call<R: Send>(
        &self,
        arguments: &[String],
        deadline: Instant,
        stop: &Stop,
        feed: impl FnOnce(&mut dyn Write) -> io::Result<()> + Send,
        take: impl FnOnce(&mut dyn Read) -> R + Send,
    ) -> Result<Answer<R>, BoxRefusal> {
        self.finish(self.command(arguments), deadline, stop, feed, take)
    }

    /// Run Docker with ARGUMENTS and no input, and read a short answer.
    pub(super) fn ask(&self, arguments: &[&str], deadline: Instant, stop: &Stop) -> Result<Answer<Capture>, BoxRefusal> {
        let arguments: Vec<String> = arguments.iter().map(|part| (*part).to_owned()).collect();
        self.call(&arguments, deadline, stop, |_| Ok(()), capture)
    }

    /// What Docker reports of one thing, or its refusal as FAULT.
    pub(super) fn inspect(&self, kind: &str, name: &str, fault: BoxFault, stop: &Stop) -> Result<Value, BoxRefusal> {
        let answer = self.ask(&[kind, "inspect", "--format", "{{json .}}", "--", name], start_deadline(), stop)?;
        if !answer.succeeded() {
            return Err(answer.refusal(fault, BoxStage::Create));
        }
        serde_json::from_slice(&answer.taken.bytes)
            .map_err(|error| BoxRefusal::new(BoxFault::AnswerInvalid, BoxStage::Create, &format!("Docker's report cannot be read: {error}")))
    }

    fn finish<R: Send>(
        &self,
        mut command: Command,
        deadline: Instant,
        stop: &Stop,
        feed: impl FnOnce(&mut dyn Write) -> io::Result<()> + Send,
        take: impl FnOnce(&mut dyn Read) -> R + Send,
    ) -> Result<Answer<R>, BoxRefusal> {
        let failed = |error: io::Error| BoxRefusal::new(BoxFault::DockerUnreachable, BoxStage::Prepare, &format!("Docker's program failed: {error}"));
        let mut child = command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().map_err(failed)?;
        let pipes = (child.stdin.take(), child.stdout.take(), child.stderr.take());
        let (Some(mut stdin), Some(mut stdout), Some(mut stderr)) = pipes else {
            end(&mut child);
            return Err(failed(io::Error::other("no pipes")));
        };
        thread::scope(|scope| {
            // Each thread ends with its pipe, and the child is gone before the join.
            // A feed that fails leaves the input short, which the receiver reports.
            let fed = scope.spawn(move || feed(&mut stdin));
            let taken = scope.spawn(move || take(&mut stdout));
            let said = scope.spawn(move || capture(&mut stderr));
            let ended = wait(&mut child, deadline, stop);
            let lost = || failed(io::Error::other("a reader stopped"));
            let fed = fed.join().map_err(|_| lost())?;
            let taken = taken.join().map_err(|_| lost())?;
            let mut stderr = said.join().map_err(|_| lost())?;
            if let Err(error) = fed && error.kind() != io::ErrorKind::BrokenPipe {
                stderr.bytes = error.to_string().into_bytes();
            }
            Ok(Answer { ended: ended.map_err(failed)?, taken, stderr })
        })
    }
}

pub(super) struct ImageProbe {
    pub(super) docker_available: bool,
    pub(super) digest: Option<String>,
    pub(super) error: Option<String>,
}

/// Read-only check for whether Docker is reachable and TAG exists locally, returning its sha256 ID.
/// Creates no directories and never modifies Docker configuration.
pub(super) fn probe_image(tag: &str, timeout: Duration) -> ImageProbe {
    let path = std::env::var_os("PATH").unwrap_or_default();
    let places: Vec<PathBuf> = std::env::split_paths(&path).chain(USUAL.map(PathBuf::from)).collect();
    let Some(program) = places
        .iter()
        .filter(|place| place.is_absolute())
        .map(|place| place.join("docker"))
        .find(|program| program.is_file())
    else {
        return ImageProbe {
            docker_available: false,
            digest: None,
            error: Some("Docker is not installed on this host".to_owned()),
        };
    };
    let deadline = Instant::now() + timeout;
    let mut cli = Cli { program, settings: PathBuf::new(), socket: String::new() };
    let mut context_cmd = Command::new(&cli.program);
    context_cmd
        .args(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
        .env_clear()
        .envs(own_settings());
    let context = match cli.finish(context_cmd, deadline, &Stop::default(), |_| Ok(()), capture) {
        Ok(answer) => answer,
        Err(refusal) => {
            return ImageProbe { docker_available: false, digest: None, error: Some(refusal.cause) };
        }
    };
    if !context.succeeded() {
        return ImageProbe {
            docker_available: false,
            digest: None,
            error: Some(context.refusal(BoxFault::DockerUnreachable, BoxStage::Prepare).cause),
        };
    }
    let endpoint = String::from_utf8_lossy(&context.taken.bytes).trim().to_owned();
    let Some(socket) = endpoint.strip_prefix("unix://") else {
        return ImageProbe {
            docker_available: false,
            digest: None,
            error: Some("Docker's current context is not a local Unix socket".to_owned()),
        };
    };
    if !std::fs::metadata(socket).is_ok_and(|facts| facts.file_type().is_socket()) {
        return ImageProbe {
            docker_available: false,
            digest: None,
            error: Some("Docker is not running".to_owned()),
        };
    }
    cli.socket = endpoint;
    let mut inspect_cmd = Command::new(&cli.program);
    inspect_cmd
        .args(["--host", &cli.socket, "image", "inspect", "--format", "{{.Id}}", "--", tag])
        .env_clear();
    let answer = match cli.finish(inspect_cmd, deadline, &Stop::default(), |_| Ok(()), capture) {
        Ok(answer) => answer,
        Err(refusal) => {
            return ImageProbe { docker_available: false, digest: None, error: Some(refusal.cause) };
        }
    };
    if !answer.succeeded() {
        return ImageProbe { docker_available: true, digest: None, error: None };
    }
    let id = String::from_utf8_lossy(&answer.taken.bytes).trim().to_owned();
    let digest = super::BoxImage::parse(&id).ok().map(|image| image.as_str().to_owned());
    ImageProbe { docker_available: true, digest, error: None }
}

fn own_settings() -> HashMap<&'static str, OsString> {
    ["HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"]
        .into_iter()
        .filter_map(|name| std::env::var_os(name).map(|value| (name, value)))
        .collect()
}

/// Wait for CHILD, and end it at DEADLINE or when STOP is asked. It is gone when this returns.
pub(super) fn wait(child: &mut Child, deadline: Instant, stop: &Stop) -> io::Result<Ended> {
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Ok(Ended::Exited(status)),
            Ok(None) => {}
            Err(error) => {
                end(child);
                return Err(error);
            }
        }
        let ended = match (stop.asked(), Instant::now() >= deadline) {
            (true, _) => Ended::Stopped,
            (false, true) => Ended::TimedOut,
            (false, false) => {
                thread::sleep(LOOK_AGAIN);
                continue;
            }
        };
        end(child);
        return Ok(ended);
    }
}

pub(super) fn end(child: &mut Child) {
    drop(child.kill());
    drop(child.wait());
}
