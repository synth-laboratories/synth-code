use super::handlers::{
    AgentAddRequest, AgentChangeOutcome, AgentRemoveRequest, AgentReviseRequest,
    AgentRollbackRequest, AppliesAt, agent_add, agent_remove, agent_revise, agent_rollback,
};
use super::store::{self, AgentRevision, ChangeActor};
use super::*;
use anyhow::{Result, ensure};
use rusqlite::Connection;

const RUN: &str = "run-1";
/// The spec §3 shared side-agent tool set; the tools lane supplies the live catalog.
const TOOLS: &[&str] = &[
    "schedule_wake",
    "cancel_wake",
    "queue_to",
    "notify_user",
    "read_journal",
    "panel_update",
    "author_glyph_view", // SYN-6504
    "read_file",
    "count_bytes",
    "monitor_create",
    "monitor_update",
    "monitor_delete",
    "monitor_list",
    "playbook_append_lesson", // lane:playbook
    "playbook_revise", // lane:playbook
    "playbook_rollback", // lane:playbook
    "hillclimb_read",  // lane:advisoragent
    "glyph_summarize", // lane:advisoragent
    "hillclimb_evidence", // lane:advisoragent (SYN-6492)
    "memory_read",     // lane:memory
    "research_record_append", // lane:memory (SYN-6638)
    "research_record_query", // lane:memory (SYN-6638)
    "research_record_withdraw", // lane:memory (SYN-6638)
    "research_record_verify_citations", // lane:memory (SYN-6638)
    "research_record_summary", // lane:memory (SYN-6638)
    "result_walkthrough_compile_and_file", // lane:memory (SYN-6647)
    "result_walkthrough_read", // lane:memory (SYN-6647)
    "finish_review",   // SYN-6624 typed Advisor review outcome
    "compute_figures",
];

fn catalog() -> ToolCatalog<'static> {
    ToolCatalog::new(TOOLS.iter().copied())
}

fn seeded() -> Result<Connection> {
    let db = Connection::open_in_memory()?;
    db.execute_batch("CREATE TABLE runs(run TEXT PRIMARY KEY);")?;
    db.execute_batch(store::SCHEMA)?;
    db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    store::seed(&db, RUN, &defaults()?, &catalog(), &ChangeActor::User)?;
    Ok(db)
}

fn entry(name: &str) -> Result<AgentEntry> {
    let mut entry = defaults()?.remove(0);
    entry.name = name.to_owned();
    Ok(entry)
}

fn refused(outcome: AgentChangeOutcome) -> Option<AgentRefusal> {
    match outcome {
        AgentChangeOutcome::Refused { refusal } => Some(refusal),
        AgentChangeOutcome::Staged { .. } => None,
    }
}

#[test]
fn default_profile_declares_three_side_agents_as_data() -> Result<()> {
    let agents = defaults()?;
    validate(&agents, &catalog())?;
    let names: Vec<_> = agents.iter().map(|entry| entry.name.as_str()).collect();
    ensure!(names == ["manager", "advisor", "visualizer"], "{names:?}");
    ensure!(agents.iter().all(|entry| entry.role == RoleClass::Side));
    Ok(())
}

