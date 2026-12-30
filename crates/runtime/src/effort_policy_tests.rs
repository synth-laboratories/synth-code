use super::*;
use crate::{
    models::{self, Provider},
    profiles,
    roles::DispatchProvider,
    settings_boundary,
    step_loop::StepRole,
};

const RUN: &str = "effort-run";
const CHATGPT: &str = "chatgpt-subscription";
/// Verified to keep its cached prefix across an effort change.
const VERIFIED: &str = "gpt-6.2-sol";
const UNVERIFIED: &str = "gpt-5.4";

struct Fixture {
    dir: std::path::PathBuf,
    db: Connection,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Fixture {
    fn new(label: &str) -> Result<Self> {
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("effort-policy-{label}-{}-{nanos}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
        tx.commit()?;
        let profile = serde_json::from_str(
            r#"{"protocol":1,"core":"chatgpt-subscription","side":"chatgpt-subscription","wake":"manual"}"#,
        )?;
        profiles::configure(&mut db, RUN, profile, None)?;
        Ok(Self { dir, db })
    }

    fn reopen(&mut self) -> Result<()> {
        self.db = crate::journal::open(&self.dir)?;
        Ok(())
    }

    /// The owner's selection, as either client sends it.
    fn choose(&mut self, role: &str, model: &str, effort: Option<&str>) -> Result<serde_json::Value> {
        let receipt = models::set(&mut self.db, RUN, role, Provider::ChatGptSubscription, Some(model), effort)?;
        Ok(serde_json::to_value(receipt)?["settings"].clone())
    }

    fn selected(&self, role: &str) -> Result<Option<String>> {
        Ok(models::resolve_binding(&self.db, RUN, role, CHATGPT)?.effort)
    }

    fn reserve(&self, role: &str, model: &str) -> Result<ReservedEffort> {
        reserve(&self.db, target(role, model), self.selected(role)?.as_deref())
    }

    fn view(&self, role: &str, model: &str) -> Result<EffortView> {
        view(&self.db, target(role, model), self.selected(role)?.as_deref())?.context("effort view")
    }

    /// Reserve and finish one turn of `role`; returns its reservation.
    fn turn(&mut self, id: &str, role: &str, model: &str, phase: &str) -> Result<i64> {
        #[derive(Serialize)]
        struct Fact<'a> {
            model: &'a str,
            #[serde(flatten)]
            effort: ReservedEffort,
        }
        let effort = self.reserve(role, model)?;
        let tx = self.db.transaction()?;
        let metadata = FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("fixture"), subject: SubjectId::Turn(id),
            turn: Some(id), kind_version: 1,
        };
        let seq = append_explicit(&tx, RUN, "turn.reserved", 1, Fact { model, effort }, metadata)?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,1)", params![RUN, id, role])?;
        tx.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?,?,?,'rev',?,?)",
            params![RUN, id, seq, CHATGPT, phase],
        )?;
        tx.commit()?;
        Ok(seq)
    }

    /// The effort of one step of `turn`, committed with the step's request.
    fn step(&mut self, turn: &str, reservation: i64, step: u32, context: &ContextPlan) -> Result<Option<TurnEffort>> {
        let (model, effort) = reserved(&self.db, RUN, reservation)?;
        let user = crate::step_surface::user_input("hello")?;
        let spec = StepTurn {
            run: RUN, turn, actor: "core", role: StepRole::Core, provider: DispatchProvider::ChatGptSubscription,
            model: &model, effort, instructions: "", user_input: &user, cause: reservation, byte_limit: 1024,
        };
        let tx = self.db.transaction()?;
        let effort = step_effort(&tx, &StepKey { run: RUN, turn, step }, &spec, context)?;
        tx.commit()?;
        Ok(effort)
    }

    fn facts(&self, kind: &str) -> Result<Vec<serde_json::Value>> {
        let mut query = self.db.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
        let rows = query.query_map(params![RUN, kind], |row| row.get::<_, String>(0))?;
        rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
    }
}

