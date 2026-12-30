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
    let profile = r#"{"protocol":1,"core":"chatgpt-subscription","side":"chatgpt-subscription","wake":"manual"}"#;
    tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", params![RUN, profile])?;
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

/// SUB-1520: the shared memory of a stricter project is not read where the rule is weaker, in the index, the rows and the
/// names of successors. An entry without a record is held to the strictest rule that there is.
#[test]
fn a_shared_entry_of_a_stricter_project_is_not_shown() -> Result<()> {
    let mut f = fixture("origin", GRANTED)?;
    let home = f.dir.canonicalize()?;
    let memory = home.join("memory");
    let (open, closed) = (home.join("open"), home.join("closed"));
    for dir in [&open, &closed, &home.join("memory-origins")] {
        std::fs::create_dir(dir)?;
    }
    let rules = |label: &str, stopped: &[&str]| {
        std::fs::write(home.join("project-rules.json"), json!({"schema": "synth-project-rules/v1", "projects": [
            {"project": closed, "label": label, "stopped": stopped, "since": "now", "network": "ask", "project_only": true, "files": {}}]}).to_string())
    };
    let origin = |file: &str, project: &Path| -> Result<()> {
        let digest = format!("{:x}", Sha256::digest(std::fs::read(memory.join(file))?));
        std::fs::write(home.join(format!("memory-origins/{digest}.json")),
            json!({"schema": "synth-memory-origin/v1", "projects": [project]}).to_string())?;
        Ok(())
    };
    origin("pressure/cost-1.md", &open)?;
    std::fs::write(memory.join("pressure/cost-2.md"),
        entry("cost-2", "decision", "canary-8812", "supersedes: cost-1\n", "canary-8812 body"))?;
    origin("pressure/cost-2.md", &closed)?;
    std::fs::write(memory.join("MEMORY.md"), "# Shared user memory index\n\n\
        - pressure/cost-1 · decision · Cost: cheapest model first @01234567 · SUPERSEDED by cost-2\n\
        - pressure/cost-2 · decision · canary-8812 @01234567\n\
        - pressure/papercut-1 · papercut · Slow index @01234567\n- … 4 more entries: run `synth-code memory list`\n")?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "pressure", true, 1)?;
    let bind = |project: &Path| -> Result<()> {
        tx.execute("INSERT OR REPLACE INTO binding VALUES(1, ?)", [project.to_str().context("workspace")?])?;
        Ok(())
    };
    let ask = |id: &str, source: &str| -> Result<Value> {
        output(&dispatch(&tx, f.cause, id, &json!({"source": source}).to_string())?)
    };
    bind(&open)?;
    assert_eq!(ask("none", "pressure")?["entries"].as_array().map(Vec::len), Some(3), "no rule is set: all are private");
    for (id, label, stopped) in [("secret", "secret", vec![]), ("stopped", "private", vec!["openai"])] {
        rules(label, &stopped)?;
        let rows = ask(&format!("{id}-rows"), "pressure")?;
        assert_eq!(rows["entries"].as_array().map(Vec::len), Some(1), "{rows}");
        assert_eq!(rows["entries"][0]["superseded_by"], json!(crate::memory_origin::WITHHELD));
        assert_eq!(rows["from_stricter_projects_not_shown"], json!(2), "the one without a record too");
        let text = ask(&format!("{id}-index"), "index")?["text"].as_str().unwrap_or_default().to_owned();
        assert!(!format!("{rows}{text}").contains("canary-8812") && !text.contains("by cost-2"), "{text}");
        assert!(text.contains("cheapest model first") && text.contains("4 more entries") && text.contains("2 not shown"), "{text}");
    }
    let memory_index::SessionIndex::Read(first) = memory_index::session_index(&tx, RUN)? else { anyhow::bail!("no index") };
    assert!(!first.body.contains("canary-8812"), "the index of a new session is the same: {}", first.body);
    // The stricter project reads its own and the weaker one's. The one without a record is held to the strictest rule,
    // and that stops the company behind this run's model.
    bind(&closed)?;
    assert_eq!(ask("own", "pressure")?["entries"].as_array().map(Vec::len), Some(2));
    // A list that says nothing opens nothing.
    std::fs::write(home.join("project-rules.json"), "{}")?;
    assert_eq!(ask("broken", "pressure")?["entries"], json!([]));
    Ok(())
}