#[test]
fn validation_refuses_unknown_tool_duplicate_cadence_and_missing_prompt() -> Result<()> {
    use engine_core::limits::{AGENT_CADENCE_SECONDS_MAX, AGENT_CADENCE_SECONDS_MIN};
    let mut unknown = defaults()?;
    unknown[0].tools.push("rm_rf".into());
    ensure!(matches!(
        validate(&unknown, &catalog()),
        Err(AgentRefusal::UnknownTool { ref tool, .. }) if tool == "rm_rf"
    ));

    let mut duplicate = defaults()?;
    duplicate.push(duplicate[0].clone());
    ensure!(matches!(
        validate(&duplicate, &catalog()),
        Err(AgentRefusal::DuplicateAgent { .. })
    ));

    for seconds in [AGENT_CADENCE_SECONDS_MIN - 1, AGENT_CADENCE_SECONDS_MAX + 1] {
        let mut fast = defaults()?;
        fast[0].wake.cadence = Cadence::Every { seconds };
        ensure!(matches!(
            validate(&fast, &catalog()),
            Err(AgentRefusal::CadenceOutOfRange { seconds: s, .. }) if s == seconds
        ));
    }
    for seconds in [AGENT_CADENCE_SECONDS_MIN, AGENT_CADENCE_SECONDS_MAX] {
        let mut edge = defaults()?;
        edge[0].wake.cadence = Cadence::Every { seconds };
        validate(&edge, &catalog())?;
    }

    for threshold_percent in [super::THRESHOLD_PERCENT_MIN - 1, super::THRESHOLD_PERCENT_MAX + 1] {
        let mut over = defaults()?;
        over[0].budget = Some(super::SpendBudget { total_tokens: 1_000, threshold_percent });
        ensure!(matches!(
            validate(&over, &catalog()),
            Err(AgentRefusal::ThresholdPercentOutOfRange { threshold_percent: t, .. }) if t == threshold_percent
        ));
    }
    for threshold_percent in [super::THRESHOLD_PERCENT_MIN, super::THRESHOLD_PERCENT_MAX] {
        let mut edge = defaults()?;
        edge[0].budget = Some(super::SpendBudget { total_tokens: 1_000, threshold_percent });
        validate(&edge, &catalog())?;
    }

    for prompt in [
        PromptSource::Inline { text: " ".into() },
        PromptSource::Document { id: String::new() },
    ] {
        let mut missing = defaults()?;
        missing[1].prompt = prompt;
        ensure!(matches!(
            validate(&missing, &catalog()),
            Err(AgentRefusal::MissingPrompt { ref agent }) if agent == "advisor"
        ));
    }

    let no_prompt_field = r#"[{"name":"x","role":"side","enabled":true,"tools":[],
        "wake":{"cadence":"none","signals":[]},"context":{"items":[]},
        "grants":{"queue_to":[],"revise_others":false,"workspace_write":false}}]"#;
    ensure!(matches!(
        parse(no_prompt_field),
        Err(AgentRefusal::InvalidAgentDefinition { .. })
    ));
    let unknown_field = serde_json::to_value(defaults()?)?;
    let mut unknown_field = unknown_field;
    unknown_field[0]["model"] = "x".into();
    ensure!(matches!(
        parse(&unknown_field.to_string()),
        Err(AgentRefusal::InvalidAgentDefinition { .. })
    ));
    Ok(())
}

#[test]
fn staged_change_applies_only_at_next_turn_boundary() -> Result<()> {
    let db = seeded()?;
    ensure!(store::begin_turn(&db, RUN, "t1")? == 1);
    let request = AgentReviseRequest {
        agent: "manager".into(),
        revision: AgentRevision::Wake(WakePolicy {
            cadence: Cadence::Every { seconds: 600 },
            signals: vec![],
            skip_when_unchanged: false,
            review_limit: None,
        }),
        reason: "quieter".into(),
    };
    let actor = ChangeActor::Agent {
        name: "manager".into(),
    };
    let outcome = agent_revise(&db, RUN, &actor, &request, &catalog())?;
    ensure!(
        outcome
            == AgentChangeOutcome::Staged {
                base_version: 1,
                applies_at: AppliesAt::NextTurnBoundary
            }
    );
    // Mid-turn: t1 still runs under version 1 and the active set is unchanged.
    let active = store::active(&db, RUN)?.ok_or_else(|| anyhow::anyhow!("no active"))?;
    ensure!(active.version == 1);
    ensure!(active.agents[0].wake.cadence == Cadence::Every { seconds: 120 });
    ensure!(store::begin_turn(&db, RUN, "t1")? == 1, "replayed turn keeps its version");

    ensure!(store::begin_turn(&db, RUN, "t2")? == 2);
    let active = store::active(&db, RUN)?.ok_or_else(|| anyhow::anyhow!("no active"))?;
    ensure!(active.agents[0].wake.cadence == Cadence::Every { seconds: 600 });
    ensure!(store::begin_turn(&db, RUN, "t3")? == 2, "no staged change, no new version");
    Ok(())
}

