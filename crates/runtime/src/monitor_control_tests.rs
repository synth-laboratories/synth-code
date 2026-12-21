use super::{apply, initialize};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::Refusal;
use crate::monitors::model::{
    Badge, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source,
};
use crate::monitors::store;
use anyhow::{Result, ensure};
use rusqlite::Connection;
use serde_json::json;

#[expect(clippy::disallowed_types, reason = "owner RPC wire fixtures")]
type Wire = serde_json::Value;

fn request(db: &mut Connection, run: &str, viewer: Option<&str>, command: Wire) -> Result<Wire> {
    apply(db, serde_json::from_value(json!({
        "version": 2, "run": run, "viewer": viewer, "command": command,
    }))?)
}

fn fixture() -> Result<(Connection, Wire)> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, "owner-run", None, json!({"op": "start"}))?;
    request(&mut db, "other-run", None, json!({"op": "start"}))?;
    let tx = db.transaction()?;
    ensure!(store::create(&tx, "owner-run", &Monitor {
        id: "fixture.monitor".into(),
        owner_role: "core".into(),
        spec: MonitorSpec {
            source: Source::Panel { id: "fixture-panel".into() },
            condition: Condition::Changed {},
            every: Every::OnCommit,
            debounce_ms: 0,
            cooldown_ms: 0,
            on_fire: OnFire { badge: Badge::None },
            expires: Expires::RunEnd,
            retention: Retention::RunScoped,
        },
    })?.is_ok(), "fixture monitor was refused");
    tx.commit()?;
    let discovered = request(&mut db, "owner-run", None, json!({
        "op": "monitor.control_identity", "monitor_id": "fixture.monitor",
    }))?;
    assert_eq!(discovered["run"], "owner-run");
    assert_eq!(discovered["owner_role"], "core");
    let binding = json!({
        "subscription_id": "fixture-subscription",
        "monitor_id": discovered["monitor_id"],
        "owner_role": discovered["owner_role"],
        "spec_revision": discovered["spec_revision"],
        "spec_sha256": discovered["spec_sha256"],
    });
    Ok((db, binding))
}

fn control(action: &str, operation: &str, binding: &Wire) -> Wire {
    json!({"op": "monitor.control", "action": action, "operation": operation, "binding": binding})
}

fn status() -> Wire {
    json!({"op": "monitor.control_status", "subscription_id": "fixture-subscription"})
}

fn assert_refusal(result: Result<Wire>, expected: DomainRefusalCode) -> Result<()> {
    let Err(error) = result else {
        anyhow::bail!("owner monitor command was accepted");
    };
    let Some(typed) = error.downcast_ref::<Refusal>() else {
        anyhow::bail!("untyped monitor control refusal: {error}");
    };
    let actual = serde_json::to_value(typed)?;
    assert_eq!(actual["code"], expected.name());
    Ok(())
}

#[test]
fn monitor_control_retains_exact_replay_after_removal() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    assert_eq!(request(&mut db, run, None, status())?, json!({"run": run, "missing": true}));
    let mut previous_seq = 1;
    for (action, phase) in [("bind", "active"), ("pause", "paused"), ("resume", "active"), ("remove", "removed")] {
        let command = control(action, action, &binding);
        let receipt = request(&mut db, run, None, command.clone())?;
        assert_eq!(receipt["binding"], binding);
        assert_eq!(receipt["phase"], phase);
        assert_eq!(receipt["operation"], action);
        assert_eq!(receipt["action"], action);
        let seq = receipt["seq"].as_i64().ok_or_else(|| anyhow::anyhow!("missing receipt seq"))?;
        assert!(seq > previous_seq);
        previous_seq = seq;
        assert_eq!(receipt, request(&mut db, run, None, command)?);
        let observed = request(&mut db, run, None, status())?;
        if phase == "removed" {
            assert_eq!(observed, receipt);
        } else {
            assert_eq!(observed, json!({
                "run": run, "binding": binding, "phase": phase, "seq": seq,
            }));
        }
    }
    let replay = request(&mut db, run, None, control("pause", "pause", &binding))?;
    assert_eq!(replay["phase"], "paused");
    assert!(replay["seq"].as_i64().is_some_and(|seq| seq < previous_seq));
    assert_eq!(request(&mut db, run, None, status())?["phase"], "removed");
    assert_eq!(request(&mut db, run, None, json!({
        "op": "monitor.control_identity", "monitor_id": "fixture.monitor",
    }))?, json!({"run": run, "missing": true}));
    Ok(())
}

