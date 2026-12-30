//! Move the fault into the worker between external I/O and acknowledgement.
//! A late writer must not overwrite the result of startup reconciliation.
use super::*;
use crate::effect_delivery::{Ack, Checkpoint};
use crate::effect_worker::Step;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

#[derive(Debug, Clone, Copy, PartialEq)]
enum Cut {
    Approved,
    Dispatched,
    Published,
    Replaced,
}

fn approve(db: &Mutex<Connection>) -> Result<String> {
    locked(db, |db| {
        let (id, digest): (String, String) =
            db.query_row("SELECT id,digest FROM effects WHERE run=?", [RUN], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })?;
        let tx = db.transaction()?;
        crate::effect_delivery::approve(&tx, RUN, &id, &digest)?;
        tx.commit()?;
        Ok(id)
    })
}

fn interrupt(db: &Mutex<Connection>, id: &str, cut: Cut) -> Result<Option<Checkpoint>> {
    let step = locked(db, |db| {
        Ok(Step::file(crate::effect_delivery::execute(
            db,
            RUN,
            id,
            &|| {},
        )?))
    })?;
    let Step::Perform(order) = step else {
        anyhow::bail!("missing order")
    };
    if cut == Cut::Dispatched {
        return Ok(None);
    }
    let mut delayed = None;
    let observed = order.perform(&mut |checkpoint| {
        if matches!(checkpoint, Checkpoint::Dispatched(_)) {
            ensure!(delayed.is_none(), "second publication");
            delayed = Some(checkpoint);
            anyhow::bail!("injected_loss_after_publication");
        }
        locked(db, |db| checkpoint.commit(db, &|| {}))
    });
    let crate::effect_worker::Observed::File {
        finished: Err(error),
        ..
    } = observed
    else {
        anyhow::bail!("missed publication boundary")
    };
    ensure!(
        error.to_string() == "injected_loss_after_publication",
        "{error:#}"
    );
    ensure!(delayed.is_some() && fs::read_to_string("notes/new.txt")? == "hello");
    Ok(delayed)
}

fn external() -> Result<Option<(u64, u64, String)>> {
    let path = Path::new("notes/new.txt");
    if !path.try_exists()? {
        return Ok(None);
    }
    let meta = path.metadata()?;
    Ok(Some((meta.dev(), meta.ino(), fs::read_to_string(path)?)))
}

async fn probe(cut: Cut) -> Result<()> {
    let f = fixture("publication")?;
    let db = &f.db;
    on_disk(db)?;
    let driver = Driver {
        db,
        plan: Arc::default(),
    };
    driver.dispatch().await?;
    ensure!(external()?.is_none());
    let id = approve(db)?;
    if cut == Cut::Approved {
        ensure!(reopen(db)?.is_empty() && external()?.is_none());
        ensure!(
            count(
                db,
                "SELECT count(*) FROM effects WHERE run=? AND phase='approved'"
            )? == 1
        );
        // Startup does not implicitly dispatch a manually approved effect.
    }
    let late = interrupt(db, &id, cut)?;
    if cut == Cut::Replaced {
        fs::write("notes/replacement", "owner edit")?;
        fs::rename("notes/replacement", "notes/new.txt")?;
    }
    let before = external()?;
    ensure!(before.is_none() == (cut == Cut::Dispatched));
    ensure!(reopen(db)? == [TURN]);
    let observed = facts(db)?;
    let events = count(db, "SELECT count(*) FROM events WHERE run=?")?;
    if let Some(checkpoint) = late {
        let ack = locked(db, |db| checkpoint.commit(db, &|| {}))?;
        ensure!(matches!(ack, Ack::Superseded), "accepted stale worker");
    }
    for _ in 0..2 {
        ensure!(reopen(db)? == [TURN] && facts(db)? == observed);
        ensure!(count(db, "SELECT count(*) FROM events WHERE run=?")? == events);
        ensure!(external()? == before, "file changed on replay");
    }
    let status: String = locked(db, |db| {
        Ok(db.query_row(
        "SELECT json_extract(output,'$.status') FROM turn_step_calls WHERE run=? AND effect_id=?",
        [RUN,&id],|r|r.get(0))?)
    })?;
    let expected = if matches!(cut, Cut::Dispatched | Cut::Replaced) {
        "unknown"
    } else {
        "complete"
    };
    ensure!(status == expected, "expected {expected}, got {status}");
    driver.resume().await?;
    ensure!(reopen(db)?.is_empty() && phase(db, TURN)? == "complete");
    ensure!(
        external()? == before
            && count(
                db,
                "SELECT count(*) FROM events WHERE run=? AND kind='effect.dispatching'"
            )? == 1
    );
    Ok(())
}

