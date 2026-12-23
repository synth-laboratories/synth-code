//! SYN-6492: `hillclimb.evidence.bind` is how an attached Hillclimb run becomes readable by
//! `hillclimb_evidence`. Bound through the wire op, the tool cites the run's evidence; a ref to
//! another run is refused, and a rebind (run switch) moves the scope so the old run's refs are.
use super::{initialize, request};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface};
use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction, params};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

const RUN: &str = "routing";
const TURN: &str = "side-turn";
const RUN_A: &str = "01a2c0de-6486-7000-8000-00000000000a";
const RUN_B: &str = "01a2c0de-6486-7000-8000-00000000000b";
const CRAFTAX: &str = include_str!("../agent_tools/fixtures/glyph_craftax_stream.ndjson");

fn scratch(tag: &str) -> Result<PathBuf> {
    let dir = std::env::temp_dir().join(format!("sc-evidence-bind-{tag}-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    std::fs::write(dir.join("glyph.ndjson"), CRAFTAX)?;
    Ok(dir)
}

fn started() -> Result<(Connection, i64)> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let cause: i64 = db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    db.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    Ok((db, cause))
}

fn bind(db: &mut Connection, hillclimb_run: &str, directory: &Path) -> Result<Value> {
    request(db, json!({"op":"hillclimb.evidence.bind","hillclimb_run":hillclimb_run,"directory":directory}))
}

fn evidence(tx: &Transaction, cause: i64, id: &str, arguments: &Value) -> Result<ToolDispatch> {
    let step = StepContext { run: RUN, identity: "routing/side-turn", step: 0, turn: TURN, actor: "side", cause };
    let arguments = arguments.to_string();
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(
        tx,
        &step,
        &ToolCall { call_id: id, name: "hillclimb_evidence", arguments: &arguments },
    )
}

fn cited_ref(dispatch: &ToolDispatch) -> Result<String> {
    let ToolDispatch::Completed { output_json } = dispatch else { anyhow::bail!("not completed: {dispatch:?}") };
    let wrapped: Value = serde_json::from_str(output_json)?;
    anyhow::ensure!(wrapped["output"]["status"] == json!("cited"), "{wrapped}");
    Ok(wrapped["output"]["ref"].as_str().context("cited ref")?.to_owned())
}

fn refused_code(result: Result<Value>) -> String {
    match result {
        Ok(reply) => format!("accepted: {reply}"),
        Err(error) => match error.downcast_ref::<crate::fault::Refusal>() {
            Some(refusal) => format!("{error} {}", refusal.failed_check),
            None => error.to_string(),
        },
    }
}

#[test]
fn bound_run_is_readable_and_a_switch_moves_the_scope() -> Result<()> {
    let dir_a = scratch("a")?;
    let dir_b = scratch("b")?;
    let (mut db, cause) = started()?;
    // Unbound: the tool refuses before the attach binds a run.
    {
        let tx = db.transaction()?;
        let unbound = evidence(&tx, cause, "u1", &json!({"query":"cite_seq","seq":14}))?;
        assert_eq!(unbound, ToolDispatch::Refused { code: ToolRefusalCode::RunOutOfScope });
    }
    let receipt = bind(&mut db, RUN_A, &dir_a)?;
    assert_eq!(receipt["binding"], json!("new"));
    let ref_a = {
        let tx = db.transaction()?;
        let reference = cited_ref(&evidence(&tx, cause, "a1", &json!({"query":"cite_seq","seq":14}))?)?;
        assert!(reference.starts_with(&format!("hc://{RUN_A}/glyph.ndjson#seq=14@")), "{reference}");
        let foreign = reference.replacen(RUN_A, RUN_B, 1);
        let refused = evidence(&tx, cause, "a2", &json!({"query":"resolve","ref":foreign}))?;
        assert_eq!(refused, ToolDispatch::Refused { code: ToolRefusalCode::RunOutOfScope });
        tx.commit()?;
        reference
    };
    // Re-attach to the same run journals nothing new.
    assert_eq!(bind(&mut db, RUN_A, &dir_a)?["binding"], json!("unchanged"));
    // Run switch: the scope moves to B; A's ref is now out of scope, B's evidence is cited.
    let switched = bind(&mut db, RUN_B, &dir_b)?;
    assert_eq!(switched["binding"], json!("replaced"));
    let tx = db.transaction()?;
    let stale = evidence(&tx, cause, "b1", &json!({"query":"resolve","ref":ref_a}))?;
    assert_eq!(stale, ToolDispatch::Refused { code: ToolRefusalCode::RunOutOfScope });
    let ref_b = cited_ref(&evidence(&tx, cause, "b2", &json!({"query":"cite_seq","seq":14}))?)?;
    assert!(ref_b.starts_with(&format!("hc://{RUN_B}/")), "{ref_b}");
    let facts: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT payload FROM events WHERE run=? AND kind='hillclimb.evidence.bound' ORDER BY seq",
        )?;
        let rows = statement.query_map([RUN], |r| r.get(0))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    assert_eq!(facts.len(), 2, "an unchanged rebind must not journal: {facts:?}");
    let replaced: Value = serde_json::from_str(&facts[1])?;
    assert_eq!((replaced["hillclimb_run"].clone(), replaced["replaced"].clone()), (json!(RUN_B), json!(RUN_A)));
    drop(tx);
    drop(std::fs::remove_dir_all(&dir_a));
    drop(std::fs::remove_dir_all(&dir_b));
    Ok(())
}

#[test]
fn bind_refuses_invalid_runs_and_directories_typed() -> Result<()> {
    let dir = scratch("guards")?;
    let (mut db, _) = started()?;
    // Guard: a run id a ref cannot carry would make every cite unusable in notify_user.
    let slashed = refused_code(bind(&mut db, "a/b", &dir));
    assert!(slashed.contains("invalid_evidence_binding") && slashed.ends_with("hillclimb_run_valid"), "{slashed}");
    // Guard: a relative directory resolves against the daemon's cwd.
    let relative = refused_code(request(
        &mut db,
        json!({"op":"hillclimb.evidence.bind","hillclimb_run":RUN_A,"directory":"evidence"}),
    ));
    assert!(relative.ends_with("evidence_directory_absolute"), "{relative}");
    // Guard: a file (the receipts document itself) is not the evidence directory.
    let file = refused_code(bind(&mut db, RUN_A, &dir.join("glyph.ndjson")));
    assert!(file.ends_with("evidence_directory_exists"), "{file}");
    let bound: i64 = db.query_row("SELECT count(*) FROM hillclimb_evidence_scope WHERE run=?", [RUN], |r| r.get(0))?;
    assert_eq!(bound, 0);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