/// SUB-1520: a record that is there and says nothing makes its entry Local only, and the person reads which entry it is.
/// An old entry without a record stays private while no project has a stricter rule.
#[test]
fn an_entry_whose_record_cannot_be_read_counts_as_local_only() -> Result<()> {
    let mut f = fixture("origin-damaged", GRANTED)?;
    let home = f.dir.canonicalize()?;
    let (here, records) = (home.join("here"), home.join("memory-origins"));
    for dir in [&here, &records] {
        std::fs::create_dir(dir)?;
    }
    let digest = format!("{:x}", Sha256::digest(std::fs::read(home.join("memory/pressure/cost-2.md"))?));
    let record = records.join(format!("{digest}.json"));
    std::fs::write(home.join("memory/MEMORY.md"), "# Shared user memory index\n\n\
        - pressure/cost-1 · decision · Cost: cheapest model first @01234567\n\
        - pressure/cost-2 · decision · canary-8812 @01234567\n")?;
    let tx = f.db.transaction()?;
    set_pack(&tx, "pressure", true, 1)?;
    tx.execute("INSERT INTO binding VALUES(1, ?)", [here.to_str().context("workspace")?])?;
    let ask = |id: &str, source: &str| -> Result<Value> {
        output(&dispatch(&tx, f.cause, id, &json!({"source": source}).to_string())?)
    };
    let told = || -> Result<Vec<String>> {
        let mut rows = tx.prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?;
        Ok(rows.query_map(params![RUN, crate::project_file_notice::KIND], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
    };
    assert_eq!(ask("old", "pressure")?["entries"].as_array().map(Vec::len), Some(3), "no entry has a record");
    assert!(told()?.is_empty());
    std::os::unix::fs::symlink(records.join("gone"), &record)?;
    assert_eq!(ask("link", "pressure")?["entries"].as_array().map(Vec::len), Some(2), "a link that leads nowhere");
    std::fs::remove_file(&record)?;
    for (index, damage) in ["{}", "", r#"{"schema":"synth-memory-origin/v1","projects":[]}"#,
        r#"{"schema":"synth-memory-origin/v1","projects":["notes"]}"#].iter().enumerate() {
        std::fs::write(&record, damage)?;
        let rows = ask(&format!("rows-{index}"), "pressure")?;
        assert_eq!(rows["entries"].as_array().map(Vec::len), Some(2), "{damage}: {rows}");
        assert_eq!(rows["from_stricter_projects_not_shown"], json!(1));
        let text = ask(&format!("index-{index}"), "index")?.to_string();
        assert!(text.contains("cheapest model first") && text.contains("1 not shown"), "{text}");
        assert!(!format!("{rows}{text}").contains("cost-2 ·"), "the agent does not read the name");
    }
    let memory_index::SessionIndex::Read(first) = memory_index::session_index(&tx, RUN)? else { anyhow::bail!("no index") };
    assert!(!first.body.contains("canary-8812"), "{}", first.body);
    let row: Value = serde_json::from_str(&told()?.join(""))?;
    assert_eq!(row, json!({"file": "pressure/cost-2", "code": "project_file_origin_unreadable"}), "one row, however often it is asked");
    Ok(())
}

/// The yes to a model in one project does not cover the private notes of another. The entry is shown once the person gave
/// that model a yes there, and from then on each request names the project.
#[test]
fn a_private_entry_needs_the_yes_of_its_own_project_for_the_models_of_the_run() -> Result<()> {
    let mut f = fixture("origin-yes", GRANTED)?;
    let home = f.dir.canonicalize()?;
    let (here, there) = (home.join("here"), home.join("there"));
    for dir in [&here, &there, &home.join("memory-origins")] {
        std::fs::create_dir(dir)?;
    }
    for (file, project) in [("cost-1", &here), ("cost-2", &there), ("papercut-1", &here)] {
        let digest = format!("{:x}", Sha256::digest(std::fs::read(home.join(format!("memory/pressure/{file}.md")))?));
        std::fs::write(home.join(format!("memory-origins/{digest}.json")),
            json!({"schema": "synth-memory-origin/v1", "projects": [project]}).to_string())?;
    }
    let allow = |project: &Path, companies: &[&str]| {
        std::fs::write(home.join("model-access.json"), json!({"schema": "synth-model-access/v1", "allowed": [
            {"project": project, "provider": "inkling-2-mini", "model": "inkling-2-mini", "companies": companies, "since": "now"}]}).to_string())
    };
    let all = ["synth", "openrouter", "prime-intellect"];
    let tx = f.db.transaction()?;
    set_pack(&tx, "pressure", true, 1)?;
    tx.execute("INSERT INTO binding VALUES(1, ?)", [here.to_str().context("workspace")?])?;
    let shown = |id: &str| -> Result<Option<usize>> {
        Ok(output(&dispatch(&tx, f.cause, id, r#"{"source":"pressure"}"#)?)?["entries"].as_array().map(Vec::len))
    };
    assert_eq!(shown("lab")?, Some(3), "a lab gets private text without a question");
    // One agent on a host is enough: what the others read reaches it.
    tx.execute("UPDATE profiles SET config=replace(config, '\"side\":\"chatgpt-subscription\"', '\"side\":\"inkling-2-mini\"')", [])?;
    allow(&here, &all)?;
    assert_eq!(shown("yes-here")?, Some(2));
    allow(&there, &["synth"])?;
    assert_eq!(shown("other-companies")?, Some(2));
    allow(&there, &all)?;
    assert_eq!(shown("yes-there")?, Some(3));
    assert_eq!(crate::read_projects::of(&tx, RUN)?, [there].into());
    Ok(())
}