#[test]
fn refused_change_stages_nothing() -> Result<()> {
    let db = seeded()?;
    let request = AgentReviseRequest {
        agent: "manager".into(),
        revision: AgentRevision::Tools(vec!["write_anything".into()]),
        reason: "escalate".into(),
    };
    let outcome = agent_revise(&db, RUN, &ChangeActor::User, &request, &catalog())?;
    ensure!(matches!(refused(outcome), Some(AgentRefusal::UnknownTool { .. })));
    let missing = AgentRemoveRequest {
        agent: "ghost".into(),
        reason: "x".into(),
    };
    let outcome = agent_remove(&db, RUN, &ChangeActor::User, &missing, &catalog())?;
    ensure!(matches!(refused(outcome), Some(AgentRefusal::UnknownAgent { .. })));
    let dup = AgentAddRequest {
        entry: entry("advisor")?,
        reason: "x".into(),
    };
    let outcome = agent_add(&db, RUN, &ChangeActor::User, &dup, &catalog())?;
    ensure!(matches!(refused(outcome), Some(AgentRefusal::DuplicateAgent { .. })));
    ensure!(store::begin_turn(&db, RUN, "t1")? == 1, "refusals must not stage");
    Ok(())
}

#[test]
fn add_remove_and_rollback_restore_previous_version() -> Result<()> {
    let db = seeded()?;
    let rollback = AgentRollbackRequest { reason: "undo".into() };
    let outcome = agent_rollback(&db, RUN, &ChangeActor::User, &rollback, &catalog())?;
    ensure!(matches!(refused(outcome), Some(AgentRefusal::NoPreviousVersion)));

    let add = AgentAddRequest {
        entry: entry("critic")?,
        reason: "try a critic".into(),
    };
    agent_add(&db, RUN, &ChangeActor::User, &add, &catalog())?;
    let remove = AgentRemoveRequest {
        agent: "visualizer".into(),
        reason: "no panels".into(),
    };
    agent_remove(&db, RUN, &ChangeActor::User, &remove, &catalog())?;
    ensure!(store::begin_turn(&db, RUN, "t1")? == 2, "both changes apply as one version");
    let names = |db: &Connection| -> Result<Vec<String>> {
        let active = store::active(db, RUN)?.ok_or_else(|| anyhow::anyhow!("no active"))?;
        Ok(active.agents.into_iter().map(|entry| entry.name).collect())
    };
    ensure!(names(&db)? == ["manager", "advisor", "critic"]);

    agent_rollback(&db, RUN, &ChangeActor::User, &rollback, &catalog())?;
    ensure!(names(&db)? == ["manager", "advisor", "critic"], "rollback is staged too");
    ensure!(store::begin_turn(&db, RUN, "t2")? == 3);
    ensure!(names(&db)? == ["manager", "advisor", "visualizer"]);
    ensure!(store::version_for_turn(&db, RUN, "t1")? == Some(2));
    ensure!(store::version_for_turn(&db, RUN, "t2")? == Some(3));
    let (actor, reason, change): (String, String, String) = db.query_row(
        "SELECT actor,reason,change FROM agent_profile_versions WHERE run=? AND version=3",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    ensure!(actor == r#"{"kind":"user"}"# && reason == "undo");
    ensure!(change == r#"{"op":"rollback","restores":1}"#, "{change}");
    Ok(())
}

#[test]
fn wake_signals_parse_into_the_closed_source_set() -> Result<()> {
    use crate::wakes::SignalSource;
    let cases = [
        ("grade.recorded", SignalSource::GradeRecorded),
        ("job.finished", SignalSource::JobFinished),
        ("job.failed", SignalSource::JobFailed),
        ("glyph.source.registered", SignalSource::GlyphSourceRegistered),
        ("source.registered", SignalSource::SourceRegistered),
        ("panel.stale", SignalSource::PanelStale),
        (
            "turn.settled:advisor",
            SignalSource::TurnSettled {
                role: "advisor".into(),
            },
        ),
        (
            "user.asked:manager",
            SignalSource::UserAsked {
                role: "manager".into(),
            },
        ),
        (
            "approval.pending>10min",
            SignalSource::ApprovalPending { minutes: 10 },
        ),
        (
            "approval.pending>3 min",
            SignalSource::ApprovalPending { minutes: 3 },
        ),
        // Same floor as `schedule_wake`'s `minimum: 0`: wake as soon as an approval is pending.
        (
            "approval.pending>0min",
            SignalSource::ApprovalPending { minutes: 0 },
        ),
        (
            "mcp:linear",
            SignalSource::McpEvent {
                server: "linear".into(),
                kind: None,
                event_name: None,
            },
        ),
        (
            "mcp:linear/resources.updated",
            SignalSource::McpEvent {
                server: "linear".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::ResourcesUpdated),
                event_name: None,
            },
        ),
        (
            "mcp:github/tools.list_changed",
            SignalSource::McpEvent {
                server: "github".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::ToolsListChanged),
                event_name: None,
            },
        ),
        (
            "mcp:playground/events.event",
            SignalSource::McpEvent {
                server: "playground".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                event_name: None,
            },
        ),
        (
            "mcp:playground/event:job.status_changed",
            SignalSource::McpEvent {
                server: "playground".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                event_name: Some("job.status_changed".into()),
            },
        ),
        (
            "mcp:playground/job.status_changed",
            SignalSource::McpEvent {
                server: "playground".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                event_name: Some("job.status_changed".into()),
            },
        ),
        (
            "mcp:playground/progress",
            SignalSource::McpEvent {
                server: "playground".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::Progress),
                event_name: None,
            },
        ),
        (
            "mcp:playground/event:progress",
            SignalSource::McpEvent {
                server: "playground".into(),
                kind: Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                event_name: Some("progress".into()),
            },
        ),
    ];
    for (raw, want) in cases {
        let got = WakeSignal(raw.into()).parse("a").map_err(anyhow::Error::new)?;
        ensure!(got == want, "{raw}: {got:?}");
    }
    for raw in [
        "eval.finished",
        "job.finished:experiment",
        "user.asked:",
        "approval.pending>-1min",
        "approval.pending>soon",
        "approval.pending>min",
        "mcp:",
        "mcp:/tools.list_changed",
        "mcp:linear/",
        "mcp:linear/has space",
        "mcp:linear/bad!name",
        "mcp:linear/evnt:foo",
        "mcp:playground/bad/name",
        "mcp:playground/event:",
        "mcp:playground/event:bad/name",
        "mcp:playground/event:bad name",
    ] {
        ensure!(
            WakeSignal(raw.into()).parse("a")
                == Err(AgentRefusal::UnknownSignal {
                    agent: "a".into(),
                    signal: raw.into()
                }),
            "{raw} must be refused"
        );
    }
    Ok(())
}

