//! `hillclimb_read` and `glyph_summarize`: grant refusal, argument refusal, the row bound,
//! replay through `once`, and the named absence of an unregistered source.
use super::*;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use serde_json::{Value, json};

const RUN: &str = "advisor-tools-run";
const TURN: &str = "turn-1";
const ACTOR: &str = "side";

struct Journal {
    dir: std::path::PathBuf,
    db: rusqlite::Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

#[derive(Serialize)]
struct Empty {}

fn journal(label: &str, allow: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "advisor-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    std::fs::write(dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant(allow)?)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

const GRANTED: &str = r#""hillclimb_read", "glyph_summarize""#;

fn step(cause: i64) -> StepContext<'static> {
    StepContext { run: RUN, identity: "advisor-tools-run/turn-1", step: 0, turn: TURN, actor: ACTOR, cause }
}

fn dispatch(tx: &Transaction, cause: i64, id: &str, name: &str, arguments: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(tx, &step(cause), &ToolCall { call_id: id, name, arguments })
}

fn output(dispatch: &ToolDispatch) -> Result<Value> {
    let ToolDispatch::Completed { output_json } = dispatch else { anyhow::bail!("not completed: {dispatch:?}") };
    let mut wrapped: Value = serde_json::from_str(output_json)?;
    anyhow::ensure!(wrapped["status"] == json!("complete"), "{wrapped}");
    Ok(wrapped["output"].take())
}

fn plant_grade(tx: &Transaction, cohort: &str, value: f64) -> Result<i64> {
    // The production shape: a native `source.fact` envelope (`hillclimb::record` via `native::append`).
    crate::journal::append_test_fact(tx, RUN, "source.fact", 1, json!({
        "source": "native-hillclimb", "kind": GRADE_KIND, "payload": {"cohort": cohort, "candidate_value": value}
    }))
}

#[test]
fn ungranted_evidence_reads_are_refused_with_a_typed_code() -> Result<()> {
    // Guard: the registry's grant check; removing it lets both reads through.
    let mut journal = journal("refuse", "")?;
    let tx = journal.db.transaction()?;
    for (name, args) in [("hillclimb_read", r#"{"query":"campaigns"}"#), ("glyph_summarize", r#"{"source":"s"}"#)] {
        assert_eq!(dispatch(&tx, journal.cause, "c1", name, args)?, refused(ToolRefusalCode::ToolNotGranted), "{name}");
    }
    Ok(())
}

#[test]
fn hillclimb_grades_are_bounded_replayed_and_argument_checked() -> Result<()> {
    let mut journal = journal("grades", GRANTED)?;
    let tx = journal.db.transaction()?;
    let mut last = 0;
    for n in 0..=ROWS {
        last = plant_grade(&tx, "train", n as f64)?;
    }
    let args = r#"{"query":"grades","since":0}"#;
    let body = output(&dispatch(&tx, journal.cause, "g1", "hillclimb_read", args)?)?;
    // Guard: `bounded` cuts to the row bound and reports more.
    assert_eq!(body["rows"].as_array().map(Vec::len), Some(ROWS));
    assert_eq!(body["truncated"], json!(true));
    // Guard: `once`; a replayed call returns its recorded output though the store moved on.
    let tail = format!(r#"{{"query":"grades","since":{}}}"#, last - 1);
    let first = dispatch(&tx, journal.cause, "g2", "hillclimb_read", &tail)?;
    assert_eq!(output(&first)?["rows"].as_array().map(Vec::len), Some(1));
    plant_grade(&tx, "heldout", 0.5)?;
    assert_eq!(dispatch(&tx, journal.cause, "g2", "hillclimb_read", &tail)?, first, "a replay re-read the store");
    let fresh = output(&dispatch(&tx, journal.cause, "g5", "hillclimb_read", &tail)?)?;
    assert_eq!(fresh["rows"].as_array().and_then(|rows| rows.last()).map(|row| row["payload"]["cohort"].clone()), Some(json!("heldout")));
    for bad in [r#"{"query":"grades"}"#, r#"{"query":"everything"}"#, r#"{"query":"campaigns","since":1}"#] {
        assert_eq!(
            dispatch(&tx, journal.cause, "g3", "hillclimb_read", bad)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid),
            "{bad}"
        );
    }
    let campaigns = output(&dispatch(&tx, journal.cause, "g4", "hillclimb_read", r#"{"query":"campaigns"}"#)?)?;
    assert_eq!(campaigns, json!({"query":"campaigns","rows":[],"truncated":false}));
    Ok(())
}

#[test]
fn glyph_summarize_reads_the_persisted_fold_or_names_its_absence() -> Result<()> {
    let mut journal = journal("glyph", GRANTED)?;
    let tx = journal.db.transaction()?;
    let absent = output(&dispatch(&tx, journal.cause, "s1", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(absent, json!({"status":"unregistered","source":"loss"}));
    let registered = crate::journal::append_test_fact(&tx, RUN, "test.registered", 1, json!({"source":"loss"}))?;
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
        params![RUN, "loss", r#"{"source":"loss","plugin":"glyph"}"#, registered],
    )?;
    let fact = crate::journal::append_test_fact(&tx, RUN, "test.fact", registered, json!({"mean": 0.25}))?;
    tx.execute("INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)", params![RUN, "loss", "summary", fact])?;
    let folded = output(&dispatch(&tx, journal.cause, "s2", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(folded["status"], json!("folded"));
    assert_eq!(folded["registration"]["plugin"], json!("glyph"));
    assert_eq!(folded["heads"], json!([{"kind":"summary","seq":fact,"payload":{"mean":0.25}}]));
    // Guard: `once`; the same call id returns its first answer after the fact heads move.
    let moved = crate::journal::append_test_fact(&tx, RUN, "test.fact", registered, json!({"mean": 0.5}))?;
    tx.execute("UPDATE surface_fact_heads SET seq=? WHERE run=? AND source=? AND kind=?", params![moved, RUN, "loss", "summary"])?;
    let replayed = output(&dispatch(&tx, journal.cause, "s2", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(replayed, folded, "a replay re-read the moved heads");
    let fresh = output(&dispatch(&tx, journal.cause, "s4", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(fresh["heads"], json!([{"kind":"summary","seq":moved,"payload":{"mean":0.5}}]));
    assert_eq!(
        dispatch(&tx, journal.cause, "s3", "glyph_summarize", r#"{"stream":"loss"}"#)?,
        refused(ToolRefusalCode::ToolArgumentsInvalid)
    );
    Ok(())
}
