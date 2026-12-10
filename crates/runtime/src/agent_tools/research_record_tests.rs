//! Unit tests for the SYN-6638 native Advisor research-record hook:
//! `memory` gating (per-run pack settings and persisted preference), byte-identical baseline when
//! disabled or absent/empty/all-withdrawn, tx-safe brief snapshot matching Python 3.12's
//! `ResearchRecordStore` / `format_advisor_brief` byte-for-byte, fail-closed handling for
//! symlinked/corrupt/tampered/diverged/world-writable stores, and bounded `research_record_*`
//! subprocess dispatch (argv/stdin contract, replay via `once`, typed Python error envelopes,
//! oversize argument/output caps, and timeout kill+reap).

use super::*;
use std::ffi::OsString;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction, params};
use serde::Serialize;
use serde_json::json;

use crate::journal::append_explicit;
use crate::pack_activation::{PREFERENCE_FILENAME, PREFERENCE_SCHEMA, TEST_PREFERENCE_DIR};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::step_loop::StepRole;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use crate::turn_context::docs::{self, DocKind};
use crate::turn_context::memory_index::TEST_ROOT;

#[expect(
    clippy::disallowed_types,
    reason = "tests inspect JSON tool outputs and fixture records at the wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "research-record-run";
const TURN: &str = "turn-1";
const BASELINE_ADVISOR_TOOLS: &[&str] = &[
    "queue_to",
    "notify_user",
    "read_journal",
    "schedule_wake",
    "cancel_wake",
    "finish_review",
    "monitor_create",
    "monitor_update",
    "monitor_delete",
    "monitor_list",
    "playbook_append_lesson",
    "playbook_revise",
    "playbook_rollback",
    "hillclimb_read",
    "glyph_summarize",
    "hillclimb_evidence",
    "memory_read",
];

/// Golden `records.jsonl` emitted by `synth_code.research_record.ResearchRecordStore`:
/// seq 1 finding (Unicode title + newline claim + commit_sha), seq 2 dead_end, seq 3 withdrawal
/// of seq 2, seq 4 walkthrough (sorts ahead of finding by weight bonus).
const GOLDEN_RECORDS_JSONL: &str = concat!(
    r#"{"author_role":"advisor","build":{"commit_sha":"abcdef1234567890","wheel_sha256":null},"citations":[{"artifact_ref":"hc://run-101/metrics.json","artifact_sha256":null,"excerpt_hash":null,"revision":null,"run_id":"run-101","trial_id":null}],"claim":"LR 3e-4 converged cleanly;\n1e-3 diverged after step 200.","created_at_utc":"2026-12-09T12:00:00Z","entities":[],"entry_digest_sha256":"0a8c02e849b1ea560980a605a1a5d53823246e15827507af23c86c2c65059350","entry_id":"rr-0a8c02e849b1ea56","evidence_status":null,"idempotency_key":null,"kind":"finding","project_id":"craftax-mlx","redacted_kinds":[],"schema":"synth.research-record.v1","seq":1,"session_id":"sess-1","supersedes_entry_id":null,"tags":["ppo"],"target_digest":null,"target_entry_id":null,"title":"LR stability threshold \u2014 caf\u00e9 check","walkthrough_digest_sha256":null,"withdrawal_reason":null}"#,
    "\n",
    r#"{"author_role":"advisor","build":{"commit_sha":null,"wheel_sha256":null},"citations":[{"artifact_ref":"hc://run-100/log.json","artifact_sha256":null,"excerpt_hash":null,"revision":null,"run_id":"run-100","trial_id":null}],"claim":"Superseded hypothesis.","created_at_utc":"2026-12-09T12:00:00Z","entities":[],"entry_digest_sha256":"f34735e71191f6ec325b686998b76e2d4e5779cdf3504e5c95feed7c17e18060","entry_id":"rr-f34735e71191f6ec","evidence_status":null,"idempotency_key":null,"kind":"dead_end","project_id":"craftax-mlx","redacted_kinds":[],"schema":"synth.research-record.v1","seq":2,"session_id":"sess-1","supersedes_entry_id":null,"tags":[],"target_digest":null,"target_entry_id":null,"title":"Withdrawn dead end","walkthrough_digest_sha256":null,"withdrawal_reason":null}"#,
    "\n",
    r#"{"author_role":"advisor","build":{"commit_sha":null,"wheel_sha256":null},"citations":[],"claim":"obsolete run","created_at_utc":"2026-12-09T12:00:00Z","entities":[],"entry_digest_sha256":"3b4ffd74e624ebdad014047dbc62f24ea9bf22d77a83fdc5c4fb8dcac6c02fcc","entry_id":"rr-3b4ffd74e624ebda","evidence_status":null,"idempotency_key":null,"kind":"withdrawal","project_id":"craftax-mlx","redacted_kinds":[],"schema":"synth.research-record.v1","seq":3,"session_id":"sess-1","supersedes_entry_id":null,"tags":[],"target_digest":"f34735e71191f6ec325b686998b76e2d4e5779cdf3504e5c95feed7c17e18060","target_entry_id":"rr-f34735e71191f6ec","title":"Withdraw rr-f34735e71191f6ec","walkthrough_digest_sha256":null,"withdrawal_reason":"obsolete run"}"#,
    "\n",
    r#"{"author_role":"advisor","build":{"commit_sha":null,"wheel_sha256":null},"citations":[{"artifact_ref":"glyph://run-101/summary.md","artifact_sha256":null,"excerpt_hash":null,"revision":null,"run_id":"run-101","trial_id":null}],"claim":"Walkthrough sorts ahead of finding due to weight bonus.","created_at_utc":"2026-12-09T12:00:00Z","entities":[],"entry_digest_sha256":"8887a2b1929c7ed2fff077424ccff8c89a653ccd6a4b7e409a5677043f4371e6","entry_id":"rr-8887a2b1929c7ed2","evidence_status":null,"idempotency_key":null,"kind":"walkthrough","project_id":"craftax-mlx","redacted_kinds":[],"schema":"synth.research-record.v1","seq":4,"session_id":"sess-1","supersedes_entry_id":null,"tags":[],"target_digest":null,"target_entry_id":null,"title":"Run 101 walkthrough","walkthrough_digest_sha256":null,"withdrawal_reason":null}"#,
    "\n",
);

