use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

use super::{RECEIVED_KIND, RESOLVED_KIND, RecordRequest, ResolveRequest, VIEW_INTENT_SCHEMA, ViewIntentAction};
use crate::journal::{Command, Request, apply_writer, open};
use crate::surface::Feed;

const RUN: &str = "run-intent-1";
const IDEM: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const APPROVAL: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

#[expect(clippy::disallowed_types, reason = "tests assert JSON wire replies")]
type WireJson = serde_json::Value;

struct TempDir(std::path::PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Result<Self> {
        static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let n = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("{prefix}-{}-{nanos}-{n}", std::process::id()));
        std::fs::create_dir_all(&path)?;
        Ok(Self(path))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn setup() -> Result<(TempDir, Connection)> {
    let dir = TempDir::new("view-intent-op")?;
    let db = open(&dir.0)?;
    let tx = db.unchecked_transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    Ok((dir, db))
}

fn dispatch(db: &mut Connection, raw: WireJson) -> Result<WireJson> {
    let encoded = serde_json::to_string(&raw)?;
    let req: Request = serde_json::from_str(&encoded)?;
    let reply = apply_writer(db, req, &Feed::default())?;
    Ok(serde_json::from_str(&serde_json::to_string(&reply)?)?)
}

fn record_cmd(payload: WireJson, action: &str, idem: &str) -> WireJson {
    json!({
        "version": 2,
        "run": RUN,
        "command": {
            "op": "glyph.view_intent.record",
            "schema": VIEW_INTENT_SCHEMA,
            "intent_id": "intent-1",
            "idempotency_key": idem,
            "action": action,
            "panel_id": "panel-a",
            "run_id": RUN,
            "source_revision": 3,
            "payload": payload,
        }
    })
}

#[test]
fn view_intent_roundtrip_and_canonical_idempotent_replay() -> Result<()> {
    let (_dir, mut db) = setup()?;
    let first = dispatch(&mut db, record_cmd(json!({"b": 2, "a": 1}), "ask_agent", IDEM))?;
    assert_eq!(first["event_kind"], RECEIVED_KIND);
    assert_eq!(first["replayed"], false);
    assert_eq!(first["tier"], "read");

    let replay = dispatch(&mut db, record_cmd(json!({"a": 1, "b": 2}), "ask_agent", IDEM))?;
    assert_eq!(replay["replayed"], true);
    assert_eq!(replay["seq"], first["seq"]);
    assert_eq!(replay["payload_sha256"], first["payload_sha256"]);

    let count: i64 = db.query_row(
        "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
        rusqlite::params![RUN, RECEIVED_KIND],
        |row| row.get(0),
    )?;
    assert_eq!(count, 1);

    let roundtrip: RecordRequest = serde_json::from_str(&serde_json::to_string(
        &serde_json::from_value::<RecordRequest>(record_cmd(json!({"q": "why"}), "ask_agent", IDEM)["command"].clone().tap_remove_op())?,
    )?)?;
    assert_eq!(roundtrip.action, ViewIntentAction::AskAgent);
    assert_eq!(roundtrip.panel_id, "panel-a");
    Ok(())
}

trait TapRemoveOp {
    fn tap_remove_op(self) -> Self;
}

impl TapRemoveOp for WireJson {
    fn tap_remove_op(mut self) -> Self {
        if let Some(obj) = self.as_object_mut() {
            obj.remove("op");
        }
        self
    }
}

#[test]
fn view_intent_conflict_cross_run_and_approval_fail_closed() -> Result<()> {
    let (_dir, mut db) = setup()?;
    dispatch(&mut db, record_cmd(json!({"question": "orig"}), "ask_agent", IDEM))?;

    let conflict = dispatch(&mut db, record_cmd(json!({"question": "tampered"}), "ask_agent", IDEM))
        .err()
        .context("conflicting payload for same idempotency_key must fail closed")?;
    assert!(format!("{conflict:#}").contains("view_intent_conflict"), "{conflict:#}");

    let mut wrong_run = record_cmd(json!({}), "ask_agent", APPROVAL);
    wrong_run["command"]["run_id"] = json!("other-run");
    let err = dispatch(&mut db, wrong_run).err().context("cross-run spoof must fail closed")?;
    assert!(format!("{err:#}").contains("invalid_view_intent"), "{err:#}");

    let mutate_key = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc";
    let recorded = dispatch(&mut db, record_cmd(json!({"note": "cap"}), "fork_from_state", mutate_key))?;
    let unapproved = json!({
        "version": 2,
        "run": RUN,
        "command": {
            "op": "glyph.view_intent.resolve",
            "intent_id": "intent-1",
            "idempotency_key": mutate_key,
            "action": "fork_from_state",
            "panel_id": "panel-a",
            "run_id": RUN,
            "outcome": "dispatched",
            "receipt": {"control_request_id": "c1", "variant_request_id": "v1"},
        }
    });
    let err = dispatch(&mut db, unapproved).err().context("unapproved paid_spend dispatch must fail closed")?;
    assert!(format!("{err:#}").contains("invalid_view_intent"), "{err:#}");

    let mut approved = json!({
        "version": 2,
        "run": RUN,
        "command": {
            "op": "glyph.view_intent.resolve",
            "intent_id": "intent-1",
            "idempotency_key": mutate_key,
            "action": "fork_from_state",
            "panel_id": "panel-a",
            "run_id": RUN,
            "outcome": "dispatched",
            "approval_digest": APPROVAL,
            "receipt": {},
        }
    });
    let err = dispatch(&mut db, approved.clone()).err().context("unbound approval digest must fail closed")?;
    assert!(format!("{err:#}").contains("invalid_view_intent"), "{err:#}");
    let recorded_seq = recorded["seq"].as_i64().context("custody sequence")?;
    let payload_sha = recorded["payload_sha256"].as_str().context("custody digest")?;
    let digest = super::sha256_hex(format!("glyph-view-intent-approval-v1:{payload_sha}:{recorded_seq}").as_bytes());
    let tx = db.transaction()?;
    let approval_seq = crate::surface::native::append(
        &tx, RUN, "research.decision.recorded", recorded_seq,
        json!({"id": format!("glyph-approval-{digest}"), "summary": digest}),
        crate::run_facts::ActorRef::Owner, None,
    )?;
    tx.commit()?;
    approved["command"]["outcome"] = json!("admitted");
    approved["command"]["approval_digest"] = json!(digest);
    approved["command"]["approval_seq"] = json!(approval_seq);
    let res1 = dispatch(&mut db, approved.clone())?;
    assert_eq!(res1["event_kind"], RESOLVED_KIND);
    assert_eq!(res1["replayed"], false);
    let res2 = dispatch(&mut db, approved)?;
    assert_eq!(res2["replayed"], true);
    assert_eq!(res2["seq"], res1["seq"]);
    let recorded_again = dispatch(&mut db, record_cmd(json!({"note": "cap"}), "fork_from_state", mutate_key))?;
    assert_eq!(recorded_again["resolved_seq"], res1["seq"]);

    let mut bad_res: ResolveRequest = serde_json::from_value(json!({
        "intent_id": "intent-1",
        "idempotency_key": mutate_key,
        "action": "fork_from_state",
        "panel_id": "panel-a",
        "run_id": RUN,
        "outcome": "refused",
        "refusal_code": "approval_required",
        "receipt": {},
    }))?;
    bad_res.refusal_code = Some("late_conflict".to_owned());
    let req = Request {
        version: 2,
        viewer: None,
        run: RUN.to_owned(),
        command: Command::GlyphViewIntentResolve(bad_res),
    };
    let conflict_res = apply_writer(&mut db, req, &Feed::default())
        .err()
        .context("conflicting resolution must fail closed")?;
    assert!(format!("{conflict_res:#}").contains("view_intent_conflict"), "{conflict_res:#}");
    Ok(())
}

#[test]
fn view_intent_attachment_reaches_only_its_approved_turn_boundary() -> Result<()> {
    let (_dir, mut db) = setup()?;
    for turn in ["core-1", "core-2"] {
        db.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,'core',1)", (RUN, turn))?;
        db.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?,?,1,'r','inkling-2-mini','awaiting_approval')",
            (RUN, turn),
        )?;
    }
    let payload = json!({"handoff_turn": "core-1", "milestone": "collect_wood"});
    dispatch(&mut db, record_cmd(payload.clone(), "ask_agent", IDEM))?;
    let resolution = json!({
        "version": 2,
        "run": RUN,
        "command": {
            "op": "glyph.view_intent.resolve",
            "intent_id": "intent-1",
            "idempotency_key": IDEM,
            "action": "ask_agent",
            "panel_id": "panel-a",
            "run_id": RUN,
            "outcome": "admitted",
            "receipt": {"turn_attachment": {
                "schema": "synth.glyph-handoff-packet.v1",
                "action": "ask_agent",
                "intent_id": "intent-1",
                "source_revision": 3,
                "target": {"run_id": RUN},
                "payload": payload,
            }},
        }
    });
    let mut tampered = resolution.clone();
    tampered["command"]["receipt"]["turn_attachment"]["payload"]["handoff_turn"] = json!("core-2");
    let denied = dispatch(&mut db, tampered).err().context("attachment retargeted")?;
    assert!(format!("{denied:#}").contains("invalid_view_intent"), "{denied:#}");
    let resolved = dispatch(&mut db, resolution.clone())?;
    assert_eq!(dispatch(&mut db, resolution)?["seq"], resolved["seq"]);
    let phase: String = db.query_row(
        "SELECT phase FROM jobs WHERE run=? AND id='core-1'", [RUN], |row| row.get(0),
    )?;
    assert_eq!(phase, "awaiting_approval");

    let tx = db.transaction()?;
    let other = crate::turn_steps::StepKey { run: RUN, turn: "core-2", step: 1 };
    assert!(crate::step_inbox::drain(&tx, &other, "core")?.is_empty());
    let active = crate::turn_steps::StepKey { run: RUN, turn: "core-1", step: 1 };
    let drained = crate::step_inbox::drain(&tx, &active, "core")?;
    assert!(!drained.is_empty());
    let requested = crate::journal::append_test_fact(
        &tx, RUN, "step.requested", resolved["seq"].as_i64().context("resolution sequence")?, json!({}),
    )?;
    crate::step_inbox::consume(&tx, &active, "core", &drained, requested)?;
    let journaled = crate::step_inbox::journaled(&tx, RUN, active.turn)?;
    assert_eq!(journaled.len(), 1);
    assert!(journaled[0].1.contains("collect_wood"));
    let consumed: i64 = tx.query_row(
        "SELECT consumed FROM glyph_turn_input_v1 WHERE run=? AND turn='core-1'",
        [RUN], |row| row.get(0),
    )?;
    assert_eq!(consumed, requested);
    let later = crate::turn_steps::StepKey { run: RUN, turn: "core-1", step: 2 };
    assert!(crate::step_inbox::drain(&tx, &later, "core")?.is_empty());
    tx.commit()?;
    Ok(())
}