#[test]
fn validation_refuses_an_unknown_wake_signal() -> Result<()> {
    let mut entries = defaults()?;
    entries[1].wake.signals.push(WakeSignal("eval.finished".into()));
    let refusal = validate(&entries, &catalog()).err();
    ensure!(
        refusal
            == Some(AgentRefusal::UnknownSignal {
                agent: entries[1].name.clone(),
                signal: "eval.finished".into()
            }),
        "{refusal:?}"
    );
    ensure!(refusal.as_ref().map(AgentRefusal::code) == Some("unknown_signal"));
    Ok(())
}

#[test]
fn monitor_templates_revise_applies_rolls_back_and_refuses_invalid() -> Result<()> {
    // Guard: `validate_shape` checks every template (the configure check) on the revise path.
    let fixture = parse(include_str!("../routing_tests/advisor_profile.json"))?;
    // The shipped Advisor carries the fixture's full set, so revise to its first template alone.
    let templates = fixture[0].monitor_templates[..1].to_vec();
    ensure!(!templates.is_empty(), "fixture carries templates");
    let db = seeded()?;
    let before = store::active(&db, RUN)?.ok_or_else(|| anyhow::anyhow!("no active"))?;
    let before = before.agents.into_iter().find(|e| e.name == "advisor").map(|e| e.monitor_templates);
    ensure!(before.as_ref() != Some(&templates), "the revision must change the templates");
    let revise = |templates: Vec<MonitorTemplate>| AgentReviseRequest {
        agent: "advisor".into(),
        revision: AgentRevision::MonitorTemplates(templates),
        reason: "watch launches".into(),
    };
    let mut broken = templates.clone();
    broken[0].spec["condition"]["type"] = "new_bset".into();
    let outcome = agent_revise(&db, RUN, &ChangeActor::User, &revise(broken), &catalog())?;
    ensure!(
        matches!(refused(outcome), Some(AgentRefusal::InvalidMonitorTemplate { ref agent, .. }) if agent == "advisor"),
        "an invalid template must be refused"
    );
    ensure!(store::begin_turn(&db, RUN, "t1")? == 1, "a refused template stages nothing");

    let outcome = agent_revise(&db, RUN, &ChangeActor::User, &revise(templates.clone()), &catalog())?;
    ensure!(refused(outcome).is_none());
    ensure!(store::begin_turn(&db, RUN, "t2")? == 2);
    let advisor_templates = |db: &Connection| -> Result<Option<Vec<MonitorTemplate>>> {
        let active = store::active(db, RUN)?.ok_or_else(|| anyhow::anyhow!("no active"))?;
        Ok(active.agents.into_iter().find(|e| e.name == "advisor").map(|e| e.monitor_templates))
    };
    ensure!(advisor_templates(&db)? == Some(templates));

    let rollback = AgentRollbackRequest { reason: "undo".into() };
    agent_rollback(&db, RUN, &ChangeActor::User, &rollback, &catalog())?;
    ensure!(store::begin_turn(&db, RUN, "t3")? == 3);
    ensure!(advisor_templates(&db)? == before, "rollback restores the earlier templates");
    Ok(())
}

