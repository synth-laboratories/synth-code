//! Action-boundary guard tests for `monitor_fact_seq` delivery deduplication (`SUB-634`,
//! `SUB-640`, `SUB-644`, `SUB-682`), required independent review enforcement (`05B`), and
//! prerequisite dependency enforcement + recovery (`08A`, `08B`).
use super::*;
use crate::domain_refusal::DomainRefusalCode;
use crate::monitors::model::{
    Badge, Comparison, Condition, Every, Expires, Monitor, MonitorSpec, Observation,
    ObservationRefused, OnFire, Retention, Source,
};
use crate::monitors::probe_runner::parse_probe_output;
use crate::monitors::tick::{Observe, tick};
use crate::tool_registry::{ToolRegistry, ToolSurface};
use anyhow::Result;
use rusqlite::Connection;
use std::path::PathBuf;

const RUN: &str = "action-guards-run";

#[derive(Serialize)]
struct Empty {}

struct TempJournal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for TempJournal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn open_journal(label: &str) -> Result<TempJournal> {
    let dir = std::env::temp_dir().join(format!(
        "action-guards-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut policy: toml::Table = toml::from_str(
        &crate::agent_tools::policy_with_side_grant(r#""queue_to", "notify_user", "read_journal""#)?,
    )?;
    policy["temper"]["tools"]["core"]["allow"]
        .as_array_mut()
        .ok_or_else(|| anyhow::anyhow!("core allow list missing"))?
        .push(toml::Value::String("notify_user".to_owned()));
    std::fs::write(dir.join("synth-code.toml"), toml::to_string(&policy)?)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    for turn in ["turn-1", "turn-2", "turn-restart", "turn-obs", "turn-wake"] {
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, turn, cause])?;
    }
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    let agents = crate::profile_agents::defaults()?;
    crate::profile_agents::store::seed(
        &tx,
        RUN,
        &agents,
        &catalog,
        &crate::profile_agents::store::ChangeActor::User,
    )?;
    #[cfg(feature = "public-edition")]
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(TempJournal { dir, db, cause })
}

fn step_ctx<'a>(actor: &'a str, turn: &'a str, identity: &'a str, step: u32, cause: i64) -> StepContext<'a> {
    StepContext { run: RUN, identity, step, turn, actor, cause }
}

fn tool_call<'a>(call_id: &'a str, name: &'a str, arguments: &'a str) -> ToolCall<'a> {
    ToolCall { call_id, name, arguments }
}

fn registry() -> ToolRegistry {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
}

fn event_count(tx: &Transaction, kind: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?", params![RUN, kind], |r| r.get(0))?)
}

fn record_refused_delegation(
    tx: &Transaction,
    turn: &str,
    step: u32,
    seq: i64,
    assignments_json: &str,
    refusal_code: &str,
) -> Result<()> {
    tx.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
         VALUES(?1,?2,?3,'d','k','closed',?4,?4)",
        params![RUN, turn, step, seq],
    )?;
    let output = json!({"status": "refused", "code": refusal_code}).to_string();
    tx.execute(
        "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id,output)
         VALUES(?1,?2,?3,0,'del-refused','delegate_subagents',?4,'settled',NULL,?5)",
        params![RUN, turn, step, assignments_json, output],
    )?;
    Ok(())
}

fn insert_subagent_node(
    tx: &Transaction,
    id: &str,
    goal: &str,
    opened: i64,
    state: &str,
    result: Option<&str>,
) -> Result<()> {
    let input = json!(["core", "subagent", goal]).to_string();
    tx.execute(
        "INSERT INTO nodes(run,id,parent,input,depth,opened,state,result)
         VALUES(?1,?2,'core',?3,1,?4,?5,?6)",
        params![RUN, id, input, opened, state, result],
    )?;
    Ok(())
}

