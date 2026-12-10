//! `hillclimb_evidence` and notice citations over the retained fixtures: an Advisor notice citing
//! the failed Craftax evaluation (Glyph seq 14), a Visualizer link to the retained banking77
//! candidate, the run scope refusal, and unavailable or changed evidence.
use super::*;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use serde_json::{Value, json};
use std::cell::Cell;

const RUN: &str = "evidence-tools-run";
const TURN: &str = "turn-1";
const HC_RUN: &str = "01a2c0de-6486-7000-8000-00000000c0de";
const CRAFTAX: &str = include_str!("fixtures/glyph_craftax_stream.ndjson");
const BANKING77: &str = include_str!("fixtures/gepa_ai_banking77_receipts.json");

struct Journal {
    dir: PathBuf,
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

fn journal(label: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "evidence-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(dir.join("evidence"))?;
    std::fs::write(dir.join("evidence").join("glyph.ndjson"), CRAFTAX)?;
    std::fs::write(dir.join("evidence").join("receipts.json"), BANKING77)?;
    let policy = crate::agent_tools::policy_with_side_grant(r#""notify_user", "hillclimb_evidence""#)?;
    std::fs::write(dir.join("synth-code.toml"), policy)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    bind(&tx, RUN, &Scope { hillclimb_run: HC_RUN.into(), directory: dir.join("evidence") })?;
    #[cfg(feature = "public-edition")]
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

fn step(cause: i64) -> StepContext<'static> {
    StepContext { run: RUN, identity: "evidence-tools-run/turn-1", step: 0, turn: TURN, actor: "side", cause }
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

fn notice_text(tx: &Transaction) -> Result<String> {
    Ok(tx.query_row(
        "SELECT json_extract(payload,'$.text') FROM events WHERE run=? AND kind='agent.notice' ORDER BY seq DESC LIMIT 1",
        [RUN],
        |row| row.get(0),
    )?)
}

fn resolve(tx: &Transaction, cause: i64, id: &str, reference: &str) -> Result<Value> {
    output(&dispatch(tx, cause, id, "hillclimb_evidence", &json!({"query":"resolve","ref":reference}).to_string())?)
}

#[test]
fn advisor_notice_cites_the_failed_craftax_evaluation() -> Result<()> {
    let mut journal = journal("advisor")?;
    let tx = journal.db.transaction()?;
    let cited = output(&dispatch(&tx, journal.cause, "e1", "hillclimb_evidence", r#"{"query":"cite_seq","seq":14}"#)?)?;
    assert_eq!(cited["status"], json!("cited"));
    assert_eq!(cited["item"]["kind"], json!("judgment"));
    assert_eq!(cited["item"]["body"]["value"]["reason"], json!("grader_error"));
    let reference = cited["ref"].as_str().unwrap_or_default().to_owned();
    let parsed = EvidenceRef::parse(&reference).map_err(|code| anyhow::anyhow!("{code:?}"))?;
    assert_eq!((parsed.run.as_str(), parsed.locator.clone()), (HC_RUN, Locator::Seq(14)));
    assert_eq!(parsed.revision, Revision::of(CRAFTAX.as_bytes()));
    let text = format!("Evaluation of sha256:fa11ed00cand2222 failed (grader_error): {reference}.");
    let notice = dispatch(&tx, journal.cause, "n1", "notify_user", &json!({"text":text,"level":"warning"}).to_string())?;
    assert!(matches!(notice, ToolDispatch::Completed { .. }), "{notice:?}");
    // The ref rides in the journaled text, so a reattached client re-parses it.
    let journaled = notice_text(&tx)?;
    assert_eq!(super::super::evidence_ref::refs_in(&journaled), Ok(vec![parsed]));
    assert_eq!(resolve(&tx, journal.cause, "r1", &reference)?["state"], json!("current"));
    Ok(())
}

#[test]
fn visualizer_links_the_retained_banking77_candidate() -> Result<()> {
    let mut journal = journal("visualizer")?;
    let tx = journal.db.transaction()?;
    let args = r#"{"query":"cite_candidate","candidate":"2"}"#;
    let cited = output(&dispatch(&tx, journal.cause, "e1", "hillclimb_evidence", args)?)?;
    assert_eq!(cited["item"]["cursor"], json!(35));
    assert_eq!(cited["item"]["event"]["candidate_idx"], json!(2));
    let reference = cited["ref"].as_str().unwrap_or_default().to_owned();
    let text = format!("Best retained candidate (heldout 6/7): {reference}");
    let notice = dispatch(&tx, journal.cause, "n1", "notify_user", &json!({"text":text,"level":"info"}).to_string())?;
    assert!(matches!(notice, ToolDispatch::Completed { .. }), "{notice:?}");
    let resolved = resolve(&tx, journal.cause, "r1", &reference)?;
    assert_eq!((resolved["state"].clone(), resolved["item"]["cursor"].clone()), (json!("current"), json!(35)));
    let missing = r#"{"query":"cite_candidate","candidate":"9"}"#;
    let absent = output(&dispatch(&tx, journal.cause, "e2", "hillclimb_evidence", missing)?)?;
    assert_eq!(absent, json!({"status":"unavailable","source":"receipts","code":"item_not_found"}));
    Ok(())
}

/// Counts reads, so a test can prove the scope check ran first.
struct Counting<'a>(&'a Cell<u32>);

impl EvidenceTransport for Counting<'_> {
    fn read(&self, scope: &Scope, source: EvidenceSource) -> Result<SourceRead> {
        self.0.set(self.0.get() + 1);
        LocalFiles.read(scope, source)
    }
}

#[test]
fn other_runs_are_refused_before_any_read() -> Result<()> {
    let mut journal = journal("scope")?;
    let tx = journal.db.transaction()?;
    let reads = Cell::new(0);
    let sha = "ab".repeat(32);
    let foreign = format!("hc://other-run/glyph.ndjson#seq=14@10:{sha}");
    let arguments = json!({"query":"resolve","ref":foreign}).to_string();
    let call = ToolCall { call_id: "s1", name: "hillclimb_evidence", arguments: &arguments };
    // Guard: the scope check precedes the transport; removing it reads the bound directory.
    assert_eq!(evidence_with(&tx, &step(journal.cause), &call, &Counting(&reads))?, refused(ToolRefusalCode::RunOutOfScope));
    assert_eq!(reads.get(), 0);
    let text = json!({"text":format!("see {foreign}"),"level":"info"}).to_string();
    assert_eq!(dispatch(&tx, journal.cause, "n1", "notify_user", &text)?, refused(ToolRefusalCode::RunOutOfScope));
    let malformed = json!({"text":"see hc://r/glyph.ndjson#seq=14","level":"info"}).to_string();
    assert_eq!(dispatch(&tx, journal.cause, "n2", "notify_user", &malformed)?, refused(ToolRefusalCode::EvidenceRefInvalid));
    assert_eq!(resolve_refused(&tx, journal.cause, "not-a-ref")?, refused(ToolRefusalCode::EvidenceRefInvalid));
    tx.execute("DELETE FROM hillclimb_evidence_scope WHERE run=?", [RUN])?;
    let unbound = dispatch(&tx, journal.cause, "s2", "hillclimb_evidence", r#"{"query":"cite_seq","seq":14}"#)?;
    assert_eq!(unbound, refused(ToolRefusalCode::RunOutOfScope));
    Ok(())
}

fn resolve_refused(tx: &Transaction, cause: i64, reference: &str) -> Result<ToolDispatch> {
    dispatch(tx, cause, "x1", "hillclimb_evidence", &json!({"query":"resolve","ref":reference}).to_string())
}

#[test]
fn appended_evidence_stays_current_and_changed_or_missing_evidence_is_named() -> Result<()> {
    let mut journal = journal("revision")?;
    let tx = journal.db.transaction()?;
    let cited = output(&dispatch(&tx, journal.cause, "e1", "hillclimb_evidence", r#"{"query":"cite_seq","seq":14}"#)?)?;
    let reference = cited["ref"].as_str().unwrap_or_default().to_owned();
    let path = journal.dir.join("evidence").join("glyph.ndjson");
    std::fs::write(&path, format!("{CRAFTAX}{{\"seq\":16}}\n"))?;
    assert_eq!(resolve(&tx, journal.cause, "r1", &reference)?["state"], json!("current"), "append");
    std::fs::write(&path, CRAFTAX.replacen("grader_error", "grader_errox", 1))?;
    let changed = resolve(&tx, journal.cause, "r2", &reference)?;
    assert_eq!(changed["state"], json!("changed"));
    assert!(changed.get("item").is_none(), "changed evidence shows no item");
    std::fs::remove_file(&path)?;
    let gone = resolve(&tx, journal.cause, "r3", &reference)?;
    assert_eq!((gone["state"].clone(), gone["code"].clone()), (json!("unavailable"), json!("run_evidence_unavailable")));
    // A document source: any change to receipts.json is `changed`.
    let args = r#"{"query":"cite_candidate","candidate":"2"}"#;
    let receipt = output(&dispatch(&tx, journal.cause, "e2", "hillclimb_evidence", args)?)?;
    std::fs::write(journal.dir.join("evidence").join("receipts.json"), format!("{BANKING77} "))?;
    let receipt_ref = receipt["ref"].as_str().unwrap_or_default().to_owned();
    assert_eq!(resolve(&tx, journal.cause, "r4", &receipt_ref)?["state"], json!("changed"));
    Ok(())
}
