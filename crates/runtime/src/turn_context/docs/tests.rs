//! Context docs through the real step request builder (SYN-6435/SYN-6432).
use super::*;
use crate::step_loop::{StepJournal, StepTransport, drive_cancellable};
use crate::step_receipt::StepReceipt;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};
use std::sync::Mutex;

const RUN: &str = "context-run";

struct Fixture {
    dir: PathBuf,
    db: Mutex<Connection>,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[derive(Serialize)]
struct Empty {}

fn fixture(label: &str) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!(
        "turn-context-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(dir.join("state"))?;
    let mut db = crate::journal::open(&dir.join("state"))?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults().map_err(|refusal| anyhow::anyhow!(refusal.code()))?;
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    tx.commit()?;
    Ok(Fixture { dir, db: Mutex::new(db), cause })
}

fn with<R>(fixture: &Fixture, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
    let mut db = fixture.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    work(&mut db)
}

/// Open turn `turn` of `actor` and record its docs, as `step_turn_started` does.
fn start(fixture: &Fixture, turn: &str, actor: &str) -> Result<()> {
    with(fixture, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![RUN, turn, actor, fixture.cause])?;
        record(&tx, RUN, turn)?;
        tx.commit()?;
        Ok(())
    })
}

/// Bind the workspace target to `<fixture>/workspace` and write `rel` there.
fn workspace_doc(fixture: &Fixture, rel: &str, body: &str) -> Result<()> {
    let root = fixture.dir.join("workspace");
    std::fs::create_dir_all(root.join(rel).parent().context("doc_parent")?)?;
    std::fs::write(root.join(rel), body)?;
    with(fixture, |db| {
        db.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [root.to_str().context("utf8")?])?;
        Ok(())
    })
}

/// Records every request the real step loop builds; each step finishes with no calls.
struct Capture(Vec<String>);

