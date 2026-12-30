//! Restart a compacting stepped turn at the request, answer and apply commits.
use super::super::super::super::step_park::{TURN, fixture};
use super::*;
use crate::settings_boundary::CompactTarget;

#[derive(Debug, Clone, Copy)]
enum Cut {
    Request,
    Answer,
    Applied,
}

impl Cut {
    fn reached(self, db: &Mutex<Connection>) -> Result<bool> {
        let sql = match self {
            Self::Request => {
                "SELECT count(*) FROM turn_steps WHERE run=? AND step=1 AND state='requested'"
            }
            Self::Answer => {
                "SELECT count(*) FROM turn_steps WHERE run=? AND step=1 AND answered_seq IS NOT NULL"
            }
            Self::Applied => {
                "SELECT count(*) FROM events WHERE run=? AND kind='step.checkpoint_applied'"
            }
        };
        Ok(count(db, sql)? == 1)
    }
}

fn compact(db: &Mutex<Connection>) -> Result<()> {
    locked(db, |db| {
        let reservation = db.query_row(
            "SELECT seq FROM jobs WHERE run=? AND id=?",
            [RUN, TURN],
            |row| row.get(0),
        )?;
        let selected = CompactTarget::current(db, RUN, TURN, reservation)?;
        let forced = selected.request(db, RUN)?;
        ensure!(
            selected.request(db, RUN)? == forced,
            "duplicate checkpoint intent"
        );
        Ok(())
    })
}

fn probe(cut: Option<Cut>) -> Result<Vec<String>> {
    let fixture = fixture("checkpoint-recovery")?;
    let db = &fixture.db;
    locked(db, |db| {
        Ok(db.execute_batch("VACUUM INTO 'journal.sqlite'")?)
    })?;
    reopen(db)?;
    let script = Scripted {
        requests: Arc::default(),
        script: &[CALL, "", ""],
        release_parent: None,
    };
    let mut trace = String::new();
    let mut coverage = Coverage::default();
    let mut actor: Option<Actor<'_>> = Some(Box::pin(drive(db, TURN, script.clone(), false)));
    for _ in 0..LIMIT {
        tick(&mut actor, 'p', &mut trace, &mut coverage)?;
        if request_count(&script)? == 1 {
            break;
        }
    }
    ensure!(
        request_count(&script)? == 1,
        "initial request never reached its receiver"
    );
    compact(db)?;
    if let Some(cut) = cut {
        for _ in 0..LIMIT {
            if cut.reached(db)? {
                break;
            }
            tick(&mut actor, 'p', &mut trace, &mut coverage)?;
        }
        ensure!(
            actor.is_some() && cut.reached(db)?,
            "missed checkpoint cut {cut:?}"
        );
        drop(actor);
        restart_during_recovery(db, 2, &mut coverage)?;
        ensure!(stable(db)? == [TURN], "compacting turn was stranded");
        actor = Some(Box::pin(drive(db, TURN, script.clone(), true)));
    }
    for _ in 0..LIMIT {
        tick(&mut actor, 'p', &mut trace, &mut coverage)?;
        if actor.is_none() {
            break;
        }
    }
    ensure!(
        actor.is_none() && phase(db, TURN)? == "complete",
        "checkpoint turn failed to finish"
    );
    for kind in [
        "step.checkpoint_forced",
        "step.checkpoint_requested",
        "step.checkpoint_applied",
        "turn.finished",
    ] {
        let events: i64 = locked(db, |db| {
            Ok(db.query_row(
                "SELECT count(*) FROM events WHERE run=? AND kind=?",
                [RUN, kind],
                |row| row.get(0),
            )?)
        })?;
        ensure!(events == 1, "expected one {kind}, got {events}");
    }
    let receiver = script
        .requests
        .lock()
        .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
    ensure!(
        receiver.steps.len() == 3,
        "wrong step count through checkpoint"
    );
    ensure!(
        receiver.steps[1].1.contains("Write a checkpoint"),
        "checkpoint prompt absent"
    );
    ensure!(
        receiver.steps[2].1.contains("said 1"),
        "committed checkpoint text missing"
    );
    ensure!(
        !receiver.steps[2].1.contains("said 0"),
        "compacted history was restored into the request"
    );
    if matches!(cut, Some(Cut::Request)) {
        // This cut follows the request commit before the first send.
        ensure!(
            receiver.retries == 0,
            "checkpoint reissued without a lost reply"
        );
    }
    locked(db, |db| {
        let mut query =
            db.prepare("SELECT messages FROM turn_steps WHERE run=? AND turn=? ORDER BY step")?;
        let rows = query.query_map([RUN, TURN], |row| row.get(0))?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    })
}

#[tokio::test]
async fn checkpoint_requests_recover_after_compaction_cuts() -> Result<()> {
    tokio::task::unconstrained(async {
        let reference = probe(None)?;
        for cut in [Cut::Request, Cut::Answer, Cut::Applied] {
            let recovered = probe(Some(cut)).with_context(|| format!("checkpoint cut={cut:?}"))?;
            ensure!(
                recovered == reference,
                "checkpoint {cut:?} changed committed model messages"
            );
            println!("checkpoint cut={cut:?} passed");
        }
        Ok(())
    })
    .await
}
