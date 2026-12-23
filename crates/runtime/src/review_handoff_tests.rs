use super::*;
use std::path::PathBuf;

#[path = "figures/tests.rs"]
mod figures;

struct JournalDir(PathBuf);

impl Drop for JournalDir {
    fn drop(&mut self) {
        if let Err(error) = std::fs::remove_dir_all(&self.0) {
            eprintln!("remove Advisor test journal {}: {error}", self.0.display());
        }
    }
}

fn open_advisor_journal(label: &str) -> Result<(JournalDir, rusqlite::Connection)> {
    let directory = JournalDir(std::env::temp_dir().join(format!(
        "advisor-review-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    )));
    std::fs::create_dir_all(&directory.0)?;
    let db = crate::journal::open(&directory.0)?;
    Ok((directory, db))
}

fn seed_advisor(tx: &Transaction<'_>) -> Result<()> {
    tx.execute("INSERT INTO runs VALUES('run')", [])?;
    tx.execute("INSERT INTO run_state VALUES('run','active')", [])?;
    #[cfg(feature = "public-edition")]
    crate::edition::test_pack_on(tx, "run")?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    crate::profile_agents::store::seed(
        tx,
        "run",
        &crate::profile_agents::defaults()?,
        &catalog,
        &crate::profile_agents::store::ChangeActor::User,
    )?;
    Ok(())
}

fn write_criterion(tx: &Transaction<'_>, revision: i64, achievement: &str) -> Result<()> {
    let layout = json!({
        "mounts": [{
            "id": "paired-priority",
            "source_id": "paired-priority",
            "view_id": "glyph-job",
            "slot": "right.top",
            "density": "full",
            "review_criterion": format!("Require positive mean gain and preserve {achievement}."),
            "review_checks": {
                "positive_mean_gain": true,
                "preserve_achievement": achievement,
                "positive_ci_lower_bound": false
            },
            "emits": null,
            "consumes": null
        }],
        "cursors": {},
        "pins": [],
        "focus": {"kind": "composer"},
        "tiling": "balanced",
        "renderer": null,
        "activity_groups": []
    });
    tx.execute(
        "INSERT INTO run_view_state(run,revision,layout) VALUES('run',?1,?2)
         ON CONFLICT(run) DO UPDATE SET revision=excluded.revision, layout=excluded.layout",
        params![revision, layout.to_string()],
    )?;
    Ok(())
}

struct PairedFixture {
    fact_seq: i64,
    criterion_digest: String,
    turn: String,
    cause: i64,
}

fn setup_paired_turn(tx: &Transaction<'_>, world22_achievements: &[&str], ci: Option<(f64, f64)>) -> Result<PairedFixture> {
    seed_advisor(tx)?;
    write_criterion(tx, 1, "collect_iron")?;
    let start = crate::journal::append_test_fact(tx, "run", "run.started", 0, json!({}))?;
    let reg_seq = crate::journal::append_test_fact(tx, "run", "source.registered", start, json!({"source":"paired-priority"}))?;
    tx.execute("INSERT INTO surface_sources(run,source,registration,seq) VALUES('run','paired-priority','{}',?1)", [reg_seq])?;
    let mut held_out = json!({"pairs": 2, "mean_delta": 1.0});
    if let Some((low, high)) = ci {
        held_out["ci_low"] = json!(low);
        held_out["ci_high"] = json!(high);
        held_out["ci_method"] = json!("paired_t_95_gepa_live_v1");
    }
    let fact_seq = crate::journal::append_test_fact(
        tx,
        "run",
        "source.fact",
        start,
        json!({
            "source": "paired-priority",
            "plugin": "glyph",
            "id": "paired-outcome-1",
            "dialect": "returns",
            "dialect_version": 1,
            "kind": "state",
            "payload": {
                "hillclimb": {
                    "paired_worlds": [
                        {
                            "world": "world-9", "seed": 10.0, "champion": 14.0,
                            "seed_achievements": ["collect_iron", "collect_stone"],
                            "champion_achievements": ["collect_iron", "collect_stone"],
                            "seed_rollout": "world-9-baseline",
                            "champion_rollout": "world-9-candidate"
                        },
                        {
                            "world": "world-22", "seed": 10.0, "champion": 8.0,
                            "seed_achievements": ["collect_iron", "collect_stone"],
                            "champion_achievements": world22_achievements,
                            "seed_rollout": "world-22-baseline",
                            "champion_rollout": "world-22-candidate"
                        }
                    ],
                    "paired_policies": {"seed": "baseline", "selected": "candidate"},
                    "held_out": held_out
                }
            }
        }),
    )?;
    let signal_payload = crate::surface::paired::paired_signal_payload(tx, "run", "paired-priority", fact_seq)?
        .ok_or_else(|| anyhow::anyhow!("expected paired evidence signal"))?;
    let criterion_digest = signal_payload["criterion_digest"]
        .as_str()
        .ok_or_else(|| anyhow::anyhow!("missing criterion_digest"))?
        .to_owned();
    let signal_seq = crate::journal::append_test_fact(tx, "run", PAIRED_EVIDENCE_KIND, fact_seq, signal_payload)?;
    tx.execute(
        "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES('run','paired-priority','state',?1)",
        [fact_seq],
    )?;
    let wake_seq = crate::journal::append_test_fact(
        tx,
        "run",
        WAKE_FIRED,
        signal_seq,
        json!({
            "key": "signal:glyph.paired_exception",
            "role": "advisor",
            "observed_at": 1_000,
            "trigger": {"signal": {"kind": PAIRED_EVIDENCE_KIND, "seq": signal_seq}}
        }),
    )?;
    let turn = format!("woken-{wake_seq}");
    tx.execute("INSERT INTO turns(run,id,role,cause,result) VALUES('run',?1,'advisor',?2,NULL)", params![turn, wake_seq])?;
    let cause = crate::journal::append_test_fact(tx, "run", "step.answered", wake_seq, json!({}))?;
    Ok(PairedFixture { fact_seq, criterion_digest, turn, cause })
}

fn call_finish(tx: &Transaction<'_>, turn: &str, cause: i64, args: &Value) -> Result<ToolDispatch> {
    let encoded = args.to_string();
    let step = StepContext {
        run: "run",
        turn,
        actor: "advisor",
        cause,
        identity: "run/review",
        step: 1,
    };
    finish_review(
        tx,
        &step,
        &ToolCall { call_id: "call-1", name: "finish_review", arguments: &encoded },
    )
}

fn refusal_code(dispatch: &ToolDispatch) -> Option<&str> {
    match dispatch {
        ToolDispatch::RefusedWith { refusal, .. } => Some(refusal.code.as_str()),
        _ => None,
    }
}

#[test]
fn producer_record_validation_requires_an_identity() {
    let document = json!({"rows":[
        {"ticket":"episode-1","receipt":"episode-1/return","summary":"fabricated-ticket","result":{"score":10}}
    ]});
    assert!(record_exists(&document, "episode-1"));
    assert!(record_exists(&document, "episode-1/return"));
    assert!(!record_exists(&document, "fabricated-ticket"));
    assert!(!record_exists(&document, "score"));
    let profile = json!({"kernel_launches":[{"launch_id":"launch-1","profile_record":"launch-1/trace"}]});
    assert!(record_exists(&profile, "launch-1"));
    assert!(record_exists(&profile, "launch-1/trace"));
}

#[test]
fn paired_producer_review_accepts_valid_world_and_typed_world_refs_and_preserves_rollouts() -> Result<()> {
    let (_dir, mut db) = open_advisor_journal("paired-valid")?;
    let tx = db.transaction()?;
    let fx = setup_paired_turn(&tx, &["collect_stone"], Some((-0.5, 2.5)))?;
    assert!(uses_typed_finish(&tx, "run", &fx.turn)?);
    assert!(!uses_typed_finish(&tx, "run", "unscoped-turn")?);

    // Unscoped turn returns distinct review_scope_missing.
    let unscoped = call_finish(&tx, "unscoped-turn", fx.cause, &json!({
        "outcome": "no_change", "evidence": []
    }))?;
    assert_eq!(refusal_code(&unscoped), Some("review_scope_missing"));

    // Paired scope with explicit pins, disposition Violated, valid CI, and typed world ref succeeds.
    let ok = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "recommend",
        "action": "Hold candidate due to collect_iron loss on world-22.",
        "decision": "needs_evidence",
        "disposition": "violated",
        "source_fact_seq": fx.fact_seq,
        "source_fact_id": "paired-outcome-1",
        "criterion_digest": fx.criterion_digest,
        "confidence_interval": {"low": -0.5, "high": 2.5, "mean": 1.0, "pairs": 2, "method": "paired_t_95_gepa_live_v1"},
        "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}],
        "paired_worlds": [{
            "source": "paired-priority",
            "seq": fx.fact_seq,
            "world": "world-22",
            "seed_rollout": "world-22-baseline",
            "champion_rollout": "world-22-candidate"
        }]
    }))?;
    assert!(matches!(ok, ToolDispatch::Completed { .. }), "{ok:?}");

    let raw: String = tx.query_row("SELECT payload FROM events WHERE run='run' AND kind=?1", [FINISHED], |r| r.get(0))?;
    let event: Value = serde_json::from_str(&raw)?;
    assert_eq!(event["schema_version"], json!(1));
    assert_eq!(event["scope_kind"], json!("paired_producer"));
    assert_eq!(event["disposition"], json!("violated"));
    assert_eq!(event["source"], json!("paired-priority"));
    assert_eq!(event["source_fact_seq"], json!(fx.fact_seq));
    assert_eq!(event["source_fact_id"], json!("paired-outcome-1"));
    assert_eq!(event["criterion_digest"], json!(fx.criterion_digest));
    assert_eq!(event["grade_seq"], Value::Null);
    assert_eq!(event["policy_revision"], Value::Null);
    assert_eq!(event["decision_id"], Value::Null);
    assert_eq!(event["evidence"][0]["record"], json!("world-22"));
    assert_eq!(event["evidence"][0]["seed_rollout"], json!("world-22-baseline"));
    assert_eq!(event["evidence"][0]["champion_rollout"], json!("world-22-candidate"));
    assert_eq!(event["paired_worlds"][0]["world"], json!("world-22"));

    let inbox_msg: String = tx.query_row("SELECT message FROM inbox WHERE run='run' AND recipient='core'", [], |r| r.get(0))?;
    assert!(inbox_msg.contains("world-22-baseline") && inbox_msg.contains("world-22-candidate"), "{inbox_msg}");
    Ok(())
}