fn target<'a>(role: &'a str, model: &'a str) -> Target<'a> {
    Target { run: RUN, role, provider: CHATGPT, model }
}

fn held(effort: ReasoningEffort) -> Option<PendingEffort> {
    Some(PendingEffort { effort, applies: Applies::AfterCompaction { reason: HoldReason::RouteUnverified } })
}

const CHECKPOINTED: ContextPlan = ContextPlan { base: 3, checkpoint: Some(2), hidden_through: 0, checkpoint_request: false };

#[test]
fn an_unchosen_effort_is_recorded_as_the_route_default() -> Result<()> {
    let mut run = Fixture::new("default")?;
    let seq = run.turn("t1", "core", VERIFIED, "complete")?;
    assert_eq!(reserved(&run.db, RUN, seq)?.1, Some(TurnEffort::same(ReasoningEffort::Medium)));
    let fact = &run.facts("turn.reserved")?[0];
    assert_eq!((&fact["effort"], &fact["effort_basis"]), (&"medium".into(), &"route_default".into()));
    Ok(())
}

#[test]
fn local_inkling_reports_the_effort_its_template_receives() -> Result<()> {
    let run = Fixture::new("local")?;
    let local = Target { run: RUN, role: "core", provider: "on-device", model: "Inkling-2-Mini-UD-Q4_K_M" };
    let first = serde_json::to_value(reserve(&run.db, local, None)?)?;
    assert_eq!(first["effort"], "low");
    assert_eq!(first["effort_basis"], "route_default");
    assert_eq!(change_state(local), SupportState::Unsupported);
    for level in ["low", "medium", "high"] {
        model_lists::validate_effort(&run.db, RUN, local.provider, local.model, Some(level))?;
        let picked = serde_json::to_value(reserve(&run.db, local, Some(level))?)?;
        assert_eq!(picked["effort"], level);
        assert_eq!(picked["effort_basis"], "chosen");
    }
    assert!(model_lists::validate_effort(&run.db, RUN, local.provider, local.model, Some("none")).is_err());
    Ok(())
}

#[test]
fn a_cache_safe_change_applies_at_the_next_turn_and_keeps_the_request_level() -> Result<()> {
    let mut run = Fixture::new("verified")?;
    run.turn("t1", "core", VERIFIED, "running")?;
    assert_eq!(run.choose("core", VERIFIED, Some("high"))?, "next_turn");
    // The running turn still works at medium.
    let view = run.view("core", VERIFIED)?;
    assert_eq!(view.in_use, ReasoningEffort::Medium);
    assert_eq!(view.pending, Some(PendingEffort { effort: ReasoningEffort::High, applies: Applies::NextTurn }));
    run.db.execute("UPDATE jobs SET phase='complete'", [])?;
    assert_eq!(run.view("core", VERIFIED)?, EffortView { in_use: ReasoningEffort::High, pending: None });
    let seq = run.turn("t2", "core", VERIFIED, "complete")?;
    let effort = reserved(&run.db, RUN, seq)?.1.context("effort")?;
    assert_eq!(effort, TurnEffort { in_use: ReasoningEffort::High, request_level: ReasoningEffort::Medium });
    assert_eq!(effort.update(), Some(ReasoningEffort::High));
    assert!(run.facts(SETTINGS_QUEUED)?.is_empty());
    Ok(())
}

#[test]
fn an_unverified_change_is_held_across_turns_and_reopening() -> Result<()> {
    let mut run = Fixture::new("held")?;
    run.turn("t1", "core", UNVERIFIED, "complete")?;
    assert_eq!(run.choose("core", UNVERIFIED, Some("high"))?, "queued");
    assert_eq!(run.facts(SETTINGS_QUEUED)?[0]["reason"], "route_unverified");
    run.reopen()?;
    let seq = run.turn("t2", "core", UNVERIFIED, "complete")?;
    assert_eq!(reserved(&run.db, RUN, seq)?.1, Some(TurnEffort::same(ReasoningEffort::Medium)));
    let view = run.view("core", UNVERIFIED)?;
    assert_eq!(view, EffortView { in_use: ReasoningEffort::Medium, pending: held(ReasoningEffort::High) });
    // The latest choice wins, and choosing the effort in use withdraws the change.
    assert_eq!(run.choose("core", UNVERIFIED, Some("low"))?, "queued");
    assert_eq!(run.view("core", UNVERIFIED)?.pending, held(ReasoningEffort::Low));
    assert_eq!(run.choose("core", UNVERIFIED, Some("medium"))?, "unchanged");
    assert_eq!(run.view("core", UNVERIFIED)?.pending, None);
    Ok(())
}

