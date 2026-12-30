use super::*;
use crate::turn_steps::StepKey;
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;

pub(super) const RUN: &str = "bound-test";
pub(super) struct Journal {
    pub(super) path: PathBuf,
    _cwd: Option<std::sync::MutexGuard<'static, ()>>,
}
impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

pub(super) fn fixture(cap: u64) -> Result<(Journal, Connection, Binding)> {
    fixture_with_questions(cap, false)
}

fn fixture_with_questions(cap: u64, questions: bool) -> Result<(Journal, Connection, Binding)> {
    // Pairing and later receipt checks must see the same project directory.
    let cwd = crate::step_loop::tests::CWD
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let dir = std::env::temp_dir().join(format!(
        "advisor-test-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    std::fs::create_dir(&dir)?;
    let journal = Journal {
        path: dir.canonicalize()?,
        _cwd: Some(cwd),
    };
    let mut db = crate::journal::open(&journal.path)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    let mut profile = json!({
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on",
        "agents":[{"name":"advisor","role":"side","enabled":true,
           "prompt":{"document":{"id":"agent.playbook/advisor"}},
           "tools":["notify_user","advisor_read","advisor_list","advisor_count"],
           "wake":{"cadence":"none","signals":[],"skip_when_unchanged":false},
           "context":{"items":[]},"grants":{"queue_to":[],"revise_others":false,
             "workspace_write":false,"manage_monitors":false},"self_tune":false}]
    });
    if questions {
        profile["agents"][0]["tools"]
            .as_array_mut()
            .context("tools")?
            .push(json!(QUESTION_TOOL));
    }
    crate::profiles::configure(&mut db, RUN, serde_json::from_value(profile)?, None)?;
    let revision = crate::profiles::load_active(&db, RUN)?.0;
    let root = journal.path.join("scope");
    std::fs::create_dir(&root)?;
    std::fs::write(root.join("brief"), "dated brief")?;
    let metadata = root.metadata()?;
    let b = serde_json::from_value(json!({
        "host":"codex","host_session":"session-a","thread":"thread-a","caller_run":"origin","attempt":"one","case_id":"request",
        "case_revision":"first","spec_id":"brief","spec_date":"2026-12-15","spec_revision":"v1",
        "spec_sha256":digest(b"dated brief"),"profile_revision":revision,
        "provider":"inkling-2-mini","model":crate::step_receipt::STEP_MODEL,
        "roots":[{"path":root,"device":metadata.dev(),"inode":metadata.ino()}],
        "questions":questions,"cap_micros":cap,"max_messages":4,"max_message_bytes":1024,"checkpoints":["kickoff","draft_ready"]
    }))?;
    Ok((journal, db, b))
}

pub(super) fn paired(tx: &Transaction<'_>, b: &Binding) -> Result<Value> {
    use std::os::unix::fs::PermissionsExt;
    let receipt = bind(tx, RUN, b)?;
    let cwd = std::fs::canonicalize(".")?;
    let project = digest(cwd.as_os_str().as_encoded_bytes());
    let meta = cwd.metadata()?;
    let boundary = guidance::fingerprint(&json!([project, meta.dev(), meta.ino()]))?;
    let dir = crate::research_actions::state_directory(tx)?
        .join("companion")
        .join(&project);
    std::fs::create_dir_all(&dir)?;
    let key = guidance::fingerprint(&json!(RUN))?;
    let record = dir.join(format!("pair-{key}.json"));
    std::fs::write(dir.join(format!("pair-{key}.lock")), b"")?;
    let data = json!({"schema":1,"run":RUN,"project":project,"boundary":boundary,
         "generation":receipt["generation"],"thread":b.thread,"host_session":b.host_session,
         "revoked":false});
    std::fs::write(&record, serde_json::to_vec(&data)?)?;
    std::fs::set_permissions(record, std::fs::Permissions::from_mode(0o600))?;
    Ok(receipt)
}

fn checkpoint(position: i64) -> Result<delivery::Milestone> {
    let files = format!(
        r#"[{{"root":0,"path":"brief","sha256":"{}"}}]"#,
        digest(b"dated brief")
    );
    serde_json::from_value(json!({
        "thread":"thread-a","origin":"codex","event_id":format!("id-{position}"),"position":position,
        "turn":"host-turn","revision":format!("v{position}"),"kind":"draft_ready",
        "tree_sha256":digest(files.as_bytes()),"files":serde_json::from_str::<Value>(&files)?,
        "file_count":1,"emitted_at":"2026-12-15T11:00:00Z","brief":"Review"
    })).map_err(Into::into)
}

#[test]
fn transaction_reopen_and_tombstone() -> Result<()> {
    let (journal, mut db, b) = fixture(10)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    assert_eq!(bind(&tx, RUN, &b)?, receipt);
    let mut changed = b.clone();
    changed.attempt = "other".into();
    assert!(bind(&tx, RUN, &changed).is_err());
    let generation = receipt["generation"].as_str().context("generation")?;
    let first = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let replay = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    assert_eq!(first["state"], "accepted");
    let current = status(&tx, RUN)?;
    assert_eq!(current["checkpoint_seq"], first["seq"]);
    assert_eq!(current["checkpoint_outcome"], "queued");
    assert_eq!(replay["state"], "duplicate");
    assert_eq!(replay["event_id"], "id-1");
    assert_eq!(replay["seq"], first["seq"]);
    assert_eq!(replay["replayed"], true);
    let turn = first["turn"].as_str().context("turn")?;
    assert!(owns_turn(&tx, RUN, turn)?);
    assert!(!owns_turn(&tx, RUN, "angel-forged")?);
    assert!(crate::turn_context::docs::record(&tx, RUN, turn)?.is_none());
    assert!(crate::turn_context::docs::recorded(&tx, RUN, turn)?.is_empty());
    assert_eq!(
        crate::turn_context::docs::instructions(&tx, RUN, turn, crate::step_loop::StepRole::Side)?,
        REVIEW_INSTRUCTIONS
    );
    let key = StepKey {
        run: RUN,
        turn,
        step: 0,
    };
    assert_eq!(
        reserve(&tx, &key, "advisor", &b.model, &b.provider)?,
        Some(10)
    );
    assert!(reserve(&tx, &key, "advisor", &b.model, &b.provider).is_err());
    let step = crate::tool_registry::StepContext {
        run: RUN,
        turn,
        step: 0,
        actor: "advisor",
        cause: 1,
        identity: "sample",
    };
    let read = || dispatch_read(&tx, &step, "advisor_read", r#"{"root":0,"path":"brief"}"#);
    let output = read()?
        .context("scoped")?
        .settled_output()
        .context("completed")?;
    assert!(output.contains("dated brief"));
    std::fs::write(journal.path.join("scope/brief"), "changed")?;
    assert!(
        read()?
            .context("scoped")?
            .settled_output()
            .context("refusal")?
            .contains("content_changed")
    );
    assert!(!notice_permitted(&tx, RUN, "advisor", &"é".repeat(513))?);
    assert!(notice_permitted(&tx, RUN, "advisor", &"é".repeat(512))?);
    let message = fact(&tx, RUN, "agent.notice", json!({"text":"one"}))?;
    notice(&tx, RUN, turn, "advisor", message, "one")?;
    tx.commit()?;
    drop(db);
    let mut db = crate::journal::open(&journal.path)?;
    let tx = db.transaction()?;
    let page = delivery::messages(&tx, RUN, generation, 0)?;
    assert_eq!(page["messages"][0]["text"], "one");
    assert_eq!(page["host_turn"], "host-turn");
    assert_eq!(page["messages"][0]["evidence"][0]["path"], "brief");
    assert_eq!(page["messages"][0]["file_count"], 1);
    assert_eq!(page, delivery::messages(&tx, RUN, generation, 0)?);
    assert!(delivery::ack(&tx, RUN, generation, message, Some("applied")).is_err());
    let ack = delivery::ack(&tx, RUN, generation, message, None)?;
    assert_eq!(ack["ack_id"], ack["seq"]);
    assert_eq!(ack, delivery::ack(&tx, RUN, generation, message, None)?);
    let claim = delivery::ack(&tx, RUN, generation, message, Some("deferred"))?;
    assert_eq!(claim["ack_id"], ack["seq"]);
    assert_ne!(claim["seq"], ack["seq"]);
    assert!(delivery::ack(&tx, RUN, generation, message, Some("applied")).is_err());
    assert_eq!(
        delivery::messages(&tx, RUN, generation, 0)?["messages"],
        json!([])
    );
    let revoked = revoke(&tx, RUN, generation)?;
    assert_eq!(revoked, revoke(&tx, RUN, generation)?);
    assert!(delivery::messages(&tx, RUN, generation, 0).is_err());
    assert!(delivery::ingest(&tx, RUN, generation, &checkpoint(2)?).is_err());
    assert_eq!(budget::usage(&tx, RUN, 0)?["summary"]["held_micros"], 10);
    tx.commit()?;
    drop(db);
    let mut db = crate::journal::open(&journal.path)?;
    let tx = db.transaction()?;
    assert!(bind(&tx, RUN, &b).is_err());
    assert_eq!(status(&tx, RUN)?["status"], "revoked");
    Ok(())
}

/// The host reads a refused event's reason from the code, so every reason has its own.
#[test]
fn a_refused_event_names_its_reason() -> Result<()> {
    use crate::domain_refusal::DomainRefusalCode as Code;
    use crate::fault::{Refusal, RefusalCode};
    fn code(refused: Result<Value>) -> Option<RefusalCode> {
        refused.err()?.downcast_ref::<Refusal>().map(|refusal| refusal.code)
    }
    let (_journal, mut db, b) = fixture(10)?;
    let tx = db.transaction()?;
    let unbound = delivery::ingest(&tx, RUN, "none", &checkpoint(1)?);
    assert_eq!(code(unbound), Some(RefusalCode::Domain(Code::AdvisorUnbound)));
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    delivery::ingest(&tx, RUN, generation, &checkpoint(2)?)?;
    let changed = |field: &str, value: Value| -> Result<delivery::Milestone> {
        let mut event = serde_json::to_value(checkpoint(2)?)?;
        event[field] = value;
        Ok(serde_json::from_value(event)?)
    };
    for (event, expected) in [
        (changed("thread", json!("other"))?, Code::AdvisorForeignEvent),
        (changed("origin", json!("other"))?, Code::AdvisorForeignEvent),
        (changed("brief", json!(" "))?, Code::AdvisorIncompleteEvent),
        (changed("tree_sha256", json!(digest(b"other")))?, Code::AdvisorEvidenceInvalid),
        (changed("brief", json!("another brief"))?, Code::AdvisorEventConflict),
        (checkpoint(1)?, Code::AdvisorStaleEvent),
    ] {
        let refused = delivery::ingest(&tx, RUN, generation, &event);
        assert_eq!(code(refused), Some(RefusalCode::Domain(expected)));
    }
    pause(&tx, RUN, generation, true)?;
    let paused = delivery::ingest(&tx, RUN, generation, &checkpoint(3)?);
    assert_eq!(code(paused), Some(RefusalCode::Domain(Code::AdvisorPaused)));
    let other = delivery::ingest(&tx, RUN, "other", &checkpoint(3)?);
    assert_eq!(code(other), Some(RefusalCode::Domain(Code::AdvisorBindingConflict)));
    revoke(&tx, RUN, generation)?;
    let revoked = delivery::ingest(&tx, RUN, generation, &checkpoint(3)?);
    assert_eq!(code(revoked), Some(RefusalCode::Domain(Code::AdvisorRevoked)));
    let accepted: i64 = tx.query_row("SELECT count(*) FROM angel_events WHERE run=?", [RUN], |row| row.get(0))?;
    assert_eq!(accepted, 1, "a refused event was kept");
    Ok(())
}

#[test]
fn no_wake_at_zero_and_one_view_writer() -> Result<()> {
    let (_journal, mut db, b) = fixture(0)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let refused = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    assert_eq!(refused["outcome"], "exhausted");
    let current = status(&tx, RUN)?;
    assert_eq!(current["checkpoint_seq"], refused["seq"]);
    assert_eq!(current["checkpoint_outcome"], "exhausted");
    let count: i64 = tx.query_row("SELECT COUNT(*) FROM input_queue WHERE run=?", [RUN], |r| {
        r.get(0)
    })?;
    assert_eq!(count, 0);
    update_view(&tx, RUN, 0, Some(1), Some(generation), r#"{"state":1}"#)?;
    assert_eq!(
        update_view(&tx, RUN, 0, Some(1), Some(generation), "{}")?["conflict"],
        true
    );
    assert!(update_view(&tx, RUN, 0, None, None, "{}").is_err());
    Ok(())
}
#[test]
fn enabling_does_not_reanimate_a_suspended_turn() -> Result<()> {
    let (_journal, mut db, b) = fixture(100)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let queued = delivery::ingest(&tx, RUN, generation, &checkpoint(0)?)?;
    let turn = queued["turn"].as_str().context("turn")?;
    let message = fact(&tx, RUN, "agent.notice", json!({"text":"old"}))?;
    notice(&tx, RUN, turn, "advisor", message, "old")?;
    let before = view(&tx, RUN)?;
    pause(&tx, RUN, generation, true)?;
    assert!(delivery::messages(&tx, RUN, generation, 0).is_err());
    pause(&tx, RUN, generation, false)?;
    let stale = delivery::messages(&tx, RUN, generation, 0)?;
    assert_eq!(stale["messages"][0]["stale"], true);
    assert!(stale["messages"][0].get("text").is_none());
    assert_eq!(
        delivery::ack(&tx, RUN, generation, message, None)?["stale"],
        true
    );
    assert!(delivery::ack(&tx, RUN, generation, message, Some("applied")).is_err());
    assert!(!delivery::current(&tx, RUN, turn, 0)?);
    assert!(notice(&tx, RUN, turn, "advisor", message, "late").is_err());
    assert_eq!(
        delivery::ingest(&tx, RUN, generation, &checkpoint(0)?)?["stale"],
        true
    );
    assert_ne!(view(&tx, RUN)?["availability"], before["availability"]);
    assert_eq!(
        update_view(&tx, RUN, 0, Some(0), Some(generation), "{}")?["conflict"],
        true
    );
    assert_eq!(
        delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?["outcome"],
        "queued"
    );
    Ok(())
}

#[test]
fn post_revoke_settlement_is_bound_to_the_original_request_and_replayed_once() -> Result<()> {
    let (_journal, mut db, b) = fixture(3000)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let queued = delivery::ingest(&tx, RUN, generation, &checkpoint(0)?)?;
    let key = StepKey {
        run: RUN,
        turn: queued["turn"].as_str().context("turn")?,
        step: 0,
    };
    reserve(&tx, &key, "advisor", &b.model, &b.provider)?;
    let prior = json!({"basis":"unresolved","response_id":"resp_x","receipt_id":"rcpt_x",
        "request_key":"original","organization":"org"});
    tx.execute(
        "UPDATE angel_steps SET receipt=? WHERE run=? AND turn=? AND step=0",
        params![prior.to_string(), RUN, key.turn],
    )?;
    revoke(&tx, RUN, generation)?;
    let proof = json!({"turn":key.turn,"step":0,"receipt_id":"rcpt_x","response_id":"resp_x",
         "request_key":"original","organization":"org","record_id":"record","revision":1,
         "charge_usd":"0.00292801","record_micros":2929,"included":true});
    let settle = |value: Value| budget::reconcile(&tx, RUN, &serde_json::from_value(value)?);
    for (field, replacement) in [
        ("request_key", json!("changed")),
        ("organization", json!("unrelated")),
        ("response_id", json!("resp_y")),
        ("record_micros", json!(2928)),
        ("charge_usd", json!("0.004")),
        ("revision", json!(0)),
    ] {
        let mut changed = proof.clone();
        changed[field] = replacement;
        assert!(settle(changed).is_err());
    }
    assert_eq!(budget::usage(&tx, RUN, 0)?["summary"]["held_micros"], 3000);
    let seq = settle(proof.clone())?;
    assert_eq!(seq["replayed"], false);
    let replay = settle(proof.clone())?;
    assert_eq!(replay["replayed"], true);
    assert_eq!(seq["seq"], replay["seq"]);
    let mut alternate = proof;
    alternate["record_id"] = json!("other");
    assert!(settle(alternate).is_err());
    let totals = budget::usage(&tx, RUN, 0)?;
    assert_eq!(totals["summary"]["held_micros"], 0);
    assert_eq!(totals["summary"]["charged_micros"], 2929);
    assert_eq!(totals["summary"]["remaining_micros"], 71);
    assert!(reserve(&tx, &key, "advisor", &b.model, &b.provider).is_err());
    Ok(())
}

#[test]
fn empty_duplicate_or_unscoped_binding_is_refused() -> Result<()> {
    let (_journal, mut db, mut b) = fixture(1)?;
    let tx = db.transaction()?;
    b.checkpoints.clear();
    assert!(bind(&tx, RUN, &b).is_err());
    b.checkpoints = vec![delivery::Kind::Kickoff; 2];
    assert!(bind(&tx, RUN, &b).is_err());
    b.checkpoints.pop();
    b.roots.clear();
    assert!(bind(&tx, RUN, &b).is_err());
    assert_eq!(status(&tx, RUN)?["status"], "unbound");
    Ok(())
}
#[test]
fn blocking_question_requires_the_selected_read_and_survives_a_replay() -> Result<()> {
    let (_journal, mut db, b) = fixture_with_questions(3000, true)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let event = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let turn = event["turn"].as_str().context("turn")?;
    let step = crate::tool_registry::StepContext {
        run: RUN,
        turn,
        step: 0,
        actor: "advisor",
        cause: 1,
        identity: "sample",
    };
    let read = dispatch_read(&tx, &step, "advisor_read", r#"{"root":0,"path":"brief"}"#)?
        .context("read")?
        .settled_output()
        .context("result")?;
    let source: Value = serde_json::from_str(&read)?;
    let args = json!({"read_seq":source["output"]["reference"]["seq"],"prompt":"Keep this change?",
        "consequence":"Protected case lost quality","choices":["Reject","Retest"]});
    let ask = |body: &Value| -> Result<Value> {
        let dispatched =
            dispatch_read(&tx, &step, QUESTION_TOOL, &body.to_string())?.context("ask")?;
        let result: Value = serde_json::from_str(&dispatched.settled_output().context("reply")?)?;
        Ok(result["output"].clone())
    };
    assert_eq!(ask(&args)?["reason"], "current_selection_required");
    let scope = digest(b"scope");
    let epoch = digest(&serde_json::to_vec(&json!([scope, 1, 0]))?);
    let mut selected = json!({"schema":1,"scope":scope,"selected":{"epoch":epoch,"ref":{
        "authority":"comparison","sha256":digest(b"other")}}});
    let rev = update_view(
        &tx,
        RUN,
        0,
        Some(1),
        Some(generation),
        &selected.to_string(),
    )?;
    assert_eq!(ask(&args)?["reason"], "current_selection_required");
    selected["selected"]["ref"]["sha256"] = json!(digest(b"dated brief"));
    let rev = update_view(
        &tx,
        RUN,
        rev["revision"].as_i64().context("revision")?,
        Some(1),
        Some(generation),
        &selected.to_string(),
    )?;
    let first = ask(&args)?;
    assert_eq!(first["status"], "recorded");
    assert_eq!(first, ask(&args)?);
    let mut changed = args;
    changed["prompt"] = json!("Another question");
    assert_eq!(ask(&changed)?["reason"], "question_already_recorded");
    let reading = view(&tx, RUN)?;
    assert_ne!(reading["revision"], rev["revision"]);
    assert_eq!(reading["question"]["id"], first["question"]);
    assert_eq!(reading["question"]["turn"], turn);
    assert_eq!(delivery::count(&tx, RUN)?, 1);
    pause(&tx, RUN, generation, true)?;
    pause(&tx, RUN, generation, false)?;
    assert!(view(&tx, RUN)?["question"].is_null());
    Ok(())
}

#[test]
fn automatic_follow_keeps_identical_comparison_and_fences_old_questions() -> Result<()> {
    let (_journal, mut db, b) = fixture(10)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let scope = digest(b"scope");
    let before = digest(&serde_json::to_vec(&json!([scope, -1, 0]))?);
    let after = digest(&serde_json::to_vec(&json!([scope, 1, 0]))?);
    let state = json!({"scope":scope,"selected":{"epoch":before,"ref":{
        "authority":"comparison","sha256":digest(b"dated brief")}},
        "blocks":{"main":{"panel":"comparison","epoch":before},
                  "pinned":{"panel":"comparison","pin":{},"epoch":before},
                  "old":{"panel":"question","epoch":before}},
        "questions":{"old":{"epoch":before}}});
    update_view(&tx, RUN, 0, Some(-1), Some(generation), &state.to_string())?;
    delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let output = view(&tx, RUN)?;
    let changed: Value = serde_json::from_str(output["state"].as_str().context("state")?)?;
    assert_eq!(changed["selected"]["epoch"], after);
    assert_eq!(changed["blocks"]["main"]["epoch"], after);
    assert_eq!(changed["blocks"]["pinned"]["epoch"], before);
    assert_eq!(changed["blocks"]["old"]["epoch"], before);
    assert_eq!(changed["questions"]["old"]["epoch"], before);
    Ok(())
}

#[test]
fn checkpoint_wakes_idle_admission_without_a_polling_loop() -> Result<()> {
    use crate::run_supervisor::CommitWake;
    let wake = |request| {
        CommitWake::for_request(&crate::protocol::Request {
            version: 1,
            viewer: None,
            run: RUN.into(),
            command: crate::protocol::Command::SideAngel {
                request: Box::new(request),
            },
        })
    };
    let submitted = Request::Checkpoint {
        generation: digest(b"test"),
        event: checkpoint(1)?,
        prior: None,
        guidance: None,
    };
    assert!(matches!(wake(submitted), Some(CommitWake::Admission)));
    assert!(wake(Request::Status).is_none());
    assert!(wake(Request::Usage { after: 0 }).is_none());
    assert!(wake(Request::View).is_none());
    Ok(())
}

#[test]
fn crash_before_claim_delivers_only_the_latest_checkpoint() -> Result<()> {
    // The ordinary queue claim requires an absolute adapter path even though
    // this test never dispatches. Isolate that setting like the routing tests.
    // The test binary itself cannot run the provider.
    let executable = std::env::current_exe()?;
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").as_deref() != Some(executable.as_os_str()) {
        let output = std::process::Command::new(&executable)
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .args([
                "--exact",
                "side_angel::tests::crash_before_claim_delivers_only_the_latest_checkpoint",
            ])
            .env("SYNTH_CODE_PROVIDER_PYTHON", &executable)
            .output()?;
        let result = String::from_utf8_lossy(&output.stdout);
        ensure!(
            output.status.success() && result.contains("1 passed"),
            "queue claim control failed: {result} {}",
            String::from_utf8_lossy(&output.stderr)
        );
        return Ok(());
    }
    let (journal, mut db, b) = fixture(240)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let first = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let latest = delivery::ingest(&tx, RUN, generation, &checkpoint(2)?)?;
    let older = first["turn"].as_str().context("first turn")?;
    let turn = latest["turn"].as_str().context("turn")?;
    assert!(!crate::input_queue::is_queued(&tx, RUN, older)?);
    assert!(crate::input_queue::is_queued(&tx, RUN, turn)?);
    tx.commit()?;
    drop(db);

    let mut db = crate::journal::open(&journal.path)?;
    let tx = db.transaction()?;
    let retry = delivery::ingest(&tx, RUN, generation, &checkpoint(2)?)?;
    assert_eq!(retry["seq"], latest["seq"]);
    assert_eq!(retry["replayed"], true);
    assert_eq!(
        delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?["stale"],
        true
    );
    let mut changed = checkpoint(2)?;
    changed.revision = "other".into();
    assert!(delivery::ingest(&tx, RUN, generation, &changed).is_err());
    tx.commit()?;

    let Some(crate::advice::jobs::Claim::Dispatch { run, id, work }) =
        crate::input_queue::claim(&mut db)?
    else {
        anyhow::bail!("expected the durable review input to reach the ordinary dispatch queue");
    };
    assert_eq!(run, RUN);
    assert_eq!(id, turn);
    let request = serde_json::to_value(work)?;
    assert_eq!(request["role"], "advisor");
    assert_eq!(request["model"], b.model);
    assert_eq!(request["provider"], b.provider);
    assert_eq!(request["workspace_write"], false);
    assert_eq!(request["thread"], Value::Null);
    let text = request["context"].as_str().context("review context")?;
    let start = text.find('{').context("checkpoint details")?;
    let context: Value = serde_json::from_str(&text[start..])?;
    assert_eq!(context["checkpoint"]["revision"], "v2");
    assert_eq!(context["spec"]["revision"], "v1");
    assert_eq!(context["prior_advice"], Value::Null);
    assert!(!text.contains("dated brief"));
    assert!(crate::input_queue::claim(&mut db)?.is_none());
    let tx = db.transaction()?;
    assert!(
        budget::usage(&tx, RUN, 0)?["records"]
            .as_array()
            .context("records")?
            .is_empty()
    );
    let mut tools = Vec::new();
    offer(&tx, RUN, turn, "advisor", &mut tools)?;
    assert_eq!(
        tools.iter().map(|t| t.name).collect::<Vec<_>>(),
        EVIDENCE_TOOLS
    );
    Ok(())
}

#[cfg(feature = "public-edition")]
#[test]
fn public_checkpoint_refuses_guidance_before_ingest() -> Result<()> {
    let (_journal, mut db, binding) = fixture(20)?;
    let tx = db.transaction()?;
    let bound = paired(&tx, &binding)?;
    let generation = bound["generation"]
        .as_str()
        .context("generation")?
        .to_owned();
    tx.commit()?;
    let before = status(&db, RUN)?;
    let request = Request::Checkpoint {
        generation,
        event: checkpoint(1)?,
        prior: None,
        guidance: Some(guidance::Pointer {
            project: digest(b"project"),
            token: digest(b"statement"),
            expires: u64::MAX,
        }),
    };
    let error = handle(&mut db, RUN, &request)
        .err()
        .context("accepted guidance")?;
    assert_eq!(error.to_string(), "advisor_guidance_unavailable");
    assert_eq!(status(&db, RUN)?, before);
    Ok(())
}

#[test]
fn guidance_is_resolved_at_step_admission_and_forgetting_invalidates_the_pointer() -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let (_journal, mut db, b) = fixture(20)?;
    let tx = db.transaction()?;
    let bound = paired(&tx, &b)?;
    let generation = bound["generation"].as_str().context("generation")?;
    let queued = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let turn = queued["turn"].as_str().context("turn")?;
    let key = StepKey {
        run: RUN,
        turn,
        step: 0,
    };
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_secs();
    let cwd = std::fs::canonicalize(".")?;
    let project = digest(cwd.as_os_str().as_encoded_bytes());
    let meta = cwd.metadata()?;
    let boundary = guidance::fingerprint(&json!([project, meta.dev(), meta.ino()]))?;
    let event = guidance::fingerprint(&serde_json::to_value(checkpoint(1)?)?)?;
    let folder = crate::research_actions::state_directory(&tx)?
        .join("companion")
        .join(&project);
    std::fs::create_dir_all(&folder)?;
    std::fs::write(folder.join("intent.lock"), b"")?;
    let path = folder.join("intent.json");
    let statement = "I value reversibility.";
    let used = serde_json::to_vec(&json!({"category":"value","statement":statement,
        "expires":now+90,"authority":"advisory_only"}))?
    .len();
    let mut grant = json!({
        "audience": "advisor", "run": RUN, "project":project,"boundary":boundary,"event":event,
        "budget_bytes":1024,"used_bytes":used,
        "generation":generation,"thread":b.thread,"position":1,"model":b.model,
        "event_id":"id-1","at":now,"expires":now+60,"availability":0,"note":"n",
        "category":"value","sha256":digest(statement.as_bytes()),"note_expires":now+90
    });
    let fields: std::collections::BTreeMap<String, Value> = serde_json::from_value(grant.clone())?;
    let token = digest(&serde_json::to_vec(&fields)?);
    grant["token"] = json!(token);
    let pointer: guidance::Pointer = serde_json::from_value(json!({
        "token":token, "expires":now+60, "project":project
    }))?;
    pointer.bind(&tx, RUN, turn)?;
    assert!(for_step(&tx, &key)?.is_none());
    let mut file = json!({"schema":1,"project":project,"boundary":boundary,
        "grants":{"advisor":grant},
        "observations":{"opaque":{"at":now,"expires":now+90,"forbidden":"private_observation"}},
        "notes":{"n":{"id":"n","topic":"value","text":statement,
        "confirmed":now,"expires":now+90,"confidence":"owner_confirmed","support":["opaque"]}}});
    std::fs::write(&path, serde_json::to_vec(&file)?)?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
    if cfg!(feature = "public-edition") {
        // Simulate a valid pointer left by a source build. Neither a new
        // review nor a previously influenced message may use it.
        assert!(admit_context(&tx, &key)?.is_none());
        tx.execute(
            "INSERT INTO angel_context_use(run,turn,fingerprint) VALUES(?,?,?)",
            params![RUN, turn, digest(statement.as_bytes())],
        )?;
        assert!(!guidance::current(&tx, RUN, turn)?);
        assert!(admit_context(&tx, &key).is_err());
        return Ok(());
    }
    let sent = admit_context(&tx, &key)?.context("missing guidance")?;
    assert!(sent.contains(statement));
    assert!(!sent.contains("private_observation"));
    let next = StepKey {
        run: RUN,
        turn,
        step: 1,
    };
    assert_eq!(admit_context(&tx, &next)?, Some(sent));
    let id = fact(&tx, RUN, "agent.notice", json!({"text":"pending"}))?;
    notice(&tx, RUN, turn, "advisor", id, "pending")?;
    let page = delivery::messages(&tx, RUN, generation, 0)?;
    assert_eq!(page["messages"][0]["text"], "pending");
    assert_eq!(status(&tx, RUN)?["context_withheld"], false);
    let support = file["observations"].take();
    file["observations"] = json!({});
    std::fs::write(&path, serde_json::to_vec(&file)?)?;
    assert!(for_step(&tx, &key)?.is_none());
    assert_eq!(status(&tx, RUN)?["context_withheld"], true);
    let Err(withdrawn) = admit_context(&tx, &next) else {
        anyhow::bail!("withdrawn advisor context must fail closed");
    };
    assert_eq!(withdrawn.to_string(), "advisor_context_withdrawn");
    let page = delivery::messages(&tx, RUN, generation, 0)?;
    assert_eq!(page["messages"][0]["stale"], true);
    assert!(page["messages"][0].get("text").is_none());
    assert!(page["messages"][0].get("evidence").is_none());
    let ack = delivery::ack(&tx, RUN, generation, id, None)?;
    assert_eq!(ack["stale"], true);
    assert!(delivery::ack(&tx, RUN, generation, id, Some("applied")).is_err());
    assert!(notice(&tx, RUN, turn, "advisor", id + 100, "late").is_err());
    file["observations"] = support;
    file["notes"]["n"]["text"] = json!("A different statement");
    std::fs::write(&path, serde_json::to_vec(&file)?)?;
    assert!(for_step(&tx, &key)?.is_none());
    std::fs::remove_file(path)?;
    assert!(for_step(&tx, &key)?.is_none());
    Ok(())
}

#[test]
fn stale_message_reports_the_current_host_turn_without_revealing_old_advice() -> Result<()> {
    let (_journal, mut db, binding) = fixture(10)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &binding)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let first = delivery::ingest(&tx, RUN, generation, &checkpoint(0)?)?;
    let turn = first["turn"].as_str().context("turn")?;
    let message = fact(&tx, RUN, "agent.notice", json!({"text":"before"}))?;
    notice(&tx, RUN, turn, "advisor", message, "before")?;
    let mut packet = serde_json::to_value(checkpoint(1)?)?;
    packet["turn"] = json!("host-next");
    let second = serde_json::from_value::<delivery::Milestone>(packet)?;
    delivery::ingest(&tx, RUN, generation, &second)?;
    let page = delivery::messages(&tx, RUN, generation, 0)?;
    assert_eq!(page["host_turn"], "host-next");
    assert_eq!(page["revision"], "v1");
    let entry = &page["messages"][0];
    assert_eq!(entry["host_turn"], "host-turn");
    assert_eq!(entry["revision"], "v0");
    assert_eq!(entry["stale"], true);
    assert!(entry.get("text").is_none() && entry.get("evidence").is_none());
    let ack = delivery::ack(&tx, RUN, generation, message, None)?;
    assert_eq!(ack["stale"], true);
    assert_eq!(delivery::ack(&tx, RUN, generation, message, None)?, ack);
    assert!(delivery::ack(&tx, RUN, generation, message, Some("applied")).is_err());
    Ok(())
}

#[test]
fn owner_reopens_only_the_original_read_for_current_advice() -> Result<()> {
    let (journal, mut db, binding) = fixture(10)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &binding)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let first = delivery::ingest(&tx, RUN, generation, &checkpoint(0)?)?;
    let turn = first["turn"].as_str().context("turn")?;
    let step = crate::tool_registry::StepContext {
        run: RUN,
        turn,
        step: 0,
        actor: "advisor",
        cause: 1,
        identity: "read",
    };
    let read = |name: &str| -> Result<i64> {
        let output = dispatch_read(&tx, &step, name, r#"{"root":0,"path":"brief"}"#)?
            .context("scoped")?
            .settled_output()
            .context("completed")?;
        let value: Value = serde_json::from_str(&output)?;
        value["output"]["reference"]["seq"]
            .as_i64()
            .context("read sequence")
    };
    let reference = read("advisor_read")?;
    let count = read("advisor_count")?;
    let message = fact(&tx, RUN, "agent.notice", json!({"text":"one"}))?;
    notice(&tx, RUN, turn, "advisor", message, "one")?;
    let later = read("advisor_read")?;
    delivery::ack(&tx, RUN, generation, message, None)?;
    let reopen = |seq| evidence::citation(&tx, RUN, generation, message, seq);
    assert_eq!(reopen(reference)?["content"], "dated brief");
    assert_eq!(reopen(count)?["content"], json!({"bytes":11}));
    assert!(reopen(later).is_err());
    assert!(evidence::citation(&tx, RUN, "foreign", message, count).is_err());
    std::fs::write(journal.path.join("scope/brief"), "modified")?;
    assert!(reopen(reference).is_err());
    std::fs::write(journal.path.join("scope/brief"), "dated brief")?;
    assert_eq!(reopen(reference)?["content"], "dated brief");
    delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    assert!(reopen(reference).is_err());
    revoke(&tx, RUN, generation)?;
    assert!(reopen(count).is_err());
    Ok(())
}
#[test]
fn queued_history_depends_on_live_consent_exact_evidence_and_unchanged_grant() -> Result<()> {
    use guidance::fingerprint;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::time::{SystemTime, UNIX_EPOCH};

    let (_journal, mut db, b) = fixture(20)?;
    let tx = db.transaction()?;
    let bound = paired(&tx, &b)?;
    let generation = bound["generation"].as_str().context("generation")?;
    let now = SystemTime::now().duration_since(UNIX_EPOCH)?;
    let cwd = fs::canonicalize(".")?;
    let project = digest(cwd.as_os_str().as_encoded_bytes());
    let meta = cwd.metadata()?;
    let boundary = fingerprint(&json!([project, meta.dev(), meta.ino()]))?;
    let scope = fingerprint(&json!([project, RUN, generation]))?;
    let dir = cwd.join(format!(
        "advisor-evidence-{}-{}",
        std::process::id(),
        now.as_nanos()
    ));
    fs::create_dir(&dir)?;
    let files = Journal {
        path: dir,
        _cwd: None,
    };
    let source = files.path.join("decision.json");
    fs::write(&source, b"{}")?;
    let relative = source.strip_prefix(&cwd)?;
    let st = source.metadata()?;
    let stamp = fingerprint(&json!([
        st.dev(),
        st.ino(),
        st.size(),
        st.mtime() * 1_000_000_000 + st.mtime_nsec(),
        st.ctime() * 1_000_000_000 + st.ctime_nsec()
    ]))?;
    let folder = crate::research_actions::state_directory(&tx)?
        .join("companion")
        .join(&project);
    fs::create_dir_all(&folder)?;
    let history = folder.join("history.json");
    let registry = folder.join("evidence.json");
    let permissions = json!({"schema":1,"project":project,"sources":{"entry":{"path":relative}}});
    let now = now.as_secs();
    let id = digest(b"note");
    let evaluator = digest(b"evaluation");
    let finding = "The earlier comparison failed.";
    let reference = json!({"authority":"comparison","project":project,"source":"entry"});
    let fragment = json!({"id":id,"revision":1,"finding":finding,"result":"failed",
        "evaluator":evaluator,"evidence":fingerprint(&reference)?});
    let used = serde_json::to_vec(&[&fragment])?.len();
    let grant = json!({"schema":1,"scope":scope,"consumer":"advisor","project":project,
       "boundary":boundary,"generation":generation,"run":RUN,"thread":b.thread,"model":b.model,
       "availability":0,"at":now,"expires":now+60,"consent":"owner","event_id":"id-1",
       "position":1,"checkpoint":fingerprint(&serde_json::to_value(checkpoint(1)?)?)?,
       "included":[fingerprint(&fragment)?],"evaluator":evaluator,"action":"verify_prior_failure",
       "used_bytes":used,"budget_bytes":used,"guards":[{"registry":"evidence","digest":fingerprint(&permissions)?,
           "files":[{"path":relative,"fingerprint":stamp,"database":false}]}]});
    let pointer = guidance::Pointer {
        project: project.clone(),
        token: fingerprint(&grant)?,
        expires: now + 60,
    };
    let mut store = json!({"schema":1,"project":project,"consent":"owner","active":true,
        "roles":["owner","advisor"],"reviews":{(scope):grant},
        "items":[{"id":id,"revision":1,"finding":finding,"outcome":"failed",
            "evaluator":evaluator,"excluded":false,"ref":reference,"rationale":"hidden reasoning"}]});
    for name in ["history.lock", "evidence.lock"] {
        fs::write(folder.join(name), b"")?;
    }
    for (path, data) in [(&registry, &permissions), (&history, &store)] {
        fs::write(path, serde_json::to_vec(data)?)?;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
    }
    let result =
        delivery::ingest_with_prior(&tx, RUN, generation, &checkpoint(1)?, Some(&pointer))?;
    let key = StepKey {
        run: RUN,
        turn: result["turn"].as_str().context("turn")?,
        step: 0,
    };
    let entry: String = tx.query_row(
        "SELECT entry FROM input_queue WHERE run=? AND id=?",
        params![RUN, key.turn],
        |r| r.get(0),
    )?;
    assert!(!entry.contains(finding) && !entry.contains("decision.json") && !entry.contains(&id));
    let context = for_step(&tx, &key)?.context("no evidence")?;
    assert!(context.contains(finding) && context.contains("verify_prior_failure"));
    assert!(!context.contains("hidden reasoning") && !context.contains("decision.json"));
    let writing = fs::File::open(folder.join("history.lock"))?;
    writing.lock()?;
    assert!(for_step(&tx, &key)?.is_none());
    drop(writing);
    let grant = store["reviews"].take();
    fs::write(&history, serde_json::to_vec(&store)?)?;
    assert!(for_step(&tx, &key)?.is_none());
    store["reviews"] = grant;
    fs::write(&history, serde_json::to_vec(&store)?)?;
    fs::write(&registry, b"{}")?;
    assert!(for_step(&tx, &key)?.is_none());
    fs::write(&registry, serde_json::to_vec(&permissions)?)?;
    assert!(for_step(&tx, &key)?.is_some());
    fs::write(&source, b"changed")?;
    assert!(for_step(&tx, &key)?.is_none());
    Ok(())
}

#[test]
fn paired_review_refuses_a_full_capture_profile() -> Result<()> {
    let (_journal, mut db, b) = fixture(20)?;
    let tx = db.transaction()?;
    tx.execute("UPDATE profiles SET config=json_set(config,'$.trace',json('{\"capture\":\"full\"}')) WHERE run=?",[RUN])?;
    let error = bind(&tx, RUN, &b).err().context("unexpected binding")?;
    assert!(
        error.to_string().contains("advisor_private_trace_required"),
        "{error}"
    );
    Ok(())
}
#[test]
fn offline_owner_tombstone_fences_queued_steps_before_native_revoke() -> Result<()> {
    let (_journal, mut db, b) = fixture(40)?;
    let tx = db.transaction()?;
    let receipt = paired(&tx, &b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let queued = delivery::ingest(&tx, RUN, generation, &checkpoint(1)?)?;
    let key = StepKey {
        run: RUN,
        turn: queued["turn"].as_str().context("turn")?,
        step: 0,
    };
    let (project, _, _) = guidance::project_folder(&tx)?;
    let id = guidance::fingerprint(&json!(RUN))?;
    let path = crate::research_actions::state_directory(&tx)?
        .join("companion")
        .join(project)
        .join(format!("pair-{id}.json"));
    let original: Value = serde_json::from_slice(&std::fs::read(&path)?)?;
    for (field, value) in [
        ("generation", json!("other")),
        ("boundary", json!("moved")),
        ("host_session", json!("peer")),
        ("revoked", json!(true)),
    ] {
        let mut altered = original.clone();
        altered[field] = value;
        std::fs::write(&path, serde_json::to_vec(&altered)?)?;
        let rejection = reserve(&tx, &key, "advisor", &b.model, &b.provider)
            .err()
            .context("unexpected admission")?;
        assert_eq!(rejection.to_string(), "advisor_owner_disconnected");
        assert!(delivery::ingest(&tx, RUN, generation, &checkpoint(2)?).is_err());
        assert!(!notice_permitted(&tx, RUN, "advisor", "hello")?);
        assert!(delivery::messages(&tx, RUN, generation, 0).is_err());
    }
    std::fs::remove_file(path)?;
    assert!(reserve(&tx, &key, "advisor", &b.model, &b.provider).is_err());
    assert_eq!(budget::usage(&tx, RUN, 0)?["summary"]["held_micros"], 0);
    assert_eq!(revoke(&tx, RUN, generation)?["status"], "revoked");
    Ok(())
}
