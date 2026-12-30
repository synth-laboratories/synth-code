//! Package A verification for side-agent model bindings (A1), the 3-role × 2-provider
//! scripted routing matrix (A2), isolated missing-credential refusals for side routes (A6),
//! and Inkling/Synth single-flight throttle recovery for a side step (A7).

use super::request;
use crate::{
    credential_gate::{CredentialGate, Priority, STEP_CREDENTIALS, single_flight_hold},
    fault::{FaultCode, ProviderFault, Stage},
    journal_actor::CommitHints,
    models::{self, Provider, SIDE_AGENT_ROLES, SideModelBinding, SideModelScope},
    roles::{DispatchProvider, TurnReservation},
    step_loop::{StepRole, StepTransport},
    step_receipt::StepReceipt,
    step_surface::{ChannelSink, rebuild_step_turn, run_steps},
    step_transport::{AdapterStepTransport, StepCancel},
    turn_actor::{Turn, TurnMsg},
    turn_live::LiveRetries,
};
use anyhow::{Context, Result, ensure};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};
use std::{
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::sync::watch;

const RUN: &str = "routing";
const DEFAULT_AGENTS_JSON: &str = include_str!("../profile_agents/agents.default.json");

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Result<Self> {
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("sc-side-models-{label}-{}-{nanos}", std::process::id()));
        std::fs::create_dir_all(&path)?;
        Ok(Self(path))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn default_agents_always_review() -> Result<Value> {
    let mut agents: Value = serde_json::from_str(DEFAULT_AGENTS_JSON)?;
    for entry in agents.as_array_mut().context("default agents array")? {
        if let Some(wake) = entry.get_mut("wake").and_then(Value::as_object_mut)
            && wake.contains_key("skip_when_unchanged")
        {
            wake.insert("skip_when_unchanged".to_owned(), json!(false));
        }
    }
    Ok(agents)
}

fn open_configured_run(label: &str, core: &str, side: &str) -> Result<(TempDir, Connection)> {
    let dir = TempDir::new(label)?;
    let mut db = crate::journal::open(&dir.0)?;
    request(&mut db, json!({"op": "start"}))?;
    let agents = default_agents_always_review()?;
    request(
        &mut db,
        json!({
            "op": "configure",
            "profile": {
                "protocol": 1,
                "core": core,
                "side": side,
                "wake": "manual",
                "subagents": "on",
                "agents": agents,
            }
        }),
    )?;
    {
        let tx = db.transaction()?;
        crate::wakes::policy::start(&tx, RUN, 0)?;
        tx.commit()?;
    }
    Ok((dir, db))
}

fn reexec_with_provider_python(exact_test: &str, program: &str) -> Result<bool> {
    if std::env::var("SYNTH_CODE_PROVIDER_PYTHON").ok().as_deref() == Some(program) {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", exact_test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", program)
        .status()?;
    ensure!(status.success(), "{exact_test} failed under SYNTH_CODE_PROVIDER_PYTHON");
    Ok(true)
}

struct ScriptedSideTransport {
    expected_provider: DispatchProvider,
    expected_model: String,
    expected_effort: Option<String>,
    funding_source: &'static str,
    sent: Arc<Mutex<Vec<Value>>>,
}

impl StepTransport for ScriptedSideTransport {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let key = super::step_route::adapter_key(request, idempotency_key)?;
        let frame: Value = serde_json::from_str(request.get())?;
        assert_eq!(frame["provider"].as_str(), Some(self.expected_provider.id()));
        let expected_wire_model = (self.expected_provider != DispatchProvider::Inkling
            || self.expected_model != crate::step_receipt::STEP_MODEL)
            .then_some(self.expected_model.as_str());
        assert_eq!(frame.get("model").and_then(Value::as_str), expected_wire_model);
        assert_eq!(frame.get("effort").and_then(Value::as_str), self.expected_effort.as_deref());
        assert_eq!(frame["role"].as_str(), Some("side"));

        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("sent_mutex_poisoned"))?;
            sent.push(frame.clone());
            sent.len() - 1
        };

        let calls = if step == 0 {
            let tools = frame["tools"].as_array().context("side step tools")?;
            assert!(
                tools.iter().any(|tool| tool["name"].as_str() == Some("read_journal")),
                "read_journal absent from side tool list: {tools:?}"
            );
            r#"{"call_id":"call_read_1","name":"read_journal","arguments":"{\"since\":0}"}"#
        } else {
            let input = frame["input"].as_array().context("step 1 input")?;
            let output = input
                .iter()
                .find(|item| {
                    item["type"].as_str() == Some("function_call_output")
                        && item["call_id"].as_str() == Some("call_read_1")
                })
                .context("missing read_journal function_call_output")?;
            let body = output["output"].as_str().context("function_call_output body")?;
            assert!(!body.contains("unknown_tool"), "read_journal unknown: {body}");
            assert!(!body.contains("tool_not_granted"), "read_journal denied: {body}");
            ""
        };
        let wire = format!(
            r#"{{"provider":"{provider}","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"{funding}"}}}},"pricing":null,"model":"{model}","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"side step {step}","stream_final":true}}],"usage":{{"input_tokens":18,"output_tokens":7,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#,
            provider = self.expected_provider.id(),
            funding = self.funding_source,
            model = self.expected_model,
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

#[derive(Deserialize)]
struct SettledTurn {
    provider: String,
    steps: Vec<SettledStep>,
}

#[derive(Deserialize)]
struct SettledStep {
    model: String,
}

#[test]
fn side_binding_precedence_reaches_all_side_roles_and_rebuilds() -> Result<()> {
    if crate::edition::offer(crate::edition::EditionFeature::Subagents) == crate::edition::Offer::Never {
        return Ok(());
    }
    let current = std::env::current_exe()?.to_string_lossy().into_owned();
    if reexec_with_provider_python(
        "journal::routing_tests::side_models::side_binding_precedence_reaches_all_side_roles_and_rebuilds",
        &current,
    )? {
        return Ok(());
    }
    let (_dir, mut db) = open_configured_run("precedence", "chatgpt-subscription", "chatgpt-subscription")?;
    let (_, profile) = crate::profiles::load_active(&db, RUN)?;

    // Default model when neither role nor `side` has an override.
    for role in SIDE_AGENT_ROLES {
        let resolved = models::resolve_binding(&db, RUN, role, "chatgpt-subscription")?;
        assert_eq!(resolved.model.as_deref(), Some("gpt-6.3-astra"), "{role}");
        assert_eq!(resolved.effort, None, "{role}");
        assert_eq!(resolved.scope, None, "{role}");
    }

    // Setting `side` applies across advisor, manager, and visualizer without touching core.
    models::set(
        &mut db,
        RUN,
        "core",
        Provider::ChatGptSubscription,
        Some("gpt-5.4"),
        Some("low"),
    )?;
    models::set(
        &mut db,
        RUN,
        "side",
        Provider::ChatGptSubscription,
        Some("gpt-6-luna"),
        Some("high"),
    )?;
    for role in SIDE_AGENT_ROLES {
        let resolved = models::resolve_binding(&db, RUN, role, "chatgpt-subscription")?;
        assert_eq!(resolved.model.as_deref(), Some("gpt-6-luna"), "{role}");
        assert_eq!(resolved.effort.as_deref(), Some("high"), "{role}");
        assert_eq!(resolved.scope, Some(SideModelScope::AllSideAgents), "{role}");
    }
    assert_eq!(models::selected(&db, RUN, "core", "chatgpt-subscription")?.as_deref(), Some("gpt-5.4"));
    assert_eq!(models::reasoning_effort(&db, RUN, "core", "chatgpt-subscription")?.as_deref(), Some("low"));

    // Per-role override wins over `side` and keeps its own `None` effort (no effort leak).
    models::set(
        &mut db,
        RUN,
        "advisor",
        Provider::ChatGptSubscription,
        Some("gpt-5.4"),
        None,
    )?;
    let advisor = models::resolve_binding(&db, RUN, "advisor", "chatgpt-subscription")?;
    assert_eq!(advisor.model.as_deref(), Some("gpt-5.4"));
    assert_eq!(advisor.effort, None);
    assert_eq!(advisor.scope, Some(SideModelScope::Role { name: "advisor".to_owned() }));

    let snap = models::snapshot(&db, RUN, Some(&profile))?;
    let targets = serde_json::to_value(&snap.targets)?;
    let find_target = |role: &str| {
        targets
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["role"].as_str() == Some(role)))
            .cloned()
    };
    assert_eq!(find_target("side").context("side target")?["model"], "gpt-6-luna");
    assert_eq!(find_target("manager").context("manager target")?["model"], "gpt-6-luna");
    assert_eq!(find_target("manager").context("manager target")?["effort"], "high");
    assert_eq!(find_target("visualizer").context("visualizer target")?["model"], "gpt-6-luna");
    assert_eq!(find_target("advisor").context("advisor target")?["model"], "gpt-5.4");
    // Its own binding never inherits `side`'s effort: it uses the route default.
    assert_eq!(find_target("advisor").context("advisor target")?["effort"], "medium");

    // Reservation and rebuild_step_turn both inherit the `side` binding for `manager`.
    let tx = db.transaction()?;
    let TurnReservation::Dispatch(dispatch) =
        crate::roles::reserve(&tx, RUN, "mgr-check", "manager", 1, None)?
    else {
        anyhow::bail!("manager turn did not dispatch");
    };
    tx.commit()?;
    let encoded = serde_json::to_value(&dispatch)?;
    assert_eq!(encoded["model"], "gpt-6-luna");
    assert_eq!(encoded["effort"], "high");
    let rebuilt = rebuild_step_turn(&db, RUN, "mgr-check")?;
    assert_eq!(rebuilt.view().model, "gpt-6-luna");
    assert_eq!(rebuilt.view().effort.map(|effort| effort.in_use.as_str()), Some("high"));

    // Clearing advisor's explicit override falls back to `side`.
    models::set(&mut db, RUN, "advisor", Provider::ChatGptSubscription, None, None)?;
    assert_eq!(models::selected(&db, RUN, "advisor", "chatgpt-subscription")?.as_deref(), Some("gpt-6-luna"));
    assert_eq!(models::reasoning_effort(&db, RUN, "advisor", "chatgpt-subscription")?.as_deref(), Some("high"));

    // SideModelBinding serialization round-trips strictly and rejects unknown fields.
    let binding = SideModelBinding {
        scope: SideModelScope::AllSideAgents,
        provider: Provider::ChatGptSubscription,
        model: "gpt-6-luna".to_owned(),
        effort: Some("high".to_owned()),
    };
    let wire = serde_json::to_string(&binding)?;
    let decoded: SideModelBinding = serde_json::from_str(&wire)?;
    assert_eq!(decoded, binding);
    assert!(
        serde_json::from_str::<SideModelBinding>(
            r#"{"scope":{"kind":"all_side_agents"},"provider":"inkling-2-mini","model":"inkling-2-mini","extra":1}"#
        )
        .is_err()
    );
    Ok(())
}

