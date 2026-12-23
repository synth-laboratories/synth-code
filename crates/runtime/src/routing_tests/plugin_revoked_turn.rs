//! SUB-591: a turn that ends because the owner revoked a plugin names that plugin in its outcome.

use super::{
    step_park::{RUN, TURN, fixture, locked},
    step_restart::{Sent, kill_mid_step, restart, restarted},
};
use crate::{
    step_loop::tests::revoke::{PACKAGE, as_plugin_read},
    step_settle::{StepResumed, resume_step_turn},
};
use anyhow::{Result, ensure};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::sync::Mutex;

/// Two calls that both wait for the owner. The first becomes the plugin's read.
const CALLS: &str = r#"{"call_id":"c1","name":"create_file","arguments":"{\"path\":\"notes/a.txt\",\"content\":\"a\"}"},{"call_id":"c2","name":"create_file","arguments":"{\"path\":\"notes/b.txt\",\"content\":\"b\"}"}"#;

/// A turn parked on a plugin's read, whose access the owner then revokes.
async fn revoked(db: &Mutex<Connection>) -> Result<Sent> {
    let sent = Sent::default();
    kill_mid_step(db, TURN, &sent).await?;
    assert_eq!(restart(db)?, [TURN.to_owned()]);
    let parked = resume_step_turn(db, &restarted(&sent, vec![CALLS]), RUN, TURN, &|| false).await?;
    ensure!(matches!(parked, StepResumed::Parked), "{parked:?}");
    locked(db, |db| {
        let effect: String = db.query_row(
            "SELECT effect_id FROM turn_step_calls WHERE run=? AND call_id='c1'", [RUN], |row| row.get(0),
        )?;
        as_plugin_read(db, RUN, &effect)?;
        let revoke = serde_json::from_value(json!({"version": 2, "run": RUN,
            "command": {"op": "plugin.access.revoked", "package": PACKAGE}}))?;
        crate::journal::apply_writer(db, revoke, &crate::surface::Feed::default()).map(drop)
    })?;
    Ok(sent)
}

fn finished(db: &Mutex<Connection>) -> Result<Value> {
    let payload: String = locked(db, |db| {
        Ok(db.query_row("SELECT payload FROM events WHERE run=? AND kind='turn.finished'", [RUN], |row| row.get(0))?)
    })?;
    Ok(serde_json::from_str(&payload)?)
}

#[tokio::test]
async fn the_outcome_names_the_revoked_plugin() -> Result<()> {
    let fixture = fixture("revoked-outcome")?;
    let sent = revoked(&fixture.db).await?;
    let resumed = resume_step_turn(&fixture.db, &restarted(&sent, vec![CALLS]), RUN, TURN, &|| false).await?;
    // `ensure`, not `assert`: a panic under the fixture's folder lock fails every later test.
    ensure!(matches!(&resumed, StepResumed::Cancelled { denied_effect_ids } if denied_effect_ids.len() == 1), "{resumed:?}");
    assert_eq!(
        finished(&fixture.db)?["outcome"],
        json!({"kind": "cancelled", "reason": "plugin_revoked", "plugin": PACKAGE})
    );
    // The turn's other card closes with it and says why.
    let decisions = locked(&fixture.db, |db| {
        Ok(serde_json::to_value(crate::history_views::approvals_list(db, RUN, None, 10)?)?["decisions"].clone())
    })?;
    assert_eq!((&decisions[0]["decision"], &decisions[0]["plugin"]), (&json!("denied"), &json!(PACKAGE)));
    assert_eq!(decisions.as_array().map(Vec::len), Some(1), "{decisions}");
    Ok(())
}

/// The owner stopped the turn after the revoke: the stop is the reason.
#[tokio::test]
async fn an_owners_stop_keeps_its_own_reason() -> Result<()> {
    let fixture = fixture("revoked-stopped")?;
    revoked(&fixture.db).await?;
    locked(&fixture.db, |db| {
        super::request(db, json!({"op": "cancel", "id": TURN})).map(drop)
    })?;
    assert_eq!(finished(&fixture.db)?["outcome"], json!({"kind": "cancelled", "reason": "user"}));
    Ok(())
}