const GOLDEN_INDEX_JSON: &str = r#"{"by_digest":{"0a8c02e849b1ea560980a605a1a5d53823246e15827507af23c86c2c65059350":"rr-0a8c02e849b1ea56","3b4ffd74e624ebdad014047dbc62f24ea9bf22d77a83fdc5c4fb8dcac6c02fcc":"rr-3b4ffd74e624ebda","8887a2b1929c7ed2fff077424ccff8c89a653ccd6a4b7e409a5677043f4371e6":"rr-8887a2b1929c7ed2","f34735e71191f6ec325b686998b76e2d4e5779cdf3504e5c95feed7c17e18060":"rr-f34735e71191f6ec"},"by_id":{"rr-0a8c02e849b1ea56":{"created_at_utc":"2026-12-09T12:00:00Z","digest_sha256":"0a8c02e849b1ea560980a605a1a5d53823246e15827507af23c86c2c65059350","kind":"finding","project_id":"craftax-mlx","seq":1,"session_id":"sess-1"},"rr-3b4ffd74e624ebda":{"created_at_utc":"2026-12-09T12:00:00Z","digest_sha256":"3b4ffd74e624ebdad014047dbc62f24ea9bf22d77a83fdc5c4fb8dcac6c02fcc","kind":"withdrawal","project_id":"craftax-mlx","seq":3,"session_id":"sess-1"},"rr-8887a2b1929c7ed2":{"created_at_utc":"2026-12-09T12:00:00Z","digest_sha256":"8887a2b1929c7ed2fff077424ccff8c89a653ccd6a4b7e409a5677043f4371e6","kind":"walkthrough","project_id":"craftax-mlx","seq":4,"session_id":"sess-1"},"rr-f34735e71191f6ec":{"created_at_utc":"2026-12-09T12:00:00Z","digest_sha256":"f34735e71191f6ec325b686998b76e2d4e5779cdf3504e5c95feed7c17e18060","kind":"dead_end","project_id":"craftax-mlx","seq":2,"session_id":"sess-1"}},"by_idempotency_key":{},"entry_count":4,"log_sha256":"bf9c76543098eba1cd7dbfcc9020c3daee2654ede7dce127291959ebbfafec13","schema":"synth.research-record-index.v1","superseded_by":{},"withdrawn_by":{"rr-f34735e71191f6ec":"rr-3b4ffd74e624ebda"}}"#;

const GOLDEN_BRIEF: &str = concat!(
    "# Research Record Brief (shown=2/2, withdrawn_count=1, superseded_count=0, rev=4:bf9c76543098)\n",
    "- [rr-8887a2b1929c7ed2 sha256:8887a2b1929c kind:walkthrough session:sess-1 status:active commit:unverified] Run 101 walkthrough: Walkthrough sorts ahead of finding due to weight bonus. (refs: run-101:glyph://run-101/summary.md)\n",
    "- [rr-0a8c02e849b1ea56 sha256:0a8c02e849b1 kind:finding session:sess-1 status:active commit:abcdef123456] LR stability threshold — café check: LR 3e-4 converged cleanly; 1e-3 diverged after step 200. (refs: run-101:hc://run-101/metrics.json)\n",
);

#[derive(Serialize)]
struct Empty {}

struct Fixture {
    dir: PathBuf,
    workspace: PathBuf,
    memory: PathBuf,
    user_state: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        TEST_ROOT.with(|cell| cell.borrow_mut().take());
        TEST_PREFERENCE_DIR.with(|cell| cell.borrow_mut().take());
        TEST_COMMAND.with(|cell| cell.borrow_mut().take());
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn fixture(label: &str, bind_workspace: bool) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!(
        "research-record-{label}-{}-{}",
        std::process::id(),
        SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
    ));
    let state = dir.join("state");
    let workspace = dir.join("workspace");
    let memory = dir.join("memory");
    let user_state = dir.join("user-state");
    std::fs::create_dir_all(&state)?;
    std::fs::create_dir_all(&workspace)?;
    std::fs::create_dir_all(&memory)?;
    TEST_ROOT.with(|cell| *cell.borrow_mut() = Some(memory.clone()));
    TEST_PREFERENCE_DIR.with(|cell| *cell.borrow_mut() = Some(user_state.clone()));
    TEST_COMMAND.with(|cell| cell.borrow_mut().take());
    let mut db = crate::journal::open(&state)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    if bind_workspace {
        tx.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [workspace.to_str().context("workspace utf8")?])?;
    }
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![RUN, TURN, "advisor", cause])?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults().map_err(|refusal| anyhow::anyhow!(refusal.code()))?;
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    #[cfg(feature = "public-edition")]
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(Fixture { dir, workspace, memory, user_state, db, cause })
}