#[tokio::test]
async fn side_agent_three_roles_complete_tool_turn_on_both_providers() -> Result<()> {
    if crate::edition::offer(crate::edition::EditionFeature::Subagents) == crate::edition::Offer::Never {
        return Ok(());
    }
    let current = std::env::current_exe()?.to_string_lossy().into_owned();
    if reexec_with_provider_python(
        "journal::routing_tests::side_models::side_agent_three_roles_complete_tool_turn_on_both_providers",
        &current,
    )? {
        return Ok(());
    }
    let routes = [
        ("synth", "chatgpt-subscription", DispatchProvider::Inkling, Provider::Inkling, "inkling-2-mini", None, "synth_plan"),
        ("chatgpt", "inkling-2-mini", DispatchProvider::ChatGptSubscription, Provider::ChatGptSubscription, "gpt-6-luna", Some("high"), "chatgpt_subscription"),
    ];
    for (tag, core_provider, side_dispatch, side_provider, model, effort, funding) in routes {
        let (dir, mut db) = open_configured_run(tag, core_provider, side_dispatch.id())?;
        models::set(&mut db, RUN, "side", side_provider, Some(model), effort)?;
        let mut dispatches = Vec::new();
        {
            let tx = db.transaction()?;
            for &role in SIDE_AGENT_ROLES {
                let turn_id = format!("matrix-{tag}-{role}");
                let TurnReservation::Dispatch(dispatch) =
                    crate::roles::reserve(&tx, RUN, &turn_id, role, 1, None)?
                else {
                    anyhow::bail!("{tag}/{role} did not reserve a dispatch");
                };
                let encoded = serde_json::to_value(&dispatch)?;
                assert_eq!(encoded["provider"], side_dispatch.id(), "{tag}/{role}");
                assert_eq!(encoded["model"], model, "{tag}/{role}");
                assert_eq!(encoded.get("effort").and_then(Value::as_str), effort, "{tag}/{role}");
                dispatches.push((role, turn_id, dispatch));
            }
            tx.commit()?;
        }
        let (journal, _writer) = crate::Journal::start(db, &dir.0, CommitHints::default())?;
        let live = LiveRetries::default();
        for (role, turn_id, dispatch) in dispatches {
            let turn = Turn::for_test(&journal, &live, RUN, &turn_id, side_dispatch);
            let (_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
            let sent: Arc<Mutex<Vec<Value>>> = Arc::default();
            let shared = Arc::clone(&sent);
            let expected_model = model.to_owned();
            let expected_effort = effort.map(str::to_owned);
            let mut transport = move |_sink: ChannelSink| {
                Ok((
                    ScriptedSideTransport {
                        expected_provider: side_dispatch,
                        expected_model: expected_model.clone(),
                        expected_effort: expected_effort.clone(),
                        funding_source: funding,
                        sent: Arc::clone(&shared),
                    },
                    StepCancel::new(),
                ))
            };
            run_steps(&turn, &dispatch, StepRole::Side, &mut controls, &mut transport).await?;
            let reader = Connection::open(dir.0.join("journal.sqlite"))?;
            let (phase, raw_result): (String, String) = reader.query_row(
                "SELECT j.phase, t.result FROM jobs j JOIN turns t USING(run,id) WHERE j.run=?1 AND j.id=?2",
                [RUN, turn_id.as_str()],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            assert_eq!(phase, "complete", "{tag}/{role}");
            let settled: SettledTurn = serde_json::from_str(&raw_result)?;
            assert_eq!(settled.provider, side_dispatch.id(), "{tag}/{role}");
            assert_eq!(settled.steps.len(), 2, "{tag}/{role}");
            for step in &settled.steps {
                assert_eq!(step.model, model, "{tag}/{role}");
            }
        }
    }
    Ok(())
}

#[tokio::test]
async fn missing_side_route_credential_settles_the_side_turn_as_signed_out() -> Result<()> {
    if crate::edition::offer(crate::edition::EditionFeature::Subagents) == crate::edition::Offer::Never {
        return Ok(());
    }
    let program = std::env::current_exe()?.to_string_lossy().into_owned();
    if reexec_with_provider_python(
        "journal::routing_tests::side_models::missing_side_route_credential_settles_the_side_turn_as_signed_out",
        &program,
    )? {
        return Ok(());
    }
    for (core, side, login) in [
        (DispatchProvider::Inkling, DispatchProvider::ChatGptSubscription, "/login codex"),
        (DispatchProvider::ChatGptSubscription, DispatchProvider::Inkling, "/login synth"),
    ] {
        let (dir, mut db) = open_configured_run("missing-cred", core.id(), side.id())?;
        let tx = db.transaction()?;
        let TurnReservation::Dispatch(side_dispatch) =
            crate::roles::reserve(&tx, RUN, "adv-missing", "advisor", 1, None)?
        else {
            anyhow::bail!("advisor did not dispatch");
        };
        tx.commit()?;

        let custody = dir.0.join("pgids");
        std::fs::create_dir_all(&custody)?;
        std::fs::create_dir_all(dir.0.join("adapters"))?;
        let script = dir.0.join("adapter.sh");
        let frame = json!({
            "version": 2,
            "kind": "fault",
            "fault": {
                "code": "signed_out", "stage": "admission", "retryable": false,
                "upstream_status": null, "cause": format!("missing credential ({login})")
            }
        });
        crate::test_program::write_program(&script, &format!("#!/bin/sh\nread -r request\nprintf '%s\\n' '{frame}'\n"))?;

        let (journal, _writer) = crate::Journal::start(db, &dir.0, CommitHints::default())?;
        let live = LiveRetries::default();
        let turn = Turn::for_test(&journal, &live, RUN, "adv-missing", side);
        let (_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
        let mut transport = move |sink: ChannelSink| {
            let adapter = AdapterStepTransport::new(
                script.clone().into_os_string(), custody.clone(), "missing".to_owned(), sink,
            )
            .with_provider(side);
            let cancel = adapter.cancel_handle();
            Ok((adapter, cancel))
        };
        let Err(error) = run_steps(&turn, &side_dispatch, StepRole::Side, &mut controls, &mut transport).await
        else {
            anyhow::bail!("missing side credential settled as success");
        };
        crate::turn_actor::settle(&journal, RUN, "adv-missing", turn.step_failed(error)).await?;
        let reader = Connection::open(dir.0.join("journal.sqlite"))?;
        let (phase, raw_result): (String, String) = reader.query_row(
            "SELECT j.phase, t.result FROM jobs j JOIN turns t USING(run,id) WHERE j.run=?1 AND j.id=?2",
            [RUN, "adv-missing"],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        assert_eq!(phase, "refused");
        let value: Value = serde_json::from_str(&raw_result)?;
        assert_eq!(value["fault"]["code"], "signed_out");
        assert_eq!(value["fault"]["stage"], "admission");
        assert_eq!(value["fault"]["retryable"], false);
        let cause = value["fault"]["cause"].as_str().context("side credential cause")?;
        for expected in ["side_route_credential_missing", "advisor", side.id(), login] {
            assert!(cause.contains(expected), "{cause}");
        }
    }
    Ok(())
}

#[test]
fn a_fresh_thread_commits_the_displayed_core_and_side_choices_together() -> Result<()> {
    let dir = TempDir::new("fresh-core-binding")?;
    let mut db = crate::journal::open(&dir.0)?;
    request(&mut db, json!({"op": "start"}))?;
    let account = "chatgpt-subscription";
    let model = "gpt-6.3-astra";
    let selection = json!({"provider": account, "model": model, "effort": "low"});
    let initial = json!({
        "op": "configure",
        "profile": {"protocol": 1, "core": account, "side": account, "wake": "manual"},
        "initial_core_model": selection,
        "initial_side_models": [{
            "scope": {"kind": "all_side_agents"}, "provider": account,
            "model": model, "effort": "low"
        }]
    });
    let counts = |db: &Connection| -> Result<(i64, i64)> {
        Ok(db.query_row(
            "SELECT (SELECT COUNT(*) FROM events WHERE run=?1),
                    (SELECT COUNT(*) FROM model_overrides WHERE run=?1)",
            [RUN], |row| Ok((row.get(0)?, row.get(1)?)),
        )?)
    };
    let empty = counts(&db)?;
    for (field, invalid) in [
        ("provider", "inkling-2-mini"),
        ("effort", "invalid"),
        ("model", "not-a-model"),
    ] {
        let mut rejected = initial.clone();
        rejected["initial_core_model"][field] = json!(invalid);
        assert!(request(&mut db, rejected).is_err(), "{field}");
        assert!(crate::profiles::load_active(&db, RUN).is_err());
        assert_eq!(counts(&db)?, empty, "a rejected {field} left a partial thread");
    }
    request(&mut db, initial.clone())?;
    let ready = counts(&db)?;
    // `core`, `side`, and `@children` (seeded from the initial ChatGPT Core selection per d2e90ecb).
    assert_eq!(ready.1, 3);
    for role in ["core", "@children", "advisor", "manager", "visualizer"] {
        let binding = models::resolve_binding(&db, RUN, role, account)?;
        assert_eq!(binding.model.as_deref(), Some(model), "{role}");
        assert_eq!(binding.effort.as_deref(), Some("low"), "{role}");
    }
    let mut replay = initial;
    replay["initial_side_models"] = json!([]);
    replay["initial_core_model"]["effort"] = json!("high");
    assert!(request(&mut db, replay).is_err());
    assert_eq!(counts(&db)?, ready);
    Ok(())
}

#[test]
fn fresh_config_commits_saved_side_model_bindings_atomically() -> Result<()> {
    let dir = TempDir::new("fresh-bindings")?;
    let mut db = crate::journal::open(&dir.0)?;
    request(&mut db, json!({"op": "start"}))?;
    let profile = json!({
        "protocol": 1, "core": "inkling-2-mini", "side": "chatgpt-subscription", "wake": "manual"
    });
    let all = json!({
        "scope": {"kind": "all_side_agents"}, "provider": "chatgpt-subscription",
        "model": "gpt-6-luna", "effort": "high"
    });
    let mut advisor = json!({
        "scope": {"kind": "role", "name": "advisor"}, "provider": "chatgpt-subscription",
        "model": "inkling-2-mini"
    });
    let configure = |advisor: &Value| json!({
        "op": "configure", "profile": profile, "initial_side_models": [all, advisor]
    });
    assert!(request(&mut db, configure(&advisor)).is_err());
    assert!(crate::profiles::load_active(&db, RUN).is_err());

    advisor["model"] = json!("gpt-5.4");
    advisor["effort"] = json!("low");
    request(&mut db, configure(&advisor))?;
    for (role, provider, model, effort) in [
        ("core", "inkling-2-mini", "inkling-2-mini", None),
        ("advisor", "chatgpt-subscription", "gpt-5.4", Some("low")),
        ("manager", "chatgpt-subscription", "gpt-6-luna", Some("high")),
        ("visualizer", "chatgpt-subscription", "gpt-6-luna", Some("high")),
    ] {
        let binding = models::resolve_binding(&db, RUN, role, provider)?;
        assert_eq!(binding.model.as_deref(), Some(model), "{role}");
        assert_eq!(binding.effort.as_deref(), effort, "{role}");
    }
    assert!(request(&mut db, configure(&advisor)).is_err());
    Ok(())
}

#[tokio::test]
async fn inkling_side_step_recovers_after_planted_single_flight_throttle() -> Result<()> {
    for cause in ["prior_call_in_flight", "rate_hold"] {
        let fault = ProviderFault {
            code: FaultCode::RateLimitExceeded,
            stage: Stage::Admission,
            retryable: true,
            upstream_status: Some(503),
            cause: cause.to_owned(),
            shoal_response_id: None,
            said: None,
        };
        assert!(single_flight_hold(&fault), "{cause}");
    }
    for (cause, retryable) in [("session_turn_in_flight", true), ("prior_call_in_flight", false)] {
        let fault = ProviderFault {
            code: FaultCode::RateLimitExceeded,
            stage: Stage::Admission,
            retryable,
            upstream_status: Some(503),
            cause: cause.to_owned(),
            shoal_response_id: None,
            said: None,
        };
        assert!(!single_flight_hold(&fault), "{cause}/{retryable}");
    }

    let dir = TempDir::new("inkling-throttle")?;
    std::fs::create_dir_all(dir.0.join("pgids"))?;
    std::fs::create_dir_all(dir.0.join("adapters"))?;
    let counter = dir.0.join("attempts");
    let marker = dir.0.join("throttled");
    let key = "ns/routing/advisor-throttle/step-0";
    let script = dir.0.join("adapter.sh");
    let body = format!(
        r#"#!/bin/sh
read -r _request
n=0
if [ -f "{counter}" ]; then n=$(cat "{counter}"); fi
n=$((n + 1))
printf '%s' "$n" > "{counter}"
if [ "$n" -eq 1 ]; then
  touch "{marker}"
  printf '%s\n' '{{"version":2,"kind":"fault","fault":{{"code":"rate_limit_exceeded","stage":"admission","retryable":true,"upstream_status":503,"cause":"prior_call_in_flight"}}}}'
  exit 0
fi
printf '%s\n' '{{"version":2,"kind":"step.receipt","provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_retry","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"synth_plan"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_retry","step":0,"messages":[{{"message_id":"m0","index":0,"phase":"final","text":"recovered","stream_final":true}}],"usage":{{"input_tokens":12,"output_tokens":4,"total_tokens":16}},"fixture":false,"history_verified":false,"function_calls":[]}}'
"#,
        counter = counter.display(),
        marker = marker.display(),
    );
    crate::test_program::write_program(&script, &body)?;

    let credential = format!("{}:inkling-2-mini", script.to_string_lossy());
    let sibling = STEP_CREDENTIALS
        .admit_with_limit(&credential, Priority::Foreground, 2)
        .await?;
    let mut transport = AdapterStepTransport::new(
        script.into_os_string(),
        dir.0.join("pgids"),
        "advisor-throttle".to_owned(),
        |_event| Ok(()),
    )
    .with_provider(DispatchProvider::Inkling)
    .with_inkling_max_in_flight(2);
    transport.set_role(StepRole::Side);

    let step_request = RawValue::from_string(r#"{"version":3,"kind":"step","role":"side"}"#.to_owned())?;
    let handle = tokio::spawn(async move { transport.send(&step_request, key).await });

    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while !(marker.exists() && sibling.current_capacity() == 1) {
        ensure!(tokio::time::Instant::now() < deadline, "side throttle did not lower Inkling capacity");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    sibling.release_settled();

    let receipt = tokio::time::timeout(Duration::from_secs(5), handle).await???;
    assert_eq!(receipt.provider, DispatchProvider::Inkling);
    assert_eq!(receipt.model, "inkling-2-mini");
    assert_eq!(std::fs::read_to_string(&counter)?, "2");

    // Verify isolated side-lane concurrency steps back up cleanly after settles and cooldown.
    let gate = CredentialGate::new(Duration::from_millis(50)).with_recovery(Duration::from_millis(20), 2, 2);
    let fg = gate.admit_with_limit("inkling-side", Priority::Foreground, 2).await?;
    let side = gate.admit_with_limit("inkling-side", Priority::Side, 2).await?;
    assert!(side.lower_to_siblings());
    side.release_unsettled();
    fg.release_settled();
    tokio::time::sleep(Duration::from_millis(25)).await;
    gate.admit_with_limit("inkling-side", Priority::Side, 2).await?.release_settled();
    let recovered = gate.admit_with_limit("inkling-side", Priority::Side, 2).await?;
    assert_eq!(recovered.current_capacity(), 2);
    drop(recovered);
    Ok(())
}
