//! Read-only command routing. ReaderPool opens each handle in SQLite read-only mode.
use super::{Command, Request, validate_run, validate_run_id};
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, bail, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use crate::journal_reply::CommandReply;
use sha2::{Digest, Sha256};

pub(crate) fn is_read(request: &Request) -> bool {
    request.viewer.is_some()
        || matches!(&request.command, Command::UiManage(operation) if operation.is_read())
        || matches!(
            &request.command,
            Command::Watch { .. }
                | Command::Events { .. }
                | Command::GetInput { .. }
                | Command::GetInputResult { .. }
                | Command::ReadBlob { .. }
                | Command::PreviewTrigger { .. }
                | Command::Composition { .. }
                | Command::SourceSnapshot(_)
                | Command::SourceEvents(_)
                | Command::Snapshot { .. }
                | Command::OwnerView { .. }
                | Command::ExtraFolder
                | Command::MonitorControlStatus { .. }
                | Command::MonitorControlIdentity { .. }
                | Command::AutomationList
                | Command::ApprovalsList { .. }
                | Command::PanelsStanding
                | Command::AutoApproveReport
                | Command::InlineViews
                | Command::McpResults { .. }
                | Command::BuildWakeAuthority { .. }
                | Command::ActiveNodes
                | Command::HillclimbResults { .. }
                | Command::Documents { .. }
                | Command::Playbook { .. } // lane:playbook2
                | Command::Read { .. }
                | Command::Trace { .. }
                | Command::Preview { .. }
                | Command::CommandLog { .. }
                | Command::ModelList(_)
                | Command::ModelInspect(_)
        )
}

