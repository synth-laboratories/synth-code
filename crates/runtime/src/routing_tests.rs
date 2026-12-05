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
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .status()?;
        anyhow::ensure!(status.success(), "owner request routing test failed");
        return Ok(());
    }
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false,"turn_limit":12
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
    assert!(context.starts_with(
        "Role core. Current owner request (routing/"
    ), "{context}");
    assert!(context.contains("):\nDelegate the trace review\n\nJournal context (reference data):"));
    assert!(!context.contains("Evidence "), "{context}");
    assert_eq!(context.matches("Delegate the trace review").count(), 1);
    Ok(())
}

#[test]
fn profile_provider_changes_compare_the_active_revision() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op": "start"}))?;
    let first_profile = json!({
        "op":"configure",
        "profile":{"protocol":1, "core":"inkling-2-mini", "side":"inkling-2-mini",
                   "wake":"manual", "turn_limit":12}
    });
    let first = request(&mut db, first_profile.clone())?;
    let mut second_profile = json!({
        "op":"configure", "expected_revision":first["revision"],
        "profile":{"protocol":1, "core":"inkling-2-mini", "side":"inkling-2-mini",
                   "wake":"manual", "turn_limit":8}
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
            model: None,
            effort: None,
            service_tier: None,
            profile: &profile,
            context_ref: &context_ref,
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
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","turn_limit":12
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
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","turn_limit":12
    });
    request(&mut db, json!({"op":"configure","profile":profile}))?;
    profile["permissions"] = json!("yolo");
    let grant = request(&mut db, json!({"op":"configure","profile":profile}))
        .err()
        .context("a standing write grant was accepted")?;
    assert_eq!(grant.to_string(), "workspace_write_unsupported");

    profile["permissions"] = json!("manual");
    profile["core"] = json!("codex");
    let retired = request(&mut db, json!({"op":"configure","profile":profile}))
        .err()
        .context("a retired core was accepted")?;
    assert_eq!(retired.to_string(), "provider_retired");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[path = "routing_tests/agent_tools.rs"]
mod agent_tools;
#[path = "routing_tests/rex_supersede.rs"]
mod rex_supersede;
#[path = "routing_tests/step_park.rs"]
mod step_park;
#[path = "routing_tests/step_route.rs"]
mod step_route;
#[path = "routing_tests/step_steer.rs"]
mod step_steer;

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
    steering::finish(&tx, run, turn, cause)?;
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
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","turn_limit":12
    }}))?;
    reserve_provider_turn(&mut db, "stepped", "core", "inkling-2-mini")?;
    let reservation: i64 =
        db.query_row("SELECT seq FROM jobs WHERE run='routing' AND id='stepped'", [], |row| row.get(0))?;
    let dispatched = crate::step_surface::step_turn(
        "routing",
        "stepped",
        "core",
        StepRole::Core,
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
fn step_role_routes_core_and_delegates_but_not_side() {
    use crate::step_loop::StepRole;
    assert_eq!(crate::step_surface::step_role("core"), Some(StepRole::Core));
    assert_eq!(crate::step_surface::step_role("worker"), Some(StepRole::Delegate));
    assert_eq!(crate::step_surface::step_role("side"), None);
}