#[test]
fn monitor_control_refuses_viewers_cross_run_and_changed_replays() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let discovery = json!({"op": "monitor.control_identity", "monitor_id": "fixture.monitor"});
    for command in [status(), discovery, control("bind", "bind", &binding)] {
        assert_refusal(request(&mut db, run, Some("fixture-viewer"), command), DomainRefusalCode::ViewerAccessDenied)?;
    }
    assert_refusal(
        request(&mut db, "other-run", None, control("bind", "bind", &binding)),
        DomainRefusalCode::MonitorControlMissing,
    )?;
    let ready = request(&mut db, run, None, control("bind", "bind", &binding))?;
    let mut replacement = binding.clone();
    replacement["subscription_id"] = json!("other-subscription");
    assert_refusal(
        request(&mut db, run, None, control("bind", "new-binding", &replacement)),
        DomainRefusalCode::MonitorControlConflict,
    )?;
    assert_refusal(
        request(&mut db, run, None, control("pause", "bind", &binding)),
        DomainRefusalCode::MonitorControlConflict,
    )?;
    replacement = binding.clone();
    replacement["spec_sha256"] = json!("0".repeat(64));
    assert_refusal(
        request(&mut db, run, None, control("pause", "new-operation", &replacement)),
        DomainRefusalCode::MonitorControlConflict,
    )?;
    assert_eq!(request(&mut db, run, None, status())?["seq"], ready["seq"]);
    Ok(())
}

#[test]
fn monitor_control_status_rechecks_live_identity_in_reader_snapshot() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let bind = control("bind", "bind", &binding);
    let receipt = request(&mut db, run, None, bind.clone())?;
    let tx = db.transaction()?;
    ensure!(store::delete(&tx, run, "core", false, "fixture.monitor")?.is_ok(),
        "fixture monitor was not deleted");
    tx.commit()?;

    let snapshot = db.transaction()?;
    let status_request = serde_json::from_value(json!({
        "version": 2, "run": run, "command": status(),
    }))?;
    let observed = super::read(&snapshot, status_request)?.into_wire()?;
    snapshot.rollback()?;
    assert_eq!(observed, json!({
        "run": run, "missing": true, "reason": "monitor_control_identity_changed",
    }));
    assert_eq!(request(&mut db, run, None, bind)?, receipt);
    Ok(())
}

fn panel_fixture(db: &mut Connection, expires: Expires) -> Result<Wire> {
    use engine_core::view_state::ViewState;
    use sha2::{Digest, Sha256};

    let run = "owner-run";
    let tx = db.transaction()?;
    // The snapshot's sorted compact representation is deliberately different from stored bytes.
    let registration = r#"{ "views": ["fixture-view"], "source": "fixture-panel-source" }"#;
    let canonical = r#"{"source":"fixture-panel-source","views":["fixture-view"]}"#;
    let digest = format!("{:x}", Sha256::digest(canonical));
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?1,'fixture-panel-source',?2,1)",
        rusqlite::params![run, registration],
    )?;
    tx.execute(
        "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq)
         VALUES(?1,'fixture-panel','visualizer','fixture-panel-source',?2,NULL)",
        rusqlite::params![run, r#"{"view":"fixture-view","stale_after_ms":1000}"#],
    )?;
    let mut layout = ViewState::default().layout;
    layout.mounts.push(serde_json::from_value(json!({
        "id": "fixture-panel", "view_id": "fixture-view", "source_id": "fixture-panel-source",
        "slot": "right.top", "density": "standard",
    }))?);
    tx.execute(
        "INSERT INTO run_view_state(run,revision,layout) VALUES(?1,1,?2)",
        rusqlite::params![run, serde_json::to_string(&layout)?],
    )?;
    for (name, condition, badge, deadline) in [
        ("stale", Condition::Stale { after_ms: 1_000 }, Badge::Panel { id: "fixture-panel".into() }, expires),
        ("shape", Condition::ShapeChanged {}, Badge::None, Expires::RunEnd),
    ] {
        ensure!(store::create(&tx, run, &Monitor {
            id: format!("panel.fixture-panel.{name}"),
            owner_role: "visualizer".into(),
            spec: MonitorSpec {
                source: Source::Panel { id: "fixture-panel-source".into() },
                condition,
                every: Every::OnCommit,
                debounce_ms: 0,
                cooldown_ms: 0,
                on_fire: OnFire { badge },
                expires: deadline,
                retention: Retention::RunScoped,
            },
        })?.is_ok(), "fixture panel monitor was refused");
    }
    tx.commit()?;
    Ok(json!({
        "id": "fixture-panel", "source": "fixture-panel-source", "view": "fixture-view",
        "registration_sha256": digest,
    }))
}

