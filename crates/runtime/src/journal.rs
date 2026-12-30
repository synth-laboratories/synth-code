use crate::domain_refusal::DomainRefusalCode;
use crate::files::Action;
pub use crate::protocol::{Command, Fact, Request};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, RUN_STARTED, SubjectId};
use anyhow::{Context, Result, bail, ensure};
use engine_core::lifecycle::EffectPhase;
use engine_core::lifecycle::Run as RunLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;
use crate::journal_reply::CommandReply;
use serde_json::json;
use std::path::Path;

#[path = "journal_read.rs"]
mod read_dispatch;
pub(crate) use read_dispatch::{is_read, pinned_original, read};

const MAX_IDENTIFIER_BYTES: usize = 96;

pub(crate) fn identifier(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= MAX_IDENTIFIER_BYTES
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
}
#[path = "journal_schema.rs"]
mod schema;
#[cfg(test)]
use schema::initialize;
pub use schema::open;
#[cfg(test)]
pub(crate) fn append_test_fact(
    tx: &Transaction,
    run: &str,
    kind: &str,
    cause: i64,
    payload: impl Serialize,
) -> Result<i64> {
    append_explicit(
        tx,
        run,
        kind,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("fixture"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )
}

pub(crate) fn append_explicit(
    tx: &Transaction,
    run: &str,
    kind: &str,
    cause: i64,
    payload: impl Serialize,
    metadata: FactMetadata<'_>,
) -> Result<i64> {
    // Existing producers wrote serde_json's canonical map order, including inside
    // nested objects. Normalize typed payloads the same way at the wire boundary.
    let canonical = crate::provider_receipt::canonical(&payload)?;
    let raw = canonical.get();
    // The private, in-memory cursor participates in transaction and savepoint rollback.
    let previous = tx
        .query_row(
            "UPDATE temp.journal_cursors SET seq=seq+1 WHERE run=? RETURNING seq",
            [run],
            |r| r.get::<_, i64>(0),
        )
        .optional()?;
    let seq = match previous {
        Some(seq) => seq,
        None => tx.query_row(
            "INSERT INTO temp.journal_cursors SELECT ?,COALESCE(MAX(seq),0)+1 FROM events
             WHERE run=? RETURNING seq",
            [run, run],
            |r| r.get(0),
        )?,
    };
    let code = DomainRefusalCode::InvalidCause;
    if seq == 1 {
        ensure!(
            cause == 0,
            code.signed(Some(run), "start_cause_eq", 0, cause)
        );
    } else {
        ensure!(
            cause > 0,
            code.signed(Some(run), "event_cause_gte", 1, cause)
        );
        ensure!(
            cause < seq,
            code.signed(Some(run), "event_cause_lt_next_seq", seq, cause)
        );
    }
    tx.execute(
        "INSERT INTO events VALUES(?,?,?,?,?)",
        params![run, seq, kind, cause, raw],
    )?;
    tx.execute(
        "INSERT INTO event_time VALUES(?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        params![run, seq],
    )?;
    crate::stream::stamp(tx, run, seq, cause, kind, raw, &metadata)?;
    metadata.insert(tx, run, seq)?;
    crate::history::record(
        tx,
        crate::history::Fact {
            run,
            seq: u64::try_from(seq)?,
            kind,
            turn: metadata.turn,
            payload: raw,
        },
    )?;
    crate::composition::fire(tx, run, kind, seq, raw)?;
    Ok(seq)
}
pub(crate) fn validate_run_id(run: &str) -> Result<()> {
    let run_bytes = run.len();
    let code = DomainRefusalCode::InvalidRun;
    ensure!(
        (1..=MAX_IDENTIFIER_BYTES).contains(&run_bytes),
        code.range(
            None,
            "run_identifier_bytes",
            1,
            MAX_IDENTIFIER_BYTES as u64,
            run_bytes as u64
        )
    );
    ensure!(
        identifier(run),
        code.required(None, "run_identifier_format")
    );
    Ok(())
}

fn validate_run(db: &Connection, request: &Request) -> Result<()> {
    let run = request.run.as_str();
    validate_run_id(run)?;
    validate_run_exists(db, request)?;
    validate_run_policy(db, request)
}

fn validate_run_exists(db: &Connection, request: &Request) -> Result<()> {
    let run = request.run.as_str();
    if !matches!(&request.command, Command::Start | Command::Describe) {
        ensure!(
            db.query_row(
                "SELECT EXISTS(SELECT 1 FROM runs WHERE run=?)",
                [run],
                |r| r.get::<_, bool>(0)
            )?,
            DomainRefusalCode::UnknownRun.required(Some(run), "run_exists")
        );
    }
    Ok(())
}

pub(crate) fn validate_run_policy(db: &Connection, request: &Request) -> Result<()> {
    let run = request.run.as_str();
    if db.query_row(
        "SELECT EXISTS(SELECT 1 FROM endings WHERE run=?)",
        [run],
        |r| r.get::<_, bool>(0),
    )? {
        let ok = match &request.command {
            Command::GetInput { .. }
            | Command::GetInputResult { .. }
            | Command::ReadBlob { .. }
            | Command::Viewer { .. }
            | Command::Watch { .. }
            | Command::PreviewTrigger { .. }
            | Command::Composition { .. }
            | Command::Events { .. }
            | Command::Acknowledge { .. }
            | Command::Start
            | Command::Fork { .. }
            | Command::ProjectHistory
            | Command::Snapshot { .. }
            | Command::OwnerView { .. }
            | Command::Plan
            | Command::ExtraFolder
            | Command::MonitorControlStatus { .. }
            | Command::MonitorControlIdentity { .. }
            | Command::AutomationList
            | Command::ApprovalsList { .. }
            | Command::PanelsStanding
            | Command::AutoApproveReport
            | Command::InlineViews
            | Command::McpResults { .. }
            | Command::ActiveNodes
            | Command::HillclimbResults { .. }
            | Command::Trace { .. }
            | Command::Preview { .. }
            | Command::CommandLog { .. }
            | Command::Documents { .. }
            | Command::Playbook { .. } // lane:playbook2
            | Command::ModelList(_)
            | Command::ModelInspect(_)
            | Command::Read { .. } => true,
            Command::SideAngel { request } => crate::side_angel::after_end(request),
            Command::Portal(req) => req.read_only(),
            Command::UiManage(_)
            | Command::AgentUiOwner(_)
            | Command::SourceSnapshot(_)
            | Command::SourceEvents(_)
            | Command::SourceViewer(_) => true,
            Command::Turn { id, .. } => db.query_row(
                "SELECT EXISTS(SELECT 1 FROM turns WHERE run=? AND id=?)",
                params![run, id],
                |r| r.get(0),
            )?,
            Command::Execute { effect } => db.query_row(
                "SELECT EXISTS(SELECT 1 FROM effects WHERE run=? AND id=? AND phase IN (?,?,?,?))",
                params![
                    run,
                    effect,
                    EffectPhase::Dispatching.as_str(),
                    EffectPhase::InDoubt.as_str(),
                    EffectPhase::Succeeded.as_str(),
                    EffectPhase::Refused.as_str()
                ],
                |r| r.get(0),
            )?,
            _ => false,
        };
        ensure!(
            ok,
            DomainRefusalCode::RunEnded.required(Some(run), "run_accepts_command")
        );
    }
    let research = (
        "research",
        DomainRefusalCode::PluginResearchUnavailable,
        "research_plugin_enabled",
    );
    let swarms = (
        "swarms",
        DomainRefusalCode::PluginSwarmsUnavailable,
        "swarms_plugin_enabled",
    );
    let capability = match &request.command {
        Command::Assess { .. } => Some(research),
        Command::Turn { role, .. } if role == "swarm-dispatch" => Some(swarms),
        Command::Record {
            kind: Fact::SwarmRequest | Fact::SwarmResult,
            ..
        } => Some(swarms),
        _ => None,
    };
    if let Some((name, code, check)) = capability {
        ensure!(
            crate::profiles::enabled(db, run, name)?,
            code.required(Some(run), check)
        );
    }
    Ok(())
}

pub fn is_batchable(request: &Request) -> bool {
    request.viewer.is_none() && matches!(&request.command, Command::Start | Command::Record { .. })
}

#[derive(Debug, PartialEq, serde::Serialize)]
pub(crate) struct AppendReceipt {
    pub(crate) seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    run: Option<String>,
}

pub(crate) fn append_request(tx: &Transaction, request: Request) -> Result<AppendReceipt> {
    validate_run(tx, &request)?;
    let run = request.run.as_str();
    let value = match request.command {
        Command::Start => {
            if tx.execute("INSERT OR IGNORE INTO runs VALUES(?)", [run])? == 1 {
                tx.execute(
                    "INSERT INTO run_state VALUES(?,?)",
                    params![run, RunLifecycle::Active.phase()],
                )?;
                append_explicit(
                    tx,
                    run,
                    RUN_STARTED,
                    0,
                    json!({"protocol": 2}),
                    FactMetadata {
                        actor: ActorRef::Owner,
                        cause: CauseRef::System("run_start_requested"),
                        subject: SubjectId::Run(run),
                        turn: None,
                        kind_version: 1,
                    },
                )?;
            }
            AppendReceipt {
                run: Some(run.to_owned()),
                seq: 1,
            }
        }
        Command::Record {
            id,
            kind,
            cause,
            summary,
        } => {
            ensure!(
                !crate::input_queue::owns_id(tx, run, &id)?,
                DomainRefusalCode::IdentityConflict.required(Some(run), "fact_id_available")
            );
            let code = DomainRefusalCode::InvalidFact;
            ensure!(identifier(&id), code.required(Some(run), "fact_identifier"));
            let bytes = summary.len() as u64;
            ensure!(
                (1..=2048).contains(&bytes),
                code.range(Some(run), "fact_summary_bytes", 1, 2048, bytes)
            );
            let key = serde_json::to_string(&(&kind, cause, &summary))?;
            let existing: Option<(String, i64)> = tx
                .query_row(
                    "SELECT input,seq FROM facts WHERE run=? AND id=?",
                    params![run, id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let seq = if let Some((old, seq)) = existing {
                ensure!(
                    old == key,
                    DomainRefusalCode::IdentityConflict
                        .required(Some(run), "fact_matches_previous")
                );
                seq
            } else {
                let seq = crate::surface::native::append(
                    tx,
                    run,
                    crate::surface::native::record_kind(&kind),
                    cause,
                    json!({"id":id,"summary":summary}),
                    ActorRef::Owner,
                    None,
                )?;
                tx.execute(
                    "INSERT INTO facts VALUES(?,?,?,?)",
                    params![run, id, key, seq],
                )?;
                seq
            };
            AppendReceipt { run: None, seq }
        }
        _ => bail!("unexpected_batch_dispatch"),
    };
    Ok(value)
}

/// Effect commands whose external step runs on a blocking effect worker.
pub(crate) fn is_effect(request: &Request) -> bool {
    matches!(
        request.command,
        Command::RexOpenView { .. } | Command::RexLookupView { .. } | Command::Execute { .. }
    )
}

/// Commits an effect command's writer-side transitions and returns the external work, if any.
pub(crate) fn begin_effect(
    db: &mut Connection,
    request: Request,
    notify_commit: impl Fn(),
) -> Result<crate::effect_worker::Step> {
    let run = request.run.as_str();
    validate_run_id(run)?;
    ensure!(is_effect(&request), "unexpected_effect_dispatch");
    validate_run_exists(db, &request)?;
    validate_run_policy(db, &request)?;
    if let Command::Execute { effect } = &request.command {
        let step = crate::effect_delivery::execute(db, run, effect, &notify_commit)?;
        return Ok(crate::effect_worker::Step::file(step));
    }
    let step = match request.command {
        Command::RexOpenView {
            effect_id,
            source_id,
            view_id,
            session_id,
            parent_block_id,
            expected_label,
            revision,
            trial,
        } => {
            let directory = db
                .path()
                .and_then(|file| Path::new(file).parent())
                .context("journal_directory_required")?
                .to_path_buf();
            let target = crate::rex_custody::SourceView {
                source_id: source_id.as_str().to_owned(),
                view_id: view_id.as_str().to_owned(),
                session_id,
                parent_block_id,
                expected_label,
                revision,
                trial,
            };
            crate::rex_custody::delivery::open(
                db,
                &directory,
                run,
                &effect_id,
                target,
                |database, scope| {
                    ensure!(
                        scope.source == source_id.as_str() && scope.view_id == view_id.as_str(),
                        "rex_grant_scope_changed"
                    );
                    crate::surface::grant_view(
                        database,
                        run,
                        crate::surface::ViewGrant {
                            id: scope.id.to_owned(),
                            digest: scope.digest.to_owned(),
                            source: source_id,
                            view_id,
                            revoke: false,
                        },
                    )?;
                    Ok(())
                },
                &notify_commit,
            )?
        }
        Command::RexLookupView { effect_id } => {
            crate::rex_custody::delivery::lookup(db, run, &effect_id)?
        }
        _ => bail!("unexpected_effect_dispatch"),
    };
    Ok(crate::effect_worker::Step::rex(step))
}

pub fn apply_writer(
    db: &mut Connection,
    request: Request,
    surfaces: &crate::surface::Feed,
) -> Result<crate::journal_reply::CommandReply> {
    apply_writer_with_checked_denial(db, request, surfaces, None)
}

pub(crate) fn apply_writer_with_checked_denial(
    db: &mut Connection,
    request: Request,
    surfaces: &crate::surface::Feed,
    observed: Option<&crate::core_eligibility::CheckedDenial>,
) -> Result<crate::journal_reply::CommandReply> {
    let run = request.run.as_str();
    validate_run_id(run)?;
    ensure!(
        !is_read(&request) && !is_batchable(&request) && !is_effect(&request),
        "unexpected_writer_dispatch"
    );
    validate_run_exists(db, &request)?;
    if let Some(operation) = crate::hillclimb::operation(&request.command) {
        return CommandReply::encoded(&crate::hillclimb::apply(
            db,
            run,
            operation,
            &request.command,
        )?);
    }
    if let Command::End { id, cancel } = &request.command {
        return Ok(CommandReply::from(crate::lifecycle::end(
            db, run, id, *cancel,
        )?));
    }
    match request.command {
        Command::SubmitInput(crate::protocol::OwnerInput { submission, sender, research_revision, research_sample }) => {
            if submission.target.0 != "core" { crate::edition::require_for_run(db, run, crate::edition::EditionFeature::Subagents)?; } // lane:pubedition: side targets need the subagents pack in public
            let receipt = crate::input_queue::submit_checked(
                db, run, submission, sender, observed, research_revision, research_sample,
            )?;
            return Ok(CommandReply::from(receipt));
        }
        Command::GiveInput { id } => {
            return Ok(CommandReply::from(crate::input_queue::give(db, run, &id)?));
        }
        Command::WithdrawInput { id } => {
            return Ok(CommandReply::from(crate::input_queue::withdraw(
                db, run, &id,
            )?));
        }
        _ => (),
    }
    if let Command::MonitorControl(control) = &request.command {
        return crate::monitor_control::apply(db, &request, control);
    }
    if let Command::AutomationControl(control) = &request.command {
        use crate::wakes::ticker::{Observe, SystemObserver};
        return crate::automations::control::apply(db, &request, control, SystemObserver.observed_ms());
    }
    if let Command::AutomationLink(link) = &request.command {
        use crate::wakes::ticker::{Observe, SystemObserver};
        return crate::automations::control::link(db, &request, link, SystemObserver.observed_ms());
    }
    if let Command::WakeFireNow { role, key } = &request.command {
        validate_run_policy(db, &request)?;
        use crate::wakes::ticker::{Observe, SystemObserver};
        let target_role = role
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("core");
        let target_key = key
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty());
        let tx = db.transaction()?;
        let receipt =
            crate::wakes::fire_now(&tx, run, target_role, target_key, SystemObserver.observed_ms())?;
        tx.commit()?;
        return Ok(CommandReply::from(receipt));
    }
    if let Command::JobLaunchBind(bind) = &request.command {
        return crate::job_launch_custody::bind(db, &request, bind);
    }
    if let Command::JobLaunchSettle(settle) = &request.command {
        return crate::job_launch_custody::settle(db, &request, settle);
    }
    if let Command::JobStopRefused(refused) = &request.command {
        return crate::job_stop_refusal::record(db, &request, refused);
    }
    if let Command::MemoryRecord(memory) = &request.command {
        return crate::memory_record::record(db, &request, memory);
    }
    if let Command::PluginAccessRevoked(revoked) = &request.command {
        return crate::plugin_revocation::record(db, &request, revoked);
    }
    validate_run_policy(db, &request)?;
    if let Command::GlyphRegister(glyph) = &request.command { return crate::glyph_bridge::register_op::handle(db, run, glyph); } // lane:glyph2
    if let Command::GlyphViewIntentRecord(intent) = &request.command { return crate::glyph_bridge::view_intent_op::record(db, run, intent); } // SYN-6551
    if let Command::GlyphViewIntentResolve(resolution) = &request.command { return crate::glyph_bridge::view_intent_op::resolve(db, run, resolution); } // SYN-6551
    if let Command::MemoryReadRecord(read) = &request.command { return crate::memory_read_op::handle(db, run, read); } // SYN-6247
    if let Command::SideAngel { request: operation } = &request.command {
        ensure!(request.viewer.is_none(), "owner_required");
        return crate::side_angel::handle(db, run, operation);
    }
    if let Command::McpEventRecord(event) = &request.command { return crate::mcp_bridge::events::handle(db, run, event); }
    if let Command::EvidenceBind(bind) = &request.command { return crate::agent_tools::evidence_bind_op::handle(db, run, bind); } // SYN-6492
    if crate::surface::is_command(&request.command) {
        return crate::surface::write(db, run, request.command, surfaces);
    }
    match request.command {
        Command::RexCloseView { effect_id } => {
            return CommandReply::encoded(&crate::rex_custody::delivery::close(
                db, run, &effect_id,
            )?);
        }
        Command::Revise { edit } => {
            return Ok(CommandReply::from(crate::documents::revise(
                db, run, edit,
            )?));
        }
        Command::Steer {
            id,
            operation,
            message,
            sender,
        } => return crate::turn_settlement::steer(db, run, &id, &operation, &message, sender),
        Command::Cancel { id } => return crate::turn_settlement::cancel(db, run, &id),
        Command::PutInputBlob { text } => {
            return Ok(CommandReply::from(crate::input_queue::put_blob(
                db, run, &text,
            )?));
        }
        Command::ResolveProviderApproval {
            id,
            request,
            decision,
        } => {
            return Ok(CommandReply::from(crate::provider_approval::resolve(
                db, run, &id, request, decision,
            )?));
        }
        Command::ResumeProvider { provider } => {
            return crate::turn_settlement::resume_provider(db, run, &provider);
        }
        Command::Viewer { id, digest, revoke } => {
            return crate::stream::viewer(db, run, &id, &digest, revoke);
        }
        Command::Fork { into } => {
            return CommandReply::encoded(&crate::turn_conversation::forked::fork(db, run, &into)?);
        }
        Command::ProjectHistory => {
            ensure!(request.viewer.is_none(), "owner_required");
            return crate::turn_conversation::forked::project::history(db, run);
        }
        Command::ProjectContinue { sha256, pages } => {
            ensure!(request.viewer.is_none(), "owner_required");
            return CommandReply::encoded(&crate::turn_conversation::forked::project::receive(db, run, sha256, pages)?);
        }
        Command::Resume => return Ok(CommandReply::from(crate::advice::resume(db, run)?)),
        Command::Acknowledge { notice } => {
            return Ok(CommandReply::from(crate::advice::acknowledge(
                db, run, notice,
            )?));
        }
        Command::Checkpoint {
            id,
            through,
            summary,
            apply_effort,
        } => {
            ensure!(request.viewer.is_none(), "owner_required");
            return crate::stream::checkpoint(db, run, &id, through, &summary, apply_effort.as_ref());
        }

        Command::Spawn {
            id,
            parent,
            kind,
            goal,
        } => {
            return Ok(CommandReply::from(crate::topology::spawn(
                db, run, &id, &parent, kind, &goal,
            )?));
        }
        Command::Close { id, cancel, result } => {
            return Ok(CommandReply::from(crate::topology::close(
                db, run, &id, cancel, &result,
            )?));
        }
        Command::Assess {
            id,
            constraint,
            pair,
        } => {
            return Ok(CommandReply::from(crate::research::assess(
                db, run, &id, constraint, pair,
            )?));
        }
        Command::Configure {
            profile,
            expected_revision,
            initial_side_models,
            initial_core_model,
        } => {
            let receipt = if initial_side_models.is_empty() && initial_core_model.is_none() {
                crate::profiles::configure(db, run, profile, expected_revision.as_deref())?
            } else {
                crate::profiles::configure_with_initial_models(
                    db, run, profile, expected_revision.as_deref(),
                    crate::profiles::InitialModels {
                        core: initial_core_model.as_ref(),
                        side: &initial_side_models,
                    },
                )?
            };
            return Ok(CommandReply::from(receipt));
        }
        Command::SetModel {
            bind_provider,
            role,
            provider,
            model,
            effort,
            mode,
        } => {
            crate::models::admit_mode(run, provider, model.as_deref(), mode)?;
            return CommandReply::encoded(&crate::models::set_target(
                db,
                run,
                &role,
                provider,
                model.as_deref(),
                effort.as_deref(),
                bind_provider,
            )?);
        }
        Command::SetSettingsApply { role, compact } => {
            ensure!(request.viewer.is_none(), "owner_required");
            if let Some(target) = compact {
                ensure!(role == "core", "owner_core_required");
                let seq = target.request(db, run)?;
                return CommandReply::encoded(&serde_json::json!({"role":role, "requested_seq":seq}));
            }
            return CommandReply::encoded(&crate::settings_boundary::apply_now(db, run, &role)?);
        }
        Command::SetServiceTier {
            role,
            provider,
            model,
            tier,
        } => {
            return CommandReply::encoded(&crate::models::set_service_tier(
                db, run, &role, provider, &model, &tier,
            )?);
        }
        Command::ModelSelect(selection) => {
            return CommandReply::encoded(&crate::models::catalog_select(db, run, &selection)?);
        }
        Command::Turn { id, role, cause } => {
            return Ok(CommandReply::from(crate::roles::turn(
                db, run, &id, &role, cause,
            )?));
        }
        _ => (),
    }
    let tx = db.transaction()?;
    #[cfg(feature = "qualification")]
    let approving = matches!(request.command, Command::Approve { .. });
    // SYN-6659: a grant goes in force, a clear takes effect, and a new owner card meets the
    // grants only once this transaction commits.
    let proposing = matches!(request.command, Command::Propose { .. });
    let mut cleared = None;
    let mut granted = None;
    let result = match request.command {
        Command::Plan => CommandReply::encoded(&crate::agent_tools::plan::latest(&tx, run)?)?,
        Command::SetGoal { goal, expected_revision } => CommandReply::encoded(
            &crate::agent_tools::plan::set_goal(&tx, run, &goal, expected_revision)?,
        )?,
        Command::ReviewDecisionOpen(binding) => {
            let cause = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
            let binding_seq = crate::handoff_decision::bind(&tx, run, cause, &binding)?;
            CommandReply::encoded(&serde_json::json!({"binding_seq": binding_seq}))?
        }
        Command::ReplayWorkflow { machine, revision, event } => {
            CommandReply::encoded(&crate::composition::replay_workflow(&tx, run, &machine, &revision, event)?)?
        }
        Command::BindWorkflow { workspace, machine, revision, active } => CommandReply::encoded(
            &crate::composition::bind_workflow(&tx, run, &workspace, &machine, &revision, active)?,
        )?,
        Command::Watch { .. }
        | Command::Viewer { .. }
        | Command::Resume
        | Command::Fork { .. }
        | Command::ProjectHistory
        | Command::ProjectContinue { .. }
        | Command::Acknowledge { .. }
        | Command::Events { .. }
        | Command::Checkpoint { .. }
        | Command::PreviewTrigger { .. }
            | Command::Composition { .. } => bail!("unexpected_dispatch"),

        Command::Spawn { .. }
        | Command::Close { .. }
        | Command::Assess { .. }
        | Command::HillclimbCampaign(_)
        | Command::HillclimbCandidate(_)
        | Command::HillclimbGrade(_)
        | Command::CoreIntent(_)
        | Command::Configure { .. }
        | Command::SetModel { .. }
        | Command::SetSettingsApply { .. }
        | Command::SetServiceTier { .. }
        | Command::ModelList(_)
        | Command::ModelInspect(_)
        | Command::ModelSelect(_)
        | Command::Turn { .. }
        | Command::SubmitInput(_)
        | Command::GetInput { .. }
        | Command::GetInputResult { .. }
        | Command::WithdrawInput { .. }
        | Command::GiveInput { .. }
        | Command::PutInputBlob { .. }
        | Command::Revise { .. }
        | Command::Documents { .. }
        | Command::Playbook { .. } // lane:playbook2
        | Command::Cancel { .. }
        | Command::TurnLive { .. }
        | Command::ReadBlob { .. }
        | Command::ResolveProviderApproval { .. }
        | Command::Steer { .. }
        | Command::End { .. }
        | Command::RexOpenView { .. }
        | Command::RexLookupView { .. }
        | Command::RexCloseView { .. }
        | Command::JobLaunchBind(_)
        | Command::JobLaunchSettle(_)
        | Command::JobStopRefused(_)
        | Command::MemoryRecord(_)
        | Command::PluginAccessRevoked(_)
        | Command::SourceRegister(_)
        | Command::GlyphRegister(_) // lane:glyph2
        | Command::GlyphViewIntentRecord(_) // SYN-6551
        | Command::GlyphViewIntentResolve(_) // SYN-6551
        | Command::EvidenceBind(_) // SYN-6492
        | Command::MemoryReadRecord(_) // SYN-6247
        | Command::McpEventRecord(_)
        | Command::SideAngel { .. }
        | Command::SourceFact(_)
        | Command::SourceFrame(_)
        | Command::SourceHealth(_)
        | Command::SourceSnapshot(_)
        | Command::SourceViewer(_)
        | Command::SourceEvents(_)
        | Command::Portal(_)
        | Command::UiManage(_)
            | Command::AgentUiOwner(_)
        | Command::Snapshot { .. }
        | Command::OwnerView { .. }
        | Command::ExtraFolder
        | Command::ApprovalsList { .. }
        | Command::PanelsStanding
            | Command::AutoApproveReport
        | Command::InlineViews
        | Command::McpResults { .. }
        | Command::BuildWakeAuthority { .. }
        | Command::MonitorControl(_)
        | Command::MonitorControlStatus { .. }
        | Command::MonitorControlIdentity { .. }
        | Command::AutomationList
        | Command::AutomationControl(_)
        | Command::AutomationLink(_)
        | Command::WakeFireNow { .. }
        | Command::ActiveNodes
        | Command::HillclimbResults { .. }
        | Command::ResumeProvider { .. }
        | Command::BoxPlan { .. }
        | Command::BoxStart { .. }
        | Command::BoxChanges
        | Command::BoxChange { .. }
        | Command::BoxCheck { .. }
        | Command::BoxCopyBack { .. }
        | Command::BoxAgent(_)
        | Command::Describe => {
            bail!("unexpected_dispatch")
        }
        Command::Start
        | Command::Record { .. }
        | Command::Trace { .. }
        | Command::Preview { .. }
        | Command::CommandLog { .. } => bail!("unexpected_dispatch"),
        Command::Read { .. } => bail!("unexpected_dispatch"),
        Command::Propose {
            cause,
            action,
            before,
            effect,
            name,
            content,
        } => {
            let reserved: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM edit_inputs WHERE run=? AND id=?)",
                params![run, effect],
                |r| r.get(0),
            )?;
            ensure!(
                !reserved,
                DomainRefusalCode::IdentityReservedForEdit
                    .required(Some(run), "effect_identity_unreserved")
            );
            CommandReply::encoded(&crate::effect_delivery::propose(
                &tx,
                run,
                ProposalInput {
                    cause: cause.unwrap_or(1),
                    origin: crate::effect_delivery::ProposalOrigin::Owner,
                    action,
                    before,
                    effect,
                    name,
                    content,
                },
            )?)?
        }
        Command::McpFollow(follow) => CommandReply::encoded(&crate::mcp_bridge::follow::propose(&tx, run, follow)?)?,
        Command::EditRequest {
            id,
            name,
            instruction,
            create,
            expected,
            cause,
        } => {
            let code = DomainRefusalCode::InvalidEditRequest;
            ensure!(identifier(&id), code.required(Some(run), "edit_identifier"));
            crate::files::validate_target(&name, code, Some(run))?;
            code.text(Some(run), "edit_instruction_bytes", &instruction, 1000)?;
            if let Some((prior_name,prior_instruction,prior_create,digest,seq))=tx.query_row("SELECT name,instruction,is_create,digest,seq FROM edit_inputs WHERE run=? AND id=?",params![run,id],|r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,bool>(2)?,r.get::<_,Option<String>>(3)?,r.get::<_,i64>(4)?))).optional()?{
                ensure!(expected.is_none() || expected==digest,DomainRefusalCode::EditSourceRevisionConflict.required(Some(run), "edit_source_revision_matches"));
                let original_cause:i64=tx.query_row("SELECT cause FROM events WHERE run=? AND seq=?",params![run,seq],|r|r.get(0))?;
                ensure!(original_cause==cause.unwrap_or(1),DomainRefusalCode::EditIdentityConflict.signed(Some(run), "edit_cause_eq", original_cause, cause.unwrap_or(1)));
                ensure!(prior_name==name && prior_instruction==instruction && prior_create==create,DomainRefusalCode::EditIdentityConflict.required(Some(run), "edit_request_matches_previous"));
                CommandReply::from(EditRequestReceipt{seq,before:digest})
            }else{
                let occupied:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM effects WHERE run=?1 AND id=?2 UNION ALL SELECT 1 FROM turns WHERE run=?1 AND id=?2)",params![run,id],|r|r.get(0))?;
                ensure!(!occupied && !crate::input_queue::owns_id(&tx, run, &id)?,DomainRefusalCode::EditIdentityConflict.required(Some(run), "edit_identity_unoccupied"));
                let (original,digest)=if create{
                    crate::files::absent(&name)?;
                    (String::new(),None)
                }else{
                    let file=crate::files::read(&name)?;
                    (file.content, Some(file.sha256))
                };
                ensure!(expected.is_none() || expected==digest,DomainRefusalCode::EditSourceRevisionConflict.required(Some(run), "edit_source_revision_matches"));
                let seq = crate::file_edit_facts::propose(
                    &tx,
                    run,
                    cause.unwrap_or(1),
                    crate::file_edit_facts::EditProposal {
                        id: &id,
                        target: &name,
                        before: digest.as_deref(),
                        instruction: &instruction,
                        create,
                    },
                )?;
                tx.execute("INSERT INTO edit_inputs VALUES(?,?,?,?,?,?,?,?)",params![run,id,name,instruction,create,original,digest,seq])?;
                CommandReply::from(EditRequestReceipt{seq,before:digest})
            }
        }
        Command::Deny { effect, digest } => {
            let (receipt, wake) = crate::effect_delivery::deny(&tx, run, &effect, &digest)?;
            tx.commit()?;
            // The woken step turn re-reads the journal: wake only after the commit.
            if let Some(wake) = wake {
                wake.wake();
            }
            return Ok(CommandReply::from(receipt));
        }
        Command::Defer { effect, digest } => {
            let (receipt, wake) = crate::effect_delivery::defer::defer(&tx, run, &effect, &digest)?;
            tx.commit()?;
            if let Some(wake) = wake {
                wake.wake();
            }
            return Ok(CommandReply::from(receipt));
        }
        Command::Approve { effect, digest, scope } => {
            let approved = match crate::effect_delivery::approve(&tx, run, &effect, &digest) {
                Ok(approved) => approved,
                Err(refusal) => {
                    // The approve wrote nothing; journal why it was refused, then refuse as before.
                    crate::effect_delivery::supersede::record_refused_approval(&tx, run, &effect, &digest)?;
                    tx.commit()?;
                    return Err(refusal);
                }
            };
            let grant = crate::approval_grants::record(&tx, run, &effect, scope)?;
            let reply = CommandReply::encoded(&Approved {
                approved,
                grant: grant.as_ref().map(crate::approval_grants::Recorded::view),
            })?;
            granted = grant;
            reply
        }
        Command::ClearGrants { grant } => {
            let ended = crate::approval_grants::clear(&tx, run, grant)?;
            let reply = CommandReply::encoded(&ended)?;
            cleared = Some(ended);
            reply
        }
        Command::FolderAdd { path } => CommandReply::encoded(&crate::extra_folder::grant(&tx, run, &path)?)?,
        Command::FolderRemove => CommandReply::encoded(&crate::extra_folder::remove(&tx, run)?)?,
        Command::Execute { .. } => bail!("unexpected_effect_dispatch"),
    };
    tx.commit()?;
    let drain = proposing || granted.is_some();
    if let Some(grant) = granted {
        crate::approval_grants::activate(run, grant);
    }
    if let Some(cleared) = cleared {
        crate::approval_grants::deactivate(run, &cleared);
    }
    if drain {
        crate::approval_grants::nudge(run);
    }
    #[cfg(feature = "qualification")]
    if approving {
        qualification_exit_after_approved();
    }
    Ok(result)
}

