//! What a turn carries, and what the person is told, when the project's own file is refused.
use std::os::unix::fs::symlink;

use super::tests::{Fixture, RUN, agents_rows, agents_workspace, clear_agents_home, fixture, start, with, workspace_doc};
use super::*;

const MADE_UP: &str = "machine example.test password made-up";

/// The `project_file.refused` facts of the run, as (file, code).
fn notices(fixture: &Fixture) -> Result<Vec<(String, String)>> {
    with(fixture, |db| {
        let mut statement = db.prepare(
            "SELECT json_extract(payload,'$.file'),json_extract(payload,'$.code') FROM events WHERE run=?1 AND kind=?2 ORDER BY seq",
        )?;
        let rows = statement
            .query_map(params![RUN, project_file_notice::KIND], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows)
    })
}

fn instructions_of(fixture: &Fixture, turn: &str, role: StepRole) -> Result<String> {
    with(fixture, |db| instructions(db, RUN, turn, role))
}

fn credential_file(fixture: &Fixture) -> Result<PathBuf> {
    let file = fixture.dir.join(".netrc");
    std::fs::write(&file, MADE_UP)?;
    Ok(file)
}

#[test]
fn a_refused_agents_md_is_named_once_and_the_turn_runs_without_it() -> Result<()> {
    let fixture = fixture("project-agents")?;
    let workspace = agents_workspace(&fixture)?;
    symlink(credential_file(&fixture)?, workspace.join("AGENTS.md"))?;
    start(&fixture, "a1", "core")?;
    start(&fixture, "a2", "core")?;
    clear_agents_home();
    for turn in ["a1", "a2"] {
        assert_eq!(agents_rows(&fixture, turn)?[0].3, "project_file_credential");
        assert!(!instructions_of(&fixture, turn, StepRole::Core)?.contains(MADE_UP));
    }
    assert_eq!(notices(&fixture)?, [("~/repo/pkg/AGENTS.md".into(), "project_file_credential".into())]);
    Ok(())
}

/// The shipped document is used instead. A role document is looked up every turn, and the person
/// is told once.
#[test]
fn a_refused_role_document_leaves_the_shipped_one_in_use() -> Result<()> {
    let fixture = fixture("project-role-doc")?;
    workspace_doc(&fixture, "agents/README.md", "own notes")?;
    symlink(credential_file(&fixture)?, fixture.dir.join("workspace/agents/core.md"))?;
    start(&fixture, "r1", "core")?;
    start(&fixture, "r2", "core")?;
    let shipped = super::super::shipped_docs::body("agents/core.md").context("shipped core.md")?;
    for turn in ["r1", "r2"] {
        let text = instructions_of(&fixture, turn, StepRole::Core)?;
        assert!(text.contains(shipped.trim_end()) && !text.contains(MADE_UP));
    }
    assert_eq!(notices(&fixture)?, [("agents/core.md".into(), "project_file_credential".into())]);
    Ok(())
}

#[test]
fn a_refused_playbook_seeds_the_shipped_one() -> Result<()> {
    let fixture = fixture("project-playbook")?;
    let playbook = "synth_code_plugins/subagents/playbooks/manager.md";
    workspace_doc(&fixture, "synth_code_plugins/subagents/playbooks/README.md", "own notes")?;
    symlink(credential_file(&fixture)?, fixture.dir.join("workspace").join(playbook))?;
    start(&fixture, "p1", "manager")?;
    start(&fixture, "p2", "manager")?;
    let text = instructions_of(&fixture, "p2", StepRole::Side)?;
    assert!(text.contains("<playbook role=\"manager\"") && !text.contains(MADE_UP), "{text}");
    assert_eq!(notices(&fixture)?, [(playbook.into(), "project_file_credential".into())]);
    Ok(())
}

/// The person's own settings may name a document outside the project; the project may not.
#[test]
fn an_absolute_document_path_is_the_persons_choice() -> Result<()> {
    let fixture = fixture("project-absolute")?;
    workspace_doc(&fixture, "README.md", "own notes")?;
    let own = fixture.dir.join("own-core.md");
    std::fs::write(&own, "my own instructions")?;
    let roots = with(&fixture, |db| DocRoots::of(db))?;
    let answer = roots.lookup(own.to_str());
    assert!(matches!(&answer.lookup, DocLookup::Found { body, .. } if body == "my own instructions"), "{answer:?}");
    assert_eq!(roots.lookup(Some("../own-core.md")).refused, Some(ProjectFileRefusal::OutsideProject));
    Ok(())
}
