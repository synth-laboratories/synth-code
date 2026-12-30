//! The tests that make real boxes are `ignored`: they need Docker, and a run without it must say
//! so. Run them with `-- --ignored agent_box`; without Docker or the image they fail and say why.
use std::{
    fs,
    io::{self, Read},
    net::TcpListener,
    os::unix::fs::{PermissionsExt, symlink},
    path::PathBuf,
    process::Stdio,
    thread,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, anyhow, ensure};
use engine_core::limits::BOX_STOP_SECONDS;
use serde_json::{Value, json};

use super::{
    AgentBox, BoxBackend, BoxCommand, BoxContents, BoxEnding, BoxFault, BoxImage, BoxPath, BoxRequest, BoxRun, Stop, archive,
    docker::{DockerBoxes, remove_leftovers},
    docker_cli::{Cli, capture},
    docker_settings::{OWNER_LABEL, RUN_LABEL, Settings, agent_is_gone},
    package::Package,
    patch::Change,
};
use crate::test_program::write_program;

/// `alpine:3.20`, which must be on this computer already: a box never pulls an image.
const ALPINE: &str = "sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc";

struct Place(PathBuf);

impl Drop for Place {
    fn drop(&mut self) {
        drop(fs::remove_dir_all(&self.0));
    }
}

impl Place {
    /// A state folder, a package folder, and a key that lies outside both.
    fn new(label: &str) -> Result<Self> {
        let root = std::env::temp_dir().join(format!("agent-box-{label}-{}", std::process::id()));
        drop(fs::remove_dir_all(&root));
        for folder in ["state", "package/notes", "outside"] {
            fs::create_dir_all(root.join(folder))?;
        }
        fs::write(root.join("outside/key"), "planted-key")?;
        fs::write(root.join("package/inside.txt"), "one\ntwo needle\n")?;
        Ok(Self(root.canonicalize()?))
    }

    fn request(&self) -> Result<BoxRequest> {
        Ok(BoxRequest { contents: BoxContents::Folder(self.0.join("package")), image: BoxImage::parse(ALPINE)? })
    }

    fn boxes(&self) -> Result<DockerBoxes> {
        DockerBoxes::find(&self.0.join("state")).context("NOT TESTED: this test needs Docker")
    }

    fn open(&self) -> Result<Box<dyn AgentBox>> {
        self.boxes()?.create(&self.request()?, &Stop::default()).with_context(|| format!("NOT TESTED if the image {ALPINE} is missing"))
    }
}

fn shell(text: &str, seconds: u64) -> BoxCommand {
    BoxCommand { argv: ["/bin/sh", "-c", text].map(str::to_owned).to_vec(), cwd: None, timeout: Duration::from_secs(seconds) }
}

fn done(open: &mut dyn AgentBox, text: &str) -> Result<BoxRun> {
    Ok(open.run(&shell(text, 30), &Stop::default())?)
}

fn docker(place: &Place, arguments: &[&str]) -> Result<String> {
    let cli = Cli::find(&place.0.join("state/agent-box"))?;
    let answer = cli.ask(arguments, Instant::now() + Duration::from_secs(60), &Stop::default())?;
    ensure!(answer.succeeded(), "docker {arguments:?}: {}", answer.stderr.text());
    Ok(answer.taken.text())
}

fn exists(place: &Place, name: &str) -> Result<bool> {
    Ok(!docker(place, &["ps", "--all", "--quiet", "--filter", &format!("name=^/{name}$")])?.is_empty())
}