#[test]
fn paired_producer_review_refuses_stale_wrong_world_bad_interval_missing_citations_and_advance() -> Result<()> {
    let (_dir, mut db) = open_advisor_journal("paired-refusals")?;
    let tx = db.transaction()?;
    let fx = setup_paired_turn(&tx, &["collect_stone"], Some((-0.5, 2.5)))?;

    let cases = [
        ("paired_review_cannot_authorize_advance", json!({
            "outcome": "recommend", "action": "Advance candidate", "decision": "advance",
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_citations_required", json!({
            "outcome": "no_change", "evidence": []
        })),
        ("review_disposition_mismatch", json!({
            "outcome": "no_change", "disposition": "satisfied",
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_source_fact_stale", json!({
            "outcome": "recommend", "action": "Hold", "source_fact_seq": fx.fact_seq - 1,
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_source_fact_mismatch", json!({
            "outcome": "recommend", "action": "Hold", "source_fact_id": "wrong-id",
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_criterion_stale", json!({
            "outcome": "recommend", "action": "Hold", "criterion_digest": "deadbeef",
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_wrong_source", json!({
            "outcome": "recommend", "action": "Hold",
            "evidence": [{"source": "other-source", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_world_not_found", json!({
            "outcome": "recommend", "action": "Hold",
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-999"}]
        })),
        ("review_rollout_mismatch", json!({
            "outcome": "recommend", "action": "Hold", "evidence": [],
            "paired_worlds": [{
                "source": "paired-priority", "seq": fx.fact_seq, "world": "world-22",
                "seed_rollout": "world-22-baseline", "champion_rollout": "forged-rollout"
            }]
        })),
        ("review_interval_invalid", json!({
            "outcome": "recommend", "action": "Hold",
            "confidence_interval": {"low": 3.0, "high": 1.0},
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_interval_invalid", json!({
            "outcome": "recommend", "action": "Hold",
            "confidence_interval": {"low": -0.5, "high": 2.5, "mean": 4.0, "pairs": 2},
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
        ("review_interval_invalid", json!({
            "outcome": "recommend", "action": "Hold",
            "confidence_interval": {"low": -0.5, "high": 2.5, "pairs": 1},
            "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
        })),
    ];
    for (expected, args) in cases {
        let result = call_finish(&tx, &fx.turn, fx.cause, &args)?;
        assert_eq!(refusal_code(&result), Some(expected), "args={args} got={result:?}");
    }

    // Changing the active owner criterion invalidates the in-flight paired review.
    write_criterion(&tx, 2, "collect_stone")?;
    let stale_criterion = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "recommend", "action": "Hold",
        "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
    }))?;
    assert_eq!(refusal_code(&stale_criterion), Some("review_criterion_stale"));

    // Restoring criterion but advancing the source fact head refuses as stale fact.
    write_criterion(&tx, 1, "collect_iron")?;
    let newer = crate::journal::append_test_fact(&tx, "run", "source.fact", fx.fact_seq, json!({"source":"paired-priority","kind":"state","payload":{}}))?;
    tx.execute("UPDATE surface_fact_heads SET seq=?1 WHERE run='run' AND source='paired-priority' AND kind='state'", [newer])?;
    let stale_head = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "recommend", "action": "Hold",
        "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
    }))?;
    assert_eq!(refusal_code(&stale_head), Some("review_source_fact_stale"));
    Ok(())
}