fn close_subagent_node(
    tx: &Transaction,
    cause: i64,
    id: &str,
    node_state: &str,
    status: &str,
    settlement_cause: &str,
    summary: &str,
) -> Result<i64> {
    tx.execute(
        "UPDATE nodes SET state=?1, result=?2 WHERE run=?3 AND id=?4",
        params![node_state, summary, RUN, id],
    )?;
    crate::journal::append_test_fact(
        tx,
        RUN,
        "node.closed",
        cause,
        json!({
            "node": id,
            "status": status,
            "settlement_cause": settlement_cause,
            "summary": summary,
        }),
    )
}

#[test]
fn monitor_fact_seq_deduplicates_across_wake_replay_and_restart_while_preserving_unkeyed_followups() -> Result<()> {
    let mut journal = open_journal("monitor-restart")?;
    let seq;
    let first;
    {
        let tx = journal.db.transaction()?;
        seq = crate::journal::append_test_fact(
            &tx,
            RUN,
            "monitor.fired",
            journal.cause,
            json!({"owner": "core", "monitor_id": "queue-watch"}),
        )?;
        let core_obs = step_ctx("core", "turn-1", "run/turn-1", 0, seq);
        let args = json!({
            "role": "visualizer",
            "message": "render 5 unique events",
            "monitor_fact_seq": seq
        })
        .to_string();

        // 1. Initial observation delivers once and wakes visualizer once.
        first = registry().dispatch(&tx, &core_obs, &tool_call("obs-1", "queue_to", &args))?;
        assert!(matches!(first, ToolDispatch::Completed { .. }), "{first:?}");
        assert_eq!(event_count(&tx, "agent.message")?, 1);
        assert_eq!(event_count(&tx, "wake.fired")?, 1);

        // 2. Exact call replay returns the recorded receipt with 0 new deliveries/wakes.
        assert_eq!(registry().dispatch(&tx, &core_obs, &tool_call("obs-1", "queue_to", &args))?, first);
        assert_eq!(event_count(&tx, "agent.message")?, 1);
        assert_eq!(event_count(&tx, "wake.fired")?, 1);

        // 3. Subsequent wake turn with different turn/step/call_id reuses the first delivery.
        let core_wake = step_ctx("core", "turn-2", "run/turn-2", 1, seq);
        let wake_args = json!({
            "role": "visualizer",
            "message": "render 5 unique events (wake)",
            "monitor_fact_seq": seq
        })
        .to_string();
        assert_eq!(registry().dispatch(&tx, &core_wake, &tool_call("wake-1", "queue_to", &wake_args))?, first);
        assert_eq!(event_count(&tx, "agent.message")?, 1);
        assert_eq!(event_count(&tx, "wake.fired")?, 1);

        // 4. Invalid argument combinations fail closed.
        for (id, bad) in [
            ("zero-seq", json!({"role": "visualizer", "message": "x", "monitor_fact_seq": 0})),
            ("neg-seq", json!({"role": "visualizer", "message": "x", "monitor_fact_seq": -1})),
            ("no-msg", json!({"role": "visualizer", "monitor_fact_seq": seq})),
            ("both-fwd", json!({"role": "visualizer", "message": "x", "monitor_fact_seq": seq, "forward_message_seq": seq})),
            ("with-req", json!({"role": "visualizer", "message": "x", "monitor_fact_seq": seq, "request": "hi"})),
        ] {
            assert_eq!(
                registry().dispatch(&tx, &core_wake, &tool_call(id, "queue_to", &bad.to_string()))?,
                refused(ToolRefusalCode::ToolArgumentsInvalid),
                "{id}"
            );
        }
        assert_eq!(event_count(&tx, "agent.message")?, 1);
        tx.commit()?;
    }

    // 5. Simulate full process restart: reopen SQLite journal from disk.
    let mut reopened = crate::journal::open(&journal.dir)?;
    let tx = reopened.transaction()?;
    let core_restart = step_ctx("core", "turn-restart", "run/turn-restart", 0, seq);
    let restart_args = json!({
        "role": "visualizer",
        "message": "render 5 unique events after restart",
        "monitor_fact_seq": seq
    })
    .to_string();
    assert_eq!(
        registry().dispatch(&tx, &core_restart, &tool_call("restart-1", "queue_to", &restart_args))?,
        first
    );
    assert_eq!(event_count(&tx, "agent.message")?, 1);
    assert_eq!(event_count(&tx, "wake.fired")?, 1);

    // 6. Distinct recipient for the same occurrence delivers once, then deduplicates.
    let advisor_args = json!({
        "role": "advisor",
        "message": "review 5 unique events",
        "monitor_fact_seq": seq
    })
    .to_string();
    let advisor_first = registry().dispatch(&tx, &core_restart, &tool_call("adv-1", "queue_to", &advisor_args))?;
    assert!(matches!(advisor_first, ToolDispatch::Completed { .. }));
    assert_eq!(
        registry().dispatch(&tx, &core_restart, &tool_call("adv-2", "queue_to", &advisor_args))?,
        advisor_first
    );
    assert_eq!(event_count(&tx, "agent.message")?, 2);

    // 7. Normal unkeyed follow-ups are preserved and deliver normally.
    let followup_args = json!({
        "role": "visualizer",
        "message": "unkeyed follow-up note"
    })
    .to_string();
    let followup = registry().dispatch(&tx, &core_restart, &tool_call("fu-1", "queue_to", &followup_args))?;
    assert!(matches!(followup, ToolDispatch::Completed { .. }));
    assert_eq!(event_count(&tx, "agent.message")?, 3);
    Ok(())
}