#[test]
fn a_held_change_never_moves_to_another_model() -> Result<()> {
    let mut run = Fixture::new("transfer")?;
    run.turn("t1", "core", UNVERIFIED, "complete")?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    assert_eq!(run.choose("core", VERIFIED, None)?, "no_thread");
    assert_eq!(run.view("core", VERIFIED)?, EffortView { in_use: ReasoningEffort::Medium, pending: None });
    Ok(())
}

#[test]
fn a_checkpoint_applies_the_held_change_once_and_resends_the_same_effort() -> Result<()> {
    let mut run = Fixture::new("checkpoint")?;
    let seq = run.turn("t1", "core", UNVERIFIED, "running")?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    let medium = Some(TurnEffort::same(ReasoningEffort::Medium));
    let high = Some(TurnEffort::same(ReasoningEffort::High));
    assert_eq!(run.step("t1", seq, 2, &ContextPlan::WHOLE)?, medium);
    assert_eq!(run.step("t1", seq, 3, &CHECKPOINTED)?, high);
    assert_eq!(run.step("t1", seq, 3, &CHECKPOINTED)?, high);
    assert_eq!(run.step("t1", seq, 4, &CHECKPOINTED)?, high);
    // A resend of an earlier step still carries what it was sent with.
    assert_eq!(run.step("t1", seq, 2, &ContextPlan::WHOLE)?, medium);
    let applied = run.facts(SETTINGS_APPLIED)?;
    assert_eq!(applied.len(), 1);
    assert_eq!((&applied[0]["boundary"], &applied[0]["from_step"]), (&"compaction".into(), &3.into()));
    run.db.execute("UPDATE jobs SET phase='complete'", [])?;
    assert_eq!(run.view("core", UNVERIFIED)?, EffortView { in_use: ReasoningEffort::High, pending: None });
    Ok(())
}

#[test]
fn a_side_role_has_no_context_to_keep_so_its_change_is_never_held() -> Result<()> {
    let mut run = Fixture::new("side")?;
    run.turn("t1", "side", UNVERIFIED, "complete")?;
    assert_eq!(run.choose("side", UNVERIFIED, Some("high"))?, "next_turn");
    let seq = run.turn("t2", "side", UNVERIFIED, "complete")?;
    assert_eq!(reserved(&run.db, RUN, seq)?.1, Some(TurnEffort::same(ReasoningEffort::High)));
    Ok(())
}

#[test]
fn the_owner_can_force_a_held_change_into_the_next_turn() -> Result<()> {
    let mut run = Fixture::new("force")?;
    run.turn("t1", "core", UNVERIFIED, "complete")?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    settings_boundary::apply_now(&mut run.db, RUN, "core")?;
    assert_eq!(run.facts(SETTINGS_APPLIED)?[0]["boundary"], "apply_now");
    let seq = run.turn("t2", "core", UNVERIFIED, "complete")?;
    assert_eq!(reserved(&run.db, RUN, seq)?.1, Some(TurnEffort::same(ReasoningEffort::High)));
    Ok(())
}

