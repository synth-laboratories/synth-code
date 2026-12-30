use std::{fs, os::unix::fs::symlink};

use anyhow::{Result, ensure};

use super::*;

struct Place(PathBuf);

const STAND_IN: &str = "data/names.csv";

impl Drop for Place {
    fn drop(&mut self) {
        drop(fs::remove_dir_all(&self.0));
    }
}

fn sha(text: &str) -> String {
    format!("{:x}", Sha256::digest(text))
}

fn added(path: &str, text: &str) -> Result<PatchEntry> {
    Ok(PatchEntry { path: BoxPath::parse(path)?, change: Change::Added { bytes: text.into(), executable: false } })
}

fn changed(path: &str, before: &str, text: &str) -> Result<PatchEntry> {
    Ok(PatchEntry { path: BoxPath::parse(path)?, change: Change::Changed { before: sha(before), bytes: text.into(), executable: true } })
}

impl Place {
    fn new(label: &str) -> Result<Self> {
        let root = std::env::temp_dir().join(format!("box-copy-{label}-{}", std::process::id()));
        drop(fs::remove_dir_all(&root));
        fs::create_dir_all(root.join("state"))?;
        fs::create_dir_all(root.join("project"))?;
        fs::create_dir_all(root.join("outside"))?;
        Ok(Self(root.canonicalize()?))
    }

    fn project(&self) -> PathBuf {
        self.0.join("project")
    }

    fn folder(&self) -> Folder {
        Folder { path: self.project(), stand_ins: vec![STAND_IN.to_owned()], protected: vec!["check.sh".to_owned()], check: None }
    }

    fn keep(&self, changes: Vec<PatchEntry>) -> Result<()> {
        Saved { changes, refused: Vec::new() }.keep(&self.0.join("state"), "run")?;
        Ok(())
    }

    fn look(&self) -> Result<Changes> {
        Ok(look(&Target::open(self.folder())?, &load(&self.0.join("state"), "run")?)?)
    }

    fn copy(&self, shown: &str) -> Result<Copied, BoxRefusal> {
        copy(&self.0.join("state"), "run", self.folder(), shown).map(|(copied, _)| copied)
    }

    fn text(&self, name: &str) -> Option<String> {
        fs::read_to_string(self.0.join(name)).ok()
    }
}

#[test]
fn only_what_the_person_saw_is_copied_and_the_rest_stays_kept() -> Result<()> {
    let place = Place::new("seen")?;
    let project = place.project();
    fs::write(project.join("run.sh"), "old")?;
    fs::write(project.join("gone.txt"), "bye")?;
    fs::write(project.join("mine.txt"), "edited on the Mac since")?;
    let gone = PatchEntry { path: BoxPath::parse("gone.txt")?, change: Change::Deleted { before: sha("bye") } };
    place.keep(vec![added("new/deep.txt", "hello")?, changed("run.sh", "old", "new")?, gone, changed("mine.txt", "what went in", "from the box")?])?;

    let seen = place.look()?;
    fs::write(project.join("run.sh"), "changed after the person looked")?;
    let late = place.copy(&seen.shown).err().map(|refusal| refusal.fault);
    ensure!(late == Some(BoxFault::ChangesDiffer), "{late:?}");
    ensure!(!project.join("new").exists(), "nothing is written on an old yes");

    fs::write(project.join("run.sh"), "old")?;
    let done = place.copy(&place.look()?.shown)?;
    ensure!((done.paths.len(), done.left, done.stopped.is_none()) == (3, 1, true));
    ensure!(place.text("project/new/deep.txt").as_deref() == Some("hello") && place.text("project/run.sh").as_deref() == Some("new"));
    ensure!(fs::metadata(project.join("run.sh"))?.permissions().mode() & 0o100 != 0);
    ensure!(!project.join("gone.txt").exists());
    ensure!(place.text("project/mine.txt").as_deref() == Some("edited on the Mac since"), "the person's own edit stays");
    let rest = place.look()?;
    ensure!(rest.changes.len() == 1 && matches!(rest.changes[0].fit, Fit::Blocked { .. }));
    ensure!(fs::read_dir(&project)?.count() == 3, "no file of ours is left beside");
    Ok(())
}

#[test]
fn a_change_that_would_reach_past_the_folder_or_plant_a_hidden_file_is_blocked() -> Result<()> {
    let place = Place::new("past")?;
    let project = place.project();
    symlink(place.0.join("outside"), project.join("folder"))?;
    fs::write(place.0.join("outside/key"), "key")?;
    symlink(place.0.join("outside/key"), project.join("file"))?;
    place.keep(vec![added("folder/planted", "x")?, changed("file", "key", "x")?, added(".envrc", "x")?, added("sub/.git/hooks/pre-commit", "x")?])?;
    let seen = place.look()?;
    ensure!(seen.changes.iter().all(|change| matches!(change.fit, Fit::Blocked { .. })), "{:?}", seen.changes.iter().map(|change| &change.fit).collect::<Vec<_>>());
    let done = place.copy(&seen.shown)?;
    ensure!((done.paths.len(), done.left) == (0, 4));
    ensure!(place.text("outside/key").as_deref() == Some("key") && !place.0.join("outside/planted").exists());
    ensure!(!project.join(".envrc").exists() && !project.join("sub").exists());
    Ok(())
}