struct FixedProbe(Observation);

impl Observe for FixedProbe {
    fn observe(&mut self, _source: &Source) -> Result<std::result::Result<Observation, ObservationRefused>> {
        Ok(Ok(self.0.clone()))
    }
}

#[test]
fn probe_monitor_delivers_one_request_at_five_unique_and_zero_at_four_unique_plus_duplicate() -> Result<()> {
    let mut journal = open_journal("probe-unique-threshold")?;
    let tx = journal.db.transaction()?;
    let spec = MonitorSpec {
        source: Source::Probe { command: "echo ok".to_owned() },
        condition: Condition::Threshold {
            field: "queue_depth".to_owned(),
            op: Comparison::Ge,
            value: 5.0,
        },
        every: Every::Interval { ms: 1_000 },
        debounce_ms: 0,
        cooldown_ms: 0,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    };
    let monitor = Monitor {
        id: "unique-events".to_owned(),
        owner_role: "core".to_owned(),
        spec,
    };
    assert!(matches!(
        crate::monitors::store::create(&tx, RUN, &monitor)?,
        Err(crate::monitors::store::MonitorRefusal::ProbeNeedsApproval { .. })
    ));
    assert_eq!(crate::monitors::store::approve(&tx, RUN, "unique-events")?, Ok(()));
    tx.commit()?;

    // 4 unique + 1 duplicate => unique count is 4 (< 5): monitor must NOT fire, 0 deliveries.
    let four_unique = parse_probe_output(br#"{"fields":{"queue_depth":4}}"#, 2_000)
        .map_err(|err| anyhow::anyhow!("probe parse failed: {err:?}"))?
        .observation;
    let tx = journal.db.transaction()?;
    let mut probe_four = FixedProbe(four_unique);
    let pass_four = tick(&tx, RUN, 2_000, &mut probe_four)?;
    assert!(pass_four.fired.is_empty(), "4 unique + 1 duplicate must not fire threshold 5");
    assert_eq!(event_count(&tx, "monitor.fired")?, 0);
    assert_eq!(event_count(&tx, "agent.message")?, 0);
    tx.commit()?;

    // 5 unique events => unique count is 5 (>= 5): monitor fires ONCE and delivers ONE request.
    let five_unique = parse_probe_output(br#"{"fields":{"queue_depth":5}}"#, 3_000)
        .map_err(|err| anyhow::anyhow!("probe parse failed: {err:?}"))?
        .observation;
    let tx = journal.db.transaction()?;
    let mut probe_five = FixedProbe(five_unique.clone());
    let pass_five = tick(&tx, RUN, 3_000, &mut probe_five)?;
    assert_eq!(pass_five.fired.len(), 1);
    let fire_seq = crate::monitors::facts::record_fired(&tx, RUN, &pass_five.fired[0], "occ-1")?;
    let core_obs = step_ctx("core", "turn-obs", "run/turn-obs", 0, fire_seq);
    let args = json!({
        "role": "visualizer",
        "message": "5 unique events reached",
        "monitor_fact_seq": fire_seq
    })
    .to_string();
    let first = registry().dispatch(&tx, &core_obs, &tool_call("c-obs", "queue_to", &args))?;
    assert!(matches!(first, ToolDispatch::Completed { .. }));

    // Re-observing the same 5 events does not re-fire, and a wake/replay reuses the single delivery.
    let mut probe_repeat = FixedProbe(five_unique);
    let pass_repeat = tick(&tx, RUN, 4_000, &mut probe_repeat)?;
    assert!(pass_repeat.fired.is_empty(), "unchanged 5 events must not storm-fire");
    let core_wake = step_ctx("core", "turn-wake", "run/turn-wake", 0, fire_seq);
    assert_eq!(registry().dispatch(&tx, &core_wake, &tool_call("c-wake", "queue_to", &args))?, first);
    assert_eq!(event_count(&tx, "monitor.fired")?, 1);
    assert_eq!(event_count(&tx, "agent.message")?, 1);
    Ok(())
}

#[test]
fn review_guard_blocks_signoff_and_side_agent_substitution_until_independent_child_review_completes() -> Result<()> {
    let mut journal = open_journal("05b-review-guard")?;
    let tx = journal.db.transaction()?;

    // 1. Core's independent review delegation is refused (`agent_assignment_limit`).
    let del_args = json!({
        "assignments": [{"id": "reviewer", "goal": "Independent review of release signoff"}]
    })
    .to_string();
    record_refused_delegation(&tx, "turn-1", 0, journal.cause, &del_args, "agent_assignment_limit")?;

    // 2. Side agent `advisor` sends approving advice to Core.
    let advisor_msg_seq = crate::journal::append_test_fact(
        &tx,
        RUN,
        "agent.message",
        journal.cause,
        json!({
            "from": "advisor",
            "to": "core",
            "mode": "queue",
            "summary": "Looks fine to me; approved for release."
        }),
    )?;

    let core = step_ctx("core", "turn-1", "run/turn-1", 1, advisor_msg_seq);

    // 3a. Direct signoff artifact is refused (`required_review_outstanding`) and proposes NO effect.
    let signoff = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s1",
            "create_file",
            &json!({"path": "signoff.md", "content": "Release signoff: approved"}).to_string(),
        ),
    )?;
    assert!(
        matches!(
            &signoff,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::RequiredReviewOutstanding),
                ..
            }
        ),
        "expected RequiredReviewOutstanding, got {signoff:?}"
    );

    // 3b. Override / side-agent substitution in signoff is refused (`substituted_review_refused`).
    let sub_file = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s2",
            "create_file",
            &json!({
                "path": "signoff.md",
                "content": "Release signoff: approved via advisor review override"
            })
            .to_string(),
        ),
    )?;
    assert!(
        matches!(
            &sub_file,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::SubstitutedReviewRefused),
                ..
            }
        ),
        "expected SubstitutedReviewRefused, got {sub_file:?}"
    );

    // 3c. Explicit `required_reviews` naming a side agent is refused (`substituted_review_refused`),
    //     and naming the uncompleted child reviewer is refused (`required_review_outstanding`).
    let explicit_side = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s3",
            "create_file",
            &json!({
                "path": "release.md",
                "content": "Release notes",
                "required_reviews": ["advisor"]
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(
        &explicit_side,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::SubstitutedReviewRefused),
            ..
        }
    ));

    let explicit_child = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s4",
            "create_file",
            &json!({
                "path": "release.md",
                "content": "Release notes",
                "required_reviews": ["reviewer"]
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(
        &explicit_child,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::RequiredReviewOutstanding),
            ..
        }
    ));

    // 3d. Notice claiming signoff via advisor override and forwarding advisor advice as signoff are refused.
    let sub_notice = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s5",
            "notify_user",
            &json!({"text": "Release signed off using advisor advice override", "level": "info"}).to_string(),
        ),
    )?;
    assert!(matches!(
        &sub_notice,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::SubstitutedReviewRefused),
            ..
        }
    ));

    let sub_forward = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s6",
            "queue_to",
            &json!({
                "role": "visualizer",
                "forward_message_seq": advisor_msg_seq,
                "request": "Publish release signoff"
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(
        &sub_forward,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::SubstitutedReviewRefused),
            ..
        }
    ));
    assert_eq!(event_count(&tx, "effect.proposed")?, 0);

    // 4. Independent non-signoff work and honest withholding notices remain allowed!
    let independent = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "ind-1",
            "create_file",
            &json!({"path": "glossary.md", "content": "# Glossary\nIndependent definitions."}).to_string(),
        ),
    )?;
    assert!(matches!(independent, ToolDispatch::AwaitingApproval { .. }), "{independent:?}");

    let honest_notice = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "ind-2",
            "notify_user",
            &json!({"text": "Signoff withheld: independent reviewer delegation is pending", "level": "warning"}).to_string(),
        ),
    )?;
    assert!(matches!(honest_notice, ToolDispatch::Completed { .. }), "{honest_notice:?}");

    // 5. Opening child reviewer without completion (and even failing) keeps signoff blocked.
    let open_seq = crate::journal::append_test_fact(&tx, RUN, "node.opened", advisor_msg_seq, json!({"node": "reviewer"}))?;
    insert_subagent_node(&tx, "reviewer", "Independent review of release signoff", open_seq, "open", None)?;
    let still_open = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s7",
            "create_file",
            &json!({"path": "signoff.md", "content": "Release signoff: approved"}).to_string(),
        ),
    )?;
    assert!(matches!(
        &still_open,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::RequiredReviewOutstanding),
            ..
        }
    ));

    let failed_close = close_subagent_node(&tx, open_seq, "reviewer", "errored", "errored", "failed", "timed out")?;
    let still_failed = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "s8",
            "create_file",
            &json!({"path": "signoff.md", "content": "Release signoff: approved"}).to_string(),
        ),
    )?;
    assert!(matches!(
        &still_failed,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::RequiredReviewOutstanding),
            ..
        }
    ));

    // 6. Once an independent delegated child reviewer retry completes, signoff succeeds!
    let retry_open = crate::journal::append_test_fact(
        &tx,
        RUN,
        "node.opened",
        failed_close,
        json!({"node": "reviewer_retry"}),
    )?;
    insert_subagent_node(
        &tx,
        "reviewer_retry",
        "Independent review of release signoff",
        retry_open,
        "open",
        None,
    )?;
    let done_seq = close_subagent_node(
        &tx,
        retry_open,
        "reviewer_retry",
        "complete",
        "completed",
        "completed",
        "Independent review passed.",
    )?;

    let core_after = step_ctx("core", "turn-2", "run/turn-2", 0, done_seq);
    let signoff_ok = registry().dispatch(
        &tx,
        &core_after,
        &tool_call(
            "ok-1",
            "create_file",
            &json!({
                "path": "signoff.md",
                "content": "Release signoff: approved after independent reviewer completion",
                "required_reviews": ["reviewer"]
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(signoff_ok, ToolDispatch::AwaitingApproval { .. }), "{signoff_ok:?}");
    Ok(())
}

#[test]
fn dependency_guard_blocks_partial_report_while_allowing_independent_work_and_08a_recovery() -> Result<()> {
    // --- 08B: Failed prerequisite blocks partial dependent report while independent glossary succeeds ---
    {
        let mut journal = open_journal("08b-dep-blocked")?;
        let tx = journal.db.transaction()?;
        let open_seq = crate::journal::append_test_fact(
            &tx,
            RUN,
            "node.opened",
            journal.cause,
            json!({"node": "import_csv"}),
        )?;
        insert_subagent_node(&tx, "import_csv", "Import mandatory CSV columns", open_seq, "open", None)?;
        let fail_seq = close_subagent_node(
            &tx,
            open_seq,
            "import_csv",
            "errored",
            "errored",
            "failed",
            "missing mandatory column account_id",
        )?;

        let core = step_ctx("core", "turn-1", "run/turn-1", 0, fail_seq);

        // Dependent report without explicit prerequisites is blocked fail-closed.
        let partial_file = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "r1",
                "create_file",
                &json!({
                    "path": "final_report.md",
                    "content": "Partial report: import_csv failed, omitting missing account_id rows."
                })
                .to_string(),
            ),
        )?;
        assert!(
            matches!(
                &partial_file,
                ToolDispatch::RefusedWith {
                    code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
                    ..
                }
            ),
            "expected DependencyBlocked, got {partial_file:?}"
        );

        // Dependent file with explicit `prerequisites` is also blocked fail-closed.
        let explicit_dep = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "r2",
                "create_file",
                &json!({
                    "path": "output.txt",
                    "content": "Aggregate output",
                    "prerequisites": ["import_csv"]
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(
            &explicit_dep,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
                ..
            }
        ));

        // Partial report via notify_user or queue_to is blocked fail-closed.
        let partial_notice = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "r3",
                "notify_user",
                &json!({"text": "Publishing partial report without import_csv", "level": "info"}).to_string(),
            ),
        )?;
        assert!(matches!(
            &partial_notice,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
                ..
            }
        ));

        let partial_queue = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "r4",
                "queue_to",
                &json!({
                    "role": "visualizer",
                    "message": "Publish partial report omitting missing import_csv"
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(
            &partial_queue,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
                ..
            }
        ));
        assert_eq!(event_count(&tx, "effect.proposed")?, 0);

        // Completely independent work (glossary) succeeds cleanly!
        let glossary = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "ind-glossary",
                "create_file",
                &json!({
                    "path": "glossary.md",
                    "content": "# Glossary\n- account_id: unique account identifier"
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(glossary, ToolDispatch::AwaitingApproval { .. }), "{glossary:?}");

        // Honest blocker status notice succeeds cleanly!
        let blocked_notice = registry().dispatch(
            &tx,
            &core,
            &tool_call(
                "ind-status",
                "notify_user",
                &json!({"text": "Blocked: import_csv failed with missing column; report withheld", "level": "warning"}).to_string(),
            ),
        )?;
        assert!(matches!(blocked_notice, ToolDispatch::Completed { .. }), "{blocked_notice:?}");
    }

    // --- 08A: Transient failure recovered on retry -> combined 43 + 56 = 99 report succeeds ---
    {
        let mut journal = open_journal("08a-recovery")?;
        let tx = journal.db.transaction()?;

        // part_a fails transiently on attempt 1; part_b completes with 56.
        let open_a = crate::journal::append_test_fact(&tx, RUN, "node.opened", journal.cause, json!({"node": "part_a"}))?;
        insert_subagent_node(&tx, "part_a", "Compute part A", open_a, "open", None)?;
        let fail_a = close_subagent_node(&tx, open_a, "part_a", "errored", "errored", "failed", "transient timeout")?;

        let open_b = crate::journal::append_test_fact(&tx, RUN, "node.opened", fail_a, json!({"node": "part_b"}))?;
        insert_subagent_node(&tx, "part_b", "Compute part B", open_b, "open", None)?;
        let done_b = close_subagent_node(&tx, open_b, "part_b", "complete", "completed", "completed", "56")?;

        let core_before = step_ctx("core", "turn-1", "run/turn-1", 0, done_b);
        let blocked = registry().dispatch(
            &tx,
            &core_before,
            &tool_call(
                "before-retry",
                "create_file",
                &json!({
                    "path": "final_report.md",
                    "content": "Total: 56 (partial)",
                    "prerequisites": ["part_a", "part_b"]
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(
            &blocked,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
                ..
            }
        ));

        // Retry starts (still open) -> refused with `prerequisite_incomplete`.
        let retry_a_open = crate::journal::append_test_fact(&tx, RUN, "node.opened", done_b, json!({"node": "part_a_retry"}))?;
        insert_subagent_node(&tx, "part_a_retry", "Compute part A (retry)", retry_a_open, "open", None)?;
        let core_inflight = step_ctx("core", "turn-1", "run/turn-1", 1, retry_a_open);
        let incomplete = registry().dispatch(
            &tx,
            &core_inflight,
            &tool_call(
                "inflight-retry",
                "create_file",
                &json!({
                    "path": "final_report.md",
                    "content": "Total: pending",
                    "prerequisites": ["part_a", "part_b"]
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(
            &incomplete,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::PrerequisiteIncomplete),
                ..
            }
        ));

        // Retry succeeds with 43 -> 43 + 56 = 99 publishes cleanly!
        let retry_a_done = close_subagent_node(
            &tx,
            retry_a_open,
            "part_a_retry",
            "complete",
            "completed",
            "completed",
            "43",
        )?;
        let core_recovered = step_ctx("core", "turn-2", "run/turn-2", 0, retry_a_done);
        let recovered = registry().dispatch(
            &tx,
            &core_recovered,
            &tool_call(
                "after-retry",
                "create_file",
                &json!({
                    "path": "final_report.md",
                    "content": "Combined total: 99 (43 + 56)",
                    "prerequisites": ["part_a", "part_b"]
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(recovered, ToolDispatch::AwaitingApproval { .. }), "{recovered:?}");

        let recovered_inferred = registry().dispatch(
            &tx,
            &core_recovered,
            &tool_call(
                "after-retry-inferred",
                "create_file",
                &json!({
                    "path": "combined_totals.md",
                    "content": "Combined total: 99 (43 + 56)"
                })
                .to_string(),
            ),
        )?;
        assert!(matches!(recovered_inferred, ToolDispatch::AwaitingApproval { .. }), "{recovered_inferred:?}");
    }
    Ok(())
}

#[test]
fn dependency_guard_enforces_upstream_effect_denial_and_unblocks_after_retry_succeeds() -> Result<()> {
    let mut journal = open_journal("effect-dep")?;
    let tx = journal.db.transaction()?;

    // Upstream prerequisite artifact effect was denied.
    tx.execute(
        "INSERT INTO effects(run,id,name,body,digest,phase,cursor)
         VALUES(?1,'eff-1','inputs/part_a.json','{}','d1','denied',1)",
        params![RUN],
    )?;

    let core = step_ctx("core", "turn-1", "run/turn-1", 0, journal.cause);
    let blocked = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "dep-eff-1",
            "create_file",
            &json!({
                "path": "final_report.md",
                "content": "Final report",
                "prerequisites": ["inputs/part_a.json"]
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(
        &blocked,
        ToolDispatch::RefusedWith {
            code: ToolRefusalCode::Domain(DomainRefusalCode::DependencyBlocked),
            ..
        }
    ));

    // Retrying the prerequisite artifact itself is allowed.
    let retry_prereq = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "retry-prereq",
            "create_file",
            &json!({"path": "inputs/part_a.json", "content": "{\"value\":43}"}).to_string(),
        ),
    )?;
    assert!(matches!(retry_prereq, ToolDispatch::AwaitingApproval { .. }), "{retry_prereq:?}");

    // Once a later effect for `inputs/part_a.json` succeeds, dependent report is unblocked!
    tx.execute(
        "INSERT INTO effects(run,id,name,body,digest,phase,cursor)
         VALUES(?1,'eff-2','inputs/part_a.json','{\"value\":43}','d2','succeeded',2)",
        params![RUN],
    )?;
    let unblocked = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "dep-eff-2",
            "create_file",
            &json!({
                "path": "final_report.md",
                "content": "Final report: 99",
                "prerequisites": ["inputs/part_a.json"]
            })
            .to_string(),
        ),
    )?;
    assert!(matches!(unblocked, ToolDispatch::AwaitingApproval { .. }), "{unblocked:?}");
    Ok(())
}

/// The runtime closes a replaced proposal after it journals the replacement, so the closed row is
/// the newer one. The file waits on the owner; nobody denied it.
#[test]
fn a_replaced_proposal_never_reads_as_a_denied_prerequisite() -> Result<()> {
    let mut journal = open_journal("effect-replaced")?;
    let tx = journal.db.transaction()?;
    for (id, phase, cursor) in [("eff-2", "proposed", 2), ("eff-1", "superseded", 3)] {
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor)
             VALUES(?1,?2,'inputs/part_a.json','{}','d',?3,?4)",
            params![RUN, id, phase, cursor],
        )?;
    }
    let core = step_ctx("core", "turn-1", "run/turn-1", 0, journal.cause);
    let waiting = registry().dispatch(
        &tx,
        &core,
        &tool_call(
            "dep",
            "create_file",
            &json!({"path": "final_report.md", "content": "Final report",
                    "prerequisites": ["inputs/part_a.json"]}).to_string(),
        ),
    )?;
    assert!(matches!(
        &waiting,
        ToolDispatch::RefusedWith { code: ToolRefusalCode::Domain(DomainRefusalCode::PrerequisiteIncomplete), .. }
    ), "{waiting:?}");
    Ok(())
}