/// The reply to `approve`: the approval, and the grant it set when its scope was wider.
#[derive(serde::Serialize)]
struct Approved<'a> {
    #[serde(flatten)]
    approved: crate::effect_delivery::ApprovalReceipt<'a>,
    #[serde(skip_serializing_if = "Option::is_none")]
    grant: Option<&'a crate::approval_grants::ActiveGrant>,
}

/// Qualification-only fault: exit once `effect.approved` is durable, before any claim.
#[cfg(feature = "qualification")]
fn qualification_exit_after_approved() {
    if std::env::var("SYNTH_CODE_EXIT_AFTER_WRITE").as_deref() == Ok("approved") {
        std::process::exit(76);
    }
}

#[cfg(test)]
#[expect(
    clippy::disallowed_types,
    reason = "tests the complete serialized journal command reply"
)]
pub(crate) fn apply(db: &mut Connection, request: Request) -> Result<serde_json::Value> {
    let reply = if is_read(&request) {
        read(db, request)?
    } else if is_batchable(&request) {
        let tx = db.transaction()?;
        let result = append_request(&tx, request)?;
        tx.commit()?;
        CommandReply::from(result)
    } else if is_effect(&request) {
        let step = begin_effect(db, request, || {})?;
        crate::effect_worker::settle_inline(db, step, &|| {})?
    } else {
        apply_writer(db, request, &crate::surface::Feed::default())?
    };
    Ok(serde_json::to_value(reply)?)
}

