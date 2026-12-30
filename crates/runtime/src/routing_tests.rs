use super::{apply, initialize};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde::Serialize;
use serde_json::json;

#[expect(
    clippy::disallowed_types,
    reason = "routing fixtures compare projected engine replies at the JSON command boundary"
)]
type FixtureReply = serde_json::Value;

fn wire_request(command: impl Serialize) -> Result<crate::protocol::Request> {
    Ok(serde_json::from_value(json!({
        "version":crate::protocol::WIRE_VERSION, "run":"routing", "command":command
    }))?)
}

fn request(db: &mut Connection, command: impl Serialize) -> Result<FixtureReply> {
    apply(db, wire_request(command)?)
}

#[test]
fn queued_core_input_is_delivered_as_the_current_owner_request() -> Result<()> {
    use engine_core::{
        input_queue::{Part, Submission},
        lifecycle::EntityId,
    };
    const TEST: &str =
        "journal::routing_tests::queued_core_input_is_delivered_as_the_current_owner_request";
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_none() {
        let status = std::process::Command::new(std::env::current_exe()?)
            .args(["--exact", TEST])
            // Other tests move this process into folders that they remove afterwards.
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .status()?;
        anyhow::ensure!(status.success(), "owner request routing test failed");
        return Ok(());
    }
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    crate::input_queue::submit(&mut db, "routing", Submission {
        id: EntityId("audit".into()),
        target: EntityId("core".into()),
        parts: vec![Part::Text { text: "Delegate the trace review".into() }],
        expected_turn_id: None,
        cause_seq: None,
    })?;
    let crate::advice::jobs::Claim::Dispatch { id, work, .. } =
        crate::input_queue::claim(&mut db)?.context("queued owner input claim")?
    else {
        anyhow::bail!("queued owner input did not dispatch");
    };
    assert_eq!(id, "audit");
    let dispatch = serde_json::to_value(&work)?;
    let context = dispatch["context"].as_str().context("turn context")?;
    assert!(context.starts_with("Role core. What this turn must do stands last in this message;"), "{context}");
    assert!(context.contains("\n\nCurrent owner request (routing/"), "{context}");
    assert!(context.ends_with("):\nDelegate the trace review"), "{context}");
    let root = std::fs::canonicalize(".")?;
    assert!(
        context.contains(&format!("\n{} {}", crate::roles::WORKSPACE_ROOT_HEADING, root.display())),
        "Core's context does not name its workspace root: {context}"
    );
    assert!(!context.contains("Evidence "), "{context}");
    assert_eq!(context.matches("Delegate the trace review").count(), 1);
    Ok(())
}

#[test]
fn configure_refuses_the_retired_turn_limit_field() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op": "start"}))?;
    let refused = wire_request(json!({
        "op":"configure",
        "profile":{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
                   "turn_limit":12}
    }))
    .err()
    .context("configure with turn_limit unexpectedly parsed")?;
    assert!(refused.to_string().contains("unknown field `turn_limit`"), "{refused}");
    Ok(())
}

