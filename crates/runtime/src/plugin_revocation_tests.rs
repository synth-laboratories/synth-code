use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::PathBuf;

const RUN: &str = "plugin-revoke-run";

struct Fixture {
    directory: PathBuf,
    db: Connection,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.directory));
    }
}

fn fixture() -> Result<Fixture> {
    let directory = std::env::temp_dir().join(format!(
        "plugin-revoke-{}-{}", std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    ));
    std::fs::create_dir_all(&directory)?;
    let mut db = crate::journal::open(&directory)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
    let origin = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    let read = serde_json::to_string(&crate::files::Action::PluginRead)?;
    let create = serde_json::to_string(&crate::files::Action::Create)?;
    for (id, action, package, phase) in [
        ("read-pending", &read, "invoice-reconcile", "proposed"),
        ("read-approved", &read, "invoice-reconcile", "approved"),
        ("read-done", &read, "invoice-reconcile", "succeeded"),
        ("read-other", &read, "other-plugin", "proposed"),
        ("file-write", &create, "invoice-reconcile", "proposed"),
    ] {
        let path = match id {
            "read-other" => "other.csv",
            "read-done" => "settled.csv",
            "file-write" => "write.csv",
            _ => "invoices.csv",
        };
        let body = match id {
            // A file write carries the file's own text, not JSON.
            "file-write" => "vendor,amount\n".to_owned(),
            _ => json!({"binding": {"package": package, "read_scope": [path]}}).to_string(),
        };
        // Real digest and operation so the store can read and close the record (10B).
        let digest = crate::effect_delivery::intent_digest(&serde_json::from_str(action)?, "x", &body, None)?;
        let operation = engine_core::effect_delivery::operation_id(
            &engine_core::lifecycle::EntityId(RUN.to_owned()), u64::try_from(origin)?, 0,
            &serde_json::to_vec(&(id, &digest))?,
        );
        tx.execute("INSERT INTO effects VALUES(?1,?2,'x',?3,?4,?5,1)", rusqlite::params![RUN, id, body, digest, phase])?;
        tx.execute("INSERT INTO file_actions VALUES(?1,?2,?3,NULL,NULL)", rusqlite::params![RUN, id, action])?;
        tx.execute("INSERT INTO effect_delivery(run,id,operation,origin_seq) VALUES(?1,?2,?3,?4)",
            rusqlite::params![RUN, id, operation.0, origin])?;
    }
    tx.commit()?;
    Ok(Fixture { directory, db })
}

fn revoke(fixture: &mut Fixture, viewer: Option<&str>) -> Result<Value> {
    let request = serde_json::from_value(json!({"version": 2, "run": RUN, "viewer": viewer,
        "command": {"op": "plugin.access.revoked", "package": "invoice-reconcile"}}))?;
    crate::journal::apply_writer(&mut fixture.db, request, &crate::surface::Feed::default())?.into_wire()
}

#[test]
fn revoking_access_invalidates_each_undelivered_read_of_that_plugin_once() -> Result<()> {
    let mut fixture = fixture()?;
    assert!(revoke(&mut fixture, Some("viewer")).is_err(), "a viewer revoked plugin access");
    let reply = revoke(&mut fixture, None)?;
    assert_eq!(reply["invalidated"], json!(["read-approved", "read-pending"]));
    let payloads: Vec<Value> = {
        let mut statement = fixture.db.prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?;
        let rows = statement.query_map([RUN, super::KIND], |row| row.get::<_, String>(0))?;
        rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect::<Result<_>>()?
    };
    for payload in &payloads {
        let fields = ["change", "reason", "package", "actor"].map(|key| payload[key].clone());
        assert_eq!(fields, [json!("invalidate"), json!("grant_revoked"), json!("invoice-reconcile"), json!("owner")]);
        assert!(payload.get("operation").is_some(), "{payload}");
    }
    assert_eq!(payloads.len(), 2);
    // 10B: proposed and approved alike end in the terminal phase, so the store agrees.
    let phase = |id: &str| -> Result<String> {
        Ok(fixture.db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", [RUN, id], |row| row.get(0))?)
    };
    assert_eq!((phase("read-pending")?, phase("read-approved")?), ("denied".to_owned(), "denied".to_owned()));
    assert_eq!(phase("read-other")?, "proposed");
    // 10B: the delivery record says why it ended, as a refused delivery does.
    let refusal = |id: &str| -> Result<(Option<String>, Option<String>)> {
        Ok(fixture.db.query_row("SELECT refusal,failure FROM effect_delivery WHERE run=?1 AND id=?2", [RUN, id],
            |row| Ok((row.get(0)?, row.get(1)?)))?)
    };
    for id in ["read-pending", "read-approved"] {
        assert_eq!(refusal(id)?, (Some("\"rejected\"".to_owned()), Some("plugin_grant_revoked".to_owned())), "{id}");
    }
    assert_eq!(refusal("read-other")?, (None, None));
    assert_eq!(revoke(&mut fixture, None)?["invalidated"], json!([]), "a second revoke invalidated again");
    assert!(super::invalidated(&fixture.db, RUN, "read-approved")?);
    assert!(!super::invalidated(&fixture.db, RUN, "read-other")?);
    Ok(())
}

#[test]
fn direct_reads_obey_owner_revocation_after_reopen() -> Result<()> {
    use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry};
    let mut fixture = fixture()?;
    // The plugin advertised a file that was never the subject of an effect.
    let db = &fixture.db;
    db.execute("INSERT INTO turns VALUES(?,'turn-1','core',1,NULL)", [RUN])?;
    db.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
         VALUES(?,'turn-1',0,'d','k','closed',1,1)", [RUN],
    )?;
    let discovery = json!({"status":"complete","output":{"tools":[
        {"package":"invoice-reconcile","read_scope":["discovered.csv"]},
        {"package":"unrelated","read_scope":["allowed.csv"]}
    ]}});
    db.execute(
        "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id,output)
         VALUES(?,'turn-1',0,0,'discover',?,'{}','settled',NULL,?)",
        rusqlite::params![RUN, crate::core_plugin::DISCOVER, discovery.to_string()],
    )?;
    super::check_read(db, RUN, "invoices.csv")?;
    revoke(&mut fixture, None)?;
    let mut reopened = crate::journal::open(&fixture.directory)?;
    let tx = reopened.transaction()?;
    let registry = ToolRegistry::for_edition();
    let step = StepContext {
        run: RUN, identity: "plugin-revoke-run/turn-1", step: 0, turn: "turn-1", actor: "core", cause: 1,
    };
    for name in ["read_file", "count_bytes"] {
        for path in ["invoices.csv", "settled.csv", "discovered.csv"] {
            let arguments = json!({"path": path}).to_string();
            let call = ToolCall { call_id: "c1", name, arguments: &arguments };
            assert!(matches!(registry.dispatch(&tx, &step, &call)?,
                ToolDispatch::Refused {
                    code: ToolRefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::PluginGrantRevoked)
                }
            ), "{name} bypassed the revoked scope for {path}");
        }
    }
    super::check_read(&tx, RUN, "allowed.csv")?;
    super::check_read(&tx, RUN, "other.csv")?;
    super::check_read(&tx, RUN, "write.csv")?;
    super::check_read(&tx, "other-run", "invoices.csv")?;
    Ok(())
}
