//! Boxes made by the Docker of this Mac.
//!
//! The runtime holds the box's input open. When the runtime ends in any way, the input closes, the
//! box's first process ends, and Docker removes the box with all that runs in it. What still stays,
//! after a crash of Docker itself, [`remove_leftovers`] finds by label.
use std::{
    fs::File,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Stdio},
    sync::OnceLock,
    thread,
    time::{Duration, Instant},
};

use engine_core::limits::{
    BOX_CPUS_MAX, BOX_FILE_SECONDS, BOX_OUTPUT_BYTES_MAX, BOX_START_SECONDS, BOX_STOP_SECONDS, BOX_WORK_BYTES_MAX, READ_RANGE_FILE_BYTES_MAX,
};
use serde_json::Value;
use sha2::{Digest, Sha256};

use super::{
    AgentBox, BoxBackend, BoxCommand, BoxEnding, BoxFault, BoxFile, BoxImage, BoxMatch, BoxMatches, BoxPatch, BoxPath, BoxRefusal,
    BoxRequest, BoxRun, BoxStage, Capture, LeftOut, Stop, archive,
    docker_cli::{Answer, Cli, Ended, capture, end, start_deadline, wait},
    docker_settings::{AGENT, OWNER_LABEL, RUN_LABEL, Settings, WORK, agent_is_gone},
    package::{Package, Sent, SentFile},
    patch::{Change, PatchEntry},
};

/// In the state folder. Its presence says that this state folder has used Docker.
const FOLDER: &str = "agent-box";
const NAME_START: &str = "synth-box";
const LOOK_AGAIN: Duration = Duration::from_millis(20);

const UNPACK: &str = r#"exec tar -x -f - -C "$1""#;
const PACK: &str = r#"[ -e "$1/$2" ] || exit 3; exec tar -c -f - -C "$1" -- "$2""#;
const READ: &str = r#"[ -e "$1" ] || exit 3; [ -f "$1" ] || exit 4; exec cat "$1""#;
/// The new text stands beside the file until all of it has arrived. An existing file keeps its mode.
const WRITE: &str = r#"[ ! -e "$1" ] || [ -f "$1" ] || exit 4
mkdir -p "${1%/*}" || exit 5
new="$1.synth-new"
if [ -f "$1" ]; then cp -p "$1" "$new" || exit 5; fi
cat > "$new" || exit 5
[ "$(wc -c < "$new")" -eq "$2" ] || { rm -f "$new"; exit 5; }
exec mv -f "$new" "$1""#;
/// Ends every process of the agent, and none of the box's own. It never reports that there was none.
const SWEEP: &str = "kill -KILL -1 2>/dev/null; exit 0";
/// The same, once its input closes. It starts before a command does: a busy Docker is slow to start a program, and a
/// person who stops the agent does not wait for that.
pub(super) const SWEEP_LATER: &str = "read -r _; kill -KILL -1 2>/dev/null; exit 0";

pub(crate) struct DockerBoxes {
    cli: std::sync::Arc<Cli>,
    owner: String,
    run: &'static str,
}

pub(super) struct DockerBox {
    pub(super) cli: std::sync::Arc<Cli>,
    name: String,
    keeper: Child,
    sent: Sent,
    left_out: Vec<LeftOut>,
    removed: bool,
}

/// TEXT that no other call gives.
pub(super) fn random() -> Result<String, BoxRefusal> {
    let mut bytes = [0_u8; 8];
    File::open("/dev/urandom").and_then(|mut source| source.read_exact(&mut bytes))
        .map_err(|error| BoxRefusal::new(BoxFault::CreateFailed, BoxStage::Prepare, &format!("no random name: {error}")))?;
    Ok(format!("{:016x}", u64::from_ne_bytes(bytes)))
}

fn this_run() -> Result<&'static str, BoxRefusal> {
    static RUN: OnceLock<String> = OnceLock::new();
    match RUN.get() {
        Some(run) => Ok(run),
        None => {
            let run = random()?;
            Ok(RUN.get_or_init(|| run))
        }
    }
}

/// Remove the boxes that an earlier runtime of this STATE folder left. Asks Docker nothing when
/// this state folder never made a box.
pub(crate) fn remove_leftovers(state: &Path) -> Result<Vec<String>, BoxRefusal> {
    if !state.join(FOLDER).is_dir() {
        return Ok(Vec::new());
    }
    DockerBoxes::find(state)?.remove_leftovers()
}