#[test]
fn stored_turn_limit_revisions_migrate_and_keep_their_revision() -> Result<()> {
    let path = std::env::temp_dir()
        .join(format!("sc-turn-limit-migration-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let mut db = initialize(Connection::open(&path)?)?;
    request(&mut db, json!({"op": "start"}))?;
    let configured = request(
        &mut db,
        json!({"op":"configure",
               "profile":{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}}),
    )?;
    let revision = configured["revision"].as_str().context("revision")?.to_owned();
    db.execute(
        "UPDATE profiles SET config=json_set(config,'$.turn_limit',12) WHERE run='routing'",
        [],
    )?;
    drop(db);
    let db = initialize(Connection::open(&path)?)?;
    let config: String =
        db.query_row("SELECT config FROM profiles WHERE run='routing'", [], |row| row.get(0))?;
    assert!(!config.contains("turn_limit"), "{config}");
    let (active, profile) = crate::profiles::load_active(&db, "routing")?;
    assert_eq!(active, revision);
    assert_eq!(profile.wake, "manual");
    drop(db);
    std::fs::remove_file(&path)?;
    Ok(())
}

#[test]
fn profile_provider_changes_compare_the_active_revision() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op": "start"}))?;
    let first_profile = json!({
        "op":"configure",
        "profile":{"protocol":1, "core":"inkling-2-mini", "side":"inkling-2-mini",
                   "wake":"manual", "attention":{"min_delta":0,"notify":false,"limit":6}}
    });
    let first = request(&mut db, first_profile.clone())?;
    let mut second_profile = json!({
        "op":"configure", "expected_revision":first["revision"],
        "profile":{"protocol":1, "core":"inkling-2-mini", "side":"inkling-2-mini",
                   "wake":"manual", "attention":{"min_delta":0,"notify":false,"limit":4}}
    });
    let second = request(&mut db, second_profile.clone())?;
    assert_ne!(first["revision"], second["revision"]);

    let stale = request(&mut db, second_profile.clone())
        .err()
        .context("stale configure unexpectedly succeeded")?;
    assert_eq!(stale.to_string(), "stale_profile_revision");
    second_profile["expected_revision"] = second["revision"].clone();
    let no_change = request(&mut db, second_profile)?;
    assert_eq!(no_change["revision"], second["revision"]);
    let mut unknown = first_profile;
    unknown["profile"]["core"] = json!("unknown");
    assert!(request(&mut db, unknown).is_err());
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn delegated_provider_depends_on_node_kind_at_any_depth() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    for (id, parent, kind) in [
        ("side-review", "core", "side_agent"),
        ("nested-core", "side-review", "subagent"),
        ("nested-side", "nested-core", "side_agent"),
        ("worker", "nested-side", "worker"),
        ("swarm", "nested-core", "swarm"),
        ("workflow", "nested-side", "workflow"),
        ("nested-worker", "swarm", "worker"),
        ("root-worker", "core", "worker"),
        ("side-worker", "side", "worker"),
    ] {
        request(
            &mut db,
            json!({
                "op":"spawn", "id":id, "parent":parent, "kind":kind, "goal":id,
            }),
        )?;
    }
    for (core, side) in [
        ("synth-swarms", "inkling-2-mini"),
        ("inkling-2-mini", "synth-swarms"),
    ] {
        for (role, expected) in [
            ("side-review", side),
            ("nested-core", core),
            ("nested-side", side),
            ("worker", side),
            ("swarm", core),
            ("workflow", side),
            ("nested-worker", core),
            ("root-worker", core),
            ("side-worker", side),
        ] {
            let (provider, goal) = crate::topology::assignment(&db, "routing", role, core, side)?;
            assert_eq!(provider, expected, "{role}");
            assert_eq!(goal, role);
        }
    }
    Ok(())
}

/// Reserve a running turn for `provider`, as dispatch does before an adapter starts.
fn reserve_provider_turn(
    db: &mut Connection,
    turn: &str,
    role: &str,
    provider: &str,
) -> Result<()> {
    let tx = db.transaction()?;
    let profile: String = tx.query_row(
        "SELECT rev FROM profiles WHERE run='routing' ORDER BY seq DESC LIMIT 1",
        [],
        |row| row.get(0),
    )?;
    let context_ref = crate::blobs::put(&tx, "routing", b"Routing fixture context")?;
    let reserved = crate::reservation::Reservation {
        run: "routing",
        id: turn,
        node: role,
        provider,
        cause_seq: 1,
        cause_kind: "run.started",
        cause_payload: "{}",
    }
    .append(
        &tx,
        crate::reservation::Details {
            workspace_write: false,
            model: crate::model_routes::provider(provider).map(|routes| routes.default_model()),
            effort: crate::effort_policy::ReservedEffort::NOT_OFFERED,
            service_tier: None,
            profile: &profile,
            context_ref: &context_ref,
            ask_at: None,
            cohort: None,
            documents: &[],
            thread: None,
            provider_thread_binding: None,
            active_sources: &[],
            checkpoint: None,
            inbox: &[],
        },
    )?;
    tx.execute(
        "INSERT INTO turns VALUES('routing',?,?,1,NULL)",
        rusqlite::params![turn, role],
    )?;
    tx.execute(
        "INSERT INTO jobs
         SELECT 'routing',?,?,rev,?,'running' FROM profiles WHERE run='routing' ORDER BY seq DESC LIMIT 1",
        rusqlite::params![turn, reserved, provider],
    )?;
    tx.commit()?;
    Ok(())
}

#[test]
fn inkling_refuses_a_model_it_does_not_serve() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let refused = request(
        &mut db,
        json!({"op":"set_model","role":"core","provider":"inkling-2-mini","model":"gpt-5.2"}),
    )
    .err()
    .context("inkling accepted a model it does not serve")?;
    assert_eq!(refused.to_string(), "invalid_provider_model");
    Ok(())
}

