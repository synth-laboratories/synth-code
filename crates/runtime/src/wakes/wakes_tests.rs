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

mod fire_now_tests {
    use super::super::{Condition, WAKE_FIRED, WakeState, fire_now, register};
    use anyhow::{Result, ensure};
    use rusqlite::params;
    use serde_json::json;

    #[test]
    fn fire_now_triggers_scheduled_core_wake_without_owner_message() -> Result<()> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-wake-fire-now-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "wake-now-run";
        {
            let tx = db.transaction()?;
            tx.execute("INSERT INTO runs VALUES(?)", [run])?;
            crate::journal::append_explicit(
                &tx,
                run,
                "run.started",
                0,
                json!({}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Owner,
                    cause: crate::run_facts::CauseRef::System("test"),
                    subject: crate::run_facts::SubjectId::Run(run),
                    turn: None,
                    kind_version: 1,
                },
            )?;
            register(&tx, run, "core", "later", &Condition::Deadline { at_ms: 9_000_000 })?;
            register(&tx, run, "core", "sooner", &Condition::Deadline { at_ms: 5_000_000 })?;
            tx.commit()?;
        }
        // Key=None picks the earliest due Core wake ("sooner").
        let receipt = {
            let tx = db.transaction()?;
            let receipt = fire_now(&tx, run, "core", None, 1_000_000)?;
            tx.commit()?;
            receipt
        };
        ensure!(receipt.role == "core");
        ensure!(receipt.key == "sooner");
        ensure!(receipt.trigger == "wake:sooner");
        let wake_seq = receipt.wake_seq;
        ensure!(receipt.input_id.as_deref() == Some(format!("woken-{wake_seq}").as_str()));

        let state: String = db.query_row(
            "SELECT state FROM wakes WHERE run=?1 AND role='core' AND key='sooner'",
            [run],
            |r| r.get(0),
        )?;
        ensure!(state == WakeState::Fired.as_str(), "expected fired, got {state}");

        // It fired already, another run has none, and a wake that waits for an event stays.
        {
            let tx = db.transaction()?;
            let event = Condition::Signal { source: crate::wakes::SignalSource::JobFinished };
            register(&tx, run, "core", "event", &event)?;
            for (run, key) in [(run, "sooner"), ("another-run", "later"), (run, "event")] {
                let refused = fire_now(&tx, run, "core", Some(key), 1_000_001);
                ensure!(refused.is_err_and(|error| error.to_string().starts_with("wake_not_pending")), "{run} {key}");
            }
            tx.commit()?;
        }

        // Explicit key fires "later" directly.
        let explicit = {
            let tx = db.transaction()?;
            let r = fire_now(&tx, run, "core", Some("later"), 1_000_002)?;
            tx.commit()?;
            r
        };
        ensure!(explicit.key == "later" && explicit.trigger == "wake:later");