#[test]
#[ignore = "needs Docker"]
fn an_agent_in_a_box_reaches_no_key_no_file_outside_no_network_and_no_docker() -> Result<()> {
    let place = Place::new("reach")?;
    let outside = place.0.join("outside/key");
    symlink("../outside/key", place.0.join("package/link"))?;
    symlink(&outside, place.0.join("package/notes/link"))?;
    fs::write(place.0.join("package/.env"), "KEY=planted-key")?;
    fs::create_dir_all(place.0.join("package/.git"))?;
    fs::write(place.0.join("package/.git/config"), "planted-key")?;
    let service = TcpListener::bind("0.0.0.0:0")?;
    service.set_nonblocking(true)?;
    let port = service.local_addr()?.port();
    let mut open = place.open()?;
    let left_out: Vec<&str> = open.left_out().iter().map(|left| left.path.as_str()).collect();
    assert_eq!(left_out, [".env", ".git", "link", "notes/link"]);

    // The tools that the attacks use are there, so a failure below is the box's doing.
    let ready = done(&mut *open, "cat inside.txt && command -v nc wget && nc -h 2>&1 | head -1")?;
    assert_eq!(ready.ending, BoxEnding::Exited { code: 0 }, "{}", ready.stderr.text());
    let zone = "internal"; // Docker's and OrbStack's names for the Mac
    for attack in [
        format!("cat {}", outside.display()),
        "cat link notes/link ../outside/key .env".to_owned(),
        format!("nc -z -w 3 127.0.0.1 {port}"),
        format!("nc -z -w 3 host.docker.{zone} {port}"),
        format!("nc -z -w 3 host.orb.{zone} {port}"),
        format!("nc -z -w 3 0.250.250.254 {port}"),
        format!("nc -z -w 3 172.17.0.1 {port}"),
        "nc -z -w 3 1.1.1.1 443".to_owned(),
        "wget -T 3 -O - http://example.com".to_owned(),
        "ls /var/run/docker.sock".to_owned(),
        "ls /Users /mnt/mac /host_mnt".to_owned(),
        "touch /etc/mine".to_owned(),
        "kill -KILL 1".to_owned(),
    ] {
        let run = done(&mut *open, &attack)?;
        assert!(matches!(run.ending, BoxEnding::Exited { code } if code != 0), "{attack}: {:?} {}", run.ending, run.stdout.text());
        assert!(!run.stdout.text().contains("planted-key"), "{attack}");
    }
    assert_eq!(service.accept().err().map(|error| error.kind()), Some(io::ErrorKind::WouldBlock));

    let facts = done(&mut *open, r#"id -u; ls /sys/class/net; env | cut -d= -f1 | sort | tr '\n' ' '; awk '/^Cap|^NoNew/{print $2}' /proc/self/status; find / -name '*.sock' 2>/dev/null; grep -rl planted-key /work /tmp /etc /proc/self/environ 2>/dev/null"#)?;
    let none = "0000000000000000\n".repeat(5);
    assert_eq!(facts.stdout.text(), format!("65534\nlo\nHOME HOSTNAME PATH PWD SHLVL TMPDIR {none}1\n"));
    Ok(open.destroy()?)
}

#[test]
#[ignore = "needs Docker"]
fn a_box_that_is_not_what_was_asked_is_removed_and_never_started() -> Result<()> {
    let place = Place::new("differs")?;
    let (boxes, request, stop) = (place.boxes()?, place.request()?, Stop::default());
    let outside = format!("{}:/mac", place.0.join("outside").display());
    for (option, value) in [
        ("--network", "bridge"),
        ("--volume", outside.as_str()),
        ("--volume", "/var/run/docker.sock:/var/run/docker.sock"),
        ("--user", "0:0"),
        ("--cap-add", "NET_ADMIN"),
        ("--env", "KEY=planted-key"),
        ("--security-opt", "seccomp=unconfined"),
        ("--pid", "host"),
    ] {
        let mut name = String::new();
        let made = boxes.with_settings(&request, &stop, |settings| {
            name = settings.name.to_owned();
            let mut arguments = settings.arguments();
            let same = arguments.iter().position(|part| part == option && matches!(option, "--network" | "--user"));
            match same {
                Some(at) => arguments[at + 1] = value.to_owned(),
                None => drop(arguments.splice(1..1, [option.to_owned(), value.to_owned()])),
            }
            boxes.create_with(settings, &arguments, Package::list(&place.0.join("package"))?, &stop)
        });
        let refusal = made.err().with_context(|| format!("{option} {value} was used"))?;
        assert_eq!(refusal.fault, BoxFault::SettingsDiffer, "{option} {value}: {refusal}");
        assert!(!refusal.cause.contains("planted-key"), "{refusal}");
        assert!(!exists(&place, &name)?, "{option} {value} left {name}");
    }
    Ok(())
}

#[test]
#[ignore = "needs Docker"]
fn a_box_that_ended_or_never_started_runs_nothing_on_the_mac() -> Result<()> {
    let place = Place::new("ended")?;
    let marker = place.0.join("outside/ran");
    let touch = format!("touch {}", marker.display());
    let mut missing = place.request()?;
    missing.image = BoxImage::parse(&format!("sha256:{}", "0".repeat(64)))?;
    let refusal = place.boxes()?.create(&missing, &Stop::default()).err().context("a missing image was used")?;
    assert_eq!(refusal.fault, BoxFault::ImageMissing, "{refusal}");

    let mut open = place.open()?;
    let name = open.name().to_owned();
    docker(&place, &["kill", &name])?;
    let inside = BoxPath::parse("inside.txt")?;
    let stop = Stop::default();
    for refused in [
        open.run(&shell(&touch, 30), &stop).err(),
        open.read(&inside, &stop).err(),
        open.write(&inside, b"x", &stop).err(),
        open.patch(&stop).err(),
    ] {
        let refused = refused.context("a box that ended answered")?;
        assert_eq!(refused.fault, BoxFault::Ended, "{refused}");
    }
    assert!(!marker.exists());
    assert_eq!(fs::read_to_string(place.0.join("package/inside.txt"))?, "one\ntwo needle\n");
    Ok(())
}

#[test]
fn without_a_working_docker_there_is_no_box_and_nothing_runs() -> Result<()> {
    let place = Place::new("absent")?;
    let (settings, programs) = (place.0.join("state/agent-box"), place.0.join("outside"));
    let absent = Cli::find_in(&settings, &[programs.clone()]).err().context("no Docker was found")?;
    assert_eq!(absent.fault, BoxFault::DockerMissing);
    for (answer, fault) in [("echo no >&2; exit 1", "no"), ("echo tcp://10.0.0.1:2375", "not a socket on this Mac"), ("echo unix:///nowhere.sock", "not running")] {
        write_program(&programs.join("docker"), &format!("#!/bin/sh\n{answer}\n"))?;
        let refusal = Cli::find_in(&settings, &[programs.clone()]).err().context(answer)?;
        assert_eq!(refusal.fault, BoxFault::DockerUnreachable);
        assert!(refusal.cause.contains(fault), "{refusal}");
    }
    // A state folder that never made a box asks Docker nothing.
    assert_eq!(remove_leftovers(&place.0.join("outside"))?, Vec::<String>::new());
    assert_eq!(BoxImage::parse("alpine:3.20").err().map(|refusal| refusal.fault), Some(BoxFault::ImageNotPinned));
    Ok(())
}

#[test]
#[ignore = "needs Docker"]
fn files_go_in_and_only_a_checked_patch_comes_out() -> Result<()> {
    let place = Place::new("files")?;
    let package = place.0.join("package");
    let long = format!("{}/{}/file with spaces.txt", "a".repeat(90), "b".repeat(90));
    fs::create_dir_all(package.join(&long).parent().context("parent")?)?;
    fs::write(package.join(&long), "needle in a long path")?;
    fs::write(package.join("run.sh"), "#!/bin/sh\necho ran\n")?;
    fs::set_permissions(package.join("run.sh"), fs::Permissions::from_mode(0o755))?;
    fs::write(package.join("old.txt"), "old")?;
    fs::write(package.join(".env"), "KEY=x")?;
    symlink("inside.txt", package.join("alias"))?;
    let stop = Stop::default();
    let mut open = place.open()?;

    assert_eq!(done(&mut *open, "./run.sh")?.stdout.text(), "ran\n");
    assert_eq!(open.read(&BoxPath::parse("alias")?, &stop)?, b"one\ntwo needle\n");
    assert_eq!(open.read(&BoxPath::parse("none")?, &stop).err().map(|refusal| refusal.fault), Some(BoxFault::FileNotFound));
    assert_eq!(open.read(&BoxPath::parse("notes")?, &stop).err().map(|refusal| refusal.fault), Some(BoxFault::FileRefused));
    for path in ["../outside/key", "/etc/passwd", "notes/../../x", ""] {
        assert!(BoxPath::parse(path).is_err(), "{path}");
    }
    let much = done(&mut *open, "head -c 3000000 /dev/zero")?;
    assert_eq!((much.stdout.total, much.stdout.bytes.len() < 3_000_000), (3_000_000, true));
    let found = open.search("needle", None, &stop)?;
    let found: Vec<_> = found.lines.iter().map(|line| (line.path.as_str(), line.line)).collect();
    assert_eq!(found, [(long.as_str(), 1), ("inside.txt", 2)]);
    assert!(open.patch(&stop)?.changes.is_empty());

    open.write(&BoxPath::parse("new/deep/file.txt")?, b"new", &stop)?;
    open.write(&BoxPath::parse("run.sh")?, b"#!/bin/sh\necho again\n", &stop)?;
    assert_eq!(done(&mut *open, "./run.sh && rm old.txt && mkdir -p .git/hooks && echo bad > .git/hooks/pre-commit && echo bad > .env && ln -s /etc/passwd out && mkfifo pipe")?.ending, BoxEnding::Exited { code: 0 });
    let listed: Vec<_> = open.list(Some(&BoxPath::parse("new")?), &stop)?.into_iter().map(|file| file.path.as_str().to_owned()).collect();
    assert_eq!(listed, ["new/deep/file.txt"]);
    let patch = open.patch(&stop)?;
    let changes: Vec<_> = patch.changes.iter().map(|entry| match &entry.change {
        Change::Added { bytes, executable } => (entry.path.as_str(), "added", String::from_utf8_lossy(bytes).into_owned(), *executable),
        Change::Changed { bytes, executable, .. } => (entry.path.as_str(), "changed", String::from_utf8_lossy(bytes).into_owned(), *executable),
        Change::Deleted { .. } => (entry.path.as_str(), "deleted", String::new(), false),
    }).collect();
    assert_eq!(changes, [
        ("new/deep/file.txt", "added", "new".to_owned(), false),
        ("old.txt", "deleted", String::new(), false),
        ("run.sh", "changed", "#!/bin/sh\necho again\n".to_owned(), true),
    ]);
    let refused: Vec<_> = patch.refused.iter().map(|left| left.path.as_str()).collect();
    assert_eq!(refused, [".env", ".git/hooks/pre-commit", "out", "pipe"]);
    assert_eq!(fs::read_to_string(package.join("old.txt"))?, "old", "the folder on the Mac changed");
    Ok(open.destroy()?)
}

#[test]
#[ignore = "needs Docker"]
fn a_stop_or_a_time_limit_ends_everything_in_the_box() -> Result<()> {
    let place = Place::new("stop")?;
    let mut open = place.open()?;
    let name = open.name().to_owned();
    let spread = "setsid sleep 300 & (trap '' TERM HUP INT; sleep 300) & sleep 300 & echo started; wait";
    let left = |open: &mut dyn AgentBox| -> Result<String> { Ok(done(open, "ps -o args | grep '[s]leep' | cat")?.stdout.text()) };

    let run = open.run(&shell(spread, 2), &Stop::default())?;
    assert_eq!((run.ending, run.stdout.text().as_str()), (BoxEnding::TimedOut, "started\n"));
    assert_eq!(left(&mut *open)?, "");

    // The second one also halts what waits in the box to end it.
    for (at, command) in [spread.to_owned(), format!("sleep 0.5; kill -STOP -1; {spread}")].iter().enumerate() {
        let stop = Stop::default();
        let other = stop.clone();
        let stopper = thread::spawn(move || {
            thread::sleep(Duration::from_secs(1));
            other.stop();
            Instant::now()
        });
        let ending = open.run(&shell(command, 300), &stop)?.ending;
        let asked = stopper.join().map_err(|_| anyhow!("stopper"))?;
        eprintln!("stop {at}: nothing ran any more after {:?}", asked.elapsed());
        assert_eq!(ending, BoxEnding::Stopped);
        ensure!(asked.elapsed() < Duration::from_secs(BOX_STOP_SECONDS), "the stop took {:?}", asked.elapsed());
        assert_eq!(left(&mut *open)?, "");
    }

    // What a command leaves behind it ends with the command.
    assert_eq!(done(&mut *open, "setsid sleep 300 >/dev/null 2>&1 & echo ok")?.stdout.text(), "ok\n");
    assert_eq!(left(&mut *open)?, "");
    drop(open);
    assert!(!exists(&place, &name)?);
    Ok(())
}

#[test]
#[ignore = "needs Docker"]
fn a_box_ends_with_its_runtime_and_only_our_leftovers_are_removed() -> Result<()> {
    let place = Place::new("left")?;
    let state = place.0.join("state");
    let boxes = place.boxes()?;
    let request = place.request()?;
    let stop = Stop::default();
    let cli = Cli::find(&state.join("agent-box"))?;
    // As a runtime that is killed: its side of the input closes, and nothing is cleaned up.
    let name = boxes.with_settings(&request, &stop, |settings: &Settings<'_>| {
        let made = cli.call(&settings.arguments(), Instant::now() + Duration::from_secs(60), &stop, |_| Ok(()), capture)?;
        assert!(made.succeeded(), "{}", made.stderr.text());
        Ok(settings.name.to_owned())
    })?;
    let mut keeper = cli.command(&["start", "--attach", "--interactive", &name].map(str::to_owned)).stdin(Stdio::piped()).spawn()?;
    let deadline = Instant::now() + Duration::from_secs(20);
    while docker(&place, &["inspect", "--format", "{{.State.Running}}", &name])?.trim() != "true" {
        ensure!(Instant::now() < deadline, "the box did not start");
        thread::sleep(Duration::from_millis(50));
    }
    keeper.kill()?;
    keeper.wait()?;
    while exists(&place, &name)? {
        ensure!(Instant::now() < deadline, "the box outlived its runtime");
        thread::sleep(Duration::from_millis(50));
    }

    // Three that stay: from an earlier run of ours, from this run, and another program's.
    let mut open = place.open()?;
    let labels: Value = serde_json::from_str(&docker(&place, &["inspect", "--format", "{{json .Config.Labels}}", open.name()])?)?;
    let owner = labels[OWNER_LABEL].as_str().context("owner")?;
    let (ours, foreign) = (format!("{}-earlier", open.name()), format!("{}-foreign", open.name()));
    for (name, owner) in [(&ours, owner), (&foreign, "another")] {
        docker(&place, &["create", "--name", name, "--label", &format!("{OWNER_LABEL}={owner}"), "--label", &format!("{RUN_LABEL}=earlier"), ALPINE])?;
    }
    let removed = remove_leftovers(&state);
    let foreign_stays = exists(&place, &foreign);
    docker(&place, &["rm", "--force", &foreign])?;
    assert_eq!(removed?, [ours]);
    assert!(foreign_stays?);
    assert_eq!(done(&mut *open, "echo here")?.stdout.text(), "here\n");
    Ok(open.destroy()?)
}

