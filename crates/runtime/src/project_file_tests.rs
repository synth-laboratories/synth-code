//! A project file is the project's own, or it is not read.
use std::os::unix::fs::symlink;
use std::process::Command;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, ensure};

use super::*;

const LIMIT: usize = 64;

/// `outside/` beside `repo/` (a repository) with `repo/pkg/`.
struct Fixture(PathBuf);

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

impl Fixture {
    fn new(label: &str) -> Result<Self> {
        let root = std::env::temp_dir().join(format!(
            "project-file-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        for folder in ["outside", "repo/.git", "repo/pkg", "repo/docs"] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        Ok(Self(root))
    }

    fn write(&self, name: &str, text: &str) -> Result<PathBuf> {
        let path = self.0.join(name);
        std::fs::write(&path, text)?;
        Ok(path)
    }

    fn pkg(&self) -> PathBuf {
        self.0.join("repo/pkg")
    }

    fn read(&self, name: &str) -> Result<Option<String>, ProjectFileRefusal> {
        read_text(&self.pkg(), Path::new(name), LIMIT)
    }
}

#[test]
fn an_ordinary_file_is_read_and_an_absent_one_is_named_absent() -> Result<()> {
    let fixture = Fixture::new("plain")?;
    fixture.write("repo/pkg/AGENTS.md", "rules")?;
    ensure!(fixture.read("AGENTS.md") == Ok(Some("rules".into())));
    ensure!(fixture.read("core.md") == Ok(None));
    ensure!(fixture.read("../docs") == Ok(None), "a folder is no file");
    ensure!(fixture.read("..") == Ok(None), "the project itself is no file");
    Ok(())
}

#[test]
fn a_link_to_another_file_of_the_repository_is_followed() -> Result<()> {
    let fixture = Fixture::new("inside")?;
    fixture.write("repo/docs/agents.md", "shared rules")?;
    symlink("../docs/agents.md", fixture.pkg().join("AGENTS.md"))?;
    ensure!(fixture.read("AGENTS.md") == Ok(Some("shared rules".into())));
    Ok(())
}

#[test]
fn a_credential_file_is_refused_by_its_name_and_through_a_link() -> Result<()> {
    let fixture = Fixture::new("credential")?;
    // Inside the repository, so only the credential check can refuse it.
    fixture.write("repo/docs/.netrc", "made up")?;
    symlink("../docs/.netrc", fixture.pkg().join("AGENTS.md"))?;
    fixture.write("repo/pkg/.env", "MADE=up")?;
    ensure!(fixture.read("AGENTS.md") == Err(ProjectFileRefusal::Credential));
    ensure!(fixture.read(".env") == Err(ProjectFileRefusal::Credential));
    Ok(())
}

#[test]
fn a_link_out_of_the_repository_is_refused_for_a_file_and_for_a_folder() -> Result<()> {
    let fixture = Fixture::new("outside")?;
    fixture.write("outside/notes.md", "someone else's")?;
    symlink(fixture.0.join("outside/notes.md"), fixture.pkg().join("AGENTS.md"))?;
    symlink(fixture.0.join("outside"), fixture.pkg().join("agents"))?;
    ensure!(fixture.read("AGENTS.md") == Err(ProjectFileRefusal::OutsideProject));
    ensure!(fixture.read("agents/notes.md") == Err(ProjectFileRefusal::OutsideProject));
    Ok(())
}

#[test]
fn a_folder_without_a_repository_is_its_own_boundary() -> Result<()> {
    let fixture = Fixture::new("no-repo")?;
    let folder = fixture.0.join("outside");
    fixture.write("notes.md", "beside the folder")?;
    symlink("../notes.md", folder.join("AGENTS.md"))?;
    ensure!(read_text(&folder, Path::new("AGENTS.md"), LIMIT) == Err(ProjectFileRefusal::OutsideProject));
    Ok(())
}

#[test]
fn the_version_control_folder_is_not_project_text() -> Result<()> {
    let fixture = Fixture::new("git")?;
    fixture.write("repo/.git/config", "[remote]")?;
    symlink("../.git/config", fixture.pkg().join("AGENTS.md"))?;
    ensure!(fixture.read("AGENTS.md") == Err(ProjectFileRefusal::OutsideProject));
    Ok(())
}

/// A home folder kept in git does not make every folder below it one project.
#[test]
fn a_repository_at_home_does_not_widen_a_folder_below_it() -> Result<()> {
    let fixture = Fixture::new("home")?;
    let home = fixture.0.join("repo");
    fixture.write("repo/docs/notes.md", "private")?;
    symlink("../docs/notes.md", fixture.pkg().join("AGENTS.md"))?;
    crate::turn_context::agents_md::TEST_HOME.with(|root| *root.borrow_mut() = Some(home));
    let read = fixture.read("AGENTS.md");
    crate::turn_context::agents_md::TEST_HOME.with(|root| *root.borrow_mut() = None);
    ensure!(read == Err(ProjectFileRefusal::OutsideProject));
    Ok(())
}

#[test]
fn a_file_or_folder_swapped_after_the_check_is_not_read() -> Result<()> {
    let fixture = Fixture::new("swap")?;
    let secret = fixture.write("outside/notes.md", "someone else's")?;
    let file = fixture.write("repo/pkg/AGENTS.md", "rules")?;
    let nested = fixture.write("repo/docs/core.md", "role")?;
    let first = locate(&fixture.pkg(), Path::new("AGENTS.md")).ok().flatten().context("located")?;
    let second = locate(&fixture.pkg(), Path::new("../docs/core.md")).ok().flatten().context("located")?;
    std::fs::remove_file(&file)?;
    symlink(&secret, &file)?;
    std::fs::rename(nested.parent().context("docs")?, fixture.0.join("repo/moved"))?;
    std::fs::write(fixture.0.join("outside/core.md"), "someone else's")?;
    symlink(fixture.0.join("outside"), fixture.0.join("repo/docs"))?;
    ensure!(first.open().err() == Some(ProjectFileRefusal::Changed));
    ensure!(second.open().err() == Some(ProjectFileRefusal::Changed));
    Ok(())
}

#[test]
fn a_huge_file_is_bounded() -> Result<()> {
    let fixture = Fixture::new("huge")?;
    let path = fixture.pkg().join("AGENTS.md");
    // Sparse: 64 GiB to a reader that does not stop, nothing on disk.
    std::fs::File::create(&path)?.set_len(64 << 30)?;
    ensure!(fixture.read("AGENTS.md") == Err(ProjectFileRefusal::TooLarge));
    let head = read_head(&fixture.pkg(), Path::new("AGENTS.md"), LIMIT).ok().flatten().context("head")?;
    ensure!(head.len() == LIMIT + 1, "{}", head.len());
    Ok(())
}

/// The reader runs on its own thread: one that waits for a writer fails the test, not the suite.
#[test]
fn a_named_pipe_is_refused_without_waiting() -> Result<()> {
    let fixture = Fixture::new("pipe")?;
    let made = Command::new("mkfifo").arg(fixture.pkg().join("AGENTS.md")).status()?;
    ensure!(made.success(), "mkfifo");
    let folder = fixture.pkg();
    let (sender, answer) = std::sync::mpsc::channel();
    let started = Instant::now();
    std::thread::spawn(move || sender.send(read_text(&folder, Path::new("AGENTS.md"), LIMIT)));
    let read = answer.recv_timeout(Duration::from_secs(5)).context("the reader waited for a writer")?;
    ensure!(read == Err(ProjectFileRefusal::NotRegular), "{read:?} after {:?}", started.elapsed());
    Ok(())
}

#[test]
fn text_that_is_not_utf8_is_named() -> Result<()> {
    let fixture = Fixture::new("utf8")?;
    std::fs::write(fixture.pkg().join("AGENTS.md"), [0x66, 0xff])?;
    ensure!(fixture.read("AGENTS.md") == Err(ProjectFileRefusal::NotUtf8));
    Ok(())
}
