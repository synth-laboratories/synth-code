//! Agent-tool grants, side-agent tools and replay (SYN-6425).
use super::*;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use anyhow::Result;
use rusqlite::Connection;
use std::path::PathBuf;

#[expect(
    clippy::disallowed_types,
    reason = "tests read tool replies and fixtures at the JSON wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "agent-tools-run";
const IDENTITY: &str = "agent-tools-run/turn-1";
const TURN: &str = "turn-1";

#[derive(Serialize)]
struct Empty {}

struct Journal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn journal(label: &str, policy: Option<&str>) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "agent-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    if let Some(policy) = policy {
        std::fs::write(dir.join("synth-code.toml"), policy)?;
    }
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    #[cfg(feature = "public-edition")] // lane:pubedition: these runs exercise pack-on mechanics (SYN-6299)
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

/// The shipped policy with the sideagent class granted the shared side-agent tools.
fn side_granted_policy() -> Result<String> {
    crate::agent_tools::policy_with_side_grant(r#""queue_to", "notify_user", "read_journal""#)
}

fn step<'a>(actor: &'a str, cause: i64) -> StepContext<'a> {
    StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor, cause }
}

fn call<'a>(call_id: &'a str, name: &'a str, arguments: &'a str) -> ToolCall<'a> {
    ToolCall { call_id, name, arguments }
}

fn count(tx: &Transaction, kind: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?", params![RUN, kind], |r| r.get(0))?)
}

fn registry() -> ToolRegistry {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
}