#[cfg(feature = "public-edition")]
fn core_profile() -> FixtureReply {
    json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    }})
}

#[cfg(feature = "public-edition")]
fn set_core_model(model: &str) -> FixtureReply {
    json!({"op":"set_model","role":"core","provider":"inkling-2-mini","model":model})
}

/// The public edition refuses side-agent delegation but still admits the core model choice.
#[cfg(feature = "public-edition")]
#[test]
fn public_refuses_side_agent_spawn_but_keeps_core_model_choice() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, core_profile())?;
    let refused = request(
        &mut db,
        json!({"op":"spawn","id":"side-review","parent":"core","kind":"side_agent","goal":"review"}),
    )
    .err()
    .context("public edition admitted a side-agent spawn")?;
    crate::edition::assert_refused(&refused, crate::edition::EditionFeature::Subagents);
    request(&mut db, set_core_model("inkling-2-mini"))?;
    assert_eq!(
        crate::models::selected(&db, "routing", "core", "inkling-2-mini")?.as_deref(),
        Some("inkling-2-mini")
    );
    let snapshot = request(&mut db, json!({"op":"snapshot"}))?;
    assert_eq!(
        snapshot["model_overrides"]["core"]["model"],
        "inkling-2-mini"
    );
    Ok(())
}

/// SYN-6299 (lane:pubedition): in the public edition a side target and a spawn are refused
/// typed while the run's subagents pack is off, and admitted once the profile turns it on;
/// a release scope without the pack refuses both as `edition_unavailable`.
#[cfg(feature = "public-edition")]
#[test]
fn public_side_targets_and_spawn_follow_the_subagents_pack() -> Result<()> {
    use crate::edition::{EditionFeature, Offer, assert_refused, offer};
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, core_profile())?;
    let ask = json!({"op":"submit_input","id":"ask-side","target":"side",
                     "parts":[{"type":"text","text":"review"}]});
    let refused = request(&mut db, ask.clone()).err().context("pack off admitted a side target")?;
    assert_refused(&refused, EditionFeature::Subagents);
    let spawn = json!({"op":"spawn","id":"helper","parent":"core","kind":"subagent","goal":"review"});
    let on = json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"
    }});
    match offer(EditionFeature::Subagents) {
        Offer::WithPack(_) => {
            request(&mut db, on)?;
            request(&mut db, ask)?;
            request(&mut db, spawn)?;
        }
        Offer::Never => {
            assert_refused(&request(&mut db, on).err().context("dropped scope admitted the pack")?,
                           EditionFeature::Subagents);
            assert_refused(&request(&mut db, spawn).err().context("dropped scope admitted a spawn")?,
                           EditionFeature::Subagents);
        }
        Offer::Always => anyhow::bail!("public edition offers subagents outright"),
    }
    Ok(())
}

#[test]
fn inkling_has_no_resume_thread() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    assert_eq!(
        crate::models::thread(
            &db,
            "routing",
            "side",
            "inkling-2-mini",
            Some("inkling-2-mini"),
        )?,
        None
    );
    Ok(())
}