        // Verify two `wake.fired` facts and ZERO owner `input.received` events were added.
        let wake_facts: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
            params![run, WAKE_FIRED],
            |r| r.get(0),
        )?;
        let owner_inputs: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind='input.received'",
            [run],
            |r| r.get(0),
        )?;
        // Each fact says who started the wake: the owner did, and a time that comes says so too.
        let by = |db: &rusqlite::Connection| -> Result<Vec<String>> {
            Ok(db.prepare("SELECT json_extract(payload,'$.trigger.deadline.by') FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?
                .query_map(params![run, WAKE_FIRED], |row| row.get(0))?
                .collect::<rusqlite::Result<_>>()?)
        };
        ensure!(by(&db)? == ["owner", "owner"], "{:?}", by(&db)?);
        {
            let tx = db.transaction()?;
            register(&tx, run, "core", "by-itself", &Condition::Deadline { at_ms: 1_000_003 })?;
            ensure!(super::super::tick(&tx, 1_000_003)?.fired.len() == 1, "the time came");
            tx.commit()?;
        }
        ensure!(by(&db)? == ["owner", "owner", "time"], "{:?}", by(&db)?);
        ensure!(wake_facts == 2 && owner_inputs == 0, "wake_facts={wake_facts} owner_inputs={owner_inputs}");

        // Protocol deserialization & admission wake check.
        let req: crate::protocol::Request = serde_json::from_value(json!({
            "version": crate::protocol::WIRE_VERSION,
            "run": run,
            "command": {"op": "wake.fire_now", "role": "core", "key": "sooner"}
        }))?;
        ensure!(matches!(
            crate::run_supervisor::CommitWake::for_request(&req),
            Some(crate::run_supervisor::CommitWake::Admission)
        ));

        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[test]
    fn lazy_description_writer_upgrades_a_legacy_journal_once() -> Result<()> {
        let mut db = rusqlite::Connection::open_in_memory()?;
        db.execute_batch("CREATE TABLE runs(run TEXT PRIMARY KEY); INSERT INTO runs VALUES('r');")?;
        let tx = db.transaction()?;
        super::super::save_description(&tx, "r", "wake", "key", Some("first"))?;
        let version: i64 = tx.query_row("PRAGMA schema_version", [], |row| row.get(0))?;
        super::super::save_description(&tx, "r", "wake", "key", Some("second"))?;
        let current: i64 = tx.query_row("PRAGMA schema_version", [], |row| row.get(0))?;
        ensure!(current == version, "a normal write changed the schema");
        let saved: String = tx.query_row("SELECT description FROM temper_descriptions", [], |row| row.get(0))?;
        ensure!(saved == "second", "the writer failed to update the description");
        Ok(())
    }

    /// Reopening a pre-migration journal without `temper_descriptions` creates the table once
    /// during `journal::open`, and subsequent `save_description` writes clamp, upsert,
    /// and clear descriptions without bumping SQLite's `schema_version`.
    #[test]
    fn reopened_journal_initializes_description_schema_and_saves_without_schema_bump() -> Result<()> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-wakes-description-{}-{nonce}", std::process::id()));
        std::fs::create_dir(&dir)?;

        let run = "reopen-desc-run";
        {
            let db = crate::journal::open(&dir)?;
            db.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
            // Simulate a journal created before `temper_descriptions` existed.
            db.execute("DROP TABLE temper_descriptions", [])?;
            let exists: i64 = db.query_row(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='temper_descriptions'",
                [],
                |r| r.get(0),
            )?;
            ensure!(exists == 0, "table should be absent before reopen");
        }

        // Reopen must create `temper_descriptions` before any `save_description` call.
        {
            let mut db = crate::journal::open(&dir)?;
            let exists: i64 = db.query_row(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='temper_descriptions'",
                [],
                |r| r.get(0),
            )?;
            ensure!(exists == 1, "journal::open must create temper_descriptions on reopen");

            let schema_before: i64 = db.query_row("PRAGMA schema_version", [], |r| r.get(0))?;
            {
                let tx = db.transaction()?;
                let saved = super::super::save_description(
                    &tx,
                    run,
                    "wake",
                    "core:check",
                    Some("  one two three four five six seven eight nine  "),
                )?;
                ensure!(
                    saved.as_deref() == Some("one two three four five six seven"),
                    "unexpected clamped description: {saved:?}"
                );
                // Upsert replaces the existing description for the same key.
                let updated = super::super::save_description(
                    &tx,
                    run,
                    "wake",
                    "core:check",
                    Some("updated concise note"),
                )?;
                ensure!(updated.as_deref() == Some("updated concise note"));
                // Foreign key against `runs` stays enforced on reopened journals.
                ensure!(
                    super::super::save_description(&tx, "missing-run", "wake", "core:x", Some("x")).is_err(),
                    "unknown run must fail foreign key check"
                );
                tx.commit()?;
            }
            let schema_after_save: i64 = db.query_row("PRAGMA schema_version", [], |r| r.get(0))?;
            ensure!(
                schema_before == schema_after_save,
                "save_description must not alter schema_version on an initialized journal ({schema_before} -> {schema_after_save})"
            );
        }

        // Second reopen preserves the saved row and allows clearing without schema change.
        {
            let mut db = crate::journal::open(&dir)?;
            let schema_before: i64 = db.query_row("PRAGMA schema_version", [], |r| r.get(0))?;
            let stored: String = db.query_row(
                "SELECT description FROM temper_descriptions WHERE run=?1 AND kind='wake' AND item_key='core:check'",
                [run],
                |r| r.get(0),
            )?;
            ensure!(stored == "updated concise note", "unexpected stored value: {stored}");
            {
                let tx = db.transaction()?;
                let cleared = super::super::save_description(&tx, run, "wake", "core:check", Some("   "))?;
                ensure!(cleared.is_none());
                tx.commit()?;
            }
            let remaining: i64 = db.query_row(
                "SELECT count(*) FROM temper_descriptions WHERE run=?1",
                [run],
                |r| r.get(0),
            )?;
            let schema_after_clear: i64 = db.query_row("PRAGMA schema_version", [], |r| r.get(0))?;
            ensure!(remaining == 0, "expected cleared row");
            ensure!(schema_before == schema_after_clear);
        }

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[test]
    fn autonomous_emitters_respect_max_reaction_depth_while_owner_fire_now_bypasses_it() -> Result<()> {
        use engine_core::lifecycle::MAX_REACTION_DEPTH;
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-wakes-depth-emitters-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "depth-emitters-run";
        {
            let tx = db.transaction()?;
            tx.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
            let start_seq = crate::journal::append_explicit(
                &tx,
                run,
                "run.started",
                0,
                json!({}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Owner,
                    cause: crate::run_facts::CauseRef::System("test"),
                    subject: crate::run_facts::SubjectId::Run(run),
                    turn: None,
                    kind_version: 1,
                },
            )?;
            // Fill autonomous reaction depth to MAX_REACTION_DEPTH via autonomous automation wakes.
            for index in 0..i64::from(MAX_REACTION_DEPTH) {
                let emitted = super::super::fire_automation(
                    &tx,
                    run,
                    "core",
                    &format!("auto-{index}"),
                    start_seq,
                    1_000 + index,
                    json!({"step": index}),
                )?;
                ensure!(emitted.is_some(), "wake {index} below MAX_REACTION_DEPTH must emit");
            }
            let fired_at_cap: i64 = tx.query_row(
                "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
                params![run, WAKE_FIRED],
                |r| r.get(0),
            )?;
            ensure!(fired_at_cap == i64::from(MAX_REACTION_DEPTH));

            // Subsequent autonomous emitters must all be blocked and journal `wake.skipped`.
            let blocked_auto = super::super::fire_automation(
                &tx,
                run,
                "core",
                "auto-blocked",
                start_seq,
                2_000,
                json!({"step": "blocked"}),
            )?;
            ensure!(blocked_auto.is_none(), "fire_automation must be blocked at MAX_REACTION_DEPTH");

            let blocked_swarm = super::super::fire_swarm(
                &tx,
                run,
                "swarm-blocked",
                start_seq,
                2_001,
                json!({"state": "completed"}),
            )?;
            ensure!(blocked_swarm.is_none(), "fire_swarm must be blocked at MAX_REACTION_DEPTH");

            super::super::core_job_failure::tell(
                &tx,
                run,
                &super::super::core_job_failure::FAILED_JOB,
                "job.failed",
                start_seq,
                r#"{"notice":"failed"}"#,
            )?;

            let fired_after_blocked: i64 = tx.query_row(
                "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
                params![run, WAKE_FIRED],
                |r| r.get(0),
            )?;
            ensure!(
                fired_after_blocked == fired_at_cap,
                "no autonomous emitter may append wake.fired past MAX_REACTION_DEPTH"
            );

            let skipped_count: i64 = tx.query_row(
                "SELECT count(*) FROM events WHERE run=?1 AND kind='wake.skipped' AND json_extract(payload,'$.reason')='reaction_depth_exceeded'",
                [run],
                |r| r.get(0),
            )?;
            ensure!(skipped_count == 3, "expected 3 reaction_depth_exceeded skips, got {skipped_count}");

            // Explicit owner `wake.fire_now` (`WokenBy::Owner`) must still bypass the cap.
            register(&tx, run, "core", "owner-nudge", &Condition::Deadline { at_ms: 9_000_000 })?;
            let owner_receipt = fire_now(&tx, run, "core", Some("owner-nudge"), 2_002)?;
            ensure!(owner_receipt.key == "owner-nudge");
            tx.commit()?;
        }
        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