impl StepTransport for Capture {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        self.0.push(request.get().to_owned());
        let step = self.0.len() - 1;
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"done","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

#[derive(Deserialize)]
struct SentRequest {
    role: String,
    instructions: String,
    tool_choice: String,
    max_output_tokens: u32,
}

/// The first request the real builder sends for `actor`'s turn.
async fn first_request(fixture: &Fixture, turn: &str, actor: &str) -> Result<SentRequest> {
    start(fixture, turn, actor)?;
    let (role, instructions) = with(fixture, |db| {
        let role = crate::step_surface::run_step_role(db, RUN, actor)?;
        Ok((role, super::instructions(db, RUN, turn, role)?))
    })?;
    let owned = crate::step_surface::step_turn(RUN, turn, actor, role, &instructions, "Context fixture", fixture.cause)?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut capture = Capture(Vec::new());
    drive_cancellable(&fixture.db, &registry, &owned.view(), &mut capture, &|| false).await?;
    let first = capture.0.first().context("no step request sent")?;
    Ok(serde_json::from_str(first)?)
}

/// The source checkout the test binary was built from (tests only; the runtime never reads it).
const CHECKOUT: &str = env!("CARGO_MANIFEST_DIR");

fn checkout_file(rel: &str) -> PathBuf {
    let direct = Path::new(CHECKOUT).join(rel);
    if direct.exists() {
        direct
    } else {
        Path::new(CHECKOUT).join("../../python/src").join(rel)
    }
}

fn pack(rel: &str) -> Result<String> {
    Ok(std::fs::read_to_string(checkout_file(rel))?.trim_end().to_owned())
}

fn section(kind: &str, role: &str, rel: &str) -> Result<String> {
    Ok(format!("\n\n<{kind} role=\"{role}\" path=\"{rel}\">\n{}\n</{kind}>", pack(rel)?))
}

/// A side agent's playbook section: the `agent.playbook/<agent>` document, seeded from the pack.
fn playbook_section(agent: &str) -> Result<String> {
    let body = pack(&format!("synth_code_plugins/subagents/playbooks/{agent}.md"))?;
    Ok(format!("\n\n<playbook role=\"{agent}\" path=\"agent.playbook/{agent}\">\n{body}\n</playbook>"))
}

/// Golden: each role's assembled context, as the step request carries it.
#[tokio::test]
async fn each_role_gets_its_doc_and_side_agents_their_playbook() -> Result<()> {
    let fixture = fixture("golden")?;
    let core = first_request(&fixture, "t-core", "core").await?;
    assert_eq!(core.role, "core");
    assert_eq!(core.instructions, format!("{}{}", STEP_INSTRUCTIONS, section("role_doc", "core", "agents/core.md")?));

    with(&fixture, |db| {
        db.execute(
            "INSERT INTO nodes VALUES(?,'worker-1','core','[\"worker-1\",\"subagent\",\"fixture goal\"]',1,?,'open',NULL)",
            params![RUN, fixture.cause],
        )?;
        Ok(())
    })?;
    let delegate = first_request(&fixture, "t-sub", "worker-1").await?;
    assert_eq!(delegate.role, "delegate");
    assert_eq!(
        delegate.instructions,
        format!("{}{}", STEP_INSTRUCTIONS, section("role_doc", "subagent", "agents/subagent.md")?)
    );

    for agent in ["manager", "advisor", "visualizer"] {
        let side = first_request(&fixture, &format!("t-{agent}"), agent).await?;
        assert_eq!(side.role, "side", "{agent}");
        assert_eq!(
            side.instructions,
            format!(
                "{}{}{}",
                SIDE_STEP_INSTRUCTIONS,
                section("role_doc", agent, &format!("agents/{agent}.md"))?,
                playbook_section(agent)?
            ),
            "{agent}"
        );
        // The turn records the journal revision it read (seeded on first use).
        let docs = with(&fixture, |db| recorded(db, RUN, &format!("t-{agent}")))?;
        assert_eq!((docs[1].kind, docs[1].revision, docs[1].state.as_str()), (DocKind::Playbook, Some(1), "used"), "{agent}");
        assert_eq!(side.max_output_tokens, engine_core::limits::STEP_OUTPUT_TOKENS, "{agent}");
    }

    // Today's paired-grade advisory step (`side`) keeps its tool-less, capped shape and reads
    // the Advisor's docs through the profile alias `[temper.roles.advisor] actors = ["side"]`
    // (removing the alias records `context_doc_not_configured` twice and sends the bare preamble).
    let side = first_request(&fixture, "t-side", "side").await?;
    assert_eq!(
        side.instructions,
        format!(
            "{}{}{}",
            SIDE_STEP_INSTRUCTIONS,
            section("role_doc", "advisor", "agents/advisor.md")?,
            playbook_section("advisor")?
        )
    );
    assert_eq!(side.tool_choice, "none");
    assert_eq!(side.max_output_tokens, 12_288);
    let aliased = with(&fixture, |db| recorded(db, RUN, "t-side"))?;
    assert_eq!(aliased.iter().map(|doc| (doc.role.as_str(), doc.state.as_str())).collect::<Vec<_>>(), [("advisor", "used"); 2]);
    Ok(())
}

/// Each turn records the sha256 of the doc body it used; a revised doc changes the next turn's
/// record while a recorded turn still renders the body it started with (byte-identical rebuild).
#[tokio::test]
async fn recorded_sha_follows_the_doc_and_a_started_turn_keeps_its_revision() -> Result<()> {
    let fixture = fixture("revision")?;
    workspace_doc(&fixture, "agents/core.md", "core doc v1\n")?;
    start(&fixture, "t1", "core")?;
    workspace_doc(&fixture, "agents/core.md", "core doc v2\n")?;
    start(&fixture, "t2", "core")?;
    let (first, second) = with(&fixture, |db| Ok((recorded(db, RUN, "t1")?, recorded(db, RUN, "t2")?)))?;
    let sha = |body: &str| format!("{:x}", Sha256::digest(body.as_bytes()));
    assert_eq!(first[0].sha256.as_deref(), Some(sha("core doc v1\n").as_str()));
    assert_eq!(second[0].sha256.as_deref(), Some(sha("core doc v2\n").as_str()));
    assert_eq!((first[0].role.as_str(), first[0].path.as_deref(), first[0].state.as_str()), ("core", Some("agents/core.md"), "used"));
    let replay = with(&fixture, |db| super::instructions(db, RUN, "t1", StepRole::Core))?;
    assert!(replay.ends_with("core doc v1\n</role_doc>"), "{replay}");
    // Recording is once per turn: a restarted start keeps the first revision.
    with(&fixture, |db| {
        let tx = db.transaction()?;
        record(&tx, RUN, "t1")?;
        tx.commit()?;
        Ok(())
    })?;
    assert_eq!(with(&fixture, |db| recorded(db, RUN, "t1"))?, first);
    Ok(())
}

/// A workspace `synth-code.toml`: the shipped policy with core's doc keys replaced by `core_keys`.
fn workspace_policy(fixture: &Fixture, core_keys: &str) -> Result<()> {
    let shipped = SHIPPED_POLICY.replacen("context_doc = \"agents/core.md\"\n", core_keys, 1);
    anyhow::ensure!(shipped != SHIPPED_POLICY, "shipped core context_doc line moved");
    Ok(std::fs::write(fixture.dir.join("state").join("synth-code.toml"), shipped)?)
}

/// A doc that resolves nowhere is the named absence `context_doc_missing`; the turn still runs.
#[tokio::test]
async fn a_missing_doc_is_a_typed_absence_and_the_turn_runs() -> Result<()> {
    let fixture = fixture("missing")?;
    workspace_policy(&fixture, "context_doc = \"agents/absent.md\"\n")?;
    let request = first_request(&fixture, "t-missing", "core").await?;
    assert_eq!(request.instructions, STEP_INSTRUCTIONS);
    let docs = with(&fixture, |db| recorded(db, RUN, "t-missing"))?;
    assert_eq!(
        docs,
        [RecordedDoc {
            kind: DocKind::RoleDoc,
            role: "core".into(),
            path: Some("agents/absent.md".into()),
            sha256: None,
            state: "context_doc_missing".into(),
            revision: None,
        }]
    );
    Ok(())
}

/// `context_doc_required = true` turns the absence into the typed refusal `context_doc_missing`.
#[test]
fn a_required_missing_doc_refuses_the_turn() -> Result<()> {
    let fixture = fixture("required")?;
    workspace_policy(&fixture, "context_doc = \"agents/absent.md\"\ncontext_doc_required = true\n")?;
    let Err(error) = start(&fixture, "t-required", "core") else {
        anyhow::bail!("a required doc must refuse");
    };
    assert!(format!("{error:#}").contains("context_doc_missing"), "{error:#}");
    Ok(())
}

/// The workspace target wins over the shipped pack.
#[test]
fn the_workspace_doc_wins_over_the_pack() -> Result<()> {
    let fixture = fixture("order")?;
    workspace_doc(&fixture, "agents/core.md", "workspace core\n")?;
    let roots = with(&fixture, |db| DocRoots::of(db))?;
    let DocLookup::Found { origin, body, .. } = roots.lookup(Some("agents/core.md"))? else {
        anyhow::bail!("core doc must resolve");
    };
    assert_eq!((origin, body.as_str()), (DocOrigin::Workspace, "workspace core\n"));
    assert!(matches!(roots.lookup(Some("agents/manager.md"))?, DocLookup::Found { origin: DocOrigin::Pack, .. }));
    Ok(())
}

/// Every `context_doc` and `playbook` the shipped policy names is in the compiled-in pack, byte
/// for byte the checkout file, and nothing else is: an installed runtime has every shipped doc.
#[test]
fn the_shipped_policy_docs_are_all_compiled_in() -> Result<()> {
    let policy: Policy = toml::from_str(SHIPPED_POLICY)?;
    let mut named: Vec<String> = policy
        .temper
        .roles
        .into_values()
        .flat_map(|docs| [docs.context_doc, docs.playbook])
        .flatten()
        .collect();
    named.sort();
    let mut shipped: Vec<String> = super::super::shipped_docs::paths().map(str::to_owned).collect();
    shipped.sort();
    assert_eq!(shipped, named, "the pack must hold exactly the docs synth-code.toml names");
    for path in &shipped {
        let on_disk = std::fs::read_to_string(checkout_file(path))?;
        assert_eq!(super::super::shipped_docs::body(path), Some(on_disk.as_str()), "{path}");
    }
    Ok(())
}

/// The pack resolves with no checkout to read: the workspace is an empty dir outside the repo.
/// `docs/engine-v2/evidence/sa14-docpath/` runs this test under a macOS sandbox that denies every
/// read of the checkout's `agents/` and `synth_code_plugins/`, which fails the old disk pack root.
#[test]
fn shipped_docs_resolve_without_the_source_checkout() -> Result<()> {
    let fixture = fixture("relocated")?;
    let empty = fixture.dir.join("empty-workspace");
    std::fs::create_dir_all(&empty)?;
    with(&fixture, |db| {
        db.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [empty.to_str().context("utf8")?])?;
        Ok(())
    })?;
    let roots = with(&fixture, |db| DocRoots::of(db))?;
    for path in super::super::shipped_docs::paths() {
        let DocLookup::Found { origin, body, .. } = roots.lookup(Some(path))? else {
            anyhow::bail!("shipped doc {path} must resolve without the checkout");
        };
        assert_eq!(origin, DocOrigin::Pack, "{path}");
        assert!(!body.trim().is_empty(), "{path}");
    }
    assert_eq!(
        roots.lookup(Some("agents/absent.md"))?,
        DocLookup::Missing { path: Some("agents/absent.md".into()), reason: MissingReason::NotFound }
    );
    Ok(())
}

