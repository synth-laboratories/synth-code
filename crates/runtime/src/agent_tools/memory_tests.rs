//! `memory_read`: pack authority (disable wins), grant refusal, journaled reads with role, path,
//! commit and sha256, supersession, the sub-folder key, the kind filter and replay through `once`.
use super::*;
use rusqlite::params;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use crate::turn_context::memory_index::TEST_ROOT;
use serde_json::{Value, json};

const RUN: &str = "memory-tools-run";
const TURN: &str = "turn-1";
const ACTOR: &str = "side";
const HEAD: &str = "0123456789abcdef0123456789abcdef01234567";

struct Fixture {
    dir: PathBuf,
    db: rusqlite::Connection,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        TEST_ROOT.with(|root| root.borrow_mut().take());
        crate::pack_activation::TEST_PREFERENCE_DIR.with(|dir| dir.borrow_mut().take());
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

#[derive(Serialize)]
struct Empty {}

fn entry(id: &str, kind: &str, title: &str, extra: &str, body: &str) -> String {
    format!("---\nid: {id}\nkind: {kind}\ntitle: {title}\n{extra}---\n{body}\n")
}

fn fixture(label: &str, allow: &str) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!(
        "memory-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    let memory = dir.join("memory");
    std::fs::create_dir_all(memory.join(".git/refs/heads"))?;
    std::fs::write(memory.join(".git/HEAD"), "ref: refs/heads/main\n")?;
    std::fs::write(memory.join(".git/refs/heads/main"), format!("{HEAD}\n"))?;
    std::fs::create_dir_all(memory.join("pressure"))?;
    std::fs::write(memory.join("pressure/cost-1.md"), entry("cost-1", "decision", "Cost: cheapest model first", "", "Minimise spend."))?;
    std::fs::write(
        memory.join("pressure/cost-2.md"),
        entry("cost-2", "decision", "Cost: quality before price", "supersedes: cost-1\n", "Pay for the stronger model."),
    )?;
    std::fs::write(memory.join("pressure/papercut-1.md"), entry("papercut-1", "papercut", "Slow index", "", "x"))?;
    std::fs::write(memory.join("pressure/not-memory.md"), "no front matter\n")?;
    std::fs::create_dir_all(memory.join("tanha/standards"))?;
    std::fs::write(
        memory.join("tanha/standards/typed-errors.md"),
        entry("typed-errors", "standard", "Typed errors", "tags: [version.1, status.adopted]\n", "Every refusal carries a typed code."),
    )?;
    std::fs::write(
        memory.join("tanha/standards/rare-iron.md"),
        entry("rare-iron", "standard", "Inspect iron", "tags: [version.2, status.withdrawn]\n", "Retired priority."),
    )?;
    std::fs::write(memory.join("MEMORY.md"), "# Memory\n- pressure/cost-2 · decision · Cost: quality before price\n")?;
    TEST_ROOT.with(|root| *root.borrow_mut() = Some(memory));
    crate::pack_activation::TEST_PREFERENCE_DIR.with(|state| *state.borrow_mut() = Some(dir.join("user-state")));
    std::fs::write(dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant(allow)?)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    tx.commit()?;
    Ok(Fixture { dir, db, cause })
}

/// The owner CLI's pack setting, delivered: an owner `effect.proposed` plus a succeeded effect.
fn set_pack(tx: &Transaction, pack: &str, enabled: bool, cursor: i64) -> Result<()> {
    let effect = format!("pack-setting-{pack}-{cursor}");
    let target = format!("synth-plugin-{pack}.json");
    append_explicit(
        tx,
        RUN,
        "effect.proposed",
        1,
        json!({"effect": effect, "target": target}),
        FactMetadata { actor: ActorRef::Owner, cause: CauseRef::System("owner_proposal"), subject: SubjectId::Effect(&effect), turn: None, kind_version: 1 },
    )?;
    tx.execute(
        "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES(?,?,?,?,?,'succeeded',?)",
        params![RUN, effect, target, json!({"pack": pack, "enabled": enabled}).to_string(), "d", cursor],
    )?;
    Ok(())
}

fn step(cause: i64) -> StepContext<'static> {
    StepContext { run: RUN, identity: "memory-tools-run/turn-1", step: 0, turn: TURN, actor: ACTOR, cause }
}

fn dispatch(tx: &Transaction, cause: i64, id: &str, arguments: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
        .dispatch(tx, &step(cause), &ToolCall { call_id: id, name: "memory_read", arguments })
}

fn output(dispatch: &ToolDispatch) -> Result<Value> {
    let ToolDispatch::Completed { output_json } = dispatch else { anyhow::bail!("not completed: {dispatch:?}") };
    let mut wrapped: Value = serde_json::from_str(output_json)?;
    anyhow::ensure!(wrapped["status"] == json!("complete"), "{wrapped}");
    Ok(wrapped["output"].take())
}

fn reads(tx: &Transaction) -> Result<Vec<Value>> {
    let mut statement = tx.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
    let rows = statement.query_map(params![RUN, MEMORY_READ_KIND], |row| row.get::<_, String>(0))?;
    rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
}

