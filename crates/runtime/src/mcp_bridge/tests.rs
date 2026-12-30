//! MCP bridge proofs against a fake host script (MCP_PLAN.md §8 contract). The fake logs
//! `<op> <journal-phase> <role>` per invocation; the journal wrapper marks every journal
//! phase with a flag file, so a host op that ran inside one logs `inside`.

use std::path::{Path, PathBuf};

use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::value::RawValue;

use super::host::{Caller, McpHost, McpRefusalCode};
use super::*;
use crate::effect_delivery::{self, Step};
use crate::step_loop::{StepJournal, StepLoopOutcome, StepRole, StepTransport, StepTurn, drive_cancellable};
use crate::step_receipt::StepReceipt;
use crate::tool_registry::{ToolRegistry, ToolSurface};

pub(super) const RUN: &str = "mcp-run";
pub(super) const TURN: &str = "turn-1";

const FAKE_HOST: &str = r#"#!/bin/sh
op="$1"
role=""
run=""
turn=""
while [ $# -gt 0 ]; do
  [ "$1" = "--role" ] && role="$2"
  [ "$1" = "--run" ] && run="$2"
  [ "$1" = "--turn" ] && turn="$2"
  shift
done
if [ -e "@DIR@/inside.flag" ]; then phase=inside; else phase=outside; fi
mode=$(cat "@DIR@/mode")
request=$(cat)
echo "$op $phase $role" >> "@DIR@/host.log"
echo "$op $run" >> "@DIR@/callers.log"
echo "$op $turn" >> "@DIR@/turns.log"
printf '%s' "$request" > "@DIR@/$op.request"
case "$op:$mode" in
  catalog:auth) echo '{"ok":false,"code":"mcp_auth_required","stage":"auth","cause":"sign in to linear","retryable":false}' ;;
  catalog:*) echo '{"ok":true,"server":"linear","identity":"https://mcp.linear.app/mcp","digest":"cat-d1","instructions":"save_* tools are upserts","tools":[{"name":"list_issues","description":"List issues","input_schema":{},"annotations":{},"class":"read"},{"name":"save_issue","description":"Create or update","input_schema":{},"annotations":{},"class":"write"}]}' ;;
  search:slow) sleep 1; echo '{"ok":true,"hits":[],"instructions":{}}' ;;
  search:searchrefuse) echo '{"ok":false,"code":"mcp_workspace_untrusted","stage":"grant","cause":"enable linear here first","retryable":false}' ;;
  search:*) echo '{"ok":true,"hits":[{"server":"linear","tool":"list_issues","description":"List issues","class":"read"}],"instructions":{"linear":"save_* tools are upserts"}}' ;;
  describe:*) echo '{"ok":true,"tool":{"name":"list_issues","input_schema":{"type":"object"},"class":"read"}}' ;;
  call:rows) echo '{"ok":true,"is_error":false,"content":[{"type":"text","text":"two rows"}],"structured":{"rows":[{"id":"ENG-1"},{"id":"ENG-2"}]},"bytes":60,"truncated":false,"spill_path":null}' ;;
  call:longtext) echo '{"ok":false,"code":"mcp_text_needs_approval","stage":"grant","cause":"more than 1024 bytes","retryable":false}' ;;
  check:unchecked) echo 'not json' ;;
  check:invalid) echo '{"ok":false,"code":"mcp_arguments_invalid","stage":"validate","cause":"query has 0 bytes of text. Nothing was sent or charged.","retryable":false}' ;;
  check:nopayer) echo '{"ok":true}' ;;
  check:unknown) echo '{"ok":true,"payer":{"kind":"unknown","cause":"service_unreachable"}}' ;;
  check:*) echo '{"ok":true,"payer":{"kind":"named","organization":"Harbor Lights Lab","org_id":"org_1","person":null}}' ;;
  call:drift) echo '{"ok":false,"code":"mcp_catalog_drift","stage":"call","cause":"digest cat-d1 no longer matches","retryable":false}' ;;
  call:garbage) echo 'not json' ;;
  call:slow|run:slow) sleep 1; echo '{"ok":true,"content":[]}' ;;
  call:indoubt) echo '{"ok":false,"code":"mcp_call_in_doubt","stage":"call","cause":"stream dropped after send","retryable":false}' ;;
  run:scripterr) echo '{"ok":false,"code":"mcp_run_script_error","stage":"run","cause":"KeyError: missing-field\\nTraceback (script):\\n  line 2: raise KeyError","retryable":false}' ;;
  run:writeref) echo '{"ok":false,"code":"mcp_run_write_refused","stage":"run","cause":"save_issue is a write; use mcp_call","retryable":false}' ;;
  run:timeout) echo '{"ok":false,"code":"mcp_run_timeout","stage":"run","cause":"the script ran past 30 s","retryable":false}' ;;
  run:calllimit) echo '{"ok":false,"code":"mcp_run_call_limit","stage":"run","cause":"more than 20 calls","retryable":false}' ;;
  run:*) echo '{"ok":true,"server":"linear","calls":3,"stdout":"RUN-SUMMARY 3 open issues\\n","bytes":26,"truncated":false,"spill_path":null}' ;;
  call:events) echo '{"ok":true,"is_error":false,"content":[{"type":"text","text":"OK"}],"structured":null,"bytes":2,"truncated":false,"spill_path":null,"events":[{"server":"linear","event_id":"piggy-1","method":"notifications/resources/updated","resource_uri":"linear://issue/ENG-1","summary":"Resource updated: linear://issue/ENG-1","observed_at":1700000000001},{"server":"linear","event_id":"piggy-1","method":"notifications/resources/updated","resource_uri":"linear://issue/ENG-1","observed_at":1700000000001},{"bad":"entry"}]}' ;;
  call:*) echo '{"ok":true,"is_error":false,"content":[{"type":"text","text":"SECRET-ISSUE-TEXT ENG-1"}],"structured":null,"bytes":23,"truncated":false,"spill_path":null}' ;;
