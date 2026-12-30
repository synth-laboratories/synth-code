use anyhow::ensure;

use super::*;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry};

const RUN: &str = "boxed";

struct Session {
    dir: PathBuf,
    db: Connection,
}

impl Drop for Session {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

impl Session {
    fn new(label: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!("box-session-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        db.pragma_update(None, "foreign_keys", false)?;
        db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        Ok(Self { dir, db })
    }

    fn turn(&self) -> Result<()> {
        self.db.execute("INSERT INTO turns VALUES(?,'one','core',10,NULL)", [RUN])?;
        self.db.execute("INSERT INTO jobs(run,id,seq,provider,phase) VALUES(?,'one',10,'inkling','running')", [RUN])?;
        Ok(())
    }

    fn put_in_a_box(&self) -> Result<()> {
        self.db.execute("INSERT INTO boxed_sessions(run,package,image,state) VALUES(?,'/p','sha256:0','failed')", [RUN])?;
        Ok(())
    }
}

fn wanted(approved: Option<&str>) -> Claim {
    Claim { package: "/p".to_owned(), image: "sha256:0".to_owned(), approved: approved.map(|digest| (digest.to_owned(), Lab::default())) }
}

/// Also when the box was never made: there is no way back to the tools of the Mac.
#[test]
fn a_session_in_a_box_has_the_box_tools_alone_and_every_other_tool_is_refused() -> Result<()> {
    let mut session = Session::new("tools")?;
    session.turn()?;
    let registry = ToolRegistry::for_edition();
    let key = crate::turn_steps::StepKey { run: RUN, turn: "one", step: 0 };
    let tx = session.db.transaction()?;
    let outside: Vec<_> = registry.step_definitions(&tx, &key, "core")?.iter().map(|tool| tool.name).collect();
    // Only the two host-side agent controls belong outside. The launch still requires
    // owner approval. Neither control is a workspace tool inside an existing box.
    let mut controls: Vec<_> = outside.iter().copied().filter(|name| name.starts_with("box_")).collect();
    controls.sort_unstable();
    ensure!(outside.contains(&"read_file") && controls == ["box_agent_launch", "box_agent_status"], "{outside:?}");
    tx.commit()?;

    session.put_in_a_box()?;
    let tx = session.db.transaction()?;
    let mut inside: Vec<_> = registry.step_definitions(&tx, &key, "core")?.iter().map(|tool| tool.name).collect();
    inside.sort_unstable();
    ensure!(inside == ["box_command", "box_edit", "box_list", "box_read", "box_search", "box_write"], "{inside:?}");
    ensure!(registry.step_definitions(&tx, &key, "manager")?.is_empty());

    let step = |actor| StepContext { run: RUN, identity: "j/boxed/one", turn: "one", actor, step: 0, cause: 10 };
    let refused = |actor, name: &str| -> Result<bool> {
        let dispatch = registry.dispatch(&tx, &step(actor), &ToolCall { call_id: "c", name, arguments: "{}" })?;
        Ok(matches!(dispatch, ToolDispatch::RefusedWith { code: ToolRefusalCode::ToolNotInBox, .. }))
    };
    for name in outside.iter().copied().chain(["command_run", "script_launch", "mcp_call", "security_change", "no_such_tool"]) {
        ensure!(refused("core", name)?, "{name} is not refused");
    }
    ensure!(refused("manager", "box_command")?, "only Core works in the box");
    let read = ToolCall { call_id: "r", name: "box_read", arguments: r#"{"path":"a.txt","offset":0}"# };
    ensure!(matches!(registry.dispatch(&tx, &step("core"), &read)?, ToolDispatch::AwaitingHost { .. }));
    ensure!(contents(&tx, RUN)?.is_none(), "no box was made");
    tx.execute("UPDATE boxed_sessions SET left_out=? WHERE run=?", [r#"[{"path":"plans","why":"off limits"}]"#, RUN])?;
    let held = contents(&tx, RUN)?;
    ensure!(matches!(&held, Some(crate::session_label::Held::Folder { package, left_out }) if package == std::path::Path::new("/p") && *left_out == ["plans"]));
    Ok(())
}

#[test]
fn only_a_session_in_which_nothing_was_said_goes_into_a_box() -> Result<()> {
    let mut session = Session::new("claim")?;
    session.turn()?;
    let refusal = claim(&mut session.db, RUN, &wanted(None))?.err().map(|refusal| refusal.fault);
    ensure!(refusal == Some(BoxFault::SessionRefused), "{refusal:?}");
    ensure!(!boxed(&session.db, RUN)?);
    let unknown = claim(&mut session.db, "other", &wanted(None))?.err().map(|refusal| refusal.fault);
    ensure!(unknown == Some(BoxFault::SessionRefused), "{unknown:?}");
    Ok(())
}

/// `agent_boxes` is the table of the agents' unread messages.
#[test]
fn a_run_with_an_unread_message_is_not_in_a_box() -> Result<()> {
    let session = Session::new("message")?;
    session.db.execute("INSERT INTO agent_boxes(run,id,owner,event,definition) VALUES(?,1,'core','e','d')", [RUN])?;
    ensure!(!boxed(&session.db, RUN)? && view(&session.db, RUN)?.is_none());
    session.put_in_a_box()?;
    ensure!(boxed(&session.db, RUN)? && view(&session.db, RUN)?.is_some());
    Ok(())
}

/// The lab of the first package has the conversation, and the yes was for that package alone.
#[test]
fn a_session_with_an_approved_package_never_gets_the_folder_or_another_package() -> Result<()> {
    let mut session = Session::new("approved")?;
    session.put_in_a_box()?;
    session.db.execute("UPDATE boxed_sessions SET approved='one' WHERE run=?", [RUN])?;
    for other in [None, Some("two")] {
        let refusal = claim(&mut session.db, RUN, &wanted(other))?.err().context("claimed")?;
        ensure!(refusal.to_string().contains("began with another package"), "{refusal}");
    }
    Ok(())
}

/// A journal that a build of before the approved packages made opens, and its box is still there.
#[test]
fn an_older_journal_gains_the_columns_of_a_box_once() -> Result<()> {
    let mut session = Session::new("older")?;
    session.db.execute_batch(
        "DROP TABLE boxed_sessions;
         CREATE TABLE boxed_sessions(run TEXT PRIMARY KEY,package TEXT NOT NULL,image TEXT NOT NULL,state TEXT NOT NULL,
           name TEXT,left_out TEXT,fault TEXT,changes TEXT);",
    )?;
    session.put_in_a_box()?;
    ensure!(view(&session.db, RUN).is_err(), "the older table lacks nothing");
    for _ in 0..2 {
        let tx = session.db.transaction()?;
        migrate(&tx)?;
        tx.commit()?;
        ensure!(view(&session.db, RUN)?.is_some());
    }
    Ok(())
}