#[test]
fn swarm_ceiling_accepts_canonical_cent_bounds_through_five_usd() {
    for ok in ["0.01", "0.05", "0.10", "1.78", "2.50", "5.00"] {
        assert!(crate::roles::valid_swarm_ceiling(Some(ok)), "{ok}");
    }
    for bad in [
        "", "0.00", "5.01", "00.50", "2.5", "2.500", "-0.05", "10.00",
    ] {
        assert!(!crate::roles::valid_swarm_ceiling(Some(bad)), "{bad}");
    }
    assert!(!crate::roles::valid_swarm_ceiling(None));
}

#[test]
fn workspace_write_grants_and_retired_cores_are_refused() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let mut profile = json!({
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    });
    request(&mut db, json!({"op":"configure","profile":profile}))?;
    profile["permissions"] = json!("yolo");
    #[cfg(feature = "public-edition")]
    {
        let grant = request(&mut db, json!({"op":"configure","profile":profile}))
            .err()
            .context("a standing write grant was accepted")?;
        assert_eq!(grant.to_string(), "workspace_write_unsupported");
    }
    #[cfg(not(feature = "public-edition"))]
    {
        let granted = request(&mut db, json!({"op":"configure","profile":profile}))?;
        assert_eq!(granted["active"], json!(true));
    }

    profile["permissions"] = json!("manual");
    profile["core"] = json!("codex");
    let retired = request(&mut db, json!({"op":"configure","profile":profile}))
        .err()
        .context("a retired core was accepted")?;
    assert_eq!(retired.to_string(), "provider_retired");
    Ok(())
}