const GRANTED: &str = r#""memory_read""#;

#[test]
fn memory_read_refuses_ungranted_callers_and_disabled_packs() -> Result<()> {
    let mut ungranted = fixture("grant", "")?;
    let tx = ungranted.db.transaction()?;
    assert_eq!(dispatch(&tx, ungranted.cause, "c0", r#"{"source":"pressure"}"#)?, refused(ToolRefusalCode::ToolNotGranted));
    drop(tx);
    drop(ungranted);

    let mut f = fixture("disabled", GRANTED)?;
    let tx = f.db.transaction()?;
    // SYN-6645: `pressure` and `tanha` start active via `default_on`; owner disable still gates reads.
    assert_eq!(output(&dispatch(&tx, f.cause, "c0a", r#"{"source":"pressure"}"#)?)?["source"], json!("pressure"));
    set_pack(&tx, "pressure", false, 1)?;
    assert_eq!(dispatch(&tx, f.cause, "c1", r#"{"source":"pressure"}"#)?, refused(ToolRefusalCode::MemoryPackDisabled));
    set_pack(&tx, "tanha", true, 2)?;
    assert_eq!(dispatch(&tx, f.cause, "c2", r#"{"source":"pressure"}"#)?, refused(ToolRefusalCode::MemoryPackDisabled));
    assert_eq!(output(&dispatch(&tx, f.cause, "c3", r#"{"source":"index"}"#)?)?["source"], json!("index"));
    // Disable wins: the latest delivered setting decides.
    set_pack(&tx, "tanha", false, 3)?;
    assert_eq!(dispatch(&tx, f.cause, "c4", r#"{"source":"tanha"}"#)?, refused(ToolRefusalCode::MemoryPackDisabled));
    assert_eq!(dispatch(&tx, f.cause, "c4b", r#"{"source":"index"}"#)?, refused(ToolRefusalCode::MemoryPackDisabled));
    for bad in [r#"{"source":"everything"}"#, r#"{"source":"index","kind":"decision"}"#, r#"{"source":"tanha","x":1}"#] {
        assert_eq!(dispatch(&tx, f.cause, "c5", bad)?, refused(ToolRefusalCode::ToolArgumentsInvalid), "{bad}");
    }
    Ok(())
}

#[test]
fn memory_read_journals_each_entry_with_role_commit_and_hash_once() -> Result<()> {
    let mut f = fixture("pressure", GRANTED)?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "pressure", true, 1)?;
    set_pack(&tx, "tanha", true, 2)?;
    let body = output(&dispatch(&tx, f.cause, "p1", r#"{"source":"pressure","kind":"decision"}"#)?)?;
    assert_eq!(body["revision"], json!(HEAD));
    let entries = body["entries"].as_array().cloned().unwrap_or_default();
    // Kind filter: the papercut is left out; the file without front matter is not memory.
    assert_eq!(entries.iter().map(|e| e["key"].clone()).collect::<Vec<_>>(), [json!("pressure/cost-1"), json!("pressure/cost-2")]);
    assert_eq!(entries[0]["superseded_by"], json!("cost-2"));
    assert_eq!(entries[1]["supersedes"], json!("cost-1"));
    assert_eq!(entries[1]["body"], json!("Pay for the stronger model.\n"));
    let facts = reads(&tx)?;
    assert_eq!(facts.len(), 2);
    let root = TEST_ROOT
        .with(|root| root.borrow().clone())
        .ok_or_else(|| anyhow::anyhow!("root"))?;
    let bytes = std::fs::read(root.join("pressure/cost-2.md"))?;
    assert_eq!(
        facts[1],
        json!({"role": ACTOR, "store": "pressure", "id": "cost-2", "scope": "user",
               "path": root.join("pressure/cost-2.md").canonicalize()?.display().to_string(), "commit": HEAD,
               "sha256": format!("{:x}", Sha256::digest(&bytes))})
    );
    // Guard: `once`; a replay returns the first answer and journals nothing again.
    std::fs::remove_file(root.join("pressure/cost-1.md"))?;
    assert_eq!(output(&dispatch(&tx, f.cause, "p1", r#"{"source":"pressure","kind":"decision"}"#)?)?, body);
    assert_eq!(reads(&tx)?.len(), 2);

    let tanha = output(&dispatch(&tx, f.cause, "t1", r#"{"source":"tanha"}"#)?)?;
    assert_eq!(tanha["entries"].as_array().map(Vec::len), Some(1));
    assert_eq!(tanha["entries"][0]["key"], json!("tanha/standards/typed-errors"));
    assert_eq!(tanha["entries"][0]["tags"], json!(["version.1", "status.adopted"]));
    let index = output(&dispatch(&tx, f.cause, "i1", r#"{"source":"index"}"#)?)?;
    assert!(index["text"].as_str().is_some_and(|t| t.contains("quality before price")), "{index}");
    let facts = reads(&tx)?;
    assert_eq!(facts.iter().map(|f| f["store"].clone()).collect::<Vec<_>>(), [json!("pressure"), json!("pressure"), json!("tanha"), json!("memory")]);
    Ok(())
}

#[test]
fn tanha_reads_only_current_checkout_and_withdrawal_masks_lower_scopes() -> Result<()> {
    let mut f = fixture("checkout-scope", GRANTED)?;
    let root = f.dir.join("memory").canonicalize()?;
    let project = f.dir.join("Research Lab");
    let foreign = f.dir.join("Other Lab");
    for dir in [&project, &foreign] {
        std::fs::create_dir(dir)?;
    }
    let project = project.canonicalize()?;
    let foreign = foreign.canonicalize()?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "tanha", true, 1)?;
    tx.execute("INSERT INTO binding VALUES(1, ?)", [project.to_str().context("workspace")?])?;
    let checked = project.join(".synth-code/tanha/standards");
    std::fs::create_dir_all(&checked)?;
    let adopted = "tags: [version.1, status.adopted]\n";
    let filename = "typed-errors.md";
    std::fs::write(checked.join(filename), entry("typed-errors", "standard", "Checked", adopted, "Team standard."))?;
    let local = root.join("projects").join(project_key(&project)?).join("tanha/standards");
    let other = root.join("projects").join(project_key(&foreign)?).join("tanha/standards");
    std::fs::create_dir_all(&local)?;
    std::fs::create_dir_all(&other)?;
    std::fs::write(other.join("secret.md"), entry("secret", "standard", "Foreign", adopted, "Other project."))?;
    let query = r#"{"source":"tanha"}"#;
    let peek = |id| -> Result<Value> { output(&dispatch(&tx, f.cause, id, query)?) };
    let checked_rows = peek("scope-1")?;
    assert_eq!(checked_rows["entries"].as_array().map(Vec::len), Some(1));
    assert_eq!(checked_rows["entries"][0]["scope"], "checked_in");
    std::fs::write(local.join(filename), entry("typed-errors", "standard", "Project", adopted, "Compare iron."))?;
    let local_rows = peek("scope-2")?;
    assert_eq!(local_rows["entries"][0]["body"], "Compare iron.\n");
    assert_eq!(local_rows["entries"][0]["scope"], "project");
    std::fs::write(local.join(filename), entry("typed-errors", "standard", "Project",
        "tags: [version.2, status.withdrawn]\n", "Compare iron."))?;
    assert_eq!(peek("scope-3")?["entries"], json!([]));
    let facts = reads(&tx)?;
    assert_eq!(facts.len(), 2);
    assert_eq!(facts[0]["commit"], "");
    assert_eq!(facts[1]["commit"], HEAD);
    assert_eq!(facts[1]["scope"], "project");
    assert_eq!(local_rows["entries"][0]["sha256"], facts[1]["sha256"]);
    Ok(())
}

#[test]
fn fresh_sessions_omit_legacy_generated_index_until_regenerated() -> Result<()> {
    let mut f = fixture("legacy", GRANTED)?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "tanha", true, 1)?;
    std::fs::write(f.dir.join("memory/MEMORY.md"),
        "# Memory index\n\nGenerated by Synth Code; do not edit.\n- tanha/standards/foreign\n")?;
    let row = output(&dispatch(&tx, f.cause, "old-index", r#"{"source":"index"}"#)?)?;
    assert!(row["text"].is_null());
    assert!(matches!(memory_index::session_index(&tx, RUN)?, memory_index::SessionIndex::Absent));
    assert!(reads(&tx)?.is_empty());
    Ok(())
}

/// An entry the checkout brought along is bounded like every other project file.
#[test]
fn a_huge_checked_in_entry_is_left_out_and_named_once() -> Result<()> {
    let mut f = fixture("checked-in-huge", GRANTED)?;
    let project = f.dir.join("lab");
    let checked = project.join(".synth-code/tanha/standards");
    std::fs::create_dir_all(&checked)?;
    let project = project.canonicalize()?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "tanha", true, 1)?;
    tx.execute("INSERT INTO binding VALUES(1, ?)", [project.to_str().context("workspace")?])?;
    let adopted = "tags: [version.1, status.adopted]\n";
    let long = "Team standard. ".repeat(ENTRY_BYTES_MAX / 8);
    std::fs::write(checked.join("typed-errors.md"), entry("typed-errors", "standard", "Checked", adopted, &long))?;
    for id in ["huge-1", "huge-2"] {
        assert_eq!(output(&dispatch(&tx, f.cause, id, r#"{"source":"tanha"}"#)?)?["entries"], json!([]));
    }
    let named: Vec<String> = tx
        .prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2")?
        .query_map(params![RUN, crate::project_file_notice::KIND], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let named: Vec<Value> = named.iter().map(|raw| serde_json::from_str(raw)).collect::<serde_json::Result<_>>()?;
    assert_eq!(named, [json!({"file": "standards/typed-errors.md", "code": "project_file_too_large"})]);
    Ok(())
}
