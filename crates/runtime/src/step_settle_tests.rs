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

struct UnusedTransport;

impl StepTransport for UnusedTransport {
    async fn send(&mut self, _request: &RawValue, _idempotency_key: &str) -> Result<crate::step_receipt::StepReceipt> {
        anyhow::bail!("unused_test_transport")
    }
}

#[tokio::test]
async fn drive_resumed_steps_fails_closed_at_iteration_cap() -> Result<()> {
    let (dir, db) = journal("iteration-cap")?;
    {
        let mut connection = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
        let tx = connection.transaction()?;
        tx.execute("INSERT OR IGNORE INTO run_state(run,phase) VALUES(?1,'active')", [RUN])?;
        tx.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,1,'run.started',0,'{}')",
            [RUN],
        )?;
        tx.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,2,'turn.reserved',1,'{\"workspace_write\":false}')",
            [RUN],
        )?;
        tx.execute(
            "INSERT INTO turns(run,id,role,cause,result) VALUES(?1,?2,'core',1,NULL)",
            params![RUN, TURN],
        )?;
        crate::effect_delivery::propose(
            &tx,
            RUN,
            crate::journal::ProposalInput {
                cause: 2,
                origin: crate::effect_delivery::ProposalOrigin::Turn { id: TURN, actor: "core" },
                action: crate::files::Action::Create,
                before: None,
                effect: "eff-cap".to_owned(),
                name: "notes/cap.txt".to_owned(),
                content: "hello".to_owned(),
            },
        )?;
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
             VALUES(?1,?2,0,'dig','idem-0','answered',2,3)",
            params![RUN, TURN],
        )?;
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id,output)
             VALUES(?1,?2,0,0,'c1','create_file','{}',?3,'eff-cap',NULL)",
            params![RUN, TURN, CallState::AwaitingApproval.as_str()],
        )?;
        // Remove the jobs row so `job_is_running` remains true while `park_step_turn`
        // updates 0 rows and returns `StepPark::DriveAgain` on every iteration.
        tx.execute("DELETE FROM jobs WHERE run=?1 AND id=?2", params![RUN, TURN])?;
        tx.commit()?;
    }
    let attempts = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let attempts_for_transport = std::sync::Arc::clone(&attempts);
    let resume = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(crate::tool_registry::ToolSurface::Workspace),
        transport: Box::new(move |_: &OwnedStepTurn, _| {
            attempts_for_transport.fetch_add(1, Ordering::SeqCst);
            Ok(UnusedTransport)
        }),
        surface: Box::new(super::DrainSurface::default()),
    };
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let owned = OwnedStepTurn::new(&crate::step_loop::StepTurn {
        run: RUN,
        turn: TURN,
        actor: "core",
        role: crate::step_loop::StepRole::Core,
        provider: crate::roles::DispatchProvider::Inkling,
        model: crate::step_receipt::STEP_MODEL,
        effort: None,
        instructions: "be brief",
        user_input: &user,
        cause: 2,
        byte_limit: 64 * 1024,
    });
    let error = drive_resumed_steps(&db, &resume, &owned, RUN, TURN, 2, &|| false, None)
        .await
        .err()
        .ok_or_else(|| anyhow::anyhow!("drive_resumed_steps must fail closed at DRIVE_RESUMED_STEPS_MAX"))?;
    assert!(
        format!("{error:#}").contains("step_resume_iteration_limit_exceeded"),
        "{error:#}"
    );
    assert_eq!(attempts.load(Ordering::SeqCst), DRIVE_RESUMED_STEPS_MAX);
    std::fs::remove_dir_all(dir)?;
    Ok(())
}