/// Both permission changes reach the next tool. A mixed edit stays behind the job boundary.
#[cfg(not(feature = "public-edition"))]
#[test]
fn only_permission_changes_are_taken_while_a_job_runs_in_both_directions() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let manual = json!({"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"});
    let mut yolo = manual.clone();
    yolo["permissions"] = json!("yolo");
    request(&mut db, json!({"op":"configure","profile":yolo}))?;
    let begin = "INSERT INTO jobs(run,id,phase) VALUES('routing','job-1','running')";
    db.execute(begin, [])?;
    let mut other = manual.clone();
    other["wake"] = json!("decision");
    let refused = request(&mut db, json!({"op":"configure","profile":other})).err().context("another change was taken")?;
    assert_eq!(refused.to_string(), "profile_boundary_busy");
    let active = |db: &Connection| crate::profiles::load_active(db, "routing");
    assert!(active(&db)?.1.permissions.is_some());
    for profile in [&manual, &yolo, &manual] {
        let receipt = request(&mut db, json!({"op":"configure","profile":profile}))?;
        assert_eq!(receipt["active"], json!(true));
        let (revision, saved) = active(&db)?;
        assert_eq!(receipt["revision"], json!(revision));
        assert_eq!(serde_json::to_value(saved.permissions)?, profile["permissions"]);
        assert_eq!(saved.wake, "manual");
    }
    let mut combined = yolo;
    combined["wake"] = json!("decision");
    let refused = request(&mut db, json!({"op":"configure","profile":combined}))
        .err()
        .context("combined permission and wake change was taken")?;
    assert_eq!(refused.to_string(), "profile_boundary_busy");
    assert!(active(&db)?.1.permissions.is_none());
    let running: i64 = db.query_row(
        "SELECT count(*) FROM jobs WHERE run='routing' AND id='job-1' AND phase='running'",
        [],
        |row| row.get(0),
    )?;
    assert_eq!(running, 1);
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[path = "routing_tests/agent_tools.rs"]
mod agent_tools;
#[cfg(not(feature = "public-edition"))]
#[path = "routing_tests/delegation.rs"]
mod delegation;
#[path = "routing_tests/core_job_failure.rs"]
mod core_job_failure;
#[path = "routing_tests/core_manager_wake.rs"]
mod core_manager_wake;
#[path = "routing_tests/rex_supersede.rs"]
mod rex_supersede;
#[path = "routing_tests/step_park.rs"]
mod step_park;
#[path = "routing_tests/step_restart.rs"]
mod step_restart;
#[path = "routing_tests/step_checkpoint.rs"]
mod step_checkpoint;
#[path = "routing_tests/step_route.rs"]
mod step_route;
#[path = "routing_tests/step_steer.rs"]
mod step_steer;
#[path = "routing_tests/provider_pause.rs"]
mod provider_pause;
#[path = "routing_tests/given_input.rs"]
mod given_input;
#[path = "routing_tests/notice_pause.rs"]
mod notice_pause;
#[path = "routing_tests/shared_conversation.rs"]
mod shared_conversation;
#[path = "routing_tests/forked_run.rs"]
mod forked_run;
#[path = "routing_tests/request_last.rs"]
mod request_last;
#[path = "routing_tests/subagent_endings.rs"]
mod subagent_endings;
#[cfg(not(feature = "public-edition"))]
#[path = "routing_tests/subagent_steer.rs"]
mod subagent_steer;
#[path = "routing_tests/wakes.rs"]
mod wakes; // lane:wakes
#[path = "routing_tests/monitors.rs"]
mod monitors; // lane:monitors
#[path = "routing_tests/sidewake.rs"]
mod sidewake; // lane:sidewake
#[cfg(not(feature = "public-edition"))]
#[path = "routing_tests/temper_limits.rs"]
mod temper_limits; // lane:limits
#[path = "routing_tests/review_limit.rs"]
mod review_limit; // SUB-684
#[path = "routing_tests/plugin_revoked_turn.rs"]
mod plugin_revoked_turn; // SUB-591
#[path = "routing_tests/glyph.rs"]
mod glyph; // lane:glyph
#[path = "routing_tests/memory_read.rs"]
mod memory_read; // SYN-6247
#[path = "routing_tests/evidence_bind.rs"]
mod evidence_bind; // SYN-6492
#[path = "routing_tests/manager.rs"]
mod manager; // lane:manager
#[path = "routing_tests/advisor.rs"]
mod advisor; // lane:advisoragent
#[path = "routing_tests/script_launch.rs"]
mod script_launch; // lane:scriptlaunch SYN-6629
#[path = "routing_tests/manager_planted.rs"]
mod manager_planted; // lane:manager2
#[path = "routing_tests/manager_revise.rs"]
mod manager_revise; // lane:revise
#[path = "routing_tests/side_models.rs"]
mod side_models;
#[path = "routing_tests/owner_controls.rs"]
mod owner_controls; // 09B owner controls reach Manager in words
#[path = "routing_tests/job_panel_stale.rs"]
mod job_panel_stale; // 06B D2 a settled job's panel never goes stale

#[path = "receipt_goldens.rs"]
mod receipt_goldens;

#[test]
fn turn_bound_steering_does_not_requeue_pending_or_uncertain_delivery() -> Result<()> {
    use crate::turn_settlement::steering::{self, Author, Steering};

    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let tx = db.transaction()?;
    let run = "routing";
    let turn = "control-turn";
    for operation in ["attempted", "pending"] {
        Steering {
            run,
            turn,
            operation,
        }
        .queue(&tx, 1, "core", "one bounded control", Author::Owner)?;
    }
    let claimed = steering::claim(&tx, run, turn)?.context("claim attempted steer")?;
    assert_eq!(claimed.operation, "attempted");
    assert_eq!(claimed.message, "one bounded control");
    let cause: i64 = tx.query_row(
        "SELECT seq FROM events WHERE run=? AND kind='input.steer_claimed'",
        [run],
        |row| row.get(0),
    )?;
    steering::finish(&tx, run, turn, cause, crate::input_queue::TurnEnd::Settled)?;
    steering::acknowledge(&tx, run, turn, "attempted", true)?;
    assert!(steering::claim(&tx, run, turn)?.is_none());
    let terminals = tx.prepare(
        "SELECT kind,json_extract(payload,'$.operation'),json_extract(payload,'$.outcome'),cause
         FROM events WHERE run=? AND kind IN ('input.steered','input.not_delivered','input.quarantined')
         ORDER BY seq",
    )?.query_map([run], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, i64>(3)?))
    })?.collect::<Result<Vec<_>, _>>()?;
    assert_eq!(
        terminals,
        vec![
            (
                "input.quarantined".into(),
                "attempted".into(),
                "unknown".into(),
                cause
            ),
            (
                "input.not_delivered".into(),
                "pending".into(),
                "not_delivered".into(),
                cause
            ),
        ]
    );
    Ok(())
}

