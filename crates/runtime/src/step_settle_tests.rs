use super::*;

const RUN: &str = "settle-run";
const TURN: &str = "turn-1";

fn journal(label: &str) -> Result<(std::path::PathBuf, std::sync::Mutex<Connection>)> {
    let dir = std::env::temp_dir().join(format!(
        "step-settle-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    db.execute(
        "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?,?,1,'r','inkling-2-mini',?)",
        params![RUN, TURN, JobPhase::AwaitingApproval.as_str()],
    )?;
    Ok((dir, std::sync::Mutex::new(db)))
}

fn phase(db: &std::sync::Mutex<Connection>) -> Result<String> {
    let db = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    Ok(db.query_row("SELECT phase FROM jobs WHERE run=? AND id=?", params![RUN, TURN], |row| row.get(0))?)
}

type UnsentTransport = crate::step_transport::AdapterStepTransport<crate::step_surface::ChannelSink>;

/// The production rebuild with a transport factory that refuses to send.
fn unsent_resume() -> StepResume<UnsentTransport> {
    StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(crate::tool_registry::ToolSurface::Workspace),
        transport: Box::new(|_: &OwnedStepTurn, _| anyhow::bail!("test_transport_unused")),
        surface: Box::new(super::DrainSurface::default()),
    }
}

#[test]
fn step_recover_leaves_awaiting_approval_parked() -> Result<()> {
    let (dir, db) = journal("recover")?;
    {
        let mut connection = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
        crate::turn_settlement::recover(&mut connection)?;
    }
    assert_eq!(phase(&db)?, "awaiting_approval");
    std::fs::remove_dir_all(dir)?;
    Ok(())
}

#[test]
fn approval_resume_reports_a_temper_step_limit() {
    let error = crate::turn_steps::StepFault {
        code: crate::turn_steps::StepFaultCode::BudgetExhausted,
        run: RUN.into(),
        turn: TURN.into(),
        step: 32,
        cause: "the last step still asked for tools".into(),
    };
    let fault = resume_fault(RUN, TURN, error.into());
    assert_eq!(fault.detail.code, FaultCode::StepBudgetExhausted);
    assert_eq!(fault.service, "temper");
    assert!(matches!(fault.detail.stage, Stage::Journal));
    assert_eq!(fault.label, "Turn step limit reached");
}

#[tokio::test]
async fn step_resume_with_missing_turn_row_stays_parked() -> Result<()> {
    let (dir, db) = journal("rebuild")?;
    let resume = unsent_resume();
    let error = resume_step_turn(&db, &resume, RUN, TURN, &|| false)
        .await
        .err()
        .ok_or_else(|| anyhow::anyhow!("rebuild must refuse"))?;
    assert!(format!("{error:#}").starts_with("step_turn_rebuild_missing_turn"), "{error:#}");
    assert_eq!(phase(&db)?, "awaiting_approval");
    std::fs::remove_dir_all(dir)?;
    Ok(())
}

#[tokio::test]
async fn step_resume_of_unparked_turn_is_a_noop() -> Result<()> {
    let (dir, db) = journal("noop")?;
    {
        let connection = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
        connection.execute("UPDATE jobs SET phase='complete'", [])?;
    }
    let resume = unsent_resume();
    assert!(matches!(resume_step_turn(&db, &resume, RUN, TURN, &|| false).await?, StepResumed::NotParked));
    std::fs::remove_dir_all(dir)?;
    Ok(())
}