pub(crate) fn read(db: &Connection, request: Request) -> Result<CommandReply> {
    let run = request.run.as_str();
    validate_run_id(run)?;
    if let Some(token) = request.viewer.as_deref() {
        return match &request.command {
            Command::Events { after, limit } | Command::Watch { after, limit, .. } => {
                crate::stream::scoped(db, run, token, *after, limit.unwrap_or(50))
            }
            Command::SourceSnapshot(lookup) => {
                let view = lookup.view_id.as_ref().ok_or_else(|| {
                    DomainRefusalCode::ViewerAccessDenied
                        .required(Some(run), "surface_view_required")
                })?;
                crate::surface::authorize_view(db, run, token, &lookup.source, view)?;
                crate::surface::scoped_snapshot(db, run, lookup)
            }
            Command::SourceEvents(events) => {
                crate::surface::authorize_view(db, run, token, &events.source, &events.view_id)?;
                crate::stream::source_page(
                    db,
                    run,
                    events.source.as_str(),
                    events.after,
                    events.limit.unwrap_or(50),
                )
            }
            _ => bail!(
                DomainRefusalCode::ViewerAccessDenied.required(Some(run), "viewer_scoped_read")
            ),
        };
    }
    validate_run(db, &request)?;
    let value = match request.command {
        Command::Watch { after, limit, .. } | Command::Events { after, limit } => {
            return crate::stream::page(db, run, after, limit.unwrap_or(50));
        }
        Command::Documents {
            scope,
            id,
            revision,
            after,
        } => {
            return Ok(CommandReply::from(crate::documents::documents(
                db,
                run,
                &scope,
                id.as_deref(),
                revision,
                &after,
            )?));
        }
        Command::Playbook { agent } => {
            return Ok(CommandReply::from(crate::playbooks::read::history(db, &agent)?)); // lane:playbook2
        }
        Command::PreviewTrigger { machine, event } => {
            return CommandReply::encoded(&crate::composition::preview_trigger(db, run, &machine, event)?);
        }
        Command::Composition { requires } => {
            return Ok(CommandReply::from(crate::composition::active(
                db, run, &requires,
            )?));
        }
        Command::Snapshot { at, before } => return crate::history::reply(db, run, at, before),
        Command::MonitorControlStatus { subscription_id } => {
            return crate::monitor_control::status(db, run, &subscription_id);
        }
        Command::MonitorControlIdentity { monitor_id } => {
            return crate::monitor_control::identity(db, run, &monitor_id);
        }
        Command::AutomationList => {
            use crate::wakes::ticker::{Observe, SystemObserver};
            return crate::automations::projection::list(db, run, SystemObserver.observed_ms());
        }
        Command::BuildWakeAuthority { turn, revision } => {
            return crate::history_authority::build_wake(db, run, &turn, &revision);
        }
        Command::OwnerView { checkpoint_id } => {
            return crate::history_views::read(db, run, checkpoint_id.as_deref());
        }
        Command::AutoApproveReport => return CommandReply::encoded(&crate::auto_approve::report::read(db)?),
        Command::PanelsStanding => {
            return Ok(CommandReply::from(crate::surface::panel_standing::read(db, run)?));
        }
        Command::InlineViews => {
            return Ok(CommandReply::from(crate::surface::inline_data::read(db, run)?));
        }
        Command::McpResults { before, limit } => {
            return Ok(CommandReply::from(crate::mcp_bridge::results::read(db, run, before.as_deref(), limit)?));
        }
        Command::ApprovalsList { after, limit } => {
            return Ok(CommandReply::from(crate::history_views::approvals_list(
                db, run, after, limit,
            )?));
        }
        Command::GetInputResult { id } => {
            return Ok(CommandReply::from(crate::history_views::input_result(
                db, run, &id,
            )?));
        }
        Command::GetInput { id } => {
            return Ok(CommandReply::from(crate::input_queue::get(
                db, run, &id,
            )?));
        }
        Command::HillclimbResults { producer_run } => {
            return Ok(CommandReply::from(crate::campaign_read::read(
                db, run, producer_run.as_deref(),
            )?));
        }
        Command::ActiveNodes => {
            return Ok(CommandReply::from(crate::topology::active_nodes(
                db, run, None,
            )?));
        }
        Command::UiManage(operation) => {
            return Ok(CommandReply::from(crate::surface::observe(
                db,
                run,
                &operation,
                engine_core::view_state::Grant::Owner,
            )?));
        }
        Command::SourceEvents(events) => {
            ensure_owner_source_view(db, run, events.source.as_str(), events.view_id.as_str())?;
            return crate::stream::source_page(
                db,
                run,
                events.source.as_str(),
                events.after,
                events.limit.unwrap_or(50),
            );
        }
        Command::SourceSnapshot(lookup) => {
            if let Some(view_id) = lookup.view_id.as_ref() {
                ensure_owner_source_view(db, run, lookup.source.as_str(), view_id.as_str())?;
            }
            return crate::surface::source_snapshot(db, run, &lookup);
        }
        Command::ReadBlob {
            sha256,
            offset,
            limit,
        } => {
            return Ok(CommandReply::from(crate::blobs::page(
                db, run, &sha256, offset, limit,
            )?));
        }
        Command::ExtraFolder => return CommandReply::encoded(&crate::extra_folder::view(db, run)?),
        Command::Read { name } => return CommandReply::encoded(&crate::files::read(&name)?),
        Command::Trace { after } => {
            ensure!(
                db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM runs WHERE run=?)",
                    [run],
                    |r| r.get::<_, bool>(0)
                )?,
                "unknown_run"
            );
            return Ok(CommandReply::from(crate::stream::trace(
                db, run, after, 100,
            )?));
        }
        Command::CommandLog { job, stream, offset } => {
            return CommandReply::encoded(&crate::command_result::owner_log(db, run, &job, stream, offset)?);
        }
        Command::ModelList(query) => {
            return CommandReply::encoded(&crate::models::catalog_list(db, run, &query)?);
        }
        Command::ModelInspect(query) => {
            return CommandReply::encoded(&crate::models::catalog_inspect(db, run, &query)?);
        }
        Command::Preview { effect } => {
            let (name, content, digest, phase, cursor): (String, String, String, String, u64) = db
                .query_row(
                    "SELECT name,body,digest,phase,cursor FROM effects WHERE run=? AND id=?",
                    params![run, effect],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?
                .ok_or_else(|| {
                    DomainRefusalCode::UnknownEffect.required(Some(run), "effect_exists")
                })?;
            let op_id: Option<String> = db
                .query_row(
                    "SELECT operation FROM effect_delivery WHERE run=? AND id=?",
                    params![run, effect],
                    |r| r.get(0),
                )
                .optional()?;
            let before: Option<String> = db
                .query_row(
                    "SELECT original FROM edit_inputs WHERE run=? AND id=? AND name=?",
                    params![run, effect, name],
                    |r| r.get(0),
                )
                .optional()?;
            let action_row: Option<(String, Option<String>, Option<String>)> = db
                .query_row(
                    "SELECT action,output,before FROM file_actions WHERE run=? AND id=?",
                    params![run, effect],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?;
            // lane:fixgate: a model `replace_file` pins only the revision, so show the text it pins.
            let before = match (before, &action_row) {
                (None, Some((raw_action, _, Some(pin)))) => {
                    pinned_original(db, run, &name, raw_action, pin)?
                }
                (before, _) => before,
            };
            let (action, output) = match action_row.map(|(action, output, _)| (action, output)) {
                Some((raw_action, raw_output)) => {
                    let action = Some(serde_json::from_str::<String>(&raw_action)?);
                    let output = raw_output
                        .as_deref()
                        .map(serde_json::from_str::<Option<Box<serde_json::value::RawValue>>>)
                        .transpose()?
                        .flatten();
                    (action, output)
                }
                None => (None, None),
            };
            let restore_sha256 = if action.as_deref() == Some("replace")
                && crate::file_restore::is_restorable(db, run, &effect, &name, &content)?
            {
                Some(format!("{:x}", Sha256::digest(content.as_bytes())))
            } else {
                None
            };
            CommandReply::from(super::EffectPreview {
                effect,
                name,
                content,
                before_content: before,
                digest,
                phase,
                action,
                restore_sha256,
                output,
                op_id,
                cursor: Some(cursor),
            })
        }
        _ => bail!("unexpected_read_dispatch"),
    };
    Ok(value)
}