fn record_dir_of(f: &Fixture) -> Result<PathBuf> {
    let canonical_ws = std::fs::canonicalize(&f.workspace)?;
    let canonical_mem = std::fs::canonicalize(&f.memory)?;
    let key = memory::project_key(&canonical_ws)?;
    Ok(canonical_mem.join("projects").join(key).join("research-record"))
}

fn seed_golden(f: &Fixture) -> Result<PathBuf> {
    let dir = record_dir_of(f)?;
    std::fs::create_dir_all(&dir)?;
    std::fs::write(dir.join("records.jsonl"), GOLDEN_RECORDS_JSONL)?;
    std::fs::write(dir.join("index.json"), GOLDEN_INDEX_JSON)?;
    Ok(dir)
}

fn set_echo_stub(counter_file: &Path) {
    let script = r#"
import json, sys
counter = sys.argv[1]
args = sys.argv[2:]
count = 0
try:
    with open(counter, "r") as fh:
        count = int(fh.read().strip() or "0")
except FileNotFoundError:
    pass
count += 1
with open(counter, "w") as fh:
    fh.write(str(count))
tool = args[args.index("--tool") + 1]
payload = json.loads(sys.stdin.read())
if payload.get("trigger_error"):
    print(json.dumps({"ok": False, "tool": tool, "error": {"code": "record_uncited_entry", "detail": "finding:requires_citations"}}))
    sys.exit(1)
print(json.dumps({"ok": True, "tool": tool, "result": {"count": count, "argv": args, "payload": payload}}))
"#;
    TEST_COMMAND.with(|cell| {
        *cell.borrow_mut() = Some(TestCommand {
            program: OsString::from("python3"),
            prefix_args: vec![OsString::from("-c"), OsString::from(script), counter_file.as_os_str().to_owned()],
            envs: Vec::new(),
            timeout: Duration::from_secs(5),
        });
    });
}

fn set_pack(tx: &Transaction, pack: &str, enabled: bool, cursor: i64) -> Result<()> {
    let effect = format!("pack-setting-{pack}-{cursor}");
    let target = format!("synth-plugin-{pack}.json");
    append_explicit(
        tx,
        RUN,
        "effect.proposed",
        1,
        json!({"effect": effect, "target": target}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("owner_proposal"),
            subject: SubjectId::Effect(&effect),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES(?,?,?,?,?,'succeeded',?)",
        params![RUN, effect, target, json!({"pack": pack, "enabled": enabled}).to_string(), "d", cursor],
    )?;
    Ok(())
}

fn step<'a>(actor: &'a str, cause: i64) -> StepContext<'a> {
    StepContext { run: RUN, identity: "research-record-run/turn-1", step: 0, turn: TURN, actor, cause }
}

fn dispatch(tx: &Transaction, cause: i64, actor: &str, id: &str, name: &str, args: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
        .dispatch(tx, &step(actor, cause), &ToolCall { call_id: id, name, arguments: args })
}

fn start_and_instructions(db: &mut Connection, cause: i64, turn: &str, actor: &str) -> Result<String> {
    let tx = db.transaction()?;
    tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![RUN, turn, actor, cause])?;
    docs::record(&tx, RUN, turn)?;
    tx.commit()?;
    docs::instructions(db, RUN, turn, StepRole::Side)
}

#[test]
fn memory_disabled_or_absent_record_leaves_advisor_tools_and_instructions_unchanged() -> Result<()> {
    let mut absent_fix = fixture("baseline-absent", true)?;
    let baseline = start_and_instructions(&mut absent_fix.db, absent_fix.cause, "t-absent", "advisor")?;
    let absent_docs = docs::recorded(&absent_fix.db, RUN, "t-absent")?;
    assert_eq!(absent_docs.iter().map(|d| d.kind).collect::<Vec<_>>(), [DocKind::RoleDoc, DocKind::Playbook]);

    // Empty `records.jsonl` also leaves Advisor instructions untouched.
    let empty_dir = record_dir_of(&absent_fix)?;
    std::fs::create_dir_all(&empty_dir)?;
    std::fs::write(empty_dir.join("records.jsonl"), "")?;
    assert_eq!(start_and_instructions(&mut absent_fix.db, absent_fix.cause, "t-empty", "advisor")?, baseline);

    // Per-run disable of both memory packs hides all research_record_* tools and suppresses the brief.
    let mut f = fixture("memory-disabled", true)?;
    seed_golden(&f)?;
    {
        let tx = f.db.transaction()?;
        set_pack(&tx, "pressure", false, 1)?;
        set_pack(&tx, "tanha", false, 2)?;
        assert_eq!(crate::agent_tools::side_tools(&tx, RUN, "advisor")?, BASELINE_ADVISOR_TOOLS);
        let offered: Vec<_> = ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
            .side_definitions(&tx, RUN, "advisor")?
            .into_iter()
            .map(|t| t.name)
            .collect();
        assert!(offered.iter().all(|name| !is_tool(name)), "{offered:?}");
        for name in TOOL_NAMES {
            assert_eq!(
                dispatch(&tx, f.cause, "advisor", "d1", name, "{}")?,
                refused(ToolRefusalCode::ToolNotGranted),
                "{name}"
            );
        }
        assert_eq!(
            dispatch_tool(&tx, &step("advisor", f.cause), &ToolCall { call_id: "d2", name: "research_record_summary", arguments: "{}" })?,
            refused(ToolRefusalCode::MemoryPackDisabled)
        );
        tx.commit()?;
    }
    assert_eq!(start_and_instructions(&mut f.db, f.cause, "t-off", "advisor")?, baseline);
    let recorded = docs::recorded(&f.db, RUN, "t-off")?;
    assert_eq!(recorded.iter().map(|d| d.kind).collect::<Vec<_>>(), [DocKind::RoleDoc, DocKind::Playbook]);

    // Disabling both memory packs via persisted side-agents-preference.json matches per-run disable.
    let mut pref_fix = fixture("pref-disabled", true)?;
    seed_golden(&pref_fix)?;
    std::fs::create_dir_all(&pref_fix.user_state)?;
    std::fs::write(
        pref_fix.user_state.join(PREFERENCE_FILENAME),
        json!({
            "schema": PREFERENCE_SCHEMA,
            "enabled": true,
            "disabled_packs": ["pressure", "tanha"],
            "updated_at": "2026-12-09T12:00:00Z",
            "app_version": "0.0.4",
            "updated_by": "owner"
        })
        .to_string(),
    )?;
    assert_eq!(start_and_instructions(&mut pref_fix.db, pref_fix.cause, "t-pref-off", "advisor")?, baseline);
    let tx = pref_fix.db.transaction()?;
    assert_eq!(crate::agent_tools::side_tools(&tx, RUN, "advisor")?, BASELINE_ADVISOR_TOOLS);
    Ok(())
}