#[test]
fn clicking_compact_is_scoped_idempotent_and_applies_only_after_a_real_boundary() -> Result<()> {
    use crate::turn_steps::{record_answered, record_requested};
    use serde_json::value::RawValue;

    let mut run = Fixture::new("click")?;
    let reservation = run.turn("t1", "core", UNVERIFIED, "running")?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    let meter = |db: &Connection| -> Result<_> { Ok(serde_json::to_value(crate::step_context::meter(db, RUN)?)?) };
    let before = meter(&run.db)?;
    assert!(before["last_input_tokens"].is_null());
    assert_eq!(before["checkpoint_percent"], engine_core::limits::TURN_CONTEXT_CHECKPOINT_AT_PERCENT);
    let target = settings_boundary::CompactTarget::Effort {
        turn: "t1".into(),
        queued_seq: before["queued_seq"].as_i64().context("held effort")?,
    };
    let key = |step| StepKey { run: RUN, turn: "t1", step };
    let request = |tx: &Transaction<'_>, step: u32, tools: bool| -> Result<_> {
        let plan = crate::step_context::plan(tx, &key(step), reservation, 32000, tools, None)?;
        record_requested(tx, &key(step), reservation, &RawValue::from_string(format!(r#"{{"step":{step}}}"#))?)?;
        Ok(plan)
    };
    let answer = |tx: &Transaction<'_>, step, text: &str| -> Result<()> {
        let receipt = RawValue::from_string(format!(
            r#"{{"turn":"resp_{step}","usage":{{"input_tokens":1110,"output_tokens":90,"output_tokens_details":{{"reasoning_tokens":20}}}}}}"#
        ))?;
        record_answered(tx, &key(step), &receipt, &[text.to_owned()], &[])?;
        Ok(())
    };
    {
        let tx = run.db.transaction()?;
        assert_eq!(request(&tx, 0, true)?, ContextPlan::WHOLE);
        tx.commit()?;
    }
    let seq = target.request(&mut run.db, RUN)?;
    run.reopen()?;
    assert_eq!(target.request(&mut run.db, RUN)?, seq);
    assert_eq!(run.view("core", UNVERIFIED)?.pending, held(ReasoningEffort::High));
    {
        let tx = run.db.transaction()?;
        assert!(!crate::step_context::plan(&tx, &key(0), reservation, 32000, true, None)?.checkpoint_request);
        answer(&tx, 0, "first")?;
        let measured = meter(&tx)?;
        assert_eq!(measured["last_input_tokens"], 1110);
        assert_eq!(measured["projected_input_tokens"], 1180);
        assert_eq!(measured["checkpoint_pending"], true);
        assert!(!request(&tx, 1, false)?.checkpoint_request);
        answer(&tx, 1, "correction")?;
        assert!(request(&tx, 2, true)?.checkpoint_request);
        assert_eq!(meter(&tx)?["summarizing"], true);
        tx.commit()?;
    }
    target.request(&mut run.db, RUN)?;
    assert_eq!(run.facts(settings_boundary::CHECKPOINT_FORCED)?.len(), 1);
    let plan = {
        let tx = run.db.transaction()?;
        answer(&tx, 2, "retained work")?;
        let plan = crate::step_context::plan(&tx, &key(3), reservation, 32000, true, None)?;
        assert_eq!(plan.checkpoint, Some(2));
        assert!(!plan.checkpoint_request);
        tx.commit()?;
        plan
    };
    assert_eq!(run.step("t1", reservation, 3, &plan)?, Some(TurnEffort::same(ReasoningEffort::High)));
    assert!(meter(&run.db)?["context_seq"].is_i64());
    assert!(meter(&run.db)?["queued_seq"].is_null());
    assert!(target.request(&mut run.db, RUN).is_err());
    assert_eq!(run.facts(SETTINGS_APPLIED)?.len(), 1);
    Ok(())
}

#[test]
fn idle_compaction_and_effort_are_atomic_and_stale_clicks_are_harmless() -> Result<()> {
    let mut run = Fixture::new("idle-click")?;
    run.turn("t1", "core", UNVERIFIED, "running")?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    let held = |db: &Connection| -> Result<_> {
        Ok(settings_boundary::CompactTarget::Effort {
            turn: "t1".to_owned(), queued_seq: settings_boundary::queued_seq(db, RUN)?.context("held effort")?,
        })
    };
    let target = held(&run.db)?;
    let checkpoint = |db: &mut Connection, target: &settings_boundary::CompactTarget| {
        let settings_boundary::CompactTarget::Effort { queued_seq, .. } = target else {
            anyhow::bail!("expected an effort change");
        };
        crate::stream::checkpoint(db, RUN, "c1", *queued_seq, "A saved recap", Some(target))
    };
    assert!(checkpoint(&mut run.db, &target).is_err());
    target.request(&mut run.db, RUN)?;
    run.choose("core", UNVERIFIED, Some("low"))?;
    assert!(settings_boundary::forced(&run.db, RUN, "t1")?.is_none());
    assert!(target.request(&mut run.db, RUN).is_err());
    run.db.execute("UPDATE jobs SET phase='complete'", [])?;
    assert!(checkpoint(&mut run.db, &target).is_err());
    assert!(crate::stream::latest_checkpoint(&run.db, RUN)?.is_none());
    let target = held(&run.db)?;
    assert!(target.request(&mut run.db, RUN).is_err());
    checkpoint(&mut run.db, &target)?;
    checkpoint(&mut run.db, &target)?;
    assert_eq!(run.facts(SETTINGS_APPLIED)?.len(), 1);
    assert_eq!(run.facts("context.checkpoint")?.len(), 1);
    assert_eq!(run.view("core", UNVERIFIED)?.in_use, ReasoningEffort::Low);
    Ok(())
}

#[test]
fn ordinary_context_tracks_the_last_input_and_limits_a_click_to_one_boundary() -> Result<()> {
    use crate::turn_steps::{record_answered, record_requested};
    use serde_json::value::RawValue;

    let mut run = Fixture::new("ordinary-meter")?;
    let reservation = run.turn("t1", "core", VERIFIED, "running")?;
    let key = |step| StepKey { run: RUN, turn: "t1", step };
    let meter = |db: &Connection| -> Result<_> { Ok(serde_json::to_value(crate::step_context::meter(db, RUN)?)?) };
    let tx = run.db.transaction()?;
    crate::step_context::plan(&tx, &key(0), reservation, 32000, true, None)?;
    record_requested(&tx, &key(0), reservation, &RawValue::from_string("{}".into())?)?;
    let answer = RawValue::from_string(
        r#"{"turn":"resp_0","usage":{"input_tokens":3300,"output_tokens":80}}"#.into(),
    )?;
    record_answered(&tx, &key(0), &answer, &["answer".into()], &[])?;
    tx.commit()?;
    let before = meter(&run.db)?;
    assert_eq!(before["context_seq"], reservation);
    assert!(before.get("queued_seq").is_none());
    assert_eq!(before["last_input_tokens"], 3300);
    assert_eq!(before["projected_input_tokens"], 3380);
    let target: settings_boundary::CompactTarget = serde_json::from_value(serde_json::json!({
        "turn": "t1", "context_seq": reservation,
    }))?;
    let both = serde_json::json!({"turn": "t1", "context_seq": reservation, "queued_seq": reservation});
    assert!(serde_json::from_value::<settings_boundary::CompactTarget>(both).is_err());
    let seq = target.request(&mut run.db, RUN)?;
    run.reopen()?;
    assert_eq!(target.request(&mut run.db, RUN)?, seq);
    assert_eq!(meter(&run.db)?["checkpoint_pending"], true);
    let tx = run.db.transaction()?;
    let plan = crate::step_context::plan(&tx, &key(1), reservation, 32000, true, None)?;
    assert!(plan.checkpoint_request);
    record_requested(&tx, &key(1), reservation, &RawValue::from_string("{}".into())?)?;
    tx.commit()?;
    let next = meter(&run.db)?;
    assert_eq!(next["summarizing"], true);
    assert_eq!(next["checkpoint_pending"], false);
    assert_ne!(next["context_seq"], reservation);
    assert!(target.request(&mut run.db, RUN).is_err());
    assert!(run.facts(SETTINGS_APPLIED)?.is_empty());
    assert_eq!(run.facts(settings_boundary::CHECKPOINT_FORCED)?.len(), 1);
    Ok(())
}

#[test]
fn ordinary_context_rejects_a_new_selection_another_turn_and_a_second_recap() -> Result<()> {
    let mut run = Fixture::new("ordinary-review")?;
    let reservation = run.turn("t1", "core", UNVERIFIED, "running")?;
    let target = settings_boundary::CompactTarget::current(&run.db, RUN, "t1", reservation)?;
    target.request(&mut run.db, RUN)?;
    run.choose("core", UNVERIFIED, Some("high"))?;
    assert!(settings_boundary::forced(&run.db, RUN, "t1")?.is_none());
    assert!(target.request(&mut run.db, RUN).is_err());
    run.db.execute("UPDATE jobs SET phase='complete'", [])?;
    assert!(crate::stream::checkpoint(&mut run.db, RUN, "c1", reservation, "Old context", Some(&target)).is_err());
    assert!(crate::stream::latest_checkpoint(&run.db, RUN)?.is_none());
    assert_eq!(run.view("core", UNVERIFIED)?.pending, held(ReasoningEffort::High));

    let mut plain = Fixture::new("ordinary-idle")?;
    let first = plain.turn("t1", "core", VERIFIED, "complete")?;
    let previous = settings_boundary::CompactTarget::current(&plain.db, RUN, "t1", first)?;
    let second = plain.turn("t2", "core", VERIFIED, "complete")?;
    let latest = settings_boundary::CompactTarget::current(&plain.db, RUN, "t2", second)?;
    let checkpoint = |db: &mut Connection, id: &str, through: i64, selection: &settings_boundary::CompactTarget| {
        crate::stream::checkpoint(db, RUN, id, through, "Findings", Some(selection))
    };
    assert!(checkpoint(&mut plain.db, "c1", first, &previous).is_err());
    checkpoint(&mut plain.db, "c2", second, &latest)?;
    checkpoint(&mut plain.db, "c2", second, &latest)?;
    let after = plain.turn("side1", "side", VERIFIED, "complete")?;
    assert!(checkpoint(&mut plain.db, "c3", after, &latest).is_err());
    assert!(crate::step_context::meter(&plain.db, RUN)?.is_none());
    assert_eq!(plain.facts("context.checkpoint")?.len(), 1);
    assert!(plain.facts(SETTINGS_APPLIED)?.is_empty());
    Ok(())
}

#[test]
fn a_provider_without_a_verified_effort_control_refuses_the_choice() -> Result<()> {
    let mut run = Fixture::new("inkling")?;
    let refused = models::set(&mut run.db, RUN, "core", Provider::Inkling, None, Some("high"));
    let error = refused.err().context("refusal")?.to_string();
    assert!(error.contains("reasoning_effort_unverified_route"), "{error}");
    Ok(())
}

/// Both clients are tested against these receipts (`tests/recorded_effort.py`).
#[test]
fn the_recorded_receipts_are_what_the_runtime_answers() -> Result<()> {
    #[derive(Deserialize)]
    struct Recorded {
        routes: std::collections::BTreeMap<String, std::collections::BTreeMap<String, serde_json::Value>>,
    }
    let recorded: Recorded = serde_json::from_str(include_str!("../tests/fixtures/effort_receipts.json"))?;
    for (model, answers) in &recorded.routes {
        for (effort, expected) in answers {
            let mut run = Fixture::new("recorded")?;
            run.choose("core", model, Some("low"))?;
            run.turn("t1", "core", model, "complete")?;
            let choice = models::set(
                &mut run.db, RUN, "core", Provider::ChatGptSubscription, Some(model), Some(effort),
            )?;
            let mut receipt = serde_json::to_value(choice)?;
            receipt.as_object_mut().context("receipt")?.remove("seq");
            assert_eq!(&receipt, expected, "{model} {effort}");
            let (_, profile) = profiles::load_active(&run.db, RUN)?;
            let targets = serde_json::to_value(models::snapshot(&run.db, RUN, Some(&profile))?.targets)?;
            for field in ["role", "provider", "model", "effort", "pending_effort"] {
                assert_eq!(targets[0].get(field), expected.get(field), "{model} {effort} {field}");
            }
        }
    }
    Ok(())
}