#[test]
fn paired_producer_review_accepts_satisfied_with_citation_when_signal_satisfied() -> Result<()> {
    let (_dir, mut db) = open_advisor_journal("paired-satisfied")?;
    let tx = db.transaction()?;
    let fx = setup_paired_turn(&tx, &["collect_iron"], None)?;
    let no_cite = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "no_change", "disposition": "satisfied", "evidence": []
    }))?;
    assert_eq!(refusal_code(&no_cite), Some("review_citations_required"));

    let ok = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "no_change", "disposition": "satisfied",
        "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
    }))?;
    assert!(matches!(ok, ToolDispatch::Completed { .. }), "{ok:?}");
    Ok(())
}

#[test]
fn native_advisor_review_outcome_replays_across_calls_and_stays_quiet() -> Result<()> {
    let (_directory, mut db) = open_advisor_journal("native-replay")?;
    let tx = db.transaction()?;
    seed_advisor(&tx)?;
    let start = crate::journal::append_test_fact(&tx, "run", "run.started", 0, json!({}))?;
    let grade = crate::journal::append_test_fact(
        &tx,
        "run",
        "source.fact",
        start,
        json!({"source":"native-grade","kind":"paired-grade",
               "payload":{"pair":{"candidate_hash":"candidate"}}}),
    )?;
    tx.execute(
        "INSERT INTO advice(run,grade,wake,revision,id,state) VALUES('run',?1,?1,'policy','wake','running')",
        [grade],
    )?;
    let cause = crate::journal::append_test_fact(&tx, "run", "step.answered", grade, json!({}))?;
    let step = StepContext {
        run: "run",
        turn: "wake",
        actor: "advisor",
        cause,
        identity: "run/wake",
        step: 1,
    };
    let dispatch = |call_id, arguments| {
        finish_review(&tx, &step, &ToolCall { call_id, name: "finish_review", arguments })
    };
    assert_eq!(
        dispatch(
            "invalid",
            r#"{"outcome":"recommend","action":"Check paired episodes","evidence":[{"source":"foreign","seq":2,"record":"candidate"}]}"#
        )?,
        refused_with(
            ToolRefusalCode::ToolArgumentsInvalid,
            EffectRefusal {
                code: "review_evidence_unverified".to_owned(),
                stage: "finish_review".to_owned(),
                cause: "evidence[0] could not be verified. Use the producer fact sequence and an exact episode ID or receipt from its payload. Retry with valid evidence.".to_owned(),
            },
        ),
    );
    let args = r#"{"outcome":"no_change","evidence":[]}"#;
    let receipt = dispatch("original", args)?;
    assert!(matches!(receipt, ToolDispatch::Completed { .. }));
    assert_eq!(dispatch("retry", args)?, receipt);
    assert_eq!(
        dispatch("changed", r#"{"outcome":"abstain","reason":"No pair","evidence":[]}"#)?,
        refused(ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict)),
    );
    assert!(!mark_incomplete(&tx, "run", "wake", "advisor", cause)?);
    assert_eq!(tx.query_row("SELECT count(*) FROM inbox", [], |row| row.get::<_, i64>(0))?, 0);
    assert_eq!(tx.query_row("SELECT count(*) FROM events WHERE kind=?1", [FINISHED], |row| row.get::<_, i64>(0))?, 1);

    let second_grade = crate::journal::append_test_fact(
        &tx,
        "run",
        "source.fact",
        cause,
        json!({"source":"native-grade","kind":"paired-grade",
               "payload":{"pair":{"candidate_hash":"second"}}}),
    )?;
    tx.execute(
        "INSERT INTO advice(run,grade,wake,revision,id,state) VALUES('run',?1,?1,'policy','second','running')",
        [second_grade],
    )?;
    let second_cause = crate::journal::append_test_fact(&tx, "run", "step.answered", second_grade, json!({}))?;
    let second_step = StepContext { turn: "second", cause: second_cause, ..step };
    let arguments = json!({"outcome":"recommend","action":"Check paired episodes",
                           "evidence":[{"source":"native-grade","seq":second_grade,
                                        "record":"second"}]})
    .to_string();
    let send = |call_id| {
        finish_review(&tx, &second_step, &ToolCall { call_id, name: "finish_review", arguments: &arguments })
    };
    let recommendation = send("send")?;
    assert!(matches!(recommendation, ToolDispatch::Completed { .. }));
    assert_eq!(send("lost_reply")?, recommendation);
    assert_eq!(tx.query_row("SELECT count(*) FROM inbox WHERE recipient='core'", [], |row| row.get::<_, i64>(0))?, 1);
    assert_eq!(tx.query_row("SELECT count(*) FROM events WHERE kind='agent.message'", [], |row| row.get::<_, i64>(0))?, 1);

    let third_grade = crate::journal::append_test_fact(
        &tx,
        "run",
        "source.fact",
        second_cause,
        json!({"source":"native-grade","kind":"paired-grade",
               "payload":{"pair":{"candidate_hash":"third"}}}),
    )?;
    tx.execute(
        "INSERT INTO advice(run,grade,wake,revision,id,state) VALUES('run',?1,?1,'policy','incomplete','running')",
        [third_grade],
    )?;
    let capacity = crate::temper_config::load(&tx)?.limits().queued_messages_per_node;
    for slot in 1..capacity {
        tx.execute("INSERT INTO inbox VALUES('run',?1,'core','fixture',NULL)", [-i64::try_from(slot)?])?;
    }
    let third_cause = crate::journal::append_test_fact(&tx, "run", "step.answered", third_grade, json!({}))?;
    let third_step = StepContext { turn: "incomplete", cause: third_cause, ..second_step };
    let args = json!({"outcome":"recommend","action":"Check paired episodes",
                     "evidence":[{"source":"native-grade","seq":third_grade,
                                  "record":"third"}]})
    .to_string();
    let denied = finish_review(&tx, &third_step, &ToolCall { name: "finish_review", call_id: "full", arguments: &args });
    let Err(error) = denied else {
        anyhow::bail!("expected a refusal for a mailbox at capacity");
    };
    assert_eq!(
        crate::tool_registry::effect_refusal_code(&error),
        ToolRefusalCode::Domain(DomainRefusalCode::AgentMailboxFull),
    );
    assert_eq!(tx.query_row("SELECT count(*) FROM events WHERE kind='agent.message'", [], |row| row.get::<_, i64>(0))?, 1);
    assert!(mark_incomplete(&tx, "run", "incomplete", "advisor", third_grade)?);
    assert!(mark_incomplete(&tx, "run", "incomplete", "advisor", third_grade)?);
    assert_eq!(tx.query_row("SELECT count(*) FROM events WHERE kind=?1", [INCOMPLETE], |row| row.get::<_, i64>(0))?, 1);
    Ok(())
}

