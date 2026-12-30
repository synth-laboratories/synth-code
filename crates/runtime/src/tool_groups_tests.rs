use super::*;
use crate::tool_registry::ToolRegistry;
use anyhow::ensure;

const RUN: &str = "groups";

struct Thread {
    dir: std::path::PathBuf,
    db: rusqlite::Connection,
}

impl Drop for Thread {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Thread {
    fn new(label: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!("tool-groups-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        db.pragma_update(None, "foreign_keys", false)?;
        Ok(Self { dir, db })
    }

    fn turn(&self, turn: &str, role: &str, seq: i64) -> Result<()> {
        self.db.execute("INSERT INTO turns VALUES(?,?,?,?,NULL)", params![RUN, turn, role, seq])?;
        self.db.execute(
            "INSERT INTO jobs(run,id,seq,provider,phase) VALUES(?,?,?,'inkling','running')",
            params![RUN, turn, seq],
        )?;
        Ok(())
    }

    /// Step `step` of `turn`, answered at `seq` with one call.
    fn answered(&self, turn: &str, step: u32, seq: i64, name: &str, arguments: &str) -> Result<()> {
        self.db.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
             VALUES(?1,?2,?3,'d',?2||?3,'closed',?4,?4)",
            params![RUN, turn, step, seq],
        )?;
        self.db.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state)
             VALUES(?1,?2,?3,0,'c',?4,?5,'settled')",
            params![RUN, turn, step, name, arguments],
        )?;
        Ok(())
    }

    fn offered(&mut self, turn: &str, step: u32) -> Result<Vec<&'static str>> {
        let tx = self.db.transaction()?;
        let key = StepKey { run: RUN, turn, step };
        Ok(ToolRegistry::for_edition().step_definitions(&tx, &key, "core")?.into_iter().map(|tool| tool.name).collect())
    }
}

#[test]
fn a_group_is_offered_from_the_step_after_it_was_opened_until_the_thread_ends() -> Result<()> {
    let mut thread = Thread::new("opened")?;
    thread.turn("one", "core", 10)?;
    thread.answered("one", 0, 11, TOOL, r#"{"groups":["automations"]}"#)?;
    thread.turn("two", "core", 20)?;
    let has = |tools: &[&str]| tools.contains(&"temper_automation");
    let first = thread.offered("one", 0)?;
    ensure!(!has(&first) && first.contains(&TOOL) && first.contains(&"read_file"), "{first:?}");
    ensure!(has(&thread.offered("one", 1)?) && has(&thread.offered("two", 0)?));
    // A replay of the first step still sees what that step saw.
    ensure!(thread.offered("one", 0)? == first);
    ensure!(!thread.offered("two", 0)?.contains(&"script_launch"), "another group opened too");
    Ok(())
}

#[test]
fn a_guide_opens_the_groups_of_the_tools_it_names() -> Result<()> {
    let mut thread = Thread::new("guide")?;
    thread.turn("one", "core", 10)?;
    thread.answered("one", 0, 11, crate::guides::TOOL, r#"{"name":"hillclimb-launch"}"#)?;
    let tools = thread.offered("one", 1)?;
    for name in ["glyph_mount", "hillclimb_launch"] {
        ensure!(tools.contains(&name), "{name} missing in {tools:?}");
    }
    ensure!(!tools.contains(&"temper_automation"));
    // An operator guide is refused, so it opens nothing.
    thread.answered("one", 1, 12, crate::guides::TOOL, r#"{"name":"jobs"}"#)?;
    ensure!(thread.offered("one", 2)? == tools);
    Ok(())
}

#[test]
fn every_group_opens_and_every_grouped_tool_is_a_core_tool() -> Result<()> {
    let mut thread = Thread::new("all")?;
    thread.turn("one", "core", 10)?;
    let all: Vec<_> = ToolGroup::ALL.into_iter().map(ToolGroup::as_str).collect();
    let before = thread.offered("one", 0)?;
    thread.answered("one", 0, 11, TOOL, &serde_json::json!({"groups": all}).to_string())?;
    let after = thread.offered("one", 1)?;
    ensure!(!after.contains(&TOOL), "nothing is left to open");
    for name in ["temper_automation", "script_launch", "grade_record", "glyph_mount"] {
        ensure!(!before.contains(&name) && after.contains(&name), "{name}");
    }
    let mut known: Vec<&str> = crate::agent_tools::LANE_TOOLS.iter().map(|tool| tool.name).collect();
    known.extend(ToolRegistry::new(crate::tool_registry::ToolSurface::WorkspaceAndAgent).definitions()?.iter().map(|tool| tool.name));
    known.extend(crate::research_actions::definitions()?.iter().map(|tool| tool.name));
    known.push(crate::automations::tool::TOOL_NAME);
    for name in ToolGroup::ALL.into_iter().flat_map(ToolGroup::tools) {
        ensure!(known.contains(name), "{name} is no core tool");
    }
    Ok(())
}

#[test]
fn a_call_answers_with_the_tools_it_opened_and_refuses_an_unknown_group() -> Result<()> {
    let ToolDispatch::Completed { output_json } = dispatch(r#"{"groups":["monitors"]}"#)? else {
        anyhow::bail!("a known group opens");
    };
    ensure!(output_json.contains("monitor_create"));
    for wrong in [r#"{"groups":[]}"#, r#"{"groups":["nope"]}"#, "{}"] {
        ensure!(matches!(dispatch(wrong)?, ToolDispatch::Refused { code: ToolRefusalCode::ToolArgumentsInvalid }), "{wrong}");
    }
    Ok(())
}