fn paused(db: &Connection, id: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT paused FROM monitor_control_v1 WHERE run='owner-run' AND id=?1",
        [id],
        |row| row.get(0),
    )?)
}

#[test]
fn monitor_control_panel_pause_rolls_back_primary_when_stale_monitor_refuses() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = panel_fixture(&mut db, Expires::At { at_ms: 1 })?;
    let receipt = request(&mut db, run, None, bind)?;
    assert_refusal(
        request(&mut db, run, None, control("pause", "pause", &binding)),
        DomainRefusalCode::MonitorControlMissing,
    )?;
    assert!(!paused(&db, "fixture.monitor")?);
    assert!(!paused(&db, "panel.fixture-panel.shape")?);
    assert_eq!(request(&mut db, run, None, status())?["seq"], receipt["seq"]);
    Ok(())
}

#[test]
fn monitor_control_preserves_independent_panel_pause_on_removal() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let pin = panel_fixture(&mut db, Expires::RunEnd)?;
    let tx = db.transaction()?;
    let panel = store::control_identity(&tx, run, "panel.fixture-panel.stale")?
        .ok_or_else(|| anyhow::anyhow!("fixture stale identity missing"))?;
    ensure!(store::set_paused(&tx, run, &panel, true, 1)?.is_ok(), "fixture pause refused");
    tx.commit()?;

    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = pin;
    request(&mut db, run, None, bind.clone())?;
    bind["panel"]["view"] = json!("unrelated-view");
    assert_refusal(request(&mut db, run, None, bind), DomainRefusalCode::MonitorControlConflict)?;
    request(&mut db, run, None, control("pause", "pause", &binding))?;
    assert!(paused(&db, "fixture.monitor")?);
    assert!(paused(&db, "panel.fixture-panel.stale")?);
    assert!(!paused(&db, "panel.fixture-panel.shape")?);
    let removed = request(&mut db, run, None, control("remove", "remove", &binding))?;
    assert_eq!(removed["panel_release"], "not_owned");
    assert!(paused(&db, "panel.fixture-panel.stale")?);
    assert_eq!(request(&mut db, run, None, status())?, removed);
    Ok(())
}

#[test]
fn monitor_control_removes_primary_without_releasing_detached_panel_pin() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = panel_fixture(&mut db, Expires::RunEnd)?;
    request(&mut db, run, None, bind)?;
    request(&mut db, run, None, control("pause", "pause", &binding))?;
    db.execute("DELETE FROM side_panels_v1 WHERE run=?1 AND panel_id='fixture-panel'", [run])?;
    assert_eq!(request(&mut db, run, None, status())?["panel_closed"], true);

    let removed = request(&mut db, run, None, control("remove", "remove", &binding))?;
    assert_eq!(removed["panel_release"], "skipped_identity_changed");
    assert_eq!(request(&mut db, run, None, status())?, removed);
    assert!(paused(&db, "panel.fixture-panel.stale")?);
    assert!(!paused(&db, "panel.fixture-panel.shape")?);
    Ok(())
}