impl DockerBoxes {
    /// The Docker of this Mac, for the boxes of the runtime with this STATE folder.
    pub(crate) fn find(state: &Path) -> Result<Self, BoxRefusal> {
        let owner = format!("{:x}", Sha256::digest(state.as_os_str().as_encoded_bytes()));
        let folder: PathBuf = state.join(FOLDER);
        Ok(Self { cli: Cli::find(&folder)?.into(), owner: owner[..16].to_owned(), run: this_run()? })
    }

    pub(super) fn remove_leftovers(&self) -> Result<Vec<String>, BoxRefusal> {
        let ours = format!("label={OWNER_LABEL}={}", self.owner);
        let format = format!(r#"{{{{.Names}}}} {{{{.Label "{RUN_LABEL}"}}}}"#);
        let listed = self.cli.ask(&["ps", "--all", "--filter", &ours, "--format", &format], start_deadline(), &Stop::default())?;
        if !listed.succeeded() {
            return Err(listed.refusal(BoxFault::DockerUnreachable, BoxStage::Remove));
        }
        let mut removed = Vec::new();
        for line in String::from_utf8_lossy(&listed.taken.bytes).lines() {
            let Some((name, run)) = line.split_once(' ') else { continue };
            if run != self.run && name.starts_with(NAME_START) {
                remove(&self.cli, name)?;
                removed.push(name.to_owned());
            }
        }
        Ok(removed)
    }

    /// Make a box with ARGUMENTS, use it only when it has SETTINGS, and copy PACKAGE into it.
    pub(super) fn create_with(&self, settings: &Settings<'_>, arguments: &[String], package: Package, stop: &Stop) -> Result<DockerBox, BoxRefusal> {
        let unused = Unused { cli: &self.cli, name: settings.name };
        let made = self.cli.call(arguments, start_deadline(), stop, |_| Ok(()), capture)?;
        if !made.succeeded() {
            return Err(made.refusal(BoxFault::CreateFailed, BoxStage::Create));
        }
        let inspect = || self.cli.inspect("container", settings.name, BoxFault::StartFailed, stop);
        settings.check(&inspect()?)?;
        let keeper = self.cli
            .command(&["start", "--attach", "--interactive", settings.name].map(str::to_owned))
            .stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null()).spawn()
            .map_err(|error| BoxRefusal::new(BoxFault::StartFailed, BoxStage::Start, &error.to_string()))?;
        std::mem::forget(unused); // from here on the box removes itself
        let mut made = DockerBox { cli: self.cli.clone(), name: settings.name.to_owned(), keeper, sent: Sent::default(), left_out: Vec::new(), removed: false };
        let deadline = start_deadline();
        loop {
            made.require_running(BoxFault::StartFailed, BoxStage::Start)?;
            let seen = inspect()?;
            if seen.pointer("/State/Running") == Some(&Value::Bool(true)) {
                settings.check(&seen)?; // and once more, as it runs
                break;
            }
            if Instant::now() >= deadline {
                return Err(BoxRefusal::new(BoxFault::StartFailed, BoxStage::Start, "the box did not start in time"));
            }
            thread::sleep(LOOK_AGAIN);
        }
        made.fill(package, stop)?;
        Ok(made)
    }
}

impl BoxBackend for DockerBoxes {
    fn create(&self, request: &BoxRequest, stop: &Stop) -> Result<Box<dyn AgentBox>, BoxRefusal> {
        let package = Package::of_contents(&request.contents)?;
        self.with_settings(request, stop, |settings| self.create_with(settings, &settings.arguments(), package, stop))
            .map(|made| Box::new(made) as Box<dyn AgentBox>)
    }
}

impl DockerBoxes {
    /// The image on this computer, by the digest that Docker itself gives it, and its facts.
    pub(super) fn image(&self, image: &BoxImage, stop: &Stop) -> Result<(BoxImage, Value), BoxRefusal> {
        self.cpus(stop)?; // a Docker that does not answer has no image either
        let found = self.cli.inspect("image", image.as_str(), BoxFault::ImageMissing, stop);
        let facts = match (found, &image.repository) {
            (Err(refusal), Some(repository)) if refusal.fault == BoxFault::ImageMissing => {
                self.cli.inspect("image", &format!("{repository}@{}", image.as_str()), BoxFault::ImageMissing, stop)?
            }
            (found, _) => found?,
        };
        let id = facts.pointer("/Id").and_then(Value::as_str).unwrap_or_default();
        Ok((BoxImage::parse(id)?, facts))
    }