#[test]
fn monitor_authority_matches_default_grants_and_refuses_contradictions() -> Result<()> {
    let agents = defaults()?;
    let authority_of = |name: &str| {
        agents.iter().find(|entry| entry.name == name).map(AgentEntry::monitor_authority)
    };
    assert_eq!(authority_of("manager"), Some(MonitorAuthority::CrossAgent));
    assert_eq!(authority_of("advisor"), Some(MonitorAuthority::OwnOnly));
    assert_eq!(authority_of("visualizer"), Some(MonitorAuthority::OwnOnly));

    let mut no_cross_tool = defaults()?;
    no_cross_tool[0].tools = vec!["notify_user".into(), "monitor_list".into()];
    assert_eq!(
        validate(&no_cross_tool, &catalog()),
        Err(AgentRefusal::ContradictoryMonitorGrant {
            agent: "manager".into(),
            stage: "profile_validation",
            cause: "manage_monitors_true_without_cross_agent_tool".into(),
        })
    );

    let mut templates_without_create = defaults()?;
    templates_without_create[1].tools.retain(|tool| tool != "monitor_create");
    assert_eq!(
        validate(&templates_without_create, &catalog()),
        Err(AgentRefusal::ContradictoryMonitorGrant {
            agent: "advisor".into(),
            stage: "profile_validation",
            cause: "monitor_templates_without_monitor_create".into(),
        })
    );
    Ok(())
}