#[test]
fn monitor_control_fences_primary_and_panel_retention_until_release() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let primary = "fixture.monitor";
    let stale = "panel.fixture-panel.stale";
    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = panel_fixture(&mut db, Expires::RunEnd)?;
    request(&mut db, run, None, bind)?;

    let check_writes = |db: &mut Connection| -> Result<()> {
        let tx = db.transaction()?;
        for (id, actor) in [(primary, "core"), (stale, "visualizer")] {
            let before = store::load(&tx, run, id)?.ok_or_else(|| anyhow::anyhow!("missing {id}"))?;
            let pin = store::control_identity(&tx, run, id)?;
            assert_eq!(store::update(&tx, run, actor, false, id, &before.monitor.spec)?, Ok(()));
            let mut proposed = before.monitor.spec.clone();
            proposed.retention = Retention::Pinned;
            assert_eq!(
                store::update(&tx, run, actor, false, id, &proposed)?,
                Err(store::MonitorRefusal::ControlBound),
            );
            assert_eq!(store::load(&tx, run, id)?, Some(before));
            assert_eq!(store::control_identity(&tx, run, id)?, pin);
        }
        tx.commit()?;
        Ok(())
    };
    check_writes(&mut db)?;
    request(&mut db, run, None, control("pause", "pause", &binding))?;
    check_writes(&mut db)?;
    let removed = request(&mut db, run, None, control("remove", "remove", &binding))?;
    assert_eq!(removed["panel_release"], "released");
    let events = |db: &Connection| -> Result<i64> {
        Ok(db.query_row("SELECT count(*) FROM events WHERE run=?1", [run], |row| row.get(0))?)
    };
    let after_remove = events(&db)?;
    assert_eq!(request(&mut db, run, None, control("remove", "remove", &binding))?, removed);
    assert_eq!(events(&db)?, after_remove, "a second Remove wrote facts");
    assert_panel_retired(&mut db, run)
}

/// The final owner release retires the mount, its registration and both monitors.
fn assert_panel_retired(db: &mut Connection, run: &str) -> Result<()> {
    let tx = db.transaction()?;
    for id in ["panel.fixture-panel.stale", "panel.fixture-panel.shape"] {
        assert!(store::load(&tx, run, id)?.is_none(), "{id} outlived its automation");
    }
    drop(tx);
    let panel_rows: i64 = db.query_row(
        "SELECT count(*) FROM side_panels_v1 WHERE run=?1 AND panel_id='fixture-panel'", [run], |row| row.get(0),
    )?;
    assert_eq!(panel_rows, 0);
    let retired: i64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind='panel.updated'
         AND json_extract(payload,'$.op')='retired' AND json_extract(payload,'$.panel_id')='fixture-panel'",
        [run], |row| row.get(0),
    )?;
    assert_eq!(retired, 1);
    let mounts = crate::surface::view::load(db, run)?.layout.mounts;
    assert!(!mounts.iter().any(|mount| mount.id.as_str() == "fixture-panel"));
    Ok(())
}