    fn cpus(&self, stop: &Stop) -> Result<u64, BoxRefusal> {
        let engine = self.cli.ask(&["info", "--format", "{{.NCPU}}"], start_deadline(), stop)?;
        String::from_utf8_lossy(&engine.taken.bytes).trim().parse::<u64>().ok().filter(|cpus| *cpus > 0 && engine.succeeded())
            .ok_or_else(|| engine.refusal(BoxFault::DockerUnreachable, BoxStage::Prepare))
    }

    pub(super) fn with_settings<R>(&self, request: &BoxRequest, stop: &Stop, make: impl FnOnce(&Settings<'_>) -> Result<R, BoxRefusal>) -> Result<R, BoxRefusal> {
        let (digest, image) = self.image(&request.image, stop)?;
        let variables: Vec<String> = image.pointer("/Config/Env").and_then(Value::as_array).into_iter().flatten()
            .filter_map(Value::as_str).map(str::to_owned).collect();
        let cpus = self.cpus(stop)?;
        let name = format!("{NAME_START}-{}-{}", &self.owner[..8], random()?);
        make(&Settings { name: &name, owner: &self.owner, run: self.run, image: &digest, image_environment: &variables, cpus: cpus.min(BOX_CPUS_MAX) })
    }
}

/// A box that was made and not yet taken into use. It is removed when this is dropped.
struct Unused<'a> {
    cli: &'a Cli,
    name: &'a str,
}

impl Drop for Unused<'_> {
    fn drop(&mut self) {
        drop(remove(self.cli, self.name));
    }
}

/// Remove the box NAME and all that runs in it, and look that it is gone.
fn remove(cli: &Cli, name: &str) -> Result<(), BoxRefusal> {
    let stop = Stop::default(); // a removal is never stopped
    let deadline = start_deadline();
    let named = format!("name=^/{name}$");
    loop {
        let asked = cli.ask(&["rm", "--force", "--", name], deadline, &stop)?;
        let left = cli.ask(&["ps", "--all", "--quiet", "--filter", &named], deadline, &stop)?;
        if left.succeeded() && left.taken.total == 0 {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(asked.refusal(BoxFault::NotRemoved, BoxStage::Remove));
        }
        thread::sleep(LOOK_AGAIN);
    }
}

/// How long the agent's processes may take to end before the whole box is ended instead.
pub(super) fn time_to_end(ended: &Ended) -> Duration {
    Duration::from_secs(if matches!(ended, Ended::Stopped) { BOX_STOP_SECONDS } else { BOX_START_SECONDS })
}

impl DockerBox {
    pub(super) fn require_running(&mut self, fault: BoxFault, stage: BoxStage) -> Result<(), BoxRefusal> {
        match self.keeper.try_wait() {
            Ok(None) if !self.removed => Ok(()),
            _ => Err(BoxRefusal::new(fault, stage, "the box is gone, and its files with it. Nothing ran in its place")),
        }
    }

    /// After a call that failed: did the box itself end?
    fn require_alive(&mut self, stage: BoxStage) -> Result<(), BoxRefusal> {
        self.require_running(BoxFault::Ended, stage)?;
        let seen = self.cli.inspect("container", &self.name, BoxFault::Ended, &Stop::default())?;
        if seen.pointer("/State/Running") == Some(&Value::Bool(true)) {
            return Ok(());
        }
        Err(BoxRefusal::new(BoxFault::Ended, stage, "the box is gone, and its files with it. Nothing ran in its place"))
    }

    pub(super) fn arguments(&self, input: bool, folder: &str, argv: impl IntoIterator<Item = String>) -> Vec<String> {
        let mut arguments = vec!["exec".to_owned()];
        if input {
            arguments.push("--interactive".to_owned());
        }
        arguments.extend(["--user", AGENT, "--workdir", folder, &self.name].map(str::to_owned));
        arguments.extend(argv);
        arguments
    }