fn paired_hillclimb(world22_champion: f64, mean_delta: f64, world22_achievements: &[&str], cursor: i64) -> Value {
    json!({
        "optimizer_cursor": cursor,
        "paired_worlds": [
            {
                "world": "world-9", "seed": 10.0, "champion": 14.0,
                "seed_achievements": ["collect_iron", "collect_stone"],
                "champion_achievements": ["collect_iron", "collect_stone"],
                "seed_rollout": "world-9-baseline",
                "champion_rollout": "world-9-candidate"
            },
            {
                "world": "world-22", "seed": 10.0, "champion": world22_champion,
                "seed_achievements": ["collect_iron", "collect_stone"],
                "champion_achievements": world22_achievements,
                "seed_rollout": "world-22-baseline",
                "champion_rollout": "world-22-candidate"
            }
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": mean_delta}
    })
}

#[test]
fn telemetry_only_source_fact_keeps_active_paired_review_valid_while_data_change_or_withdrawal_refuses() -> Result<()> {
    // 1) Telemetry-only advance (rollouts / optimizer_cursor) preserves equivalence with pinned fact.
    let (_dir, mut db) = open_advisor_journal("paired-telemetry-ok")?;
    let tx = db.transaction()?;
    let fx = setup_paired_turn(&tx, &["collect_stone"], None)?;
    let telemetry_seq = crate::journal::append_test_fact(
        &tx,
        "run",
        "source.fact",
        fx.fact_seq,
        json!({
            "source": "paired-priority",
            "plugin": "glyph",
            "id": "paired-telemetry-2",
            "dialect": "returns",
            "dialect_version": 1,
            "kind": "state",
            "payload": {
                "rollouts": 18,
                "hillclimb": paired_hillclimb(8.0, 1.0, &["collect_stone"], 7)
            }
        }),
    )?;
    assert!(crate::surface::paired::paired_signal_payload(&tx, "run", "paired-priority", telemetry_seq)?.is_none());
    tx.execute(
        "UPDATE surface_fact_heads SET seq=?1 WHERE run='run' AND source='paired-priority' AND kind='state'",
        [telemetry_seq],
    )?;
    let accepted = call_finish(&tx, &fx.turn, fx.cause, &json!({
        "outcome": "recommend",
        "action": "Hold candidate after collect_iron loss on world-22.",
        "source_fact_seq": fx.fact_seq,
        "source_fact_id": "paired-outcome-1",
        "criterion_digest": fx.criterion_digest,
        "evidence": [{"source": "paired-priority", "seq": fx.fact_seq, "record": "world-22"}]
    }))?;
    assert!(matches!(accepted, ToolDispatch::Completed { .. }), "{accepted:?}");

    // 2) Real paired-row score change refuses completion as stale.
    let (_dir_changed, mut db_changed) = open_advisor_journal("paired-row-changed")?;
    let tx_changed = db_changed.transaction()?;
    let fx_changed = setup_paired_turn(&tx_changed, &["collect_stone"], None)?;
    let changed_seq = crate::journal::append_test_fact(
        &tx_changed,
        "run",
        "source.fact",
        fx_changed.fact_seq,
        json!({
            "source": "paired-priority",
            "plugin": "glyph",
            "id": "paired-outcome-2",
            "dialect": "returns",
            "dialect_version": 1,
            "kind": "state",
            "payload": {"hillclimb": paired_hillclimb(12.0, 3.0, &["collect_stone"], 8)}
        }),
    )?;
    let superseding = crate::surface::paired::paired_signal_payload(&tx_changed, "run", "paired-priority", changed_seq)?
        .ok_or_else(|| anyhow::anyhow!("expected superseding paired signal"))?;
    crate::journal::append_test_fact(&tx_changed, "run", PAIRED_EVIDENCE_KIND, changed_seq, superseding)?;
    tx_changed.execute(
        "UPDATE surface_fact_heads SET seq=?1 WHERE run='run' AND source='paired-priority' AND kind='state'",
        [changed_seq],
    )?;
    let refused_changed = call_finish(&tx_changed, &fx_changed.turn, fx_changed.cause, &json!({
        "outcome": "recommend",
        "action": "Hold candidate.",
        "evidence": [{"source": "paired-priority", "seq": fx_changed.fact_seq, "record": "world-22"}]
    }))?;
    assert_eq!(refusal_code(&refused_changed), Some("review_source_fact_stale"));

    // 3) Withdrawal fact refuses completion as stale.
    let (_dir_withdrawn, mut db_withdrawn) = open_advisor_journal("paired-withdrawn")?;
    let tx_withdrawn = db_withdrawn.transaction()?;
    let fx_withdrawn = setup_paired_turn(&tx_withdrawn, &["collect_stone"], None)?;
    let withdrawn_seq = crate::journal::append_test_fact(
        &tx_withdrawn,
        "run",
        "source.fact",
        fx_withdrawn.fact_seq,
        json!({
            "source": "paired-priority",
            "plugin": "glyph",
            "id": "paired-withdrawn-2",
            "dialect": "returns",
            "dialect_version": 1,
            "kind": "state",
            "payload": {
                "hillclimb": {
                    "paired_worlds": [],
                    "paired_policies": {"seed": "baseline", "selected": "candidate"},
                    "held_out": {"pairs": 0, "mean_delta": null}
                }
            }
        }),
    )?;
    let withdrawal = crate::surface::paired::paired_signal_payload(&tx_withdrawn, "run", "paired-priority", withdrawn_seq)?
        .ok_or_else(|| anyhow::anyhow!("expected withdrawal signal"))?;
    crate::journal::append_test_fact(&tx_withdrawn, "run", PAIRED_EVIDENCE_KIND, withdrawn_seq, withdrawal)?;
    tx_withdrawn.execute(
        "UPDATE surface_fact_heads SET seq=?1 WHERE run='run' AND source='paired-priority' AND kind='state'",
        [withdrawn_seq],
    )?;
    let refused_withdrawn = call_finish(&tx_withdrawn, &fx_withdrawn.turn, fx_withdrawn.cause, &json!({
        "outcome": "recommend",
        "action": "Hold candidate.",
        "evidence": [{"source": "paired-priority", "seq": fx_withdrawn.fact_seq, "record": "world-22"}]
    }))?;
    assert_eq!(refusal_code(&refused_withdrawn), Some("review_source_fact_stale"));
    Ok(())
}

#[test]
fn withdrawal_fences_queued_paired_advice_across_journal_restart() -> Result<()> {
    let (dir, mut db) = open_advisor_journal("paired-fence-restart")?;
    let tx = db.transaction()?;
    seed_advisor(&tx)?;
    let start = crate::journal::append_test_fact(&tx, "run", "run.started", 0, json!({}))?;
    tx.commit()?;

    let feed = crate::surface::Feed::default();
    let reg_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "source.register",
        "source": "paired-priority",
        "plugin": "glyph",
        "dialect": "returns",
        "dialect_version": 1,
        "schema_ref": "returns-v1",
        "transport": "push",
        "bounds": {"max_payload_bytes": 16384},
        "facts": {"state": {"type": "object"}},
        "streams": {},
        "views": ["glyph-job"]
    }))?;
    crate::surface::write(&mut db, "run", reg_cmd, &feed)?;
    let reg_seq: i64 = db.query_row(
        "SELECT seq FROM surface_sources WHERE run='run' AND source='paired-priority'",
        [],
        |row| row.get(0),
    )?;
    let mount_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "ui_manage",
        "action": "apply",
        "args": {
            "expected_revision": 0,
            "changes": [{
                "change": "mount",
                "mount": {
                    "id": "paired-priority",
                    "source_id": "paired-priority",
                    "view_id": "glyph-job",
                    "slot": "right.top",
                    "density": "full",
                    "review_criterion": "Require positive mean gain and preserve collect_iron.",
                    "review_checks": {
                        "positive_mean_gain": true,
                        "preserve_achievement": "collect_iron",
                        "positive_ci_lower_bound": false
                    }
                }
            }]
        }
    }))?;
    crate::surface::write(&mut db, "run", mount_cmd, &feed)?;

    let publish = |conn: &mut rusqlite::Connection, id: &str, payload: Value| -> Result<()> {
        let cmd: crate::protocol::Command = serde_json::from_value(json!({
            "op": "source.fact",
            "source": "paired-priority",
            "dialect": "returns",
            "dialect_version": 1,
            "id": id,
            "kind": "state",
            "cause": reg_seq,
            "payload": payload
        }))?;
        crate::surface::write(conn, "run", cmd, &feed)?;
        Ok(())
    };
    publish(&mut db, "fact-51", json!({
        "rollouts": 16,
        "hillclimb": paired_hillclimb(8.0, 1.0, &["collect_stone"], 1)
    }))?;

    let (fact_seq, signal_seq, unrelated_seq, advice_msg_seq, review_seq) = {
        let tx = db.transaction()?;
        let fact_seq: i64 = tx.query_row(
            "SELECT seq FROM surface_fact_heads WHERE run='run' AND source='paired-priority' AND kind='state'",
            [],
            |row| row.get(0),
        )?;
        let signal_seq: i64 = tx.query_row(
            "SELECT seq FROM events WHERE run='run' AND kind=?1 ORDER BY seq DESC LIMIT 1",
            [PAIRED_EVIDENCE_KIND],
            |row| row.get(0),
        )?;
        let unrelated_seq = crate::journal::append_test_fact(
            &tx,
            "run",
            "agent.message",
            start,
            json!({"from": "manager", "to": "core", "summary": "Unrelated status note", "mode": "queue"}),
        )?;
        tx.execute(
            "INSERT INTO inbox VALUES('run',?1,'core','Unrelated status note',NULL)",
            [unrelated_seq],
        )?;
        let wake_seq = crate::journal::append_test_fact(
            &tx,
            "run",
            WAKE_FIRED,
            signal_seq,
            json!({
                "key": "signal:glyph.paired_exception",
                "role": "advisor",
                "observed_at": 1_000,
                "trigger": {"signal": {"kind": PAIRED_EVIDENCE_KIND, "seq": signal_seq}}
            }),
        )?;
        let turn = format!("woken-{wake_seq}");
        tx.execute(
            "INSERT INTO turns(run,id,role,cause,result) VALUES('run',?1,'advisor',?2,NULL)",
            params![turn, wake_seq],
        )?;
        let cause = crate::journal::append_test_fact(&tx, "run", "step.answered", wake_seq, json!({}))?;
        let completed = call_finish(&tx, &turn, cause, &json!({
            "outcome": "recommend",
            "action": "Hold candidate due to world-22 regression.",
            "evidence": [{"source": "paired-priority", "seq": fact_seq, "record": "world-22"}]
        }))?;
        let ToolDispatch::Completed { output_json } = completed else {
            anyhow::bail!("expected queued paired advice, got {completed:?}");
        };
        let parsed: Value = serde_json::from_str(&output_json)?;
        let review_seq = parsed["output"]["review_seq"]
            .as_i64()
            .ok_or_else(|| anyhow::anyhow!("missing review_seq"))?;
        let advice_msg_seq = parsed["output"]["message_seq"]
            .as_i64()
            .ok_or_else(|| anyhow::anyhow!("missing message_seq"))?;
        assert!(is_paired_review_current(&tx, "run", review_seq)?);
        tx.commit()?;
        (fact_seq, signal_seq, unrelated_seq, advice_msg_seq, review_seq)
    };
    assert!(signal_seq > fact_seq);

    // Telemetry-only update keeps the queued paired recommendation active.
    publish(&mut db, "fact-55-telemetry", json!({
        "rollouts": 18,
        "hillclimb": paired_hillclimb(8.0, 1.0, &["collect_stone"], 2)
    }))?;
    {
        let tx = db.transaction()?;
        assert!(is_paired_review_current(&tx, "run", review_seq)?);
        let pending = serde_json::to_value(
            crate::node_actor::NodeActor { run: "run", id: "core" }.pending(&tx)?,
        )?;
        assert_eq!(pending.as_array().map(Vec::len), Some(2));
    }

    // Explicit withdrawal supersedes the paired signal and fences the queued recommendation.
    publish(&mut db, "fact-68-withdrawn", json!({
        "rollouts": 18,
        "hillclimb": {
            "paired_worlds": [],
            "paired_policies": {"seed": "baseline", "selected": "candidate"},
            "held_out": {"pairs": 0, "mean_delta": null}
        }
    }))?;
    let withdrawal_signal_seq: i64 = db.query_row(
        "SELECT seq FROM events WHERE run='run' AND kind=?1 ORDER BY seq DESC LIMIT 1",
        [PAIRED_EVIDENCE_KIND],
        |row| row.get(0),
    )?;
    assert!(withdrawal_signal_seq > signal_seq);

    // Reopen from disk to simulate daemon restart before the next Core turn.
    drop(db);
    let mut reopened = crate::journal::open(&dir.0)?;
    let tx = reopened.transaction()?;
    assert!(!is_paired_review_current(&tx, "run", review_seq)?);
    let consumed_by: Option<i64> = tx.query_row(
        "SELECT consumed FROM inbox WHERE run='run' AND seq=?1 AND recipient='core'",
        [advice_msg_seq],
        |row| row.get(0),
    )?;
    assert_eq!(consumed_by, Some(withdrawal_signal_seq));
    let actor = crate::node_actor::NodeActor { run: "run", id: "core" };
    let pending = serde_json::to_value(actor.pending(&tx)?)?;
    let items = pending.as_array().ok_or_else(|| anyhow::anyhow!("pending array"))?;
    assert_eq!(items.len(), 1, "obsolete paired advice remained pending: {pending}");
    assert_eq!(items[0]["event"], json!(unrelated_seq));
    assert!(actor.last_answered_advice(&tx)?.is_none());
    Ok(())
}


#[test]
fn native_command_measurement_cites_only_its_own_job() {
    use super::verify::command_measurement_job;
    let fact = json!({
        "kind": crate::surface::native::MEASUREMENT_GRADE,
        "payload": {"job": "receipt-one", "candidate": "measured-policy"},
    });
    assert!(command_measurement_job(&fact, "native-experiment", "receipt-one"));
    assert!(!command_measurement_job(&fact, "native-experiment", "unrelated-job"));
    assert!(!command_measurement_job(&fact, "native-experiment", "measured-policy"));
    assert!(!command_measurement_job(&fact, "other-experiment", "receipt-one"));
    let wrong_kind = json!({"kind": "experiment.other", "payload": {"job": "receipt-one"}});
    assert!(!command_measurement_job(&wrong_kind, "native-experiment", "receipt-one"));
}