/// The one playbook seam: a source supplies the revision; only side agents read one.
#[test]
fn a_playbook_source_supplies_the_side_playbook() -> Result<()> {
    struct Store;
    impl PlaybookSource for Store {
        fn current(
            &self,
            _tx: &Transaction,
            _at: ReadAt<'_>,
            agent: &str,
        ) -> Result<Result<crate::playbooks::Playbook, PlaybookRefusal>> {
            Ok(Ok(crate::playbooks::Playbook { agent: agent.into(), revision: 7, body: "rev 7".into() }))
        }
    }
    let fixture = fixture("seam")?;
    let at = ReadAt { run: RUN, cause: fixture.cause, turn: None };
    let (side, core) = with(&fixture, |db| {
        let tx = db.transaction()?;
        Ok((resolve(&tx, at, StepRole::Side, "manager", &Store)?, resolve(&tx, at, StepRole::Core, "core", &Store)?))
    })?;
    assert_eq!(side.len(), 2);
    assert!(matches!(&side[1].lookup, DocLookup::Found { body, origin: DocOrigin::Journal { revision: 7 }, .. } if body == "rev 7"));
    assert_eq!(core.len(), 1, "only side agents read a playbook");
    Ok(())
}

/// A revised playbook reaches the next turn; the started turn keeps the revision it recorded.
#[test]
fn the_next_turn_reads_the_current_playbook_revision() -> Result<()> {
    let fixture = fixture("playbook-rev")?;
    start(&fixture, "t1", "manager")?;
    with(&fixture, |db| {
        let tx = db.transaction()?;
        let body = format!("{}\n- lesson\n", pack("synth_code_plugins/subagents/playbooks/manager.md")?);
        crate::playbooks::store::write(
            &tx, RUN, "manager", &body, crate::playbooks::store::Author::Agent("manager"),
            crate::playbooks::store::Operation::Lesson, fixture.cause, None,
        )?;
        tx.commit()?;
        Ok(())
    })?;
    start(&fixture, "t2", "manager")?;
    let (first, second) = with(&fixture, |db| Ok((recorded(db, RUN, "t1")?, recorded(db, RUN, "t2")?)))?;
    // Guard: `record` writes `turn_context_playbooks` from the journal revision.
    assert_eq!((first[1].revision, second[1].revision), (Some(1), Some(2)));
    assert_ne!(first[1].sha256, second[1].sha256);
    let replay = with(&fixture, |db| super::instructions(db, RUN, "t1", StepRole::Side))?;
    assert!(!replay.contains("- lesson"), "a started turn renders the revision it recorded");
    Ok(())
}