    /// Run one of the scripts above in the box, with VALUES as `$1`, `$2`.
    fn script<R: Send>(
        &mut self,
        script: &str,
        values: &[&str],
        stop: &Stop,
        feed: Option<&mut (dyn FnMut(&mut dyn Write) -> io::Result<()> + Send)>,
        take: impl FnOnce(&mut dyn Read) -> R + Send,
    ) -> Result<Answer<R>, BoxRefusal> {
        self.require_running(BoxFault::Ended, BoxStage::Files)?;
        let argv = ["/bin/sh", "-c", script, "sh"].into_iter().chain(values.iter().copied()).map(str::to_owned);
        let arguments = self.arguments(feed.is_some(), "/", argv);
        let deadline = Instant::now() + Duration::from_secs(BOX_FILE_SECONDS);
        let write = move |out: &mut dyn Write| feed.map_or(Ok(()), |feed| feed(out));
        let answer = self.cli.call(&arguments, deadline, stop, write, take)?;
        if !matches!(answer.ended, Ended::Exited(_)) {
            self.sweep(None, time_to_end(&answer.ended))?;
        }
        Ok(answer)
    }

    /// What a script's failure means.
    fn failed<R>(&mut self, answer: &Answer<R>, path: &str) -> BoxRefusal {
        if let Err(gone) = self.require_alive(BoxStage::Files) {
            return gone;
        }
        let code = match &answer.ended {
            Ended::Exited(status) => status.code(),
            Ended::TimedOut | Ended::Stopped => None,
        };
        match code {
            Some(3) => BoxRefusal::new(BoxFault::FileNotFound, BoxStage::Files, &format!("{path} is not in the box")),
            Some(4) => BoxRefusal::new(BoxFault::FileRefused, BoxStage::Files, &format!("{path} is not a file")),
            _ => answer.refusal(BoxFault::FileRefused, BoxStage::Files),
        }
    }

    fn fill(&mut self, package: Package, stop: &Stop) -> Result<(), BoxRefusal> {
        let mut sent = Err(io::Error::other("the package was not copied"));
        let mut feed = |out: &mut dyn Write| {
            sent = package.send(out);
            sent.as_ref().map(|_| ()).map_err(|error| io::Error::new(error.kind(), error.to_string()))
        };
        let answer = self.script(UNPACK, &[WORK], stop, Some(&mut feed), capture)?;
        if !answer.succeeded() {
            return Err(self.failed(&answer, "the package"));
        }
        self.sent = sent.map_err(|error| BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Start, &error.to_string()))?;
        self.left_out = package.left_out;
        Ok(())
    }

    /// Read FOLDER's archive with READER.
    fn unpack<R: Send>(&mut self, folder: Option<&BoxPath>, stop: &Stop, reader: impl FnOnce(&mut dyn Read) -> io::Result<R> + Send) -> Result<R, BoxRefusal> {
        let shown = folder.map_or(".", BoxPath::as_str);
        let named = format!("./{}", folder.map_or("", BoxPath::as_str));
        let answer = self.script(PACK, &[WORK, &named], stop, None, reader)?;
        match (&answer.taken, answer.succeeded()) {
            (Err(error), true) => Err(BoxRefusal::new(BoxFault::AnswerInvalid, BoxStage::Files, &error.to_string())),
            // The reader stopped first, and the box's program ended on that.
            (Err(error), false) if error.kind() == io::ErrorKind::InvalidData => Err(BoxRefusal::new(BoxFault::AnswerInvalid, BoxStage::Files, &error.to_string())),
            (_, false) => Err(self.failed(&answer, shown)),
            (Ok(_), true) => answer.taken.map_err(|error| BoxRefusal::new(BoxFault::AnswerInvalid, BoxStage::Files, &error.to_string())),
        }
    }

    /// End all that the agent started in the box, with SWEEPER when one waits there. When Docker does
    /// not show WITHIN this time that nothing of it is left, the box itself is ended.
    pub(super) fn sweep(&mut self, sweeper: Option<Child>, within: Duration) -> Result<(), BoxRefusal> {
        let (start, never) = (Instant::now(), Stop::default());
        let deadline = start + within;
        let mut swept = sweeper.is_some_and(|mut sweeper| {
            drop(sweeper.stdin.take());
            // Half of the time: the agent can have halted it.
            wait(&mut sweeper, start + within / 2, &never).is_ok_and(|ended| matches!(ended, Ended::Exited(status) if status.success()))
        });
        while Instant::now() < deadline {
            if !swept {
                let arguments = self.arguments(false, "/", ["/bin/sh", "-c", SWEEP].map(str::to_owned));
                swept = self.cli.call(&arguments, deadline, &never, |_| Ok(()), capture).is_ok_and(|answer| answer.succeeded());
            }
            let left = self.cli.ask(&["top", &self.name, "-eo", "user,pid,stat"], deadline, &never);
            if swept && left.is_ok_and(|left| left.succeeded() && agent_is_gone(&String::from_utf8_lossy(&left.taken.bytes))) {
                return Ok(());
            }
            swept = false;
            if self.keeper.try_wait().is_ok_and(|ended| ended.is_some()) {
                break; // the box ended by itself
            }
            thread::sleep(LOOK_AGAIN);
        }
        self.cut()?;
        Err(BoxRefusal::new(BoxFault::Ended, BoxStage::Command, "a command could not be ended in time, so the box was ended with all that ran in it. The changes from before that command were kept"))
    }

    /// End the box now, and remove it after that. Its first process ends when its input closes, which asks nothing new of Docker.
    fn cut(&mut self) -> Result<(), BoxRefusal> {
        drop(self.keeper.stdin.take());
        let ended = wait(&mut self.keeper, Instant::now() + Duration::from_secs(BOX_STOP_SECONDS), &Stop::default());
        // Docker's program gives the first process's own status: a lost connection is no proof of an end.
        if !matches!(ended, Ok(Ended::Exited(status)) if status.success()) {
            return self.end();
        }
        self.removed = true;
        let (cli, name) = (self.cli.clone(), self.name.clone());
        thread::spawn(move || {
            if let Err(refusal) = remove(&cli, &name) {
                eprintln!("agent_box_not_removed: {refusal}");
            }
        });
        Ok(())
    }

    fn end(&mut self) -> Result<(), BoxRefusal> {
        if self.removed {
            return Ok(());
        }
        drop(self.keeper.stdin.take()); // the box begins to end by itself, also when Docker is slow to answer
        let removed = remove(&self.cli, &self.name);
        end(&mut self.keeper);
        self.removed = removed.is_ok();
        removed
    }
}