#[test]
fn cancelled_turn_withdraws_pending_steer() -> Result<()> {
    use crate::turn_settlement::steering::{self, Author, Steering};

    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let tx = db.transaction()?;
    let run = "routing";
    let turn = "stopped-turn";
    Steering {
        run,
        turn,
        operation: "pending",
    }
    .queue(&tx, 1, "core", "late steer", Author::Owner)?;
    steering::finish(&tx, run, turn, 1, crate::input_queue::TurnEnd::Cancelled)?;
    let terminal: (String, String, String) = tx.query_row(
        "SELECT kind,json_extract(payload,'$.outcome'),json_extract(payload,'$.status')
         FROM events WHERE run=? AND kind IN ('input.withdrawn','input.not_delivered','input.quarantined')",
        [run],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    assert_eq!(
        terminal,
        (
            "input.withdrawn".into(),
            "withdrawn".into(),
            "withdrawn".into()
        )
    );
    Ok(())
}

#[test]
fn typed_reply_probe_distinguishes_legacy_controls_from_plain_json() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let tx = db.transaction()?;
    let response = json!({"messages":[
        {"text":"[\"workflow_status\"]"},
        {"text":"{\"example\":\"agent_message\"}"},
        {"text":"{\"workflow_status\":null}"},
        {"text":"{\"agent_delegate\":{\"anything\":true},\"note\":\"text\"}"}
    ]});
    crate::messaging::reject_reply(&tx, "routing", "core", "fixture", 1, &response)?;
    let rejected = tx
        .prepare(
            "SELECT json_extract(payload,'$.message_index') FROM events
         WHERE run=? AND kind='agent.message_refused' ORDER BY seq",
        )?
        .query_map(["routing"], |r| r.get::<_, u32>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    assert_eq!(rejected, [2, 3]);
    Ok(())
}

#[test]
fn step_rebuild_matches_the_dispatched_turn() -> Result<()> {
    use crate::step_loop::StepRole;
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op": "start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    }}))?;
    reserve_provider_turn(&mut db, "stepped", "core", "inkling-2-mini")?;
    let reservation: i64 =
        db.query_row("SELECT seq FROM jobs WHERE run='routing' AND id='stepped'", [], |row| row.get(0))?;
    let dispatched = crate::step_surface::step_turn(
        "routing",
        "stepped",
        "core",
        StepRole::Core,
        &crate::turn_context::docs::instructions(&db, "routing", "stepped", StepRole::Core)?,
        "Routing fixture context",
        reservation,
    )?;
    let rebuilt = crate::step_surface::rebuild_step_turn(&db, "routing", "stepped")?;
    let (dispatched, rebuilt) = (dispatched.view(), rebuilt.view());
    assert_eq!(
        (dispatched.actor, dispatched.role, dispatched.instructions),
        (rebuilt.actor, rebuilt.role, rebuilt.instructions)
    );
    assert_eq!(dispatched.user_input.get(), rebuilt.user_input.get());
    assert_eq!(
        (dispatched.cause, dispatched.byte_limit),
        (rebuilt.cause, rebuilt.byte_limit)
    );
    assert_eq!(
        rebuilt.user_input.get(),
        r#"{"type":"message","role":"user","content":"Routing fixture context"}"#
    );
    Ok(())
}

#[test]
fn step_role_routes_every_agent_role() {
    use crate::step_loop::StepRole;
    assert_eq!(crate::step_surface::step_role("core"), StepRole::Core);
    assert_eq!(crate::step_surface::step_role("worker"), StepRole::Delegate);
    assert_eq!(crate::step_surface::step_role("side"), StepRole::Side);
}
