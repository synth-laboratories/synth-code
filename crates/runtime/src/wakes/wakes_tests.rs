mod identity_tests {
    use super::super::TurnIdentity;

    #[test]
    fn advice_identity_keeps_reserved_turn_id_and_advice_wake_cause() {
        assert_eq!(TurnIdentity::Woken.input(41), ("woken-41".to_owned(), 41));
        assert_eq!(
            TurnIdentity::Advice { grade: 7, wake: 9 }.input(41),
            ("wake-7".to_owned(), 9),
            "an advice-keyed wake must not take the wake.fired seq or a woken- id"
        );
    }
}

mod register_after_tests {
    use super::super::{Condition, SCHEMA, SignalSource, first_match, pending::{self, Row}, register, register_after};
    use anyhow::{Result, ensure};
    use rusqlite::Connection;

    const GRADE: Condition = Condition::Signal {
        source: SignalSource::GradeRecorded,
    };

    fn pending(tx: &rusqlite::Transaction<'_>) -> Result<Vec<Row>> {
        pending::keys(tx)?.iter().filter_map(|key| pending::load(tx, key).transpose()).collect()
    }

    /// A minimal journal: run start at seq 1, the triggering paired grade at seq 2.
    fn journal_with_grade() -> Result<(Connection, i64)> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(id TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             INSERT INTO runs VALUES('r');
             INSERT INTO events VALUES('r',1,'run.started','{}'),
                                      ('r',2,'experiment.paired_grade.recorded','{}');",
        )?;
        db.execute_batch(SCHEMA)?;
        Ok((db, 2))
    }

    fn stored_match(db: &mut Connection) -> Result<Option<i64>> {
        Ok(stored_kind_match(db)?.map(|(seq, _)| seq))
    }

    fn stored_kind_match(db: &mut Connection) -> Result<Option<(i64, String)>> {
        let tx = db.transaction()?;
        let wakes = pending(&tx)?;
        let [wake] = wakes.as_slice() else {
            anyhow::bail!("expected one live grade wake");
        };
        first_match(&tx, wake, &SignalSource::GradeRecorded, 0)
    }

    /// Guard: `register_after(trigger - 1)` matches the already-committed trigger,
    /// while plain `register` (start = latest seq) does not.
    #[test]
    fn register_after_matches_the_committed_trigger() -> Result<()> {
        let (mut db, trigger) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, trigger - 1)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)? == Some(trigger), "trigger grade must match");

        let (mut db, _) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register(&tx, "r", "side", "k", &GRADE)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "plain register starts after latest seq");
        Ok(())
    }

    #[test]
    fn manager_job_wakes_follow_the_exact_native_evaluation_outcome() -> Result<()> {
        for (source, seq, kind) in [
            (SignalSource::JobFailed, 5, "workspace.evaluation.failed"),
            (SignalSource::JobFinished, 4, "workspace.evaluation.recorded"),
        ] {
            let (mut db, _) = journal_with_grade()?;
            let tx = db.transaction()?;
            let condition = Condition::Signal { source: source.clone() };
            register(&tx, "r", "manager", "k", &condition)?;
            let wakes = pending(&tx)?;
            let [wake] = wakes.as_slice() else { anyhow::bail!("expected one Manager wake") };
            for (index, producer, event) in [
                (3, "another-stream", "workspace.evaluation.failed"),
                (4, "native-workspace", "workspace.evaluation.recorded"),
                (5, "native-workspace", "workspace.evaluation.failed"),
            ] {
                let payload = serde_json::json!({"source": producer, "kind": event});
                tx.execute("INSERT INTO events VALUES('r',?,'source.fact',?)", (index, payload.to_string()))?;
            }
            assert_eq!(first_match(&tx, wake, &source, 0)?, Some((seq, kind.to_owned())));
        }
        Ok(())
    }

    /// Guard (owner decision H): `grade.recorded` matches a hillclimb grade too, and
    /// the match names the kind that matched.
    #[test]
    fn grade_recorded_matches_a_hillclimb_grade() -> Result<()> {
        let (mut db, _) = journal_with_grade()?;
        db.execute("INSERT INTO events VALUES('r',3,'hillclimb.grade.recorded','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 2)?;
            tx.commit()?;
        }
        ensure!(
            stored_kind_match(&mut db)? == Some((3, "hillclimb.grade.recorded".to_owned())),
            "a hillclimb grade must match grade.recorded"
        );
        db.execute("INSERT INTO events VALUES('r',4,'job.finished','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 3)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "the kind set is closed");
        Ok(())
    }

    #[test]
    fn mcp_event_signal_matches_server_and_optional_kind() -> Result<()> {
        let (mut db, _) = journal_with_grade()?;
        db.execute(
            "INSERT INTO events VALUES('r',3,'mcp.event','{\"server\":\"linear\",\"event_id\":\"e1\",\"kind\":\"resources.updated\",\"method\":\"notifications/resources/updated\",\"observed_at\":1}')",
            [],
        )?;
        let any_linear = SignalSource::McpEvent { server: "linear".into(), kind: None, event_name: None };
        let updated_linear = SignalSource::McpEvent {
            server: "linear".into(),
            kind: Some(crate::mcp_bridge::events::McpEventKind::ResourcesUpdated),
            event_name: None,
        };
        let tools_linear = SignalSource::McpEvent {
            server: "linear".into(),
            kind: Some(crate::mcp_bridge::events::McpEventKind::ToolsListChanged),
            event_name: None,
        };
        let other_server = SignalSource::McpEvent { server: "github".into(), kind: None, event_name: None };

        let cond = Condition::Signal { source: updated_linear.clone() };
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "mcp-k", &cond, 2)?;
            tx.commit()?;
        }
        let tx = db.transaction()?;
        let wakes = pending(&tx)?;
        let [wake] = wakes.as_slice() else { anyhow::bail!("expected one live mcp wake"); };
        ensure!(first_match(&tx, wake, &any_linear, 0)? == Some((3, "mcp.event".to_owned())));
        ensure!(first_match(&tx, wake, &updated_linear, 0)? == Some((3, "mcp.event".to_owned())));
        ensure!(first_match(&tx, wake, &tools_linear, 0)?.is_none());
        ensure!(first_match(&tx, wake, &other_server, 0)?.is_none());
        drop(tx);

        // SEP-3415 event-name wake matching (`mcp:<server>/event:<name>` and shorthand `mcp:<server>/<name>`),
        // strictly distinct from generic event kinds.
        db.execute(
            "INSERT INTO events VALUES('r',4,'mcp.event','{\"server\":\"playground\",\"event_id\":\"ev1\",\"kind\":\"events.event\",\"method\":\"notifications/events/event\",\"event_name\":\"job.status_changed\",\"subscription_id\":\"sub1\",\"observed_at\":2}')",
            [],
        )?;
        db.execute(
            "INSERT INTO events VALUES('r',5,'mcp.event','{\"server\":\"playground\",\"event_id\":\"prog1\",\"kind\":\"progress\",\"method\":\"notifications/progress\",\"observed_at\":3}')",
            [],
        )?;
        let job_wake = crate::profile_agents::WakeSignal("mcp:playground/job.status_changed".into())
            .parse("side")
            .map_err(anyhow::Error::new)?;
        let explicit_job_wake = crate::profile_agents::WakeSignal("mcp:playground/event:job.status_changed".into())
            .parse("side")
            .map_err(anyhow::Error::new)?;
        ensure!(job_wake == explicit_job_wake);
        let generic_progress_wake = crate::profile_agents::WakeSignal("mcp:playground/progress".into())
            .parse("side")
            .map_err(anyhow::Error::new)?;
        let named_progress_wake = crate::profile_agents::WakeSignal("mcp:playground/event:progress".into())
            .parse("side")
            .map_err(anyhow::Error::new)?;
        let pulse_wake = crate::profile_agents::WakeSignal("mcp:playground/system.pulse".into())
            .parse("side")
            .map_err(anyhow::Error::new)?;
        let tx = db.transaction()?;
        ensure!(first_match(&tx, wake, &job_wake, 0)? == Some((4, "mcp.event".to_owned())));
        ensure!(first_match(&tx, wake, &generic_progress_wake, 0)? == Some((5, "mcp.event".to_owned())));
        // Generic `progress` notification must NOT match a named `event:progress` subscription!
        ensure!(first_match(&tx, wake, &named_progress_wake, 0)?.is_none());
        ensure!(first_match(&tx, wake, &pulse_wake, 0)?.is_none());
        Ok(())
    }
}