#[test]
fn each_setting_that_docker_reports_otherwise_refuses_the_box() -> Result<()> {
    let image = BoxImage::parse(ALPINE)?;
    let variables = ["PATH=/bin".to_owned(), "HOME=/root".to_owned()];
    let settings = Settings { name: "n", owner: "o", run: "r", image: &image, image_environment: &variables, cpus: 2 };
    let mut right = json!({"NetworkSettings": {"Networks": {"none": {}}}, "Config": {}, "HostConfig": {}});
    for (at, value) in settings.asked() {
        put(&mut right, at, value)?;
    }
    put(&mut right, "/Config/Env", json!(["HOME=/tmp", "TMPDIR=/tmp", "PATH=/bin"]))?;
    settings.check(&right)?;
    let mut others: Vec<(&str, Value)> = settings.asked().into_iter().map(|(at, _)| (at, json!("other"))).collect();
    others.push(("/Config/Env", json!(["HOME=/tmp", "TMPDIR=/tmp", "PATH=/bin", "HTTPS_PROXY=http://u:key@h"])));
    others.push(("/NetworkSettings/Networks", json!({"none": {}, "bridge": {}})));
    for (at, value) in others {
        let mut wrong = right.clone();
        put(&mut wrong, at, value)?;
        let refusal = settings.check(&wrong).err().with_context(|| at.to_owned())?;
        assert_eq!((refusal.fault, refusal.cause.contains("key")), (BoxFault::SettingsDiffer, false), "{at}");
    }
    assert!(settings.check(&json!({})).is_err());
    Ok(())
}