#[test]
fn seeded_brief_matches_python_golden_is_snapshotted_and_isolated_to_advisor() -> Result<()> {
    let mut baseline_fix = fixture("snap-base", true)?;
    let baseline = start_and_instructions(&mut baseline_fix.db, baseline_fix.cause, "t0", "advisor")?;

    let mut f = fixture("snap-seeded", true)?;
    let store_dir = seed_golden(&f)?;
    let log_path = store_dir.join("records.jsonl");

    let first = start_and_instructions(&mut f.db, f.cause, "t1", "advisor")?;
    let expected_full = format!(
        "{baseline}\n\n<research_record role=\"advisor\" path=\"{}\">\n{}\n</research_record>",
        log_path.display(),
        GOLDEN_BRIEF.trim_end()
    );
    assert_eq!(first, expected_full);

    // Unchanged log/index on turn 2 reuses the recorded brief blob for the same revision.
    {
        let tx = f.db.transaction()?;
        assert!(matches!(
            crate::turn_context::research_record::session_brief(&tx, RUN)?,
            crate::turn_context::research_record::SessionBrief::Recorded { .. }
        ));
    }
    assert_eq!(start_and_instructions(&mut f.db, f.cause, "t2", "advisor")?, expected_full);
    assert_eq!(docs::recorded(&f.db, RUN, "t1")?[2].sha256, docs::recorded(&f.db, RUN, "t2")?[2].sha256);

    // Corrupting the log after turn 2 fails closed on turn 3 while leaving historical turn 1 intact.
    std::fs::remove_file(store_dir.join("index.json"))?;
    std::fs::write(&log_path, "{corrupt-after-snapshot}\n")?;
    assert_eq!(start_and_instructions(&mut f.db, f.cause, "t3", "advisor")?, baseline);
    assert_eq!(docs::recorded(&f.db, RUN, "t3")?[2].state, "research_record_corrupt");
    assert_eq!(docs::instructions(&f.db, RUN, "t1", StepRole::Side)?, expected_full);

    // Other side agents never receive the Advisor brief or research_record_* grants.
    let manager_instructions = start_and_instructions(&mut f.db, f.cause, "t-mgr", "manager")?;
    assert!(!manager_instructions.contains("<research_record"), "{manager_instructions}");
    let tx = f.db.transaction()?;
    let offered: Vec<_> = ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
        .side_definitions(&tx, RUN, "advisor")?
        .into_iter()
        .map(|t| t.name)
        .collect();
    for name in TOOL_NAMES {
        assert!(offered.contains(&name), "{name} missing from Advisor definitions");
        assert_eq!(dispatch(&tx, f.cause, "manager", "m1", name, "{}")?, refused(ToolRefusalCode::ToolNotGranted));
        assert_eq!(dispatch(&tx, f.cause, "visualizer", "v1", name, "{}")?, refused(ToolRefusalCode::ToolNotGranted));
        assert_eq!(dispatch(&tx, f.cause, "core", "c1", name, "{}")?, refused(ToolRefusalCode::ToolNotGranted));
    }
    Ok(())
}