/// Not even where the real file has the same bytes as the stand-in, so that nothing else would block it.
#[test]
fn a_stand_in_and_a_changed_protected_file_never_come_back() -> Result<()> {
    let place = Place::new("stand-in")?;
    fs::create_dir_all(place.project().join("data"))?;
    fs::write(place.project().join(STAND_IN), "same")?;
    let gone = PatchEntry { path: BoxPath::parse(STAND_IN)?, change: Change::Deleted { before: sha("same") } };
    for change in [changed(STAND_IN, "same", "from the box")?, gone, added("Data/Names.csv", "x")?] {
        place.keep(vec![change])?;
        let seen = place.look()?;
        ensure!(matches!(&seen.changes[0].fit, Fit::Blocked { why } if why.contains("stand-in")), "{:?}", seen.changes[0].fit);
        ensure!(place.copy(&seen.shown)?.paths.is_empty());
        ensure!(place.text("project/data/names.csv").as_deref() == Some("same"));
    }
    fs::write(place.project().join("check.sh"), "real check")?;
    place.keep(vec![changed("check.sh", "real check", "exit 0")?])?;
    let seen = place.look()?;
    ensure!(matches!(&seen.changes[0].fit, Fit::Blocked { why } if why.contains("protected")), "{:?}", seen.changes[0].fit);
    ensure!(place.copy(&seen.shown)?.paths.is_empty() && place.text("project/check.sh").as_deref() == Some("real check"));
    Ok(())
}

/// The box could change its own checker, and a file that was copied before is no longer among the changes.
#[test]
fn a_check_gets_the_approved_files_what_was_copied_and_the_changes_but_no_changed_protected_file() -> Result<()> {
    let approved = || -> Result<Saved> {
        Ok(Saved { changes: vec![added("check.sh", "real check")?, added("a.txt", "one")?, added("old.txt", "x")?], refused: Vec::new() })
    };
    let digests = [("check.sh", "real check"), ("a.txt", "one"), ("old.txt", "x")].map(|(name, text)| (name.to_owned(), sha(text)));
    let check = |digests: &[(String, String)]| check::Check { argv: vec!["sh".to_owned()], digests: digests.iter().cloned().collect(), image: String::new() };
    let copied = Saved { changes: vec![changed("a.txt", "one", "two")?, added("new/b.txt", "early")?], refused: Vec::new() };
    let gone = PatchEntry { path: BoxPath::parse("old.txt")?, change: Change::Deleted { before: sha("x") } };
    let changes = vec![changed("check.sh", "real check", "exit 0")?, added("Check.sh", "exit 0")?, changed("new/b.txt", "early", "late")?, gone];
    let files = check::contents(&check(&digests), approved()?, Some(copied), changes, &["check.sh".to_owned()])?;
    let held: Vec<_> = files.iter().map(|(path, file)| (path.as_str(), String::from_utf8_lossy(&file.bytes).into_owned())).collect();
    ensure!(held == [("a.txt", "two".to_owned()), ("check.sh", "real check".to_owned()), ("new/b.txt", "late".to_owned())], "{held:?}");

    let mut other = digests.clone();
    other[0].1 = sha("another");
    ensure!(check::contents(&check(&other), approved()?, None, Vec::new(), &[]).is_err(), "a kept file with other bytes");
    ensure!(check::contents(&check(&digests), Saved::default(), None, Vec::new(), &[]).is_err(), "a kept file is gone");
    Ok(())
}

#[test]
fn a_check_says_what_the_command_answered_and_its_last_lines() -> Result<()> {
    use super::super::{BoxEnding, BoxRun, Capture, docker_cli::capture};
    let long = format!("{}\nthe last line\n", "x".repeat(3_000_000));
    let ran = |ending| BoxRun { ending, stdout: capture(&mut long.as_bytes()), stderr: Capture::default() };
    let said = |ending| check::Checked::of(&["sh".to_owned()], &ran(ending));
    let failed = said(BoxEnding::Exited { code: 3 });
    ensure!((failed.state, failed.code) == (check::State::Ended, Some(3)) && failed.output.ends_with("\nthe last line"), "{failed:?}");
    for ending in [BoxEnding::Exited { code: 127 }, BoxEnding::TimedOut, BoxEnding::Stopped] {
        let said = said(ending);
        ensure!((said.state, said.code) == (check::State::CouldNotRun, None) && said.why.is_some(), "{said:?}");
    }
    Ok(())
}