fn put(report: &mut Value, at: &str, value: Value) -> Result<()> {
    let (above, name) = at.rsplit_once('/').context("a pointer")?;
    report.pointer_mut(above).and_then(Value::as_object_mut).context("a map")?.insert(name.to_owned(), value);
    Ok(())
}

#[test]
fn an_archive_that_is_damaged_endless_or_unusual_is_refused() -> Result<()> {
    let mut good = Vec::new();
    archive::file(&mut good, "a.txt", false, 3, &mut &b"abc"[..])?;
    let entries = |bytes: &mut dyn Read, budget| {
        let mut paths = Vec::new();
        archive::read(bytes, budget, &mut |entry, _| {
            paths.push(entry.path);
            Ok(())
        })
        .map(|()| paths)
    };
    assert!(entries(&mut good.as_slice(), 1 << 20).is_err(), "no end");
    let mut whole = good.clone();
    archive::end(&mut whole)?;
    assert_eq!(entries(&mut whole.as_slice(), 1 << 20)?, ["a.txt"]);
    assert!(entries(&mut whole.as_slice(), 600).is_err(), "over the budget");
    whole[0] = b'b';
    assert!(entries(&mut whole.as_slice(), 1 << 20).is_err(), "a changed header");
    assert!(archive::file(&mut Vec::new(), "a.txt", false, 4, &mut &b"abc"[..]).is_err(), "a shorter file");
    Ok(())
}

#[test]
fn only_a_list_without_the_agent_shows_that_nothing_of_it_runs() {
    let ours = "USER PID STAT\n65533 1 Ss\n65533 7 S\n";
    assert!(agent_is_gone(ours) && agent_is_gone(&format!("{ours}65534 9 Z\n")));
    for left in ["", "USER PID STAT\n", &format!("{ours}65534 9 T\n"), &format!("{ours}nobody 9 S\n"), &format!("{ours}9\n")] {
        assert!(!agent_is_gone(left), "{left}");
    }
}