#[test]
fn symlinked_corrupt_world_writable_and_diverged_stores_fail_closed() -> Result<()> {
    let mut baseline_fix = fixture("fail-base", true)?;
    let baseline = start_and_instructions(&mut baseline_fix.db, baseline_fix.cause, "t0", "advisor")?;

    // 1. Symlinked records.jsonl
    let mut sym = fixture("symlink-log", true)?;
    let store_dir = record_dir_of(&sym)?;
    std::fs::create_dir_all(&store_dir)?;
    let outside = sym.dir.join("outside.jsonl");
    std::fs::write(&outside, "")?;
    std::os::unix::fs::symlink(&outside, store_dir.join("records.jsonl"))?;
    assert_eq!(start_and_instructions(&mut sym.db, sym.cause, "t1", "advisor")?, baseline);
    let sym_docs = docs::recorded(&sym.db, RUN, "t1")?;
    assert_eq!(sym_docs[2].state, "research_record_symlink_rejected");
    assert!(sym_docs[2].sha256.is_none());
    {
        let tx = sym.db.transaction()?;
        let ToolDispatch::RefusedWith { code, refusal } = dispatch(&tx, sym.cause, "advisor", "s1", "research_record_summary", "{}")? else {
            anyhow::bail!("expected RefusedWith on symlinked records.jsonl");
        };
        assert_eq!(code, ToolRefusalCode::ResearchRecordRefused);
        assert_eq!(refusal.code, "record_symlink_rejected");
    }

    // 2. Symlinked research-record directory
    let mut sym_dir = fixture("symlink-dir", true)?;
    let target_dir = sym_dir.dir.join("elsewhere");
    std::fs::create_dir_all(&target_dir)?;
    let link_dir = record_dir_of(&sym_dir)?;
    std::fs::create_dir_all(link_dir.parent().context("parent")?)?;
    std::os::unix::fs::symlink(&target_dir, &link_dir)?;
    assert_eq!(start_and_instructions(&mut sym_dir.db, sym_dir.cause, "t1", "advisor")?, baseline);
    assert_eq!(docs::recorded(&sym_dir.db, RUN, "t1")?[2].state, "research_record_symlink_rejected");

    // 3. Corrupt JSONL line
    let mut corrupt = fixture("corrupt-log", true)?;
    let corrupt_dir = record_dir_of(&corrupt)?;
    std::fs::create_dir_all(&corrupt_dir)?;
    std::fs::write(corrupt_dir.join("records.jsonl"), "{not-valid-json}\n")?;
    assert_eq!(start_and_instructions(&mut corrupt.db, corrupt.cause, "t1", "advisor")?, baseline);
    assert_eq!(docs::recorded(&corrupt.db, RUN, "t1")?[2].state, "research_record_corrupt");

    // 4. Tampered digest
    let mut tampered = fixture("tampered-digest", true)?;
    let tampered_dir = seed_golden(&tampered)?;
    let log_path = tampered_dir.join("records.jsonl");
    let raw = std::fs::read_to_string(&log_path)?.replace("LR 3e-4 converged cleanly", "LR 9e-1 converged cleanly");
    std::fs::write(&log_path, raw)?;
    assert_eq!(start_and_instructions(&mut tampered.db, tampered.cause, "t1", "advisor")?, baseline);
    assert_eq!(docs::recorded(&tampered.db, RUN, "t1")?[2].state, "research_record_corrupt");

    // 5. Diverged index.json
    let mut diverged = fixture("diverged-index", true)?;
    let diverged_dir = seed_golden(&diverged)?;
    std::fs::write(
        diverged_dir.join("index.json"),
        r#"{"schema":"synth.research-record-index.v1","log_sha256":"0000000000000000000000000000000000000000000000000000000000000000","entry_count":0,"by_id":{},"by_digest":{},"by_idempotency_key":{},"withdrawn_by":{},"superseded_by":{}}"#,
    )?;
    assert_eq!(start_and_instructions(&mut diverged.db, diverged.cause, "t1", "advisor")?, baseline);
    assert_eq!(docs::recorded(&diverged.db, RUN, "t1")?[2].state, "research_record_corrupt");

    // 6. World-writable records.jsonl
    let mut writable = fixture("world-writable", true)?;
    let writable_dir = seed_golden(&writable)?;
    std::fs::set_permissions(writable_dir.join("records.jsonl"), std::fs::Permissions::from_mode(0o606))?;
    assert_eq!(start_and_instructions(&mut writable.db, writable.cause, "t1", "advisor")?, baseline);
    assert_eq!(docs::recorded(&writable.db, RUN, "t1")?[2].state, "research_record_unreadable");
    Ok(())
}