#[test]
fn ungranted_agent_tool_is_refused_with_a_typed_code() -> Result<()> {
    // Guard: removing the grant check in `ToolRegistry::dispatch` lets the call through.
    let mut journal = journal("refuse", Some(&crate::agent_tools::policy_with_side_grant("")?))?;
    let tx = journal.db.transaction()?;
    for (name, args) in [
        ("queue_to", r#"{"role":"core","message":"hi"}"#),
        ("notify_user", r#"{"text":"hi","level":"info"}"#),
        ("read_journal", r#"{"kinds":[],"since":0}"#),
    ] {
        let dispatch = registry().dispatch(&tx, &step("side", journal.cause), &call("c1", name, args))?;
        assert_eq!(dispatch, refused(ToolRefusalCode::ToolNotGranted), "{name}");
        assert_eq!(
            dispatch.settled_output().as_deref(),
            Some(r#"{"status":"refused","code":"tool_not_granted"}"#),
        );
    }
    assert_eq!(count(&tx, "agent.message")? + count(&tx, "agent.notice")?, 0);
    Ok(())
}

#[test]
fn grants_come_from_profile_data_not_agent_names() -> Result<()> {
    // Guard: the same actor flips from refused to dispatched only by editing the policy.
    let mut journal = journal("grant", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    assert!(check_grant(&tx, &step("side", journal.cause), "notify_user")?.is_none());
    assert_eq!(
        check_grant(&tx, &step("side", journal.cause), "delegate_subagents")?,
        Some(ToolRefusalCode::ToolNotGranted)
    );
    Ok(())
}

/// SYN-6299 (lane:pubedition): in the public edition the registry advertises agent tools, so the
/// run's pack switch is what keeps them from a pack-off run. Guard: dropping the `retain` in
/// `granted` leaves `notify_user` granted with the pack off.
#[cfg(feature = "public-edition")]
#[test]
fn public_pack_off_run_is_granted_no_agent_tool() -> Result<()> {
    let mut journal = journal("pack-off", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    assert!(granted(&tx, RUN, "side")?.iter().any(|name| name == "notify_user"));
    tx.execute("DELETE FROM profiles WHERE run=?", [RUN])?;
    let off = granted(&tx, RUN, "side")?;
    assert!(off.iter().all(|name| AgentTool::from_name(name).is_none()), "{off:?}");
    assert_eq!(
        check_grant(&tx, &step("side", journal.cause), "notify_user")?,
        Some(ToolRefusalCode::ToolNotGranted)
    );
    Ok(())
}

#[test]
fn queue_to_delivers_each_owned_monitor_occurrence_once() -> Result<()> {
    let policy = crate::agent_tools::policy_with_side_grant(r#""queue_to""#)?;
    let mut journal = journal("queue-monitor", Some(&policy))?;
    let tx = journal.db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults()?;
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    let core = step("core", journal.cause);
    let fire = |owner: &str| crate::journal::append_test_fact(
        &tx, RUN, "monitor.fired", journal.cause, serde_json::json!({"owner":owner}),
    );
    let notify = |id: &str, seq: i64| {
        let args = serde_json::json!({
            "role":"visualizer", "message":"render latest", "monitor_fact_seq":seq
        }).to_string();
        registry().dispatch(&tx, &core, &call(id, "queue_to", &args))
    };
    let seq = fire("core")?;
    let first = notify("observed", seq)?;
    assert!(matches!(first, ToolDispatch::Completed { .. }));
    assert_eq!(notify("wake", seq)?, first);
    assert_eq!(count(&tx, "agent.message")?, 1);
    assert_eq!(notify("other", fire("side")?)?, refused(ToolRefusalCode::ToolArgumentsInvalid));
    assert_eq!(notify("wrong-kind", journal.cause)?, refused(ToolRefusalCode::ToolArgumentsInvalid));
    assert!(matches!(notify("next", fire("core")?)?, ToolDispatch::Completed { .. }));
    assert_eq!(count(&tx, "agent.message")?, 2);
    Ok(())
}

#[test]
fn queue_to_happy_path_refusal_and_replay() -> Result<()> {
    let mut policy: toml::Table = toml::from_str(&side_granted_policy()?)?;
    policy["temper"]["tools"]["core"]["allow"]
        .as_array_mut()
        .ok_or_else(|| anyhow::anyhow!("Core tool grant fixture must be an array"))?
        .retain(|name| name.as_str() != Some("queue_to"));
    let mut journal = journal("queue", Some(&toml::to_string(&policy)?))?;
    let tx = journal.db.transaction()?;
    let context = step("side", journal.cause);
    let queue = call("q1", "queue_to", r#"{"role":"core","message":"retrying X fails on Y"}"#);
    let first = registry().dispatch(&tx, &context, &queue)?;
    assert!(matches!(first, ToolDispatch::Completed { .. }), "{first:?}");
    // Replay of the same call returns the recorded output and queues nothing new.
    // Guard: dropping `once` in `queue_to` makes the second dispatch append a second message.
    assert_eq!(registry().dispatch(&tx, &context, &queue)?, first);
    assert_eq!(count(&tx, "agent.message")?, 1);
    // The fixture withholds the Core tool grant. A refused call queues nothing.
    let denied = call("q2", "queue_to", r#"{"role":"side","message":"x"}"#);
    let refusal = registry().dispatch(&tx, &step("core", journal.cause), &denied)?;
    assert_eq!(refusal, refused(ToolRefusalCode::ToolNotGranted));
    let bad = call("q3", "queue_to", r#"{"role":"core"}"#);
    assert_eq!(registry().dispatch(&tx, &context, &bad)?, refused(ToolRefusalCode::ToolArgumentsInvalid));
    assert_eq!(count(&tx, "agent.message")?, 1);
    Ok(())
}

#[test]
fn queue_to_forwards_only_an_inbound_message_and_preserves_its_citations() -> Result<()> {
    let mut journal = journal("forward", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    let context = step("side", journal.cause);
    let original = "Open J1/trace, source dispatch, fact 41.";
    let seq = crate::journal::append_test_fact(&tx, RUN, "agent.message", journal.cause,
        json!({"from":"core", "to":"side", "mode":"queue", "summary":original}))?;
    let recipient = crate::node_actor::NodeActor { run: RUN, id: "side" };
    recipient.deliver(&tx, seq, crate::node_actor::MailboxMessage::Queue { text: original })?;
    let input = serde_json::to_value(recipient.pending(&tx)?)?;
    assert_eq!(input[0]["from"], "core");
    assert_eq!(input[0]["forward_message_seq"], seq);
    let args = json!({"role":"core", "forward_message_seq":seq}).to_string();
    let request = call("forward", "queue_to", &args);
    let sent = registry().dispatch(&tx, &context, &request)?;
    assert!(matches!(sent, ToolDispatch::Completed { .. }));
    assert_eq!(registry().dispatch(&tx, &context, &request)?, sent);
    let (outgoing, delivered): (i64, String) = tx.query_row(
        "SELECT seq,json_extract(payload,'$.summary') FROM events WHERE run=? AND kind='agent.message'
         AND json_extract(payload,'$.to')='core'", [RUN], |row| Ok((row.get(0)?, row.get(1)?)))?;
    assert_eq!(delivered, original);
    let annotated = json!({"role":"core","forward_message_seq":seq,"request":"Open the measured episodes."}).to_string();
    let req = call("annotated", "queue_to", &annotated);
    let result = registry().dispatch(&tx, &context, &req)?;
    assert!(matches!(result, ToolDispatch::Completed { .. }));
    assert_eq!(registry().dispatch(&tx, &context, &req)?, result);
    let forwarded: String = tx.query_row(
        "SELECT json_extract(payload,'$.summary') FROM events WHERE run=? AND kind='agent.message' ORDER BY seq DESC LIMIT 1",
        [RUN], |row| row.get(0))?;
    assert_eq!(forwarded, format!("Request from side: Open the measured episodes.\nForwarded message #{seq}: {original}"));
    for (id, args) in [
        ("orphan", json!({"role":"core","message":"body","request":"Open it."})),
        ("blank", json!({"role":"core","forward_message_seq":seq,"request":" "})),
        ("oversize", json!({"role":"core","forward_message_seq":seq,"request":"a".repeat(513)})),
        ("self-forward", json!({"role":"side","forward_message_seq":seq})),
        ("conflict", json!({"role":"core","forward_message_seq":seq,"message":"other"})),
    ] {
        assert_eq!(registry().dispatch(&tx, &context, &call(id, "queue_to", &args.to_string()))?,
            refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    // The call is well formed, but the number is no message to the caller: the refusal says what to send instead.
    for (id, seq) in [("unrelated", journal.cause), ("outbound", outgoing)] {
        let args = json!({"role":"core","forward_message_seq":seq}).to_string();
        let ToolDispatch::RefusedWith { code, refusal } = registry().dispatch(&tx, &context, &call(id, "queue_to", &args))? else {
            anyhow::bail!("{id} was not refused with a cause");
        };
        assert_eq!(code, ToolRefusalCode::MessageNotDelivered, "{id}");
        assert!(refusal.cause.contains("send your own words in message"), "{}", refusal.cause);
    }
    assert_eq!(count(&tx, "agent.message")?, 3);
    Ok(())
}

#[test]
fn notify_user_happy_path_refusal_and_replay() -> Result<()> {
    let mut journal = journal("notify", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    let context = step("side", journal.cause);
    let notice = call("n1", "notify_user", r#"{"text":"approval waiting 12 min","level":"warning"}"#);
    let first = registry().dispatch(&tx, &context, &notice)?;
    assert!(matches!(first, ToolDispatch::Completed { .. }), "{first:?}");
    // Guard: dropping `once` in `notify_user` journals a second notice on replay.
    assert_eq!(registry().dispatch(&tx, &context, &notice)?, first);
    assert_eq!(count(&tx, "agent.notice")?, 1);
    // A different call id is a different notice.
    let other = call("n2", "notify_user", r#"{"text":"budget near","level":"info"}"#);
    assert!(matches!(registry().dispatch(&tx, &context, &other)?, ToolDispatch::Completed { .. }));
    assert_eq!(count(&tx, "agent.notice")?, 2);
    // Guard: removing the text check admits a multi-line notice.
    let multi = call("n3", "notify_user", r#"{"text":"a\nb","level":"info"}"#);
    assert_eq!(registry().dispatch(&tx, &context, &multi)?, refused(ToolRefusalCode::NoticeTextInvalid));
    assert_eq!(count(&tx, "agent.notice")?, 2);
    Ok(())
}

#[test]
fn read_journal_is_bounded_and_filtered() -> Result<()> {
    let mut journal = journal("read", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    for _ in 0..READ_JOURNAL_ROWS + 5 {
        crate::journal::append_test_fact(&tx, RUN, "job.failed", journal.cause, Empty {})?;
    }
    let context = step("side", journal.cause);
    let read = |args: &str| -> Result<WireJson> {
        let ToolDispatch::Completed { output_json } = registry().dispatch(&tx, &context, &call("r", "read_journal", args))? else {
            anyhow::bail!("read_journal did not complete");
        };
        Ok(serde_json::from_str::<WireJson>(&output_json)?["output"].clone())
    };
    // Guard: removing the LIMIT/truncate returns every row.
    let all = read(r#"{"kinds":[],"since":0}"#)?;
    assert_eq!(all["facts"].as_array().map(Vec::len), Some(READ_JOURNAL_ROWS));
    assert_eq!(all["truncated"], true);
    assert!(all.get("hint").is_none(), "valid empty kinds must not emit a hint: {all}");
    // Omitting `kinds` reads all events since `since`, matching `kinds: []`.
    let omitted = read(r#"{"since":0}"#)?;
    assert_eq!(omitted["facts"].as_array().map(Vec::len), Some(READ_JOURNAL_ROWS));
    assert_eq!(omitted["truncated"], true);
    assert!(omitted.get("hint").is_none(), "omitting kinds must not emit a hint: {omitted}");
    // Guard: removing the kinds filter returns run.started too.
    let started = read(r#"{"kinds":["run.started"],"since":0}"#)?;
    assert_eq!(started["facts"].as_array().map(Vec::len), Some(1));
    assert_eq!(started["truncated"], false);
    assert!(started.get("hint").is_none(), "dotted kinds must not emit a hint: {started}");
    // Guard: non-dotted digest section names surface an actionable hint rather than silent empty facts.
    let section_names = read(r#"{"kinds":["turns","failures","tool_calls"],"since":0}"#)?;
    assert_eq!(section_names["facts"].as_array().map(Vec::len), Some(0));
    assert_eq!(section_names["truncated"], false);
    let hint = section_names["hint"].as_str().ok_or_else(|| anyhow::anyhow!("missing hint for non-dotted kinds"))?;
    assert!(
        hint.contains("turns") && hint.contains("failures") && hint.contains("tool_calls") && hint.contains("effect.refused"),
        "unexpected hint: {hint}"
    );
    let bad = registry().dispatch(&tx, &context, &call("r", "read_journal", r#"{"kinds":"x","since":0}"#))?;
    assert_eq!(bad, refused(ToolRefusalCode::ToolArgumentsInvalid));
    Ok(())
}

/// A side agent whose profile `tools` name granted, ungranted and workspace tools.
const SIDE_ENTRY: &str = r#"[
  {"name":"side","role":"side","enabled":true,"prompt":{"inline":{"text":"watch"}},
   "tools":["notify_user","read_journal","schedule_wake","read_file"],
   "wake":{"cadence":"none","signals":[]},"context":{"items":[]},
   "grants":{"queue_to":[],"revise_others":false,"workspace_write":false}}
]"#;

fn seed_side_entry(tx: &rusqlite::Transaction) -> Result<()> {
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::parse(SIDE_ENTRY)?;
    crate::profile_agents::store::seed(tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    Ok(())
}

#[test]
fn side_step_stays_tool_less_without_a_grant() -> Result<()> {
    // Guard: advertising agent tools without the grant filter makes this non-empty.
    let mut journal = journal("side-default", Some(&crate::agent_tools::policy_with_side_grant("")?))?;
    let tx = journal.db.transaction()?;
    seed_side_entry(&tx)?;
    assert!(registry().side_definitions(&tx, RUN, "side")?.is_empty());
    Ok(())
}

/// SYN-6425 decision: a side step is offered the class grant intersected with its own profile
/// `tools`. No entry for the actor is the empty set (today's advisory step).
#[test]
fn side_step_offers_the_grant_intersected_with_its_profile_tools() -> Result<()> {
    // Guard: dropping the `entry.tools` filter in `side_tools` advertises queue_to; dropping the
    // class-grant filter advertises schedule_wake; reading no entry as "all" fills the first assert.
    let mut granted = journal_with_grant()?;
    let tx = granted.db.transaction()?;
    assert!(registry().side_definitions(&tx, RUN, "side")?.is_empty(), "no applied set");
    seed_side_entry(&tx)?;
    let names: Vec<_> = registry().side_definitions(&tx, RUN, "side")?.into_iter().map(|t| t.name).collect();
    assert_eq!(names, ["notify_user", "read_journal"]);
    assert!(registry().side_definitions(&tx, RUN, "advisor")?.is_empty(), "no entry for actor");
    Ok(())
}

/// SYN-6429 gap 1: a profile agent's `grants.queue_to` bounds its `queue_to` targets on top of
/// the class grant. The shipped Advisor may queue only to core.
#[test]
fn queue_to_outside_the_agent_grant_is_refused_and_queues_nothing() -> Result<()> {
    // Guard: dropping `queue_target_granted` in `queue_to` delivers the visualizer message.
    let policy = crate::agent_tools::policy_with_side_grant(r#""queue_to""#)?;
    let mut journal = journal("queue-agent-grant", Some(&policy))?;
    let tx = journal.db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults()?;
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    let advisor = step("advisor", journal.cause);
    let out = call("q1", "queue_to", r#"{"role":"visualizer","message":"pin the loss chart"}"#);
    assert_eq!(registry().dispatch(&tx, &advisor, &out)?, refused(ToolRefusalCode::ToolNotGranted));
    assert_eq!(count(&tx, "agent.message")?, 0);
    // The same target is in the Manager's grant, so the class grant alone admits it.
    let manager = step("manager", journal.cause);
    let routed = registry().dispatch(&tx, &manager, &call("q2", "queue_to", r#"{"role":"visualizer","message":"x"}"#))?;
    assert!(matches!(routed, ToolDispatch::Completed { .. }), "{routed:?}");
    let core = registry().dispatch(&tx, &advisor, &call("q3", "queue_to", r#"{"role":"core","message":"y"}"#))?;
    assert!(matches!(core, ToolDispatch::Completed { .. }), "{core:?}");
    assert_eq!(count(&tx, "agent.message")?, 2);
    Ok(())
}

#[test]
fn queue_to_wakes_enabled_profile_side_agents_and_coalesces_message_wakes() -> Result<()> {
    let policy = crate::agent_tools::policy_with_side_grant(r#""queue_to""#)?;
    let mut journal = journal("queue-message-wake", Some(&policy))?;
    let tx = journal.db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults()?;
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    let core = step("core", journal.cause);

    // Two rapid messages to an idle visualizer deliver both inbox rows but coalesce to one wake input.
    let first = registry().dispatch(&tx, &core, &call("v1", "queue_to", r#"{"role":"visualizer","message":"render curve"}"#))?;
    let second = registry().dispatch(&tx, &core, &call("v2", "queue_to", r#"{"role":"visualizer","message":"highlight best"}"#))?;
    assert!(matches!(first, ToolDispatch::Completed { .. }), "{first:?}");
    assert!(matches!(second, ToolDispatch::Completed { .. }), "{second:?}");
    let vis_inbox: i64 = tx.query_row("SELECT count(*) FROM inbox WHERE run=? AND recipient='visualizer'", [RUN], |r| r.get(0))?;
    assert_eq!(vis_inbox, 2);
    let vis_queued: Vec<(String, String)> = tx
        .prepare("SELECT id, json_extract(entry,'$.submission.parts[0].text') FROM input_queue WHERE run=? AND target='visualizer' AND status='queued'")?
        .query_map([RUN], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(vis_queued.len(), 1, "rapid queue_to calls must coalesce: {vis_queued:?}");
    assert!(vis_queued[0].0.starts_with(crate::wakes::WOKEN_INPUT_PREFIX));
    let woken: WireJson = serde_json::from_str(&vis_queued[0].1)?;
    assert_eq!(woken["wake"]["key"], json!(crate::wakes::MESSAGE_KEY));
    assert_eq!(woken["wake"]["trigger"]["signal"]["kind"], json!("agent.message"));
    assert!(woken.get("setup").is_none(), "queue_to wake must not emit LaunchKind::Watch setup: {woken}");
    assert_eq!(count(&tx, "input.received")?, 0);

    // Enabled profile `advisor` receives under `advisor` (not aliased to legacy `side`) and wakes once.
    let adv = registry().dispatch(&tx, &core, &call("a1", "queue_to", r#"{"role":"advisor","message":"check CI"}"#))?;
    assert!(matches!(adv, ToolDispatch::Completed { .. }), "{adv:?}");
    let adv_inbox: i64 = tx.query_row("SELECT count(*) FROM inbox WHERE run=? AND recipient='advisor'", [RUN], |r| r.get(0))?;
    let side_inbox: i64 = tx.query_row("SELECT count(*) FROM inbox WHERE run=? AND recipient='side'", [RUN], |r| r.get(0))?;
    let adv_queued: i64 = tx.query_row("SELECT count(*) FROM input_queue WHERE run=? AND target='advisor' AND status='queued'", [RUN], |r| r.get(0))?;
    assert_eq!((adv_inbox, side_inbox, adv_queued), (1, 0, 1));
    assert_eq!(count(&tx, "input.received")?, 0);

    // Once the queued wake is claimed (mid-turn), sending more messages enqueues exactly one follow-up wake.
    tx.execute(
        "UPDATE input_queue SET entry = json_set(entry, '$.outcome.status', 'claimed')
         WHERE run=? AND target='visualizer' AND status='queued'",
        [RUN],
    )?;
    assert!(matches!(registry().dispatch(&tx, &core, &call("v3", "queue_to", r#"{"role":"visualizer","message":"mid-turn 1"}"#))?, ToolDispatch::Completed { .. }));
    assert!(matches!(registry().dispatch(&tx, &core, &call("v4", "queue_to", r#"{"role":"visualizer","message":"mid-turn 2"}"#))?, ToolDispatch::Completed { .. }));
    let followup_queued: i64 = tx.query_row("SELECT count(*) FROM input_queue WHERE run=? AND target='visualizer' AND status='queued'", [RUN], |r| r.get(0))?;
    let vis_wakes: i64 = tx.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.role')='visualizer' AND json_extract(payload,'$.key')=?",
        params![RUN, crate::wakes::WAKE_FIRED, crate::wakes::MESSAGE_KEY],
        |r| r.get(0),
    )?;
    assert_eq!((followup_queued, vis_wakes), (1, 2));

    // Visualizer's shipped grant now allows queuing back to core without emitting a wake.fired for core.
    let visualizer = step("visualizer", journal.cause);
    let reply = registry().dispatch(&tx, &visualizer, &call("vc1", "queue_to", r#"{"role":"core","message":"panel updated"}"#))?;
    assert!(matches!(reply, ToolDispatch::Completed { .. }), "{reply:?}");
    let core_inbox: i64 = tx.query_row("SELECT count(*) FROM inbox WHERE run=? AND recipient='core'", [RUN], |r| r.get(0))?;
    let core_wakes: i64 = tx.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.role')='core'",
        params![RUN, crate::wakes::WAKE_FIRED],
        |r| r.get(0),
    )?;
    assert_eq!((core_inbox, core_wakes), (1, 0));
    Ok(())
}

fn journal_with_grant() -> Result<Journal> {
    journal("side-granted", Some(&side_granted_policy()?))
}

#[test]
fn undispatched_agent_tools_stay_unadvertised() -> Result<()> {
    // Guard: dropping `AgentTool::dispatches` from advertisement offers always-refused tools.
    let names: Vec<_> = registry().definitions()?.into_iter().map(|t| t.name).collect();
    for tool in AgentTool::ALL {
        assert_eq!(names.contains(&tool.name()), tool.dispatches(), "{}", tool.name());
    }
    Ok(())
}

mod profile_tools {
    use super::*;
    use crate::agent_tools::profile::{Authority, Requested, authority};
    use crate::profile_agents::{AgentEntry, ToolCatalog, parse, store, validate};

    /// `side` (the side-agent actor) may revise others; `advisor` may not.
    const AGENTS: &str = r#"[
      {"name":"side","role":"side","enabled":true,"prompt":{"inline":{"text":"watch"}},
       "tools":["queue_to","agent_revise","agent_add","agent_remove","agent_rollback"],
       "wake":{"cadence":"none","signals":[]},"context":{"items":[]},
       "grants":{"queue_to":["core"],"revise_others":true,"workspace_write":false}},
      {"name":"advisor","role":"side","enabled":true,"prompt":{"inline":{"text":"advise"}},"tools":["read_journal"],
       "wake":{"cadence":"none","signals":[]},"context":{"items":[]},
       "grants":{"queue_to":[],"revise_others":false,"workspace_write":false}}
    ]"#;

    fn agents() -> Result<Vec<AgentEntry>> {
        Ok(parse(AGENTS)?)
    }

    fn policy() -> Result<String> {
        crate::agent_tools::policy_with_side_grant(r#""agent_revise", "agent_add", "agent_remove", "agent_rollback""#)
    }

    fn seeded(label: &str) -> Result<Journal> {
        let mut journal = journal(label, Some(&policy()?))?;
        let tx = journal.db.transaction()?;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        store::seed(&tx, RUN, &agents()?, &catalog, &store::ChangeActor::User)?;
        tx.commit()?;
        Ok(journal)
    }

    fn output(dispatch: ToolDispatch) -> Result<String> {
        dispatch.settled_output().ok_or_else(|| anyhow::anyhow!("agent tool awaited approval"))
    }

    #[test]
    fn agent_may_only_tune_itself_without_revise_others() -> Result<()> {
        // Guard: `may_target` in `profile::authority`.
        let agents = agents()?;
        let prompt = store::AgentRevision::Enabled(false);
        let advisor = agents.iter().find(|a| a.name == "advisor");
        assert_eq!(authority(advisor, Requested::Revise { agent: "advisor", revision: &prompt }), Authority::Allowed);
        assert_eq!(authority(advisor, Requested::Revise { agent: "side", revision: &prompt }), Authority::NotGranted);
        assert_eq!(authority(advisor, Requested::Remove { agent: "side" }), Authority::NotGranted);
        assert_eq!(authority(None, Requested::Revise { agent: "side", revision: &prompt }), Authority::NotGranted);
        Ok(())
    }

    #[test]
    fn revise_others_grant_allows_adjusting_other_agents() -> Result<()> {
        // Guard: the `revise_others` grant is read from the caller's entry, not its name.
        let agents = agents()?;
        let enabled = store::AgentRevision::Enabled(false);
        let side = agents.iter().find(|a| a.name == "side");
        assert_eq!(authority(side, Requested::Revise { agent: "advisor", revision: &enabled }), Authority::Allowed);
        assert_eq!(authority(side, Requested::Remove { agent: "advisor" }), Authority::Allowed);
        Ok(())
    }

    #[test]
    fn tools_grants_add_and_rollback_need_user_approval() -> Result<()> {
        // Guard: the NeedsApproval arms in `profile::authority`.
        let agents = agents()?;
        let side = agents.iter().find(|a| a.name == "side");
        let tools = store::AgentRevision::Tools(vec!["notify_user".into()]);
        let role = store::AgentRevision::Role(crate::profile_agents::RoleClass::Subagent);
        for revision in [tools, role, store::AgentRevision::Enabled(true)] {
            assert_eq!(authority(side, Requested::Revise { agent: "side", revision: &revision }), Authority::NeedsApproval);
        }
        assert_eq!(authority(side, Requested::Add), Authority::NeedsApproval);
        assert_eq!(authority(side, Requested::Rollback), Authority::NeedsApproval);
        Ok(())
    }

    #[test]
    fn agent_revise_dispatches_once_and_refuses_typed() -> Result<()> {
        let mut journal = seeded("profile-dispatch")?;
        let tx = journal.db.transaction()?;
        let side = step("side", journal.cause);
        let registry = registry();
        let names: Vec<_> = registry.side_definitions(&tx, RUN, "side")?.iter().map(|t| t.name).collect();
        assert_eq!(names, ["agent_revise", "agent_add", "agent_remove", "agent_rollback"]);
        let revise = r#"{"agent":"advisor","revision":{"field":"enabled","value":false},"reason":"quiet"}"#;
        let first = output(registry.dispatch(&tx, &side, &call("c1", "agent_revise", revise))?)?;
        assert_eq!(first, r#"{"status":"complete","output":{"outcome":"staged","base_version":1,"applies_at":"next_turn_boundary"}}"#);
        assert_eq!(output(registry.dispatch(&tx, &side, &call("c1", "agent_revise", revise))?)?, first);
        let receipts: i64 = tx.query_row("SELECT count(*) FROM agent_tool_receipts WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(receipts, 1);
        let tools = r#"{"agent":"advisor","revision":{"field":"tools","value":["notify_user"]},"reason":"more"}"#;
        assert!(matches!(registry.dispatch(&tx, &side, &call("c2", "agent_revise", tools))?, ToolDispatch::AwaitingApproval { .. }));
        let ghost = r#"{"agent":"ghost","revision":{"field":"enabled","value":false},"reason":"x"}"#;
        assert_eq!(
            output(registry.dispatch(&tx, &side, &call("c3", "agent_revise", ghost))?)?,
            r#"{"status":"refused","code":"agent_profile_refused","refusal":{"code":"unknown_agent","agent":"ghost"}}"#
        );
        // Core is not granted `agent_*` by the shipped policy.
        let core = step("core", journal.cause);
        assert_eq!(registry.dispatch(&tx, &core, &call("c4", "agent_revise", revise))?, refused(ToolRefusalCode::ToolNotGranted));
        Ok(())
    }

    fn staged_rows(tx: &Transaction) -> Result<i64> {
        Ok(tx.query_row("SELECT count(*) FROM agent_profile_staged WHERE run=?", [RUN], |r| r.get(0))?)
    }

    fn effect_rows(tx: &Transaction) -> Result<i64> {
        Ok(tx.query_row("SELECT count(*) FROM effects WHERE run=?", [RUN], |r| r.get(0))?)
    }

    /// Propose a gated change from `side`; returns (effect, digest).
    fn propose_gated(journal: &mut Journal, call_id: &str, name: &str, args: &str) -> Result<(String, String)> {
        let tx = journal.db.transaction()?;
        let side = step("side", journal.cause);
        let ToolDispatch::AwaitingApproval { effect_id, digest } = registry().dispatch(&tx, &side, &call(call_id, name, args))? else {
            anyhow::bail!("gated change did not propose");
        };
        // Guard: a proposal stages nothing before the user approves.
        assert_eq!(staged_rows(&tx)?, 0);
        tx.commit()?;
        Ok((effect_id, digest))
    }

    fn deliver(journal: &mut Journal, effect: &str) -> Result<()> {
        let crate::effect_delivery::Step::Perform(pending) = crate::effect_delivery::execute(&mut journal.db, RUN, effect, &|| {})? else {
            anyhow::bail!("approved profile effect did not dispatch");
        };
        let db = &mut journal.db;
        let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
        Ok(())
    }

    const TOOLS: &str = r#"{"agent":"advisor","revision":{"field":"tools","value":["notify_user"]},"reason":"more"}"#;

    #[test]
    fn approved_profile_change_stages_and_applies_at_the_turn_boundary() -> Result<()> {
        // Guard: the AgentProfile arm in `Settlement::commit` is the only path that stages.
        let mut journal = seeded("profile-approve")?;
        let (effect, digest) = propose_gated(&mut journal, "c1", "agent_revise", TOOLS)?;
        let tx = journal.db.transaction()?;
        let body: String = tx.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, effect.as_str()], |r| r.get(0))?;
        // The TUI card test (tests/test_approvals_agent_profile.py) decodes this exact body.
        assert_eq!(body, include_str!("agent_tools/agent_profile_proposal.json").trim_end());
        let card: WireJson = serde_json::from_str(&body)?;
        assert_eq!(
            card["diff"],
            serde_json::json!([{"entry":"advisor","field":"tools","before":["read_journal"],"after":["notify_user"]}])
        );
        crate::effect_delivery::approve(&tx, RUN, &effect, &digest)?;
        tx.commit()?;
        deliver(&mut journal, &effect)?;
        let tx = journal.db.transaction()?;
        assert_eq!(staged_rows(&tx)?, 1);
        let phase: String = tx.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect.as_str()], |r| r.get(0))?;
        assert_eq!(phase, "succeeded");
        // Still not applied mid-turn; the next boundary applies it.
        let advisor_tools = |tx: &Transaction| -> Result<Vec<String>> {
            let active = store::active(tx, RUN)?.ok_or_else(|| anyhow::anyhow!("no active set"))?;
            Ok(active.agents.into_iter().find(|a| a.name == "advisor").map(|a| a.tools).unwrap_or_default())
        };
        assert_eq!(advisor_tools(&tx)?, ["read_journal"]);
        assert_eq!(store::begin_turn(&tx, RUN, "turn-2")?, 2);
        assert_eq!(advisor_tools(&tx)?, ["notify_user"]);
        Ok(())
    }

    #[test]
    fn rejected_profile_change_stages_nothing() -> Result<()> {
        // Guard: rejection settles the call as denied; no staging path runs.
        let mut journal = seeded("profile-reject")?;
        let add = r#"{"entry":{"name":"scout","role":"side","enabled":true,"prompt":{"inline":{"text":"scout"}},"tools":[],
            "wake":{"cadence":"none","signals":[]},"context":{"items":[]},
            "grants":{"queue_to":[],"revise_others":false,"workspace_write":false}},"reason":"help"}"#;
        let (effect, digest) = propose_gated(&mut journal, "c1", "agent_add", add)?;
        let tx = journal.db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect, &digest)?;
        tx.commit()?;
        assert!(crate::effect_delivery::execute(&mut journal.db, RUN, &effect, &|| {}).is_err());
        let tx = journal.db.transaction()?;
        assert_eq!(staged_rows(&tx)?, 0);
        let phase: String = tx.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect.as_str()], |r| r.get(0))?;
        assert_eq!(phase, "denied");
        Ok(())
    }

    /// Apply a user change at a turn boundary, so the active set gains a version.
    fn apply_user_change(journal: &mut Journal, turn: &str, change: impl FnOnce(&Transaction, &ToolCatalog<'_>) -> Result<()>) -> Result<()> {
        let tx = journal.db.transaction()?;
        change(&tx, &ToolCatalog::new(crate::tool_registry::catalog_names()))?;
        store::begin_turn(&tx, RUN, turn)?;
        tx.commit()?;
        Ok(())
    }

    fn remove_advisor(tx: &Transaction, catalog: &ToolCatalog<'_>) -> Result<()> {
        let request = serde_json::from_str(r#"{"agent":"advisor","reason":"trim"}"#)?;
        crate::profile_agents::handlers::agent_remove(tx, RUN, &store::ChangeActor::User, &request, catalog)?;
        Ok(())
    }

    fn effect_body(journal: &mut Journal, effect: &str) -> Result<WireJson> {
        let body: String =
            journal.db.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, effect], |r| r.get(0))?;
        Ok(serde_json::from_str(&body)?)
    }

    #[test]
    fn rollback_card_shows_the_set_it_restores() -> Result<()> {
        // Guard: the rollback diff reads `store::previous`, not a placeholder.
        let mut journal = seeded("profile-rollback-card")?;
        apply_user_change(&mut journal, "turn-2", remove_advisor)?;
        let (effect, _) = propose_gated(&mut journal, "c1", "agent_rollback", r#"{"reason":"undo"}"#)?;
        assert_eq!(
            effect_body(&mut journal, &effect)?["diff"],
            serde_json::json!([
                {"entry":"*","field":"version","before":2,"after":1},
                {"entry":"*","field":"agents","before":["side"],"after":["side","advisor"]},
            ])
        );
        Ok(())
    }

    #[test]
    fn rollback_without_an_earlier_version_is_refused_typed() -> Result<()> {
        // Guard: no earlier set means no proposal, not a card restoring nothing.
        let mut journal = seeded("profile-rollback-none")?;
        let tx = journal.db.transaction()?;
        let dispatch = registry().dispatch(&tx, &step("side", journal.cause), &call("c1", "agent_rollback", r#"{"reason":"undo"}"#))?;
        assert_eq!(
            output(dispatch)?,
            r#"{"status":"refused","code":"agent_profile_refused","refusal":{"code":"no_previous_version"}}"#
        );
        assert_eq!(effect_rows(&tx)?, 0);
        Ok(())
    }

    #[test]
    fn replayed_gated_call_proposes_once() -> Result<()> {
        // Guard: `profile::propose` returns the existing effect for a replayed call id, even
        // after the agent set changed (a fresh proposal would carry a different diff).
        let mut journal = seeded("profile-replay")?;
        apply_user_change(&mut journal, "turn-2", remove_advisor)?;
        let first = propose_gated(&mut journal, "c1", "agent_rollback", r#"{"reason":"undo"}"#)?;
        let before = effect_body(&mut journal, &first.0)?;
        apply_user_change(&mut journal, "turn-3", |tx, catalog| {
            let request = serde_json::from_str(r#"{"agent":"side","revision":{"field":"enabled","value":false},"reason":"x"}"#)?;
            crate::profile_agents::handlers::agent_revise(tx, RUN, &store::ChangeActor::User, &request, catalog)?;
            Ok(())
        })?;
        let second = propose_gated(&mut journal, "c1", "agent_rollback", r#"{"reason":"undo"}"#)?;
        assert_eq!(first, second);
        assert_eq!(effect_body(&mut journal, &first.0)?, before);
        let tx = journal.db.transaction()?;
        assert_eq!(effect_rows(&tx)?, 1);
        Ok(())
    }

    #[test]
    fn staging_refused_on_reconcile_after_a_crash_settles_refused() -> Result<()> {
        // Guard: the Lookup arm of the AgentProfile refusal in `Settlement::commit`; a dispatch
        // receipt there is rejected for an in-doubt row and the effect never settles.
        let mut journal = seeded("profile-crash-refuse")?;
        let (effect, digest) = propose_gated(&mut journal, "c1", "agent_revise", TOOLS)?;
        let tx = journal.db.transaction()?;
        crate::effect_delivery::approve(&tx, RUN, &effect, &digest)?;
        tx.commit()?;
        // Crash after the Dispatching commit, before the settling one; the row is in doubt.
        let crate::effect_delivery::Step::Perform(_crashed) = crate::effect_delivery::execute(&mut journal.db, RUN, &effect, &|| {})? else {
            anyhow::bail!("approved profile effect did not dispatch");
        };
        drop(_crashed);
        crate::effect_delivery::mark_in_doubt(&mut journal.db, RUN, &effect)?;
        // Meanwhile the target agent is removed, so staging the change is refused.
        apply_user_change(&mut journal, "turn-2", remove_advisor)?;
        deliver(&mut journal, &effect)?;
        let tx = journal.db.transaction()?;
        let phase: String = tx.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect.as_str()], |r| r.get(0))?;
        assert_eq!(phase, "refused");
        assert_eq!(staged_rows(&tx)?, 0);
        Ok(())
    }

    #[test]
    fn registry_is_the_profile_tool_catalog() -> Result<()> {
        // Guard: `profiles::configure` validates against `tool_registry::catalog_names`.
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        let mut entries = agents()?;
        validate(&entries, &catalog)?;
        entries[0].tools.push("shell".into());
        assert_eq!(
            validate(&entries, &catalog),
            Err(crate::profile_agents::AgentRefusal::UnknownTool { agent: "side".into(), tool: "shell".into() })
        );
        Ok(())
    }
}

#[test]
fn read_journal_returns_glyph_bridge_facts() -> Result<()> {
    // lane:glyph2 — a registered Glyph producer's rows reach a side agent through read_journal.
    let mut journal = journal("glyph", Some(&side_granted_policy()?))?;
    let file = journal.dir.join("producer.ndjson");
    std::fs::write(&file, include_str!("glyph_bridge/fixtures/rlvr-three-actor-archive.ndjson"))?;
    let tx = journal.db.transaction()?;
    let registration =
        crate::glyph_bridge::Registration { stream: "rl".into(), endpoint: file, window_ms: None, stall_ms: None };
    crate::glyph_bridge::register(&tx, RUN, &registration)?;
    crate::wakes::ticker::journal_pass(&tx, 1_000)?;
    let context = step("side", journal.cause);
    let args = r#"{"kinds":["glyph.event"],"since":0}"#;
    let ToolDispatch::Completed { output_json } = registry().dispatch(&tx, &context, &call("g", "read_journal", args))? else {
        anyhow::bail!("read_journal did not complete");
    };
    let output = serde_json::from_str::<serde_json::Value>(&output_json)?["output"].clone();
    let facts = output["facts"].as_array().ok_or_else(|| anyhow::anyhow!("read_journal facts missing"))?;
    assert!(!facts.is_empty(), "read_journal returned no glyph.event facts");
    assert!(facts.iter().all(|fact| fact["kind"] == crate::glyph_bridge::EVENT_KIND), "{facts:?}");
    assert!(facts.iter().any(|fact| fact["payload"]["kind"] == "judgment" || fact.to_string().contains("judgment")));
    Ok(())
}

#[test]
fn notify_user_validates_draft_review_citations_inline() -> Result<()> {
    let mut journal = journal("notify-verify", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let defaults = crate::profile_agents::defaults()?;
    crate::profile_agents::store::seed(
        &tx,
        RUN,
        &defaults,
        &catalog,
        &crate::profile_agents::store::ChangeActor::User,
    )?;
    let packet = json!({
        "brief": {"revision": "release-spec/r2"},
        "evidence": [{"id": "evaluation", "revision": "evaluation/r7"}],
    });
    let prompt = format!("Verify draft.\nVerification request (JSON evidence):\n{packet}");
    crate::journal::append_test_fact(
        &tx,
        RUN,
        "input.received",
        journal.cause,
        json!({"id": TURN, "from": "owner", "target": "advisor", "parts": [{"type": "text", "text": prompt}]}),
    )?;
    crate::journal::append_explicit(
        &tx,
        RUN,
        "memory.read.recorded",
        journal.cause,
        json!({
            "role": "advisor",
            "store": "tanha",
            "id": "no-ga-yet",
            "scope": "repo",
            "path": "standards/no-ga-yet.md",
            "commit": "abc1234",
            "sha256": "deadbeef",
        }),
        FactMetadata {
            actor: ActorRef::Agent("advisor"),
            cause: CauseRef::Turn(TURN),
            subject: SubjectId::Node("advisor"),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    let context = step("advisor", journal.cause);

    // A combined citation is not a source ID. The refusal offers an exact pair for reuse.
    let typo_notice = json!({
        "verdict": "revise",
        "resonance": 0.25,
        "confidence": "high",
        "findings": [{
            "kind": "requirement",
            "status": "fail",
            "location": "Opening sentence",
            "source_id": "brief@release-spec/r2",
            "source_revision": "release-spec/r2",
            "reason": "Draft says GA while brief requires preview.",
        }],
        "next_step": "Keep the release in preview.",
    });
    let typo_dispatch = registry().dispatch(
        &tx,
        &context,
        &call("v1", "notify_user", &json!({"text": typo_notice.to_string(), "level": "warning"}).to_string()),
    )?;
    let ToolDispatch::RefusedWith { code, refusal } = typo_dispatch else {
        anyhow::bail!("expected typed refusal for source_id typo, got {typo_dispatch:?}");
    };
    assert_eq!(code, ToolRefusalCode::EvidenceRefInvalid);
    assert_eq!(refusal.code, "verifier_citation_invalid");
    assert_eq!(refusal.stage, "notify_user");
    let (_, pair) = refusal.cause.split_once("Example: ").ok_or_else(|| anyhow::anyhow!("citation example missing"))?;
    let citation = serde_json::from_str::<WireJson>(pair)?;
    assert_eq!(citation, json!({"source_id":"brief","source_revision":"release-spec/r2"}));
    assert_eq!(count(&tx, "agent.notice")?, 0);

    // Mismatched revision on an otherwise valid source_id is refused inline.
    let bad_rev = json!({
        "verdict": "revise",
        "resonance": 0.25,
        "confidence": "high",
        "findings": [{
            "kind": "requirement",
            "status": "fail",
            "location": "Opening sentence",
            "source_id": "evaluation",
            "source_revision": "unread/revision",
            "reason": "Draft says GA while brief requires preview.",
        }],
        "next_step": "Keep the release in preview.",
    });
    let bad_rev_dispatch = registry().dispatch(
        &tx,
        &context,
        &call("v2", "notify_user", &json!({"text": bad_rev.to_string(), "level": "warning"}).to_string()),
    )?;
    assert!(matches!(bad_rev_dispatch, ToolDispatch::RefusedWith { code: ToolRefusalCode::EvidenceRefInvalid, refusal }
        if refusal.cause.contains(r#"{"source_id":"evaluation","source_revision":"evaluation/r7"}"#)));
    assert_eq!(count(&tx, "agent.notice")?, 0);

    // Self-corrected notice citing brief and recorded tanha standard passes cleanly.
    let corrected = json!({
        "verdict": "revise",
        "resonance": 0.25,
        "confidence": "high",
        "findings": [
            {
                "kind": "requirement",
                "status": "fail",
                "location": "Opening sentence",
                "source_id": citation["source_id"],
                "source_revision": citation["source_revision"],
                "reason": "Draft says GA while brief requires preview.",
            },
            {
                "kind": "requirement",
                "status": "fail",
                "location": "Launch note",
                "source_id": "tanha/no-ga-yet",
                "source_revision": "abc1234",
                "reason": "Violates active preview-only standard.",
            },
        ],
        "next_step": "Keep the release in preview.",
    });
    let ok = registry().dispatch(
        &tx,
        &context,
        &call("v3", "notify_user", &json!({"text": corrected.to_string(), "level": "warning"}).to_string()),
    )?;
    assert!(matches!(ok, ToolDispatch::Completed { .. }), "{ok:?}");
    assert_eq!(count(&tx, "agent.notice")?, 1);
    Ok(())
}

#[test]
fn notify_user_validates_structured_json_seq_and_placeholders() -> Result<()> {
    let mut journal = journal("notify-json", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    let context = step("side", journal.cause);

    let malformed = registry().dispatch(
        &tx,
        &context,
        &call("j1", "notify_user", &json!({"text": "{not-valid-json", "level": "info"}).to_string()),
    )?;
    let ToolDispatch::RefusedWith { code, refusal } = malformed else {
        anyhow::bail!("expected NoticeTextInvalid for malformed JSON, got {malformed:?}");
    };
    assert_eq!(code, ToolRefusalCode::NoticeTextInvalid);
    assert_eq!(refusal.code, "notice_json_invalid");

    for (cid, payload, expected_code) in [
        ("j2", json!({"summary": "missing", "seq": 999_999}).to_string(), "citation_seq_not_found"),
        ("j3", json!({"summary": "zero", "seq": 0}).to_string(), "citation_seq_invalid"),
        ("j4", json!({"summary": "typed", "fact_seq": "abc"}).to_string(), "citation_seq_invalid"),
        (
            "j5",
            json!({"findings": [{"source_id": "source_id", "source_revision": "r1"}]}).to_string(),
            "citation_source_invalid",
        ),
        (
            "j6",
            json!({"citations": [{"source_id": "tanha/unread", "source_revision": "abc"}]}).to_string(),
            "verifier_citation_invalid",
        ),
    ] {
        let dispatch = registry().dispatch(
            &tx,
            &context,
            &call(cid, "notify_user", &json!({"text": payload, "level": "warning"}).to_string()),
        )?;
        let ToolDispatch::RefusedWith { code, refusal } = dispatch else {
            anyhow::bail!("{cid}: expected RefusedWith, got {dispatch:?}");
        };
        assert_eq!(code, ToolRefusalCode::EvidenceRefInvalid, "{cid}");
        assert_eq!(refusal.code, expected_code, "{cid}: {refusal:?}");
    }
    assert_eq!(count(&tx, "agent.notice")?, 0);

    let valid = json!({"summary": "observed run start", "seq": journal.cause}).to_string();
    let passed = registry().dispatch(
        &tx,
        &context,
        &call("j7", "notify_user", &json!({"text": valid, "level": "info"}).to_string()),
    )?;
    assert!(matches!(passed, ToolDispatch::Completed { .. }), "{passed:?}");
    assert_eq!(count(&tx, "agent.notice")?, 1);
    Ok(())
}

#[path = "agent_tools/revise_tests.rs"]
mod revise; // lane:revise
#[path = "agent_tools/review_after_pause_tests.rs"]
mod review_after_pause;