/// SYN-6247: MEMORY.md is read once at session start, journaled with its commit, then reused.
#[test]
fn memory_index_is_fixed_at_session_start_and_read_once() -> Result<()> {
    let fixture = fixture("memory-index")?;
    let memory = fixture.dir.join("memory");
    std::fs::create_dir_all(memory.join(".git/refs/heads"))?;
    std::fs::write(memory.join(".git/HEAD"), "ref: refs/heads/main\n")?;
    std::fs::write(memory.join(".git/refs/heads/main"), "abc123\n")?;
    std::fs::write(memory.join("MEMORY.md"), "# Memory index\n- tanha/cost · standard · Cheap first @abc12345\n")?;
    crate::turn_context::memory_index::TEST_ROOT.with(|root| *root.borrow_mut() = Some(memory.clone()));
    let first = with(&fixture, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![RUN, "m1", "core", fixture.cause])?;
        let read = record(&tx, RUN, "m1")?;
        tx.commit()?;
        Ok(read)
    })?;
    let read = first.context("first core turn journals the read")?;
    assert_eq!((read.store, read.id, read.commit.as_str()), ("memory", "MEMORY", "abc123"));
    assert_eq!(read.path, memory.join("MEMORY.md").display().to_string());
    std::fs::write(memory.join("MEMORY.md"), "# changed mid-session\n")?;
    let second = with(&fixture, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![RUN, "m2", "core", fixture.cause])?;
        let read = record(&tx, RUN, "m2")?;
        tx.commit()?;
        Ok(read)
    })?;
    crate::turn_context::memory_index::TEST_ROOT.with(|root| *root.borrow_mut() = None);
    assert!(second.is_none(), "later turns reuse the session-start read");
    let text = with(&fixture, |db| instructions(db, RUN, "m2", StepRole::Core))?;
    assert!(text.contains("<memory_index role=\"core\""), "{text}");
    assert!(text.contains("Cheap first") && !text.contains("changed mid-session"), "{text}");
    Ok(())
}