#[test]
fn dispatch_replays_once_maps_errors_and_enforces_caps_and_deadline() -> Result<()> {
    let mut unbound = fixture("unbound", false)?;
    {
        let tx = unbound.db.transaction()?;
        assert_eq!(
            dispatch(&tx, unbound.cause, "advisor", "u1", "research_record_summary", "{}")?,
            refused(ToolRefusalCode::RunOutOfScope)
        );
    }

    let mut f = fixture("bounds", true)?;
    let counter = f.dir.join("calls.txt");
    set_echo_stub(&counter);
    let store_dir = record_dir_of(&f)?;
    let tx = f.db.transaction()?;

    // Happy path sends scoped flags + verbatim stdin JSON and caches receipt for replay via `once`.
    let query_args = r#"{"tags":["ppo"],"limit":4}"#;
    let first = dispatch(&tx, f.cause, "advisor", "q1", "research_record_query", query_args)?;
    let second = dispatch(&tx, f.cause, "advisor", "q1", "research_record_query", query_args)?;
    assert_eq!(first, second);
    let ToolDispatch::Completed { output_json } = first else {
        anyhow::bail!("expected completed reply");
    };
    let parsed: WireJson = serde_json::from_str(&output_json)?;
    assert_eq!(parsed["output"]["count"], 1);
    assert_eq!(parsed["output"]["payload"], json!({"tags": ["ppo"], "limit": 4}));
    let argv = parsed["output"]["argv"].as_array().context("argv array")?;
    assert!(argv.iter().any(|item| item == &json!(store_dir.display().to_string())), "{argv:?}");
    assert!(argv.iter().any(|item| item == &json!(RUN)), "{argv:?}");
    assert!(argv.iter().any(|item| item == &json!("advisor")), "{argv:?}");

    // Typed error envelope from Python surfaces as ResearchRecordRefused without caching.
    let ToolDispatch::RefusedWith { code, refusal } = dispatch(&tx, f.cause, "advisor", "e1", "research_record_append", r#"{"trigger_error":true}"#)? else {
        anyhow::bail!("expected RefusedWith");
    };
    assert_eq!(code, ToolRefusalCode::ResearchRecordRefused);
    assert_eq!(refusal.code, "record_uncited_entry");
    assert_eq!(refusal.stage, "research_record_append");

    // Argument size cap and JSON object requirement fail closed before spawning.
    let huge = format!("{{\"text_query\":\"{}\"}}", "x".repeat(MAX_ARGS_BYTES));
    assert_eq!(
        dispatch(&tx, f.cause, "advisor", "b1", "research_record_query", &huge)?,
        refused(ToolRefusalCode::ToolArgumentsInvalid)
    );
    assert_eq!(
        dispatch(&tx, f.cause, "advisor", "b2", "research_record_query", "[]")?,
        refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    // Timeout kills and reaps hung subprocess and flags mutating calls as in doubt.
    TEST_COMMAND.with(|cell| {
        *cell.borrow_mut() = Some(TestCommand {
            program: OsString::from("python3"),
            prefix_args: vec![OsString::from("-c"), OsString::from("import time; time.sleep(5)")],
            envs: Vec::new(),
            timeout: Duration::from_millis(120),
        });
    });
    let started = Instant::now();
    let ToolDispatch::RefusedWith { code, refusal } = dispatch(&tx, f.cause, "advisor", "t1", "research_record_append", "{}")? else {
        anyhow::bail!("expected timeout refusal");
    };
    assert_eq!(code, ToolRefusalCode::ResearchRecordRefused);
    assert_eq!(refusal.code, "research_record_timeout");
    assert!(refusal.cause.contains("in doubt"), "{}", refusal.cause);
    assert!(started.elapsed() < Duration::from_secs(2));

    // Oversize stdout kills and reaps and refuses typed.
    TEST_COMMAND.with(|cell| {
        *cell.borrow_mut() = Some(TestCommand {
            program: OsString::from("python3"),
            prefix_args: vec![OsString::from("-c"), OsString::from("import sys; sys.stdout.write('x' * 200000)")],
            envs: Vec::new(),
            timeout: Duration::from_secs(5),
        });
    });
    let ToolDispatch::RefusedWith { code, refusal } = dispatch(&tx, f.cause, "advisor", "o1", "research_record_query", "{}")? else {
        anyhow::bail!("expected oversize refusal");
    };
    assert_eq!(code, ToolRefusalCode::ResearchRecordRefused);
    assert_eq!(refusal.code, "research_record_output_oversize");
    Ok(())
}

const BRIDGE_BOOTSTRAP: &str = concat!(
    "import os, runpy, sys, types; ",
    "root = sys.argv.pop(1); ",
    "sys.path.insert(0, root); ",
    "sc = types.ModuleType('synth_code'); sc.__path__ = [os.path.join(root, 'synth_code')]; ",
    "mem = types.ModuleType('synth_code.memory'); mem.__path__ = [os.path.join(root, 'synth_code', 'memory')]; ",
    "sys.modules['synth_code'] = sc; sys.modules['synth_code.memory'] = mem; ",
    "sys.argv[0] = 'synth_code.research_record_tools'; ",
    "runpy.run_module('synth_code.research_record_tools', run_name='__main__', alter_sys=True)"
);

fn resolve_python_for_bridge() -> Result<(OsString, PathBuf)> {
    let cwd_py = std::env::current_dir()?.join("python");
    let manifest_py = std::env::var_os("CARGO_MANIFEST_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")))
        .join("python");
    let python_root = if cwd_py.join("synth_code/research_record_tools.py").is_file() {
        cwd_py
    } else if manifest_py.join("synth_code/research_record_tools.py").is_file() {
        manifest_py
    } else {
        anyhow::bail!(
            "missing synth_code/research_record_tools.py (cwd={}, manifest={})",
            cwd_py.display(),
            manifest_py.display()
        );
    };
    let mut candidates: Vec<OsString> = Vec::new();
    if let Some(env_py) = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").filter(|v| !v.is_empty()) {
        candidates.push(env_py);
    }
    candidates.extend(["python3.12", "python3.13", "python3.11", "python3"].into_iter().map(OsString::from));
    let mut notes = Vec::new();
    for candidate in candidates {
        match Command::new(&candidate)
            .args(["-c", BRIDGE_BOOTSTRAP])
            .arg(&python_root)
            .arg("schemas")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
        {
            Ok(out) if out.status.success() => return Ok((candidate, python_root)),
            Ok(out) => notes.push(format!(
                "{}: exit={:?} stderr={}",
                candidate.to_string_lossy(),
                out.status.code(),
                String::from_utf8_lossy(&out.stderr).trim()
            )),
            Err(error) => notes.push(format!("{}: {error}", candidate.to_string_lossy())),
        }
    }
    anyhow::bail!("no compatible python3 for research_record_tools: {}", notes.join("; "))
}