impl Drop for DockerBox {
    fn drop(&mut self) {
        if let Err(refusal) = self.end() {
            eprintln!("agent_box_not_removed: {refusal}");
        }
    }
}

impl AgentBox for DockerBox {
    fn name(&self) -> &str {
        &self.name
    }

    fn left_out(&self) -> &[LeftOut] {
        &self.left_out
    }

    fn run(&mut self, command: &BoxCommand, stop: &Stop) -> Result<BoxRun, BoxRefusal> {
        self.require_running(BoxFault::Ended, BoxStage::Command)?;
        let folder = command.cwd.as_ref().map_or_else(|| WORK.to_owned(), |cwd| format!("{WORK}/{}", cwd.as_str()));
        let arguments = self.arguments(false, &folder, command.argv.iter().cloned());
        let later = self.arguments(true, "/", ["/bin/sh", "-c", SWEEP_LATER].map(str::to_owned));
        let sweeper = self.cli.command(&later).stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null()).spawn().ok();
        let answer = self.cli.call(&arguments, Instant::now() + command.timeout, stop, |_| Ok(()), capture);
        self.sweep(sweeper, answer.as_ref().map_or(Duration::from_secs(BOX_START_SECONDS), |answer| time_to_end(&answer.ended)))?;
        let answer = answer?;
        let ending = match answer.ended {
            Ended::TimedOut => BoxEnding::TimedOut,
            Ended::Stopped => BoxEnding::Stopped,
            Ended::Exited(status) => {
                if !status.success() {
                    self.require_alive(BoxStage::Command)?;
                }
                BoxEnding::Exited { code: status.code().unwrap_or(-1) }
            }
        };
        Ok(BoxRun { ending, stdout: answer.taken, stderr: answer.stderr })
    }

    fn read(&mut self, path: &BoxPath, stop: &Stop) -> Result<Vec<u8>, BoxRefusal> {
        let most = READ_RANGE_FILE_BYTES_MAX as u64;
        let whole = move |input: &mut dyn Read| {
            let mut bytes = Vec::new();
            input.take(most + 1).read_to_end(&mut bytes).map(|_| bytes)
        };
        let answer = self.script(READ, &[&format!("{WORK}/{}", path.as_str())], stop, None, whole)?;
        if answer.taken.as_ref().is_ok_and(|bytes| bytes.len() as u64 > most) {
            return Err(BoxRefusal::new(BoxFault::FileRefused, BoxStage::Files, &format!("{} is longer than {most} bytes", path.as_str())));
        }
        if !answer.succeeded() {
            return Err(self.failed(&answer, path.as_str()));
        }
        answer.taken.map_err(|error| BoxRefusal::new(BoxFault::AnswerInvalid, BoxStage::Files, &error.to_string()))
    }

    fn write(&mut self, path: &BoxPath, bytes: &[u8], stop: &Stop) -> Result<(), BoxRefusal> {
        let mut feed = |out: &mut dyn Write| out.write_all(bytes);
        let target = format!("{WORK}/{}", path.as_str());
        let answer = self.script(WRITE, &[&target, &bytes.len().to_string()], stop, Some(&mut feed), capture)?;
        if answer.succeeded() { Ok(()) } else { Err(self.failed(&answer, path.as_str())) }
    }

    fn list(&mut self, folder: Option<&BoxPath>, stop: &Stop) -> Result<Vec<BoxFile>, BoxRefusal> {
        let mut files = self.unpack(folder, stop, |input| {
            let mut files = Vec::new();
            archive::read(input, BOX_WORK_BYTES_MAX, &mut |entry, _| {
                if let (archive::Kind::File { .. }, Ok(path)) = (&entry.kind, BoxPath::parse(&entry.path)) {
                    files.push(BoxFile { path, bytes: entry.bytes });
                }
                Ok(())
            })?;
            Ok(files)
        })?;
        files.sort_by(|one, other| one.path.cmp(&other.path));
        Ok(files)
    }

    fn search(&mut self, text: &str, folder: Option<&BoxPath>, stop: &Stop) -> Result<BoxMatches, BoxRefusal> {
        let mut found = self.unpack(folder, stop, |input| {
            let mut found = BoxMatches::default();
            let mut kept = 0;
            archive::read(input, BOX_WORK_BYTES_MAX, &mut |entry, content| {
                let (archive::Kind::File { .. }, Ok(path)) = (&entry.kind, BoxPath::parse(&entry.path)) else { return Ok(()) };
                if entry.bytes > READ_RANGE_FILE_BYTES_MAX as u64 {
                    return Ok(());
                }
                let mut bytes = Vec::new();
                content.read_to_end(&mut bytes)?;
                let Ok(whole) = String::from_utf8(bytes) else { return Ok(()) };
                for (at, line) in whole.lines().enumerate().filter(|(_, line)| line.contains(text)) {
                    kept += line.len() + path.as_str().len();
                    if kept > BOX_OUTPUT_BYTES_MAX {
                        found.cut = true;
                        break;
                    }
                    found.lines.push(BoxMatch { path: path.clone(), line: at as u64 + 1, text: line.to_owned() });
                }
                Ok(())
            })?;
            Ok(found)
        })?;
        found.lines.sort_by(|one, other| (&one.path, one.line).cmp(&(&other.path, other.line)));
        Ok(found)
    }

    fn patch(&mut self, stop: &Stop) -> Result<BoxPatch, BoxRefusal> {
        let (sent, left_out) = (std::mem::take(&mut self.sent), std::mem::take(&mut self.left_out));
        let patch = self.unpack(None, stop, |input| BoxPatch::read(input, &sent, &left_out));
        (self.sent, self.left_out) = (sent, left_out);
        patch
    }

    fn copied_back(&mut self, done: &[PatchEntry]) {
        for PatchEntry { path, change } in done {
            match change {
                Change::Added { bytes, executable } | Change::Changed { bytes, executable, .. } => {
                    let sha256 = format!("{:x}", Sha256::digest(bytes));
                    self.sent.files.insert(path.clone(), SentFile { sha256, executable: *executable });
                }
                Change::Deleted { .. } => drop(self.sent.files.remove(path)),
            }
        }
    }

    fn destroy(mut self: Box<Self>) -> Result<(), BoxRefusal> {
        self.end()
    }
}

impl Capture {
    /// The kept part as text, for a person or a model to read.
    pub(crate) fn text(&self) -> String {
        String::from_utf8_lossy(&self.bytes).into_owned()
    }
}