#[tokio::test]
async fn publication_receipts_survive_driver_loss() -> Result<()> {
    for cut in [
        Cut::Approved,
        Cut::Dispatched,
        Cut::Published,
        Cut::Replaced,
    ] {
        probe(cut).await.with_context(|| format!("cut={cut:?}"))?;
        println!("publication cut={cut:?} passed");
    }
    Ok(())
}

/// Exercise the stop transaction with and without an already committed approval,
/// then interrupt before or after synchronous terminal settlement.
#[tokio::test]
async fn cancel_wins_before_dispatch_across_restart() -> Result<()> {
    use engine_core::lifecycle::CancelReason;

    for approved in [false, true] {
        for interrupt_settlement in [false, true] {
            let fixture = fixture("cancel-before-dispatch")?;
            let db = &fixture.db;
            on_disk(db)?;
            Driver {
                db,
                plan: Arc::default(),
            }
            .dispatch()
            .await?;
            if approved {
                approve(db)?;
            }
            let (id, digest): (String, String) = locked(db, |db| {
                Ok(
                    db.query_row("SELECT id,digest FROM effects WHERE run=?", [RUN], |row| {
                        Ok((row.get(0)?, row.get(1)?))
                    })?,
                )
            })?;
            if interrupt_settlement {
                locked(db, |db| {
                    let tx = db.transaction()?;
                    let cause = tx.query_row(
                        "SELECT seq FROM jobs WHERE run=? AND id=?",
                        [RUN, TURN],
                        |row| row.get(0),
                    )?;
                    crate::turn_settlement::stop_parked(
                        &tx,
                        RUN,
                        TURN,
                        cause,
                        cause,
                        CancelReason::User,
                        TURN,
                    )?;
                    Ok(tx.commit()?)
                })?;
                ensure!(phase(db, TURN)? == "stopping");
            } else {
                locked(db, |db| {
                    crate::turn_settlement::cancel(db, RUN, TURN).map(drop)
                })?;
            }
            ensure!(reopen(db)?.is_empty() && phase(db, TURN)? == "cancelled");
            let events = count(db, "SELECT count(*) FROM events WHERE run=?")?;
            locked(db, |db| {
                let tx = db.transaction()?;
                let Err(error) = crate::effect_delivery::approve(&tx, RUN, &id, &digest) else {
                    anyhow::bail!("late approval reopened a cancelled effect");
                };
                ensure!(error.to_string().contains("approval_denied"), "{error:#}");
                tx.rollback()?;
                let Err(error) = crate::effect_delivery::execute(db, RUN, &id, &|| {}) else {
                    anyhow::bail!("late execute admitted a cancelled effect");
                };
                ensure!(error.to_string().contains("approval_required"), "{error:#}");
                crate::turn_settlement::cancel(db, RUN, TURN).map(drop)
            })?;
            ensure!(reopen(db)?.is_empty() && external()?.is_none());
            ensure!(
                count(
                    db,
                    "SELECT count(*) FROM effects WHERE run=? AND phase='denied'"
                )? == 1
            );
            ensure!(
                count(
                    db,
                    "SELECT count(*) FROM events WHERE run=? AND kind='effect.dispatching'"
                )? == 0
            );
            ensure!(
                count(
                    db,
                    "SELECT count(*) FROM events WHERE run=? AND kind='turn.finished'"
                )? == 1
            );
            ensure!(count(db, "SELECT count(*) FROM events WHERE run=?")? == events);
            println!(
                "cancel before dispatch approved={approved} interrupted={interrupt_settlement} passed"
            );
        }
    }
    Ok(())
}
