//! A state folder a repository could write to is refused, whichever way it overlaps.
use super::*;
use anyhow::{Context, Result, ensure};

struct Folder(PathBuf);

impl Folder {
    fn new(label: &str) -> Result<Self> {
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("runtime-roots-{label}-{}-{nanos}", std::process::id()));
        fs::create_dir_all(&path)?;
        Ok(Self(path))
    }

    fn private(&self, name: &str) -> Result<PathBuf> {
        let path = self.0.join(name);
        fs::create_dir_all(&path)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700))?;
        Ok(path)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn refused(state: &Path, workspace: &Path) -> Result<String> {
    Ok(RuntimeRoots::resolve(state, workspace).err().context("the folders were accepted")?.to_string())
}

#[test]
fn a_state_folder_inside_the_workspace_is_refused_also_through_a_link() -> Result<()> {
    let folder = Folder::new("inside")?;
    let workspace = folder.private("workspace")?;
    let inside = folder.private("workspace/state")?;
    let link = folder.0.join("link");
    std::os::unix::fs::symlink(&inside, &link)?;
    for state in [&inside, &link, &workspace] {
        assert_eq!(refused(state, &workspace)?, "overlapping_roots", "{}", state.display());
    }
    Ok(())
}

#[test]
fn a_workspace_inside_the_state_folder_is_refused() -> Result<()> {
    let folder = Folder::new("around")?;
    let state = folder.private("state")?;
    let workspace = folder.private("state/workspace")?;
    assert_eq!(refused(&state, &workspace)?, "overlapping_roots");
    Ok(())
}

#[test]
fn a_state_folder_others_can_write_is_refused() -> Result<()> {
    let folder = Folder::new("shared")?;
    let (state, workspace) = (folder.private("state")?, folder.private("workspace")?);
    fs::set_permissions(&state, fs::Permissions::from_mode(0o770))?;
    assert_eq!(refused(&state, &workspace)?, "state_directory_must_be_private");
    Ok(())
}

#[test]
fn separate_folders_resolve_and_a_shared_name_prefix_is_no_overlap() -> Result<()> {
    let folder = Folder::new("apart")?;
    let (state, workspace) = (folder.private("project-state")?, folder.private("project")?);
    let roots = RuntimeRoots::resolve(&state, &workspace)?;
    ensure!(roots.state == fs::canonicalize(&state)?, "state folder changed");
    ensure!(roots.workspace == fs::canonicalize(&workspace)?, "workspace changed");
    Ok(())
}