fn set_real_python_bridge() -> Result<()> {
    let (program, python_root) = resolve_python_for_bridge()?;
    TEST_COMMAND.with(|cell| {
        *cell.borrow_mut() = Some(TestCommand {
            program,
            prefix_args: vec![
                OsString::from("-c"),
                OsString::from(BRIDGE_BOOTSTRAP),
                python_root.into_os_string(),
            ],
            envs: vec![(OsString::from("PYTHONDONTWRITEBYTECODE"), OsString::from("1"))],
            timeout: Duration::from_secs(10),
        });
    });
    Ok(())
}

fn dispatch_json(tx: &Transaction, cause: i64, id: &str, tool: &str, args: &WireJson) -> Result<WireJson> {
    let raw = serde_json::to_string(args)?;
    let outcome = dispatch(tx, cause, "advisor", id, tool, &raw)?;
    let ToolDispatch::Completed { output_json } = outcome else {
        anyhow::bail!("expected Completed for {tool}/{id}, got {outcome:?}");
    };
    let parsed: WireJson = serde_json::from_str(&output_json)?;
    Ok(parsed["output"].clone())
}

fn sample_walkthrough_args(title: &str, observed: f64, revision: &str) -> WireJson {
    json!({
        "walkthrough": {
            "run_id": RUN,
            "title": title,
            "run_summary": {"text": format!("Summary for {title}."), "citation_ref_ids": ["cand"]},
            "metrics": [{
                "name": "reward",
                "basis": "paired",
                "observed": {"status": "measured", "value": observed, "citation_ref_id": "cand"},
                "floor": {"status": "measured", "value": 0.2, "citation_ref_id": "floor"},
                "control": {"status": "measured", "value": 0.4, "citation_ref_id": "ctrl"}
            }],
            "key_artifacts": [
                {"ref_id": "cand", "label": "Candidate", "artifact_ref": "hc://run/cand.json", "revision": revision},
                {"ref_id": "floor", "label": "Floor", "artifact_ref": "hc://run/floor.json", "revision": revision},
                {"ref_id": "ctrl", "label": "Control", "artifact_ref": "hc://run/ctrl.json", "revision": revision}
            ],
            "anomalies_or_failures": [],
            "anomalies_none_ref_ids": ["cand"],
            "open_questions": [],
            "open_questions_none_ref_ids": ["cand"],
            "recommended_next_action": {"text": "Continue sweep.", "citation_ref_ids": ["cand"]}
        }
    })
}

#[test]
fn brief_revalidates_across_restart_supersession_and_split_commit_prefix() -> Result<()> {
    let mut base_fix = fixture("reval-base", true)?;
    let baseline = start_and_instructions(&mut base_fix.db, base_fix.cause, "t0", "advisor")?;

    let mut f = fixture("reval", true)?;
    set_real_python_bridge()?;
    let store_dir = record_dir_of(&f)?;
    let first_id = {
        let tx = f.db.transaction()?;
        let out = dispatch_json(
            &tx,
            f.cause,
            "a1",
            "research_record_append",
            &json!({
                "kind": "finding",
                "title": "Initial prior",
                "claim": "PRIOR-ALPHA-OWL",
                "citations": [{"run_id": RUN, "artifact_ref": "hc://run/r1.json"}],
                "idempotency_key": "k-alpha"
            }),
        )?;
        tx.commit()?;
        out["entry"]["entry_id"].as_str().context("first entry_id")?.to_owned()
    };
    let turn1 = start_and_instructions(&mut f.db, f.cause, "t-rev-1", "advisor")?;
    assert!(turn1.contains("PRIOR-ALPHA-OWL"), "{turn1}");
    assert!(turn1.contains("rev=1:"), "{turn1}");
    let index_rev1 = std::fs::read(store_dir.join("index.json"))?;

    // Supersede entry 1, reopen SQLite (same-run restart), and confirm entry 1 drops immediately.
    let second_id = {
        let tx = f.db.transaction()?;
        let out = dispatch_json(
            &tx,
            f.cause,
            "a2",
            "research_record_append",
            &json!({
                "kind": "finding",
                "title": "Replacement prior",
                "claim": "PRIOR-BETA-HAWK",
                "citations": [{"run_id": RUN, "artifact_ref": "hc://run/r2.json"}],
                "supersedes_entry_id": first_id,
                "idempotency_key": "k-beta"
            }),
        )?;
        tx.commit()?;
        out["entry"]["entry_id"].as_str().context("second entry_id")?.to_owned()
    };
    let state_dir = f.dir.join("state");
    drop(std::mem::replace(&mut f.db, crate::journal::open(&state_dir)?));
    let turn2 = start_and_instructions(&mut f.db, f.cause, "t-rev-2", "advisor")?;
    assert!(!turn2.contains("PRIOR-ALPHA-OWL"), "{turn2}");
    assert!(turn2.contains("PRIOR-BETA-HAWK"), "{turn2}");
    assert!(turn2.contains("superseded_count=1, rev=2:"), "{turn2}");
    // Historical turn 1 retains its original revision-1 snapshot unchanged.
    assert_eq!(docs::instructions(&f.db, RUN, "t-rev-1", StepRole::Side)?, turn1);

    // Split-commit crash prefix index remains readable without false corruption refusal.
    std::fs::write(store_dir.join("index.json"), &index_rev1)?;
    let turn3 = start_and_instructions(&mut f.db, f.cause, "t-rev-3", "advisor")?;
    assert!(turn3.contains("PRIOR-BETA-HAWK") && !turn3.contains("PRIOR-ALPHA-OWL"), "{turn3}");

    // Withdrawing the replacement entry drops the brief on the next turn after restart.
    {
        let tx = f.db.transaction()?;
        dispatch_json(
            &tx,
            f.cause,
            "w1",
            "research_record_withdraw",
            &json!({"entry_id": second_id, "reason": "Revoked after audit", "idempotency_key": "k-withdraw"}),
        )?;
        tx.commit()?;
    }
    drop(std::mem::replace(&mut f.db, crate::journal::open(&state_dir)?));
    let turn4 = start_and_instructions(&mut f.db, f.cause, "t-rev-4", "advisor")?;
    assert_eq!(turn4, baseline);
    Ok(())
}