/// The owner's Remove ends both monitors of the automation's bound agent panel in the same
/// transaction with owner facts; the panel retires once and a replayed Remove writes nothing.
#[test]
fn monitor_control_remove_retires_the_bound_panel_and_its_monitors() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = panel_fixture(&mut db, Expires::RunEnd)?;
    request(&mut db, run, None, bind)?;
    request(&mut db, run, None, control("pause", "pause", &binding))?;
    request(&mut db, run, None, control("resume", "resume", &binding))?;
    let removed = request(&mut db, run, None, control("remove", "remove", &binding))?;
    assert_eq!(removed["panel_release"], "released");
    for id in ["panel.fixture-panel.stale", "panel.fixture-panel.shape"] {
        let removed_facts: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind='monitor.removed'
               AND json_extract(payload,'$.identity.monitor_id')=?2
               AND json_extract(payload,'$.actor')='owner'",
            rusqlite::params![run, id],
            |row| row.get(0),
        )?;
        assert_eq!(removed_facts, 1, "{id} has no owner monitor.removed fact");
    }
    let control: String = db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind='monitor.control' ORDER BY seq DESC LIMIT 1",
        [run], |row| row.get(0),
    )?;
    assert!(control.contains(r#""summary":"owner removed fixture monitor""#), "{control}");
    assert_panel_retired(&mut db, run)
}

/// 09B (qha39, qia39): pause → close the panel → reopen it → resume → remove. The close retires
/// the panel's monitors with a fact each; the reopen brings them back with the same identity, so
/// the owner's controls still reach the panel, and Remove retires the panel.
#[test]
fn monitor_control_survives_panel_close_and_reopen() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    let mut bind = control("bind", "bind", &binding);
    bind["panel"] = panel_fixture(&mut db, Expires::RunEnd)?;
    request(&mut db, run, None, bind)?;
    let tx = db.transaction()?;
    crate::journal::append_test_fact(&tx, run, "panel.updated", 1, json!({
        "op": "mounted", "panel_id": "fixture-panel", "source": "fixture-panel-source",
        "view_spec": {"view": "fixture-view", "stale_after_ms": 1000}, "stalled": false,
        "monitors": ["panel.fixture-panel.stale", "panel.fixture-panel.shape"], "call": "call-mount",
    }))?;
    tx.commit()?;
    request(&mut db, run, None, control("pause", "pause", &binding))?;
    assert!(paused(&db, "fixture.monitor")? && paused(&db, "panel.fixture-panel.stale")?);
    let identities = |db: &Connection| -> Result<Vec<Option<store::MonitorControlIdentity>>> {
        ["panel.fixture-panel.stale", "panel.fixture-panel.shape"].iter()
            .map(|id| store::control_identity(db, run, id)).collect()
    };
    let before = identities(&db)?;
    assert!(before.iter().all(Option::is_some));

    // Close: the panel leaves the layout; its monitors are retired, each with a fact.
    let tx = db.transaction()?;
    crate::agent_tools::panel::retire_detached(&tx, run, &[])?;
    tx.commit()?;
    let retired: Vec<(String, String, String)> = db.prepare(
        "SELECT json_extract(payload,'$.monitor_id'),json_extract(payload,'$.actor'),json_extract(payload,'$.reason')
         FROM events WHERE run=?1 AND kind='monitor.removed' ORDER BY seq",
    )?.query_map([run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?.collect::<rusqlite::Result<_>>()?;
    let closed = |id: &str| (id.to_owned(), "runtime".to_owned(), "panel_closed".to_owned());
    assert_eq!(retired, [closed("panel.fixture-panel.stale"), closed("panel.fixture-panel.shape")]);
    let state = request(&mut db, run, None, status())?;
    assert_eq!((state["phase"].clone(), state["panel_closed"].clone()), (json!("paused"), json!(true)));

    // Reopen (undo): the same monitors come back, same identity, still paused.
    let mount: engine_core::view_state::Mount = serde_json::from_value(json!({
        "id": "fixture-panel", "view_id": "fixture-view", "source_id": "fixture-panel-source",
        "slot": "right.top", "density": "standard",
    }))?;
    let tx = db.transaction()?;
    crate::agent_tools::panel::retired::restore_reattached(&tx, run, std::slice::from_ref(&mount))?;
    tx.commit()?;
    assert_eq!(identities(&db)?, before, "the reopen changed the panel monitors' identity");
    assert!(paused(&db, "panel.fixture-panel.stale")?, "the reopen lost the owner's pause");
    let restored_at: i64 = db.query_row("SELECT max(seq) FROM events WHERE run=?1", [run], |row| row.get(0))?;
    let fixture: serde_json::Map<String, Wire> =
        serde_json::from_str(include_str!("../tests/fixtures/panel_updated_shapes.json"))?;
    let keys = |value: &Wire| value.as_object().map(|fields| fields.keys().cloned().collect::<Vec<_>>());
    let restored: Wire = serde_json::from_str(&db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind='panel.updated' ORDER BY seq DESC LIMIT 1",
        [run], |row| row.get::<_, String>(0),
    )?)?;
    assert_eq!((restored["op"].clone(), restored["call"].clone()), (json!("mounted"), json!("call-mount")));
    assert_eq!(keys(&restored), keys(&fixture["mounted_restored"]), "the restore left the client contract");

    request(&mut db, run, None, control("resume", "resume", &binding))?;
    assert!(!paused(&db, "fixture.monitor")? && !paused(&db, "panel.fixture-panel.stale")?, "resume missed the panel");
    let removed = request(&mut db, run, None, control("remove", "remove", &binding))?;
    assert_eq!((removed["phase"].clone(), removed["panel_release"].clone()), (json!("removed"), json!("released")));
    let after: Vec<(String, String)> = db.prepare(
        "SELECT json_extract(payload,'$.identity.monitor_id'),json_extract(payload,'$.actor') FROM events
         WHERE run=?1 AND seq>?2 AND kind='monitor.removed' ORDER BY seq",
    )?.query_map(rusqlite::params![run, restored_at], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    assert!(after.iter().all(|(_, actor)| actor == "owner"), "a panel_closed removal followed Remove: {after:?}");
    assert!(after.iter().any(|(id, _)| id == "panel.fixture-panel.stale"), "{after:?}");
    let registered: i64 = db.query_row(
        "SELECT count(*) FROM side_panels_v1 WHERE run=?1 AND panel_id='fixture-panel'", [run], |row| row.get(0),
    )?;
    assert_eq!(registered, 0, "Remove left the panel registered");
    Ok(())
}

/// 09B (qha39): mount → close → reopen restores the panel's registration and monitors exactly.
#[test]
fn a_reopened_panel_gets_its_registration_back() -> Result<()> {
    let (mut db, _binding) = fixture()?;
    let run = "owner-run";
    panel_fixture(&mut db, Expires::RunEnd)?;
    let registration = |db: &Connection| -> Result<Vec<String>> {
        Ok(db.prepare("SELECT json_array(panel_id,owner_role,source,view_spec,stalled_at_seq) FROM side_panels_v1 WHERE run=?1")?
            .query_map([run], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
    };
    let monitors = |db: &Connection| -> Result<Vec<String>> {
        Ok(db.prepare("SELECT json_array(id,owner_role,spec) FROM monitors_v1 WHERE run=?1 AND id LIKE 'panel.fixture-panel.%' ORDER BY id")?
            .query_map([run], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
    };
    let (before, monitors_before) = (registration(&db)?, monitors(&db)?);
    assert_eq!((before.len(), monitors_before.len()), (1, 2));
    let mount: engine_core::view_state::Mount = serde_json::from_value(json!({
        "id": "fixture-panel", "view_id": "fixture-view", "source_id": "fixture-panel-source",
        "slot": "right.top", "density": "standard",
    }))?;
    let tx = db.transaction()?;
    crate::agent_tools::panel::retire_detached(&tx, run, &[])?;
    crate::agent_tools::panel::retired::restore_reattached(&tx, run, &[])?;
    tx.commit()?;
    assert!(registration(&db)?.is_empty() && monitors(&db)?.is_empty(), "the close kept the panel");
    let tx = db.transaction()?;
    crate::agent_tools::panel::retired::restore_reattached(&tx, run, std::slice::from_ref(&mount))?;
    tx.commit()?;
    assert_eq!(registration(&db)?, before, "the reopen changed the registration");
    assert_eq!(monitors(&db)?, monitors_before, "the reopen did not restore the panel's monitors");
    // No agent call mounted this fixture panel, so no restore fact has a truthful `call`.
    let restored: i64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind='panel.updated'", [run], |row| row.get(0),
    )?;
    assert_eq!(restored, 0);
    Ok(())
}

/// 09B (qjd39): a refused owner control is journaled with its code, and changes nothing else.
#[test]
fn a_refused_owner_control_is_journaled_with_its_code() -> Result<()> {
    let (mut db, binding) = fixture()?;
    let run = "owner-run";
    request(&mut db, run, None, control("bind", "bind", &binding))?;
    let mut other = binding.clone();
    other["spec_revision"] = json!(binding["spec_revision"].as_u64().unwrap_or(0) + 7);
    assert!(request(&mut db, run, None, control("pause", "pause-stale", &other)).is_err());
    let refused: Vec<String> = db.prepare(
        "SELECT payload FROM events WHERE run=?1 AND kind='monitor.control.refused'",
    )?.query_map([run], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    assert_eq!(refused.len(), 1, "{refused:?}");
    let fact: Wire = serde_json::from_str(&refused[0])?;
    assert_eq!((fact["action"].clone(), fact["code"].clone(), fact["check"].clone()),
        (json!("pause"), json!("monitor_control_conflict"), json!("monitor_control_binding")));
    assert_eq!((fact["operation"].clone(), fact["actor"].clone()), (json!("pause-stale"), json!("owner")));
    assert!(!paused(&db, "fixture.monitor")?, "a refused pause applied");
    Ok(())
}