/// Receipt for an owner edit request: the proposal fact and the source digest it targets.
#[derive(Serialize)]
pub(crate) struct EditRequestReceipt {
    seq: i64,
    before: Option<String>,
}

/// Owner preview of a proposed effect.
#[derive(Serialize)]
pub(crate) struct EffectPreview {
    pub(crate) effect: String,
    pub(crate) name: String,
    pub(crate) content: String,
    pub(crate) before_content: Option<String>,
    pub(crate) digest: String,
    pub(crate) phase: String,
    /// The effect's `files::Action` (`create`, `memory_adopt`, ...) so a pack can verify the
    /// approved effect is its own kind before applying it.
    pub(crate) action: Option<String>,
    /// Content SHA-256 for a replacement that matches an earlier applied revision of this file.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) restore_sha256: Option<String>,
    /// The settled delivery receipt recorded in `file_actions.output`, when non-null.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) output: Option<Box<serde_json::value::RawValue>>,
    /// Deterministic durable delivery operation id from `effect_delivery`, when present.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) op_id: Option<String>,
    /// Current durable journal cursor of the effect row.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) cursor: Option<u64>,
}

pub struct ProposalInput<'a> {
    pub cause: i64,
    pub origin: crate::effect_delivery::ProposalOrigin<'a>,
    pub action: Action,
    pub before: Option<String>,
    pub effect: String,
    pub name: String,
    pub content: String,
}

#[cfg(test)]
#[path = "routing_tests.rs"]
mod routing_tests;

#[cfg(test)]
#[path = "monitor_control_tests.rs"]
mod monitor_control_tests;

#[cfg(test)]
#[path = "history_tests.rs"]
mod history_tests;

#[cfg(test)]
#[path = "journal_restart_simulation.rs"]
mod restart_simulation;
