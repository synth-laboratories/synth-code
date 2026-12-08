//! Read-only command routing. ReaderPool opens each handle in SQLite read-only mode.
use super::{Command, Request, validate_run, validate_run_id};
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, bail, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use crate::journal_reply::CommandReply;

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
                | Command::Composition { .. }
                | Command::SourceSnapshot(_)
                | Command::SourceEvents(_)
                | Command::Snapshot { .. }
                | Command::OwnerView { .. }
                | Command::ApprovalsList { .. }
                | Command::BuildWakeAuthority { .. }
                | Command::ActiveNodes
                | Command::Documents { .. }
                | Command::Playbook { .. } // lane:playbook2
                | Command::Read { .. }
                | Command::Trace { .. }
                | Command::Preview { .. }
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
        Command::Composition { requires } => {
            return Ok(CommandReply::from(crate::composition::active(
                db, run, &requires,
            )?));
        }
        Command::Snapshot { at, before } => return crate::history::reply(db, run, at, before),
        Command::BuildWakeAuthority { turn, revision } => {
            return crate::history_authority::build_wake(db, run, &turn, &revision);
        }
        Command::OwnerView { checkpoint_id } => {
            return crate::history_views::read(db, run, checkpoint_id.as_deref());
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
            return crate::stream::source_page(
                db,
                run,
                events.source.as_str(),
                events.after,
                events.limit.unwrap_or(50),
            );
        }
        Command::SourceSnapshot(lookup) => {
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
        Command::Preview { effect } => {
            let (name, content, digest, phase): (String, String, String, String) = db
                .query_row(
                    "SELECT name,body,digest,phase FROM effects WHERE run=? AND id=?",
                    params![run, effect],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?
                .ok_or_else(|| {
                    DomainRefusalCode::UnknownEffect.required(Some(run), "effect_exists")
                })?;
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
                (None, Some((raw_action, _, Some(pin)))) => pinned_original(&name, raw_action, pin),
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
            CommandReply::from(super::EffectPreview {
                effect,
                name,
                content,
                before_content: before,
                digest,
                phase,
                action,
                output,
            })
        }
        _ => bail!("unexpected_read_dispatch"),
    };
    Ok(value)
}

/// lane:fixgate (SYN-6434, live16-onarm P2): the workspace text a model `replace_file` pins.
///
/// A model replace journals the file's SHA-256 revision, not its text, so the card had only
/// the new file to show and the change sat below the clip. The daemon's cwd is the bound
/// workspace (`main.rs`), so read the file now and return it only while its digest still
/// equals the pin: that is exactly the text the approved write replaces. Any other state
/// (moved, edited, unreadable) has no faithful `before`; the card then shows the proposal
/// alone, and delivery re-checks the pin and refuses `target_revision_conflict` typed.
fn pinned_original(name: &str, raw_action: &str, pin: &str) -> Option<String> {
    let replace = serde_json::to_string(&crate::files::Action::Replace).ok()?;
    if raw_action != replace {
        return None;
    }
    crate::files::read(name).ok().filter(|file| file.sha256 == pin).map(|file| file.content)
}

#[cfg(test)]
mod tests {
    use super::pinned_original;
    use anyhow::Result;

    /// The pinned original is returned only for a replace whose pin still matches the file.
    #[test]
    fn model_replace_preview_shows_the_pinned_original() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD.lock().map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let text = std::fs::read_to_string("Cargo.toml")?;
        let pin = crate::files::read("Cargo.toml")?.sha256;
        let replace = serde_json::to_string(&crate::files::Action::Replace)?;
        let create = serde_json::to_string(&crate::files::Action::Create)?;
        assert_eq!(pinned_original("Cargo.toml", &replace, &pin).as_deref(), Some(text.as_str()));
        assert_eq!(pinned_original("Cargo.toml", &replace, &"0".repeat(64)), None, "a stale pin has no before");
        assert_eq!(pinned_original("Cargo.toml", &create, &pin), None, "only a replace has a before");
        assert_eq!(pinned_original("no-such-file.py", &replace, &pin), None);
        Ok(())
    }
}