#[derive(serde::Deserialize)]
struct RegisteredSourceViews {
    #[serde(default)]
    views: Vec<String>,
}

fn ensure_owner_source_view(db: &Connection, run: &str, source: &str, view_id: &str) -> Result<()> {
    let raw: String = db
        .query_row(
            "SELECT registration FROM surface_sources WHERE run=?1 AND source=?2",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::UnknownSource.check(
                Some(run),
                "source_registered",
                crate::fault::CheckValue::Flag(true),
                crate::fault::CheckValue::Text(source.into()),
            )
        })?;
    let registered: RegisteredSourceViews = serde_json::from_str(&raw)?;
    ensure!(
        registered.views.iter().any(|declared| declared == view_id),
        DomainRefusalCode::InvalidViewState.check(
            Some(run),
            "source_view_registered",
            crate::fault::CheckValue::Flag(true),
            crate::fault::CheckValue::Text(view_id.into()),
        )
    );
    Ok(())
}

/// lane:fixgate (SYN-6434, live16-onarm P2): the workspace text a model `replace_file` pins.
///
/// Read the approved revision from the run's blob store. Older proposals
/// may lack a stored snapshot, so fall back only to a matching current file.
pub(crate) fn pinned_original(
    db: &Connection,
    run: &str,
    name: &str,
    raw_action: &str,
    pin: &str,
) -> Result<Option<String>> {
    if raw_action != serde_json::to_string(&crate::files::Action::Replace)? {
        return Ok(None);
    }
    let stored: Option<Vec<u8>> = db
        .query_row(
            "SELECT b.body FROM run_blobs r JOIN blobs b USING(sha256)
             WHERE r.run=? AND r.sha256=? AND length(b.body)<=?",
            params![run, pin, engine_core::limits::GENERATED_FILE_BYTES_MAX],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(bytes) = stored {
        return Ok(String::from_utf8(bytes).ok());
    }
    Ok(crate::extra_folder::read(db, run, name).ok().filter(|file| file.sha256 == pin).map(|file| file.content))
}

#[cfg(test)]
mod tests {
    use super::pinned_original;
    use anyhow::Result;
    use rusqlite::Connection;

    /// Stored originals are run scoped. Legacy previews need a matching workspace file.
    #[test]
    fn model_replace_preview_shows_the_pinned_original() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD.lock().map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let mut db = Connection::open_in_memory()?;
        db.execute_batch("CREATE TABLE runs(run TEXT PRIMARY KEY); INSERT INTO runs VALUES('test'), ('another');")?;
        db.execute_batch(crate::blobs::SCHEMA)?;
        let text = std::fs::read_to_string("Cargo.toml")?;
        let pin = crate::files::read("Cargo.toml")?.sha256;
        let replace = serde_json::to_string(&crate::files::Action::Replace)?;
        let create = serde_json::to_string(&crate::files::Action::Create)?;
        assert_eq!(pinned_original(&db, "test", "Cargo.toml", &replace, &pin)?.as_deref(), Some(text.as_str()));
        assert_eq!(pinned_original(&db, "test", "Cargo.toml", &replace, &"0".repeat(64))?, None, "a stale pin has no before");
        assert_eq!(pinned_original(&db, "test", "Cargo.toml", &create, &pin)?, None, "only a replace has a before");
        let tx = db.transaction()?;
        let archived = crate::blobs::put(&tx, "test", b"original workspace policy\n")?;
        tx.commit()?;
        assert_eq!(
            pinned_original(&db, "test", "no-such-file.py", &replace, &archived.sha256)?.as_deref(),
            Some("original workspace policy\n")
        );
        assert_eq!(pinned_original(&db, "another", "no-such-file.py", &replace, &archived.sha256)?, None);
        Ok(())
    }

    #[test]
    fn owner_source_view_check_refuses_unknown_source_and_undeclared_view() -> Result<()> {
        let db = rusqlite::Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,kind_version INTEGER,actor TEXT,turn TEXT,subject TEXT,cause TEXT,PRIMARY KEY(run,seq));
             INSERT INTO runs VALUES('roles');
             INSERT INTO events VALUES('roles',4,'source.registered',1,'{}');",
        )?;
        crate::surface::initialize(&db)?;
        db.execute(
            "INSERT INTO surface_sources VALUES('roles','batched-pairs',?,4)",
            [r#"{"views":["glyph-job"]}"#],
        )?;
        super::ensure_owner_source_view(&db, "roles", "batched-pairs", "glyph-job")?;

        let missing_source = super::ensure_owner_source_view(&db, "roles", "mistyped", "glyph-job")
            .err()
            .ok_or_else(|| anyhow::anyhow!("expected unknown_source"))?;
        let source_refusal = missing_source
            .downcast_ref::<crate::fault::Refusal>()
            .ok_or_else(|| anyhow::anyhow!("expected typed refusal"))?;
        assert_eq!(
            source_refusal.code,
            crate::fault::RefusalCode::Domain(super::DomainRefusalCode::UnknownSource)
        );
        assert_eq!(source_refusal.failed_check, "source_registered");

        let missing_view = super::ensure_owner_source_view(&db, "roles", "batched-pairs", "mistyped-view")
            .err()
            .ok_or_else(|| anyhow::anyhow!("expected source_view_registered refusal"))?;
        let view_refusal = missing_view
            .downcast_ref::<crate::fault::Refusal>()
            .ok_or_else(|| anyhow::anyhow!("expected typed refusal"))?;
        assert_eq!(
            view_refusal.code,
            crate::fault::RefusalCode::Domain(super::DomainRefusalCode::InvalidViewState)
        );
        assert_eq!(view_refusal.failed_check, "source_view_registered");
        assert!(matches!(
            view_refusal.actual,
            crate::fault::CheckValue::Text(ref text) if text == "mistyped-view"
        ));
        Ok(())
    }
}