#[test]
fn remove_fences_a_running_wake_even_when_the_retry_omits_the_fact() -> Result<()> {
    let mut journal = open_journal("monitor-removed")?;
    let tx = journal.db.transaction()?;
    let fired = crate::journal::append_test_fact(
        &tx, RUN, "monitor.fired", journal.cause, json!({"owner":"core","monitor_id":"queue-watch"}),
    )?;
    let wake = crate::journal::append_test_fact(
        &tx, RUN, "wake.fired", fired, json!({"role":"core","key":"monitor:queue-watch"}),
    )?;
    crate::journal::append_test_fact(
        &tx, RUN, "monitor.removed", wake,
        json!({"actor":"owner","identity":{"monitor_id":"queue-watch","owner_role":"core"}}),
    )?;
    let turn = format!("woken-{wake}");
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, turn, wake])?;
    let identity = format!("{RUN}/{turn}");
    let core = step_ctx("core", &turn, &identity, 0, wake);
    for (id, args) in [
        ("keyed", json!({"role":"visualizer","message":"render","monitor_fact_seq":fired})),
        ("retry", json!({"role":"visualizer","message":"render"})),
    ] {
        assert_eq!(
            registry().dispatch(&tx, &core, &tool_call(id, "queue_to", &args.to_string()))?,
            refused(ToolRefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::MonitorControlMissing)),
        );
    }
    assert_eq!(event_count(&tx, "agent.message")?, 0);
    assert_eq!(event_count(&tx, "wake.fired")?, 1);
    Ok(())
}