esac
"#;

pub(super) struct Fixture {
    dir: PathBuf,
    journal: FlagJournal,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Fixture {
    pub(super) fn new(label: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!(
            "mcp-bridge-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let script = dir.join("fake-host");
        crate::test_program::write_program(&script, &FAKE_HOST.replace("@DIR@", dir.to_str().unwrap_or_default()))?;
        std::fs::write(dir.join("mode"), "ok")?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [dir.to_str().unwrap_or_default()])?;
        let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
        #[cfg(feature = "public-edition")]
        crate::edition::test_pack_on(&tx, RUN)?;
        tx.commit()?;
        let journal = FlagJournal { db: std::sync::Mutex::new(db), flag: dir.join("inside.flag") };
        Ok(Self { dir, journal, cause })
    }

    fn host(&self) -> McpHost {
        McpHost::program(self.dir.join("fake-host"))
    }

    pub(super) fn registry(&self) -> ToolRegistry {
        ToolRegistry::new(ToolSurface::Workspace).with_mcp_host(self.host())
    }

    /// lane:mcpinteg: bind a workspace (apart from the state dir) whose config enables linear.
    pub(super) fn enable_workspace_server(&self) -> Result<()> {
        let workspace = self.dir.join("workspace");
        std::fs::create_dir_all(&workspace)?;
        std::fs::write(workspace.join("synth-code.toml"), "[mcp.servers.linear]\nroles = [\"core\"]\n")?;
        let target = workspace.to_str().unwrap_or_default().to_owned();
        self.with_db(|db| Ok(db.execute("UPDATE binding SET target=?1 WHERE id=1", [target]).map(|_| ())?))
    }

    pub(super) fn mode(&self, mode: &str) -> Result<()> {
        Ok(std::fs::write(self.dir.join("mode"), mode)?)
    }

    pub(super) fn log(&self) -> Vec<String> {
        self.lines("host.log")
    }

    /// `<op> <run>` per host invocation.
    fn callers(&self) -> Vec<String> {
        self.lines("callers.log")
    }

    fn lines(&self, name: &str) -> Vec<String> {
        std::fs::read_to_string(self.dir.join(name))
            .unwrap_or_default()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    pub(super) fn with_db<R>(&self, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
        let mut db = self.journal.db.lock().map_err(|_| anyhow::anyhow!("poisoned"))?;
        work(&mut db)
    }

    pub(super) fn count(&self, kind: &str) -> Result<i64> {
        self.with_db(|db| Ok(db.query_row("SELECT COUNT(*) FROM events WHERE run=? AND kind=?", params![RUN, kind], |r| r.get(0))?))
    }
}

/// The step journal, with a flag file present for the whole of every journal phase.
struct FlagJournal {
    db: std::sync::Mutex<Connection>,
    flag: PathBuf,
}

impl StepJournal for FlagJournal {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let mut db = self.db.lock().map_err(|_| anyhow::anyhow!("poisoned"))?;
        std::fs::write(&self.flag, "")?;
        let result = work(&mut db);
        std::fs::remove_file(&self.flag)?;
        result
    }

    fn calls_committed(&self) {}
}

/// Step N answers with `script[N]` calls; `fail_at` makes that send fail once (a crash).
pub(super) struct Adapter {
    pub(super) script: Vec<String>,
    pub(super) requests: Vec<String>,
    pub(super) fail_at: Option<usize>,
}

impl StepTransport for Adapter {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let step = self.requests.len();
        if self.fail_at == Some(step) {
            self.fail_at = None;
            anyhow::bail!("transport_down");
        }
        self.requests.push(request.get().to_owned());
        let calls = self.script.get(step).cloned().unwrap_or_default();
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

pub(super) fn mcp_call(call_id: &str, tool: &str, arguments: &str) -> String {
    let args = serde_json::json!({"server": "linear", "tool": tool, "arguments_json": arguments}).to_string();
    serde_json::json!({"call_id": call_id, "name": "mcp_call", "arguments": args}).to_string()
}

pub(super) async fn drive(fixture: &Fixture, registry: &ToolRegistry, adapter: &mut Adapter) -> Result<StepLoopOutcome> {
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let turn = StepTurn {
        run: RUN,
        turn: TURN,
        actor: "core",
        role: StepRole::Core,
        provider: crate::roles::DispatchProvider::Inkling,
        model: crate::step_receipt::STEP_MODEL,
        effort: None,
        instructions: "be brief",
        user_input: &user,
        cause: fixture.cause,
        byte_limit: 64 * 1024,
    };
    drive_cancellable(&fixture.journal, registry, &turn, adapter, &|| false).await
}

#[tokio::test]
async fn read_settles_outside_the_transaction_and_replay_makes_no_host_call() -> Result<()> {
    let fixture = Fixture::new("read")?;
    let registry = fixture.registry();
    let mut adapter = Adapter {
        script: vec![mcp_call("c1", "list_issues", r#"{"team":"ENG"}"#), mcp_call("c2", "list_issues", "{}")],
        requests: Vec::new(),
        // The send of step 1 fails once: the next drive replays from the journal.
        fail_at: Some(1),
    };
    assert!(drive(&fixture, &registry, &mut adapter).await.is_err());
    assert_eq!(fixture.log(), ["catalog outside core", "call outside core"]);
    let outcome = drive(&fixture, &registry, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    // Replay re-sent step 1 from the journaled result: no second call for c1, and the
    // turn's pin is reused for c2 (one catalog op per turn).
    assert_eq!(fixture.log(), ["catalog outside core", "call outside core", "call outside core"]);
    assert!(adapter.requests[1].contains("SECRET-ISSUE-TEXT ENG-1"), "{}", adapter.requests[1]);
    assert_eq!(fixture.count(CATALOG_PINNED)?, 1);
    assert_eq!(fixture.count(CALL_SETTLED)?, 2);
    // Facts carry digests and sizes, never result content.
    let facts: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT group_concat(payload) FROM events WHERE run=? AND kind LIKE 'mcp.%'", [RUN], |r| r.get(0))?)
    })?;
    assert!(!facts.contains("SECRET-ISSUE-TEXT"), "{facts}");
    assert!(facts.contains("output_digest") && facts.contains("cat-d1"), "{facts}");
    // A finished turn re-driven makes no host call either.
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.log().len(), 3);
    Ok(())
}

#[tokio::test]
async fn write_needs_a_card_and_a_denied_write_never_reaches_the_host() -> Result<()> {
    let fixture = Fixture::new("write")?;
    let registry = fixture.registry();
    let mut adapter = Adapter {
        script: vec![mcp_call("c1", "save_issue", r#"{"title":"Fix login","team":"ENG"}"#)],
        requests: Vec::new(),
        fail_at: None,
    };
    let StepLoopOutcome::AwaitingApproval { effect_ids } = drive(&fixture, &registry, &mut adapter).await? else {
        anyhow::bail!("a write must park on an approval card");
    };
    assert_eq!(effect_ids.len(), 1);
    // Only the catalog pin ran: the write itself never reached the host.
    assert_eq!(fixture.log(), ["catalog outside core"]);
    let (body, digest): (String, String) = fixture.with_db(|db| {
        Ok(db.query_row("SELECT body,digest FROM effects WHERE run=? AND id=?", params![RUN, effect_ids[0]], |r| Ok((r.get(0)?, r.get(1)?)))?)
    })?;
    let body: WriteBody = serde_json::from_str(&body)?;
    let asked: serde_json::Value = serde_json::from_str(&adapter.requests[0])?;
    assert_eq!(body.turn.as_deref(), asked["identity"].as_str());
    assert_eq!((body.server.as_str(), body.tool.as_str(), body.catalog_digest.as_str()), ("linear", "save_issue", "cat-d1"));
    assert_eq!(body.summary["kind"], "mcp_call");
    assert_eq!(body.identity, "https://mcp.linear.app/mcp");
    // Re-driving while parked proposes nothing new and calls nothing.
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::AwaitingApproval { .. }));
    assert_eq!(fixture.log().len(), 1);
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        let (_, wake) = effect_delivery::deny(&tx, RUN, &effect_ids[0], &digest)?;
        tx.commit()?;
        drop(wake);
        // Delivery of a denied write is refused before any host is resolved.
        assert!(effect_delivery::execute(db, RUN, &effect_ids[0], &|| {}).is_err());
        Ok(())
    })?;
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert!(adapter.requests[1].contains(r#"\"status\":\"denied\""#) || adapter.requests[1].contains("denied"));
    assert_eq!(fixture.log(), ["catalog outside core"]);
    Ok(())
}

/// The run reaches the host from Core's journal on every op. A run named in the model's
/// arguments stays inside the request, and an approved write carries its effect's run.
#[tokio::test]
async fn every_host_op_names_the_journaled_run_and_a_model_cannot() -> Result<()> {
    let fixture = Fixture::new("caller")?;
    fixture.enable_workspace_server()?;
    let registry = fixture.registry();
    let forged = r#"{"run":"other-run","_meta":{"run":"other-run"}}"#;
    let describe = serde_json::json!({"call_id":"c2","name":"mcp_describe","arguments":r#"{"server":"linear","tool":"list_issues"}"#}).to_string();
    let script = format!("{},{describe},{}", mcp_call("c1", "list_issues", forged), mcp_run("c3", SCRIPT));
    let mut adapter = Adapter { script: vec![script], requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let named = |op: &str| format!("{op} {RUN}");
    assert_eq!(fixture.callers(), ["search", "catalog", "call", "describe", "run"].map(named));
    // Every call of the turn names it as the provider calls do. The servers line calls no tool.
    let turn = serde_json::from_str::<serde_json::Value>(&adapter.requests[0])?["identity"].as_str().context("identity")?.to_owned();
    let of_turn = |op: &str| format!("{op} {turn}");
    assert_eq!(fixture.lines("turns.log")[0], "search ");
    assert_eq!(fixture.lines("turns.log")[1..], ["catalog", "call", "describe", "run"].map(of_turn));
    let request: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(fixture.dir.join("call.request"))?)?;
    assert_eq!(request["arguments"]["run"], "other-run");
    assert!(request.get("run").is_none(), "{request}");
    let body = to_raw_value(&json!({
        "server": "linear", "identity": "https://mcp.linear.app/mcp", "tool": "save_issue", "arguments": {"run": "other-run"},
        "summary": {}, "catalog_digest": "cat-d1", "role": "core", "workspace": fixture.dir,
        "turn": "journal/run/turn-1",
    }))?;
    assert!(deliver(&HostSource::Explicit(fixture.host()), "effect-run", body.get(), None).is_ok());
    assert_eq!(fixture.lines("turns.log").last().map(String::as_str), Some("call journal/run/turn-1"));
    assert_eq!(fixture.callers().last().map(String::as_str), Some("call effect-run"));
    Ok(())
}

#[tokio::test]
async fn in_doubt_write_is_never_retried() -> Result<()> {
    let fixture = Fixture::new("indoubt")?;
    let registry = fixture.registry();
    let mut adapter = Adapter {
        script: vec![mcp_call("c1", "save_issue", r#"{"title":"Fix login"}"#)],
        requests: Vec::new(),
        fail_at: None,
    };
    let StepLoopOutcome::AwaitingApproval { effect_ids } = drive(&fixture, &registry, &mut adapter).await? else {
        anyhow::bail!("a write must park on an approval card");
    };
    let body: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT body FROM effects WHERE run=? AND id=?", params![RUN, effect_ids[0]], |r| r.get(0))?)
    })?;
    let source = HostSource::Explicit(fixture.host());
    // An unreadable reply or the host's own in-doubt answer leaves the outcome unknown.
    for mode in ["garbage", "indoubt"] {
        fixture.mode(mode)?;
        assert!(matches!(deliver(&source, RUN, &body, None), Err(ApplyFailure::InDoubt(_))), "{mode}");
    }
    // A pre-send refusal is a definite, typed refusal.
    fixture.mode("drift")?;
    let Err(ApplyFailure::Refused(error)) = deliver(&source, RUN, &body, None) else {
        anyhow::bail!("drift must refuse");
    };
    assert_eq!(crate::tool_registry::effect_domain_code(&error), Some(ToolRefusalCode::Mcp(McpRefusalCode::McpCatalogDrift)));
    let calls = fixture.log().iter().filter(|line| line.starts_with("call")).count();
    assert_eq!(calls, 3);
    // An approved write left in doubt is reconciled as a lookup: never re-sent.
    fixture.with_db(|db| {
        let digest: String = db.query_row("SELECT digest FROM effects WHERE run=? AND id=?", params![RUN, effect_ids[0]], |r| r.get(0))?;
        let tx = db.transaction()?;
        effect_delivery::approve(&tx, RUN, &effect_ids[0], &digest)?;
        tx.commit()?;
        let Step::Perform(_dispatch) = effect_delivery::execute(db, RUN, &effect_ids[0], &|| {})? else {
            anyhow::bail!("approved write must dispatch");
        };
        effect_delivery::mark_in_doubt(db, RUN, &effect_ids[0])?;
        for _ in 0..2 {
            let Step::Perform(lookup) = effect_delivery::execute(db, RUN, &effect_ids[0], &|| {})? else {
                anyhow::bail!("in-doubt write must reconcile");
            };
            lookup.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
        }
        let phase: String = db.query_row("SELECT phase FROM effects WHERE run=? AND id=?", params![RUN, effect_ids[0]], |r| r.get(0))?;
        assert_eq!(phase, "in_doubt");
        Ok(())
    })?;
    assert_eq!(fixture.log().iter().filter(|line| line.starts_with("call")).count(), calls);
    Ok(())
}

#[tokio::test]
async fn role_without_the_grant_is_refused_typed() -> Result<()> {
    let fixture = Fixture::new("grant")?;
    let registry = fixture.registry();
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        let step = StepContext { run: RUN, identity: "mcp-run/turn-1", step: 0, turn: TURN, actor: "side", cause: fixture.cause };
        let call = ToolCall { call_id: "c1", name: CALL, arguments: r#"{"server":"linear","tool":"list_issues","arguments_json":"{}"}"# };
        assert_eq!(registry.dispatch(&tx, &step, &call)?, ToolDispatch::Refused { code: ToolRefusalCode::ToolNotGranted });
        let core = StepContext { actor: "core", ..step };
        assert!(matches!(registry.dispatch(&tx, &core, &call)?, ToolDispatch::AwaitingHost { .. }));
        let rows: i64 = tx.query_row("SELECT COUNT(*) FROM mcp_host_calls", [], |r| r.get(0))?;
        assert_eq!(rows, 1);
        // Strict arguments: a non-object arguments_json or an extra field is refused.
        let bad = ToolCall { call_id: "c2", name: CALL, arguments: r#"{"server":"linear","tool":"t","arguments_json":"[1]"}"# };
        assert_eq!(registry.dispatch(&tx, &core, &bad)?, ToolDispatch::Refused { code: ToolRefusalCode::ToolArgumentsInvalid });
        Ok(())
    })?;
    assert!(fixture.log().is_empty());
    Ok(())
}

#[tokio::test]
async fn drift_and_host_refusals_reach_the_model_typed() -> Result<()> {
    for (mode, tool, code, ops) in [
        ("drift", "list_issues", "mcp_catalog_drift", vec!["catalog", "call"]),
        ("auth", "list_issues", "mcp_auth_required", vec!["catalog"]),
        ("ok", "no_such_tool", "mcp_tool_unknown", vec!["catalog"]),
    ] {
        let fixture = Fixture::new(mode)?;
        fixture.mode(mode)?;
        let registry = fixture.registry();
        let mut adapter = Adapter { script: vec![mcp_call("c1", tool, "{}")], requests: Vec::new(), fail_at: None };
        assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
        let expected = format!(r#"\"status\":\"refused\",\"code\":\"{code}\""#);
        assert!(adapter.requests[1].contains(&expected), "{mode}: {}", adapter.requests[1]);
        let seen: Vec<String> = fixture.log().iter().map(|line| line.split(' ').next().unwrap_or_default().to_owned()).collect();
        assert_eq!(seen, ops, "{mode}");
    }
    Ok(())
}

#[tokio::test]
async fn search_and_describe_run_through_the_host_phase() -> Result<()> {
    let fixture = Fixture::new("search")?;
    let registry = fixture.registry();
    let search = serde_json::json!({"call_id":"c1","name":"mcp_search","arguments":r#"{"query":"issues","server":null}"#}).to_string();
    let describe = serde_json::json!({"call_id":"c2","name":"mcp_describe","arguments":r#"{"server":"linear","tool":"list_issues"}"#}).to_string();
    let mut adapter = Adapter { script: vec![format!("{search},{describe}")], requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.log(), ["search outside core", "catalog outside core", "describe outside core"]);
    assert!(adapter.requests[1].contains("save_* tools are upserts"));
    Ok(())
}

pub(super) fn mcp_run(call_id: &str, script: &str) -> String {
    let args = serde_json::json!({"server": "linear", "script": script}).to_string();
    serde_json::json!({"call_id": call_id, "name": "mcp_run", "arguments": args}).to_string()
}

pub(super) const SCRIPT: &str = "a = linear.list_issues(team='SYN')\nprint('RUN-SUMMARY', len(a))";

/// lane:mcprun: `mcp_run` takes the host-read path: pinned, run once outside the transaction,
/// journaled, and a replay re-sends the journaled stdout without a second run.
#[tokio::test]
async fn run_settles_once_and_replay_makes_zero_host_runs() -> Result<()> {
    let fixture = Fixture::new("run")?;
    let registry = fixture.registry();
    let mut adapter = Adapter { script: vec![mcp_run("c1", SCRIPT)], requests: Vec::new(), fail_at: Some(1) };
    assert!(drive(&fixture, &registry, &mut adapter).await.is_err());
    assert_eq!(fixture.log(), ["catalog outside core", "run outside core"]);
    let request: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(fixture.dir.join("run.request"))?)?;
    assert_eq!(request, serde_json::json!({"server": "linear", "digest": "cat-d1", "script": SCRIPT}));
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.log(), ["catalog outside core", "run outside core"], "a replay never re-runs the script");
    assert!(adapter.requests[1].contains("RUN-SUMMARY 3 open issues"), "{}", adapter.requests[1]);
    // The settled output is the host's stdout reply; the facts hold only its digest and size.
    let output: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=? AND call_id='c1'", [RUN], |r| r.get(0))?)
    })?;
    assert!(output.contains("RUN-SUMMARY 3 open issues") && output.contains(r#""calls":3"#), "{output}");
    let facts: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT group_concat(payload) FROM events WHERE run=? AND kind LIKE 'mcp.%'", [RUN], |r| r.get(0))?)
    })?;
    assert!(!facts.contains("RUN-SUMMARY") && facts.contains(r#""op":"run""#), "{facts}");
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.log().len(), 2);
    Ok(())
}

/// lane:mcpinteg: the prompt's server line comes from one empty-query `search` per turn, and
/// every request of the turn (replays included) carries the journaled copy.
#[tokio::test]
async fn server_line_comes_from_one_empty_search_and_replays_from_the_journal() -> Result<()> {
    let fixture = Fixture::new("line")?;
    fixture.enable_workspace_server()?;
    let registry = fixture.registry();
    let mut adapter = Adapter { script: vec![mcp_call("c1", "list_issues", "{}")], requests: Vec::new(), fail_at: Some(1) };
    assert!(drive(&fixture, &registry, &mut adapter).await.is_err());
    assert_eq!(fixture.log(), ["search outside core", "catalog outside core", "call outside core"]);
    let line = "MCP server linear: reach it with mcp_search, mcp_describe, mcp_call and mcp_run. Common tools: list_issues. Server instructions: save_* tools are upserts";
    assert!(adapter.requests[0].contains(line), "{}", adapter.requests[0]);
    // The host now answers differently; the replayed step 1 must still carry the journaled line.
    fixture.mode("searchrefuse")?;
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.log().iter().filter(|op| op.starts_with("search")).count(), 1, "{:?}", fixture.log());
    assert!(adapter.requests[1].contains(line), "{}", adapter.requests[1]);
    assert_eq!(fixture.count(servers_line::SERVERS_LINE)?, 1);
    Ok(())
}

/// Settings that lead out of the project enable nothing; the host is not asked.
#[tokio::test]
async fn project_settings_that_lead_elsewhere_enable_no_server() -> Result<()> {
    let fixture = Fixture::new("settings-link")?;
    fixture.enable_workspace_server()?;
    let settings = fixture.dir.join("workspace/synth-code.toml");
    std::fs::rename(&settings, fixture.dir.join("elsewhere.toml"))?;
    std::os::unix::fs::symlink("../elsewhere.toml", &settings)?;
    let cause = fixture.cause;
    let pending = fixture.with_db(|db| {
        let tx = db.transaction()?;
        let request = servers_line::pending(&tx, RUN, TURN, "core", cause)?;
        tx.commit()?;
        Ok(request.is_some())
    })?;
    assert!(!pending);
    assert_eq!(fixture.count(crate::project_file_notice::KIND)?, 1);
    Ok(())
}

#[tokio::test]
async fn run_refusals_reach_the_model_typed_with_their_cause() -> Result<()> {
    for (mode, code, cause) in [
        ("scripterr", "mcp_run_script_error", "KeyError: missing-field Traceback (script): line 2: raise KeyError"),
        ("writeref", "mcp_run_write_refused", "use mcp_call"),
        ("timeout", "mcp_run_timeout", "ran past"),
        ("calllimit", "mcp_run_call_limit", "more than 20 calls"),
    ] {
        let fixture = Fixture::new(mode)?;
        fixture.mode(mode)?;
        let registry = fixture.registry();
        let mut adapter = Adapter { script: vec![mcp_run("c1", SCRIPT)], requests: Vec::new(), fail_at: None };
        assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
        let seen = &adapter.requests[1];
        assert!(seen.contains(&format!(r#"\"status\":\"refused\",\"code\":\"{code}\""#)), "{mode}: {seen}");
        assert!(seen.contains(cause), "{mode}: the cause reaches the model: {seen}");
    }
    Ok(())
}

#[test]
fn run_arguments_are_strict_and_bounded() {
    let tool = crate::mcp_bridge::RUN; // the module's RUN here is the test run id
    assert!(intent(tool, r#"{"server":"linear","script":"print(1)"}"#).is_some());
    assert!(intent(tool, r#"{"server":"linear","script":"  "}"#).is_none());
    assert!(intent(tool, r#"{"server":"linear","script":"print(1)","extra":1}"#).is_none());
    let long = serde_json::json!({"server": "linear", "script": "#".repeat(SCRIPT_BYTES_MAX + 1)}).to_string();
    assert!(intent(tool, &long).is_none());
    assert_eq!(transcript_target(tool, r#"{"server":"linear","script":"print(1)"}"#), "linear · run");
}

/// Migration step `mcp_run_v1`: a journal whose `mcp_host_calls` predates `run` is rebuilt with
/// its rows; a current one is left alone.
#[test]
fn run_op_migration_rebuilds_an_old_table_once() -> Result<()> {
    let mut db = Connection::open_in_memory()?;
    let legacy = SCHEMA.replace(",'run','plugin_discover','plugin_read'", "");
    db.execute_batch(&legacy)?;
    let row = "INSERT INTO mcp_host_calls VALUES('r','t',0,?1,?2,'{}','d','/w','core','core',1)";
    db.execute(row, params!["c1", "call"])?;
    assert!(db.execute(row, params!["c2", "run"]).is_err(), "the v1 table refuses run");
    for _ in 0..2 {
        let tx = db.transaction()?;
        migrate_run_op(&tx)?;
        tx.commit()?;
    }
    db.execute(row, params!["c2", "run"])?;
    db.execute(row, params!["c3", "plugin_discover"])?;
    db.execute(row, params!["c4", "plugin_read"])?;
    let ops: Vec<String> = db.prepare("SELECT op FROM mcp_host_calls ORDER BY call_id")?.query_map([], |r| r.get(0))?.collect::<rusqlite::Result<_>>()?;
    assert_eq!(ops, ["call", "run", "plugin_discover", "plugin_read"]);
    Ok(())
}

#[tokio::test]
async fn refused_server_line_is_journaled_typed_and_the_turn_runs_without_it() -> Result<()> {
    let fixture = Fixture::new("linerefused")?;
    fixture.enable_workspace_server()?;
    fixture.mode("searchrefuse")?;
    let registry = fixture.registry();
    let mut adapter = Adapter { script: Vec::new(), requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert!(!adapter.requests[0].contains("MCP server linear:"), "{}", adapter.requests[0]);
    // lane:fixgate: a refused search lists no server, so no bridge tool is offered either.
    assert!(offered_names(&adapter.requests[0])?.iter().all(|name| !is_bridge_tool(name)), "{}", adapter.requests[0]);
    let payload: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT payload FROM events WHERE run=? AND kind=?", params![RUN, servers_line::SERVERS_LINE], |r| r.get(0))?)
    })?;
    assert!(payload.contains(r#""outcome":"refused""#) && payload.contains("mcp_workspace_untrusted"), "{payload}");
    Ok(())
}

#[test]
fn bridge_schemas_are_strict() -> Result<()> {
    for schema in [SEARCH_SCHEMA, DESCRIBE_SCHEMA, CALL_SCHEMA, RUN_SCHEMA] {
        let value: serde_json::Value = serde_json::from_str(schema)?;
        assert_eq!(value["additionalProperties"], false);
        let properties: Vec<&String> = value["properties"].as_object().map(|p| p.keys().collect()).unwrap_or_default();
        let required: Vec<&str> = value["required"].as_array().map(|r| r.iter().filter_map(|v| v.as_str()).collect()).unwrap_or_default();
        assert_eq!(properties.len(), required.len(), "{schema}");
    }
    let _ = Path::new("");
    Ok(())
}

/// The tool names a journaled step request offers.
fn offered_names(request: &str) -> Result<Vec<String>> {
    let request: serde_json::Value = serde_json::from_str(request)?;
    let tools = request["tools"].as_array().ok_or_else(|| anyhow::anyhow!("request has no tools array"))?;
    Ok(tools.iter().filter_map(|tool| tool["name"].as_str().map(str::to_owned)).collect())
}

/// lane:fixgate (SYN-6466, live16-onarm P1): the bridge tools are offered only when the turn's
/// journaled server line lists a server. With none, Core never sees them (live, every call was
/// refused `mcp_host_failed`); with one, all four are offered, and a replay offers the same set
/// from the journaled line even after the workspace config changes.
#[tokio::test]
async fn bridge_tools_are_offered_only_when_the_turn_lists_a_server() -> Result<()> {
    let bridge = [SEARCH, DESCRIBE, CALL, crate::mcp_bridge::RUN];
    let bare = Fixture::new("offer-none")?;
    let mut adapter = Adapter { script: Vec::new(), requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&bare, &bare.registry(), &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let offered = offered_names(&adapter.requests[0])?;
    assert!(offered.iter().any(|name| name == "read_file"), "{offered:?}");
    assert!(offered.iter().all(|name| !bridge.contains(&name.as_str())), "no server, no bridge tools: {offered:?}");
    assert!(bare.log().is_empty(), "no host op without a server: {:?}", bare.log());

    let served = Fixture::new("offer-served")?;
    served.enable_workspace_server()?;
    let registry = served.registry();
    let mut adapter = Adapter { script: vec![mcp_call("c1", "list_issues", "{}")], requests: Vec::new(), fail_at: Some(1) };
    assert!(drive(&served, &registry, &mut adapter).await.is_err());
    let offered = offered_names(&adapter.requests[0])?;
    assert!(bridge.iter().all(|tool| offered.iter().any(|name| name == tool)), "a listed server offers the bridge: {offered:?}");
    // The config no longer enables the server; the replayed step reads the journaled line.
    std::fs::remove_file(served.dir.join("workspace").join("synth-code.toml"))?;
    assert!(matches!(drive(&served, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(offered_names(&adapter.requests[1])?, offered, "a replay offers the same tools");
    Ok(())
}

/// SYN-6598 (MCP Phase 4): side agents (`role = "sideagent"`) may run read-class MCP calls,
/// while write-class calls are refused `mcp_tool_not_granted` with zero approval card proposed.
#[tokio::test]
async fn sideagent_mcp_is_strictly_read_only() -> Result<()> {
    let fixture = Fixture::new("sideagent-ro")?;
    let host = fixture.host();
    let workspace = fixture.dir.clone();
    // Seed a valid host-call cause for `turn-side` so `record_pin` can append `mcp.catalog.pinned`.
    fixture.with_db(|db| {
        db.execute(
            "INSERT INTO mcp_host_calls(run,turn,step,call_id,op,request,request_digest,workspace,role,actor,cause)
             VALUES(?1,'turn-side',0,'seed','call','{}','d',?2,'sideagent','advisor',?3)",
            rusqlite::params![RUN, workspace.to_str().unwrap_or_default(), fixture.cause],
        )?;
        Ok(())
    })?;
    let read_req = HostRequest {
        call_id: "side-read".to_owned(),
        intent: Intent::Call {
            server: "linear".to_owned(),
            tool: "list_issues".to_owned(),
            arguments: r#"{"team":"SYN"}"#.to_owned(),
        },
        caller: Caller { run: RUN.to_owned(), workspace: workspace.clone(), role: "sideagent".to_owned(), turn: None },
        actor: "advisor".to_owned(),
    };
    let read_res = resolve(&fixture.journal, host.clone(), "turn-side", &read_req).await?;
    let Resolution::Settled { output: read_out, .. } = read_res else {
        anyhow::bail!("expected sideagent read to settle without card");
    };
    assert!(read_out.contains("\"status\":\"complete\""), "{read_out}");
    assert!(read_out.contains("\"ok\":true"), "{read_out}");

    let write_req = HostRequest {
        call_id: "side-write".to_owned(),
        intent: Intent::Call {
            server: "linear".to_owned(),
            tool: "save_issue".to_owned(),
            arguments: r#"{"title":"blocked"}"#.to_owned(),
        },
        caller: Caller { run: RUN.to_owned(), workspace: workspace.clone(), role: "sideagent".to_owned(), turn: None },
        actor: "advisor".to_owned(),
    };
    let write_res = resolve(&fixture.journal, host.clone(), "turn-side", &write_req).await?;
    let Resolution::Settled { output: write_out, .. } = write_res else {
        anyhow::bail!("sideagent write must never propose an approval card");
    };
    assert!(write_out.contains("mcp_tool_not_granted"), "{write_out}");

    // Positive control: core calling the same write tool still proposes an approval card.
    let core_write = HostRequest {
        call_id: "core-write".to_owned(),
        caller: Caller { role: "core".to_owned(), ..write_req.caller.clone() },
        actor: "core".to_owned(),
        ..write_req
    };
    let core_res = resolve(&fixture.journal, host, "turn-side", &core_write).await?;
    assert!(matches!(core_res, Resolution::ProposeWrite { ref tool, .. } if tool == "save_issue"));

    // A read that the host will not send without the person: a card for Core, a refusal for a side agent.
    fixture.mode("longtext")?;
    let side = resolve(&fixture.journal, fixture.host(), "turn-side", &read_req).await?;
    assert!(matches!(side, Resolution::Settled { ref output, .. } if output.contains("mcp_text_needs_approval")));
    let core_read = HostRequest { caller: Caller { role: "core".to_owned(), ..read_req.caller.clone() }, ..read_req };
    let core = resolve(&fixture.journal, fixture.host(), "turn-side", &core_read).await?;
    assert!(matches!(core, Resolution::ProposeWrite { ref tool, .. } if tool == "list_issues"));
    Ok(())
}

/// Piggybacked `events` on a host-step reply are journaled as `mcp.event` in the settlement
/// transaction, deduplicated by `(run, server, event_id)`, and malformed entries never fail settlement.
#[tokio::test]
async fn host_step_journals_piggybacked_mcp_events_and_ignores_malformed() -> Result<()> {
    let fixture = Fixture::new("piggybacked-events")?;
    fixture.mode("events")?;
    let registry = fixture.registry();
    let mut adapter = Adapter {
        script: vec![mcp_call("c1", "list_issues", "{}"), String::new()],
        requests: Vec::new(),
        fail_at: None,
    };
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.count(events::EVENT_KIND)?, 1);
    let payload: String = fixture.with_db(|db| {
        Ok(db.query_row("SELECT payload FROM events WHERE run=? AND kind=?", params![RUN, events::EVENT_KIND], |r| r.get(0))?)
    })?;
    let parsed: serde_json::Value = serde_json::from_str(&payload)?;
    assert_eq!(parsed["server"], "linear");
    assert_eq!(parsed["event_id"], "piggy-1");
    assert_eq!(parsed["kind"], "resources.updated");
    assert_eq!(parsed["resource_uri"], "linear://issue/ENG-1");
    Ok(())
}

#[test]
fn plugin_read_requires_same_core_turn_and_exact_local_owner_approval() -> Result<()> {
    let fixture = Fixture::new("owner-plugin-approval")?;
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?1,?2,'core',?3)", params![RUN, TURN, fixture.cause])?;
        let body = crate::core_plugin::Body {
            workspace: fixture
                .dir
                .to_str()
                .ok_or_else(|| anyhow::anyhow!("UTF-8 fixture"))?
                .to_owned(),
            binding: crate::core_plugin::Binding {
                package: "reports".into(),
                install_identity: "a".repeat(64),
                revision: "b".repeat(64),
                tool: "summarize".into(),
                read_scope: vec!["summary.json".into()],
            },
            arguments: to_raw_value(&json!({"source_path": "summary.json"}))?,
            summary: json!({}),
        };
        let proposed = effect_delivery::propose(&tx, RUN, ProposalInput {
            cause: fixture.cause,
            origin: ProposalOrigin::Turn { id: TURN, actor: "core" },
            action: Action::PluginRead,
            before: None,
            effect: "read-report".to_owned(),
            name: "read-report.json".to_owned(),
            content: serde_json::to_string(&body)?,
        })?;
        assert!(effect_delivery::approve(&tx, RUN, &proposed.effect, "wrong-digest").is_err());
        tx.commit()?;
        assert!(effect_delivery::execute(db, RUN, &proposed.effect, &|| {}).is_err());

        let tx = db.transaction()?;
        effect_delivery::approve(&tx, RUN, &proposed.effect, &proposed.digest)?;
        tx.execute("UPDATE binding SET target='/wrong-workspace' WHERE id=1", [])?;
        tx.commit()?;
        assert!(effect_delivery::execute(db, RUN, &proposed.effect, &|| {}).is_err());

        db.execute("UPDATE binding SET target=?1 WHERE id=1", [&body.workspace])?;
        let Step::Perform(_) = effect_delivery::execute(db, RUN, &proposed.effect, &|| {})? else {
            anyhow::bail!("exact owner approval should authorize one dispatch");
        };
        Ok(())
    })
}

#[test]
fn plugin_read_wrong_argument_key_is_refused_and_exact_retry_proposes() -> Result<()> {
    let identity = "a".repeat(64);
    let revision = "b".repeat(64);
    let tools = || -> Result<Vec<crate::core_plugin::Tool>> {
        Ok(vec![serde_json::from_value(json!({
            "package": "invoice-reconcile",
            "tool": "reconcile_invoices",
            "install_identity": identity,
            "revision": revision,
            "read_scope": ["invoices.csv"],
            "description": "Read a scoped file",
        }))?])
    };
    let mut request = json!({
        "package": "invoice-reconcile",
        "tool": "reconcile_invoices",
        "install_identity": identity,
        "revision": revision,
        "arguments_json": r#"{"path":"invoices.csv"}"#,
    });
    let legacy: crate::core_plugin::Read = serde_json::from_value(request.clone())?;
    assert!(legacy.valid());
    assert!(matches!(
        prepare_plugin_read(&legacy, tools()?),
        Err(ToolRefusalCode::PluginArgumentsOutOfScope),
    ));
    let mut catalog = tools()?;
    let discovered = catalog.pop().context("one tool")?.discovery_output();
    request.as_object_mut().context("read request")?.remove("arguments_json");
    request["source_path"] = discovered["source_path"].clone();
    assert_eq!(request["source_path"], "invoices.csv");
    let retry: crate::core_plugin::Read = serde_json::from_value(request.clone())?;
    assert!(retry.valid());
    assert!(matches!(
        prepare_plugin_read(&retry, tools()?),
        Ok(Resolution::ProposePlugin { arguments, .. })
            if arguments.get() == r#"{"source_path":"invoices.csv"}"#,
    ));
    request["source_path"] = json!("../Birch/invoices.csv");
    let widened = serde_json::from_value(request.clone())?;
    assert!(matches!(
        prepare_plugin_read(&widened, tools()?),
        Err(ToolRefusalCode::PluginArgumentsOutOfScope),
    ));
    request["source_path"] = discovered["source_path"].clone();
    request["install_identity"] = json!("c".repeat(64));
    let stale = serde_json::from_value(request)?;
    assert!(matches!(
        prepare_plugin_read(&stale, tools()?),
        Err(ToolRefusalCode::PluginBindingChanged),
    ));
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[path = "paid_index_tests.rs"]
mod paid_index_tests;

#[test]
fn lookup_requires_an_intact_private_reply_for_this_attempt() -> Result<()> {
    use std::os::unix::fs::{OpenOptionsExt, symlink};
    use std::io::Write;

    let fixture = Fixture::new("receipt")?;
    let path = fixture.dir.join("attempt-one");
    let other = fixture.dir.join("attempt-two");
    assert!(lookup(&path).is_none());
    let write = |payload: &str| -> Result<()> {
        let digest = Sha256::new().chain_update(b"attempt-one").chain_update(payload);
        let mut file = std::fs::OpenOptions::new().create(true).write(true).truncate(true).mode(0o600).open(&path)?;
        write!(file, "{:x}\n{payload}", digest.finalize())?;
        Ok(())
    };
    write(r#"{"ok":true,"content":[],"is_error":false}"#)?;
    assert!(matches!(lookup(&path), Some(Ok(_))));
    std::fs::copy(&path, &other)?;
    assert!(lookup(&other).is_none());
    std::fs::remove_file(&other)?;
    symlink(&path, &other)?;
    assert!(lookup(&other).is_none());
    write(r#"{"ok":false,"code":"mcp_timeout","stage":"call","cause":"lost"}"#)?;
    assert!(lookup(&path).is_none());
    write(r#"{"ok":false,"code":"mcp_server_disabled","stage":"grant","cause":"disabled"}"#)?;
    assert!(matches!(lookup(&path), Some(Err(HostRefusal { code: McpRefusalCode::McpServerDisabled, .. }))));
    std::fs::write(&path, b"partial")?;
    assert!(lookup(&path).is_none());
    Ok(())
}