#[test]
fn native_walkthrough_tools_execute_end_to_end_and_honor_gating() -> Result<()> {
    let mut f = fixture("wt-e2e", true)?;
    set_real_python_bridge()?;
    let (v1_id, v1_doc, v2_id) = {
        let tx = f.db.transaction()?;
        let filed_v1 = dispatch_json(
            &tx,
            f.cause,
            "wt1",
            "result_walkthrough_compile_and_file",
            &sample_walkthrough_args("Walkthrough Rev 1", 0.55, "r1"),
        )?;
        let v1_id = filed_v1["receipt"]["entry"]["entry_id"].as_str().context("v1 id")?.to_owned();
        let doc_ref = filed_v1["document_ref"].as_str().context("document_ref")?.to_owned();
        assert_eq!(filed_v1["receipt"]["entry"]["walkthrough_document_ref"].as_str(), Some(doc_ref.as_str()));

        let read_v1 = dispatch_json(&tx, f.cause, "wtr1", "result_walkthrough_read", &json!({"entry_id": v1_id}))?;
        assert_eq!(read_v1["status"], "active");
        assert_eq!(read_v1["walkthrough"], filed_v1["walkthrough"]);

        let mut v2_args = sample_walkthrough_args("Walkthrough Rev 2", 0.82, "r2");
        v2_args["supersedes_entry_id"] = json!(v1_id);
        let filed_v2 = dispatch_json(&tx, f.cause, "wt2", "result_walkthrough_compile_and_file", &v2_args)?;
        let v2_id = filed_v2["receipt"]["entry"]["entry_id"].as_str().context("v2 id")?.to_owned();
        assert_eq!(filed_v2["receipt"]["entry"]["supersedes_entry_id"].as_str(), Some(v1_id.as_str()));

        let read_old = dispatch_json(&tx, f.cause, "wtr-old", "result_walkthrough_read", &json!({"document_ref": doc_ref}))?;
        assert_eq!(read_old["status"], "superseded");
        assert_eq!(read_old["superseded_by"], json!([v2_id]));
        assert_eq!(read_old["walkthrough"], filed_v1["walkthrough"]);

        let mut bad = sample_walkthrough_args("Bad metric", 0.0, "r3");
        bad["walkthrough"]["metrics"] = json!([{"name": "reward", "observed": 0, "unavailable_reason": "no grade", "citation_ref_id": "cand"}]);
        let ToolDispatch::RefusedWith { code, refusal } =
            dispatch(&tx, f.cause, "advisor", "wt-bad", "result_walkthrough_compile_and_file", &bad.to_string())?
        else {
            anyhow::bail!("expected RefusedWith for conflicting metric value and unavailable_reason");
        };
        assert_eq!(code, ToolRefusalCode::ResearchRecordRefused);
        assert_eq!(refusal.code, "record_schema_invalid");
        tx.commit()?;
        (v1_id, filed_v1["walkthrough"].clone(), v2_id)
    };
    assert_eq!(v1_doc["title"], "Walkthrough Rev 1");
    let prompt = start_and_instructions(&mut f.db, f.cause, "t-after-wt", "advisor")?;
    assert!(prompt.contains(&v2_id) && prompt.contains("Walkthrough Rev 2"), "{prompt}");
    assert!(!prompt.contains(&v1_id) && !prompt.contains("Walkthrough Rev 1"), "{prompt}");
    Ok(())
}

#[cfg(feature = "public-edition")]
#[test]
fn public_edition_hides_walkthrough_tools_when_subagents_pack_is_off() -> Result<()> {
    let mut f = fixture("pub-off", true)?;
    let tx = f.db.transaction()?;
    tx.execute("DELETE FROM profiles WHERE run=?1 AND rev='pack-on'", [RUN])?;
    let offered: Vec<_> = ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
        .side_definitions(&tx, RUN, "advisor")?
        .into_iter()
        .map(|tool| tool.name)
        .collect();
    for name in ["result_walkthrough_compile_and_file", "result_walkthrough_read"] {
        assert!(!offered.contains(&name), "{name} leaked with subagents pack off");
        assert_eq!(dispatch(&tx, f.cause, "advisor", "p1", name, "{}")?, refused(ToolRefusalCode::ToolNotGranted));
        assert_eq!(
            dispatch_tool(&tx, &step("advisor", f.cause), &ToolCall { call_id: "p2", name, arguments: "{}" })?,
            refused(ToolRefusalCode::ToolNotGranted)
        );
    }
    Ok(())
}
