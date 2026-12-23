//! Read-only source/view custody. A run history grant carries different authority.

use crate::domain_refusal::DomainRefusalCode as Code;
use anyhow::{Result, ensure};
use engine_core::view_state::{SourceId, ViewId};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS surface_viewers(
    run TEXT NOT NULL,
    id TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    view_id TEXT NOT NULL,
    revoked INTEGER NOT NULL CHECK(revoked IN (0,1)),
    PRIMARY KEY(run,id),
    FOREIGN KEY(run,source) REFERENCES surface_sources(run,source)
);";
const VIEWER_LIMIT: u32 = engine_core::limits::VIEWER_GRANTS_MAX;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ViewGrant {
    pub(crate) id: String,
    pub(crate) digest: String,
    pub(crate) source: SourceId,
    pub(crate) view_id: ViewId,
    #[serde(default)]
    pub(crate) revoke: bool,
}

#[derive(Serialize)]
pub(crate) struct GrantReceipt {
    id: String,
    source: SourceId,
    view_id: ViewId,
    revoked: bool,
}

pub(crate) fn grant_view(db: &mut Connection, run: &str, grant: ViewGrant) -> Result<GrantReceipt> {
    let code = Code::InvalidViewer;
    ensure!(
        crate::journal::identifier(&grant.id),
        code.required(Some(run), "viewer_identifier")
    );
    ensure!(
        grant.digest.len() == 64
            && grant
                .digest
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase()),
        code.required(Some(run), "viewer_sha256_lowercase")
    );
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let existing: Option<(String, String, String, bool)> = tx
        .query_row(
            "SELECT digest,source,view_id,revoked FROM surface_viewers WHERE run=? AND id=?",
            params![run, grant.id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .optional()?;
    if let Some((digest, source, view, revoked)) = existing {
        ensure!(
            digest == grant.digest
                && source == grant.source.as_str()
                && view == grant.view_id.as_str(),
            Code::ViewerIdentityConflict.required(Some(run), "surface_viewer_identity_immutable")
        );
        ensure!(
            grant.revoke || !revoked,
            Code::ViewerRevoked.required(Some(run), "viewer_available")
        );
        if grant.revoke && !revoked {
            tx.execute(
                "UPDATE surface_viewers SET revoked=1 WHERE run=? AND id=?",
                params![run, grant.id],
            )?;
        }
    } else {
        ensure!(
            !grant.revoke,
            Code::UnknownViewer.required(Some(run), "surface_viewer_exists")
        );
        ensure!(
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM surface_sources WHERE run=? AND source=?)",
                params![run, grant.source.as_str()],
                |row| row.get::<_, bool>(0),
            )?,
            Code::UnknownSource.required(Some(run), "source_registered")
        );
        let count: u32 = tx.query_row(
            // Revoked grants keep their row (the digest stays burned) but no seat.
            "SELECT count(*) FROM surface_viewers WHERE run=? AND revoked=0",
            [run],
            |row| row.get(0),
        )?;
        ensure!(
            count < VIEWER_LIMIT,
            Code::ViewerLimit.limit(
                Some(run),
                "surface_viewer_grants_lt",
                VIEWER_LIMIT.into(),
                count.into()
            )
        );
        let inserted = tx.execute(
            "INSERT INTO surface_viewers(run,id,digest,source,view_id,revoked)
             VALUES(?,?,?,?,?,0) ON CONFLICT(digest) DO NOTHING",
            params![
                run,
                grant.id,
                grant.digest,
                grant.source.as_str(),
                grant.view_id.as_str()
            ],
        )?;
        ensure!(
            inserted == 1,
            Code::ViewerIdentityConflict.required(Some(run), "surface_viewer_digest_unique")
        );
    }
    tx.commit()?;
    Ok(GrantReceipt {
        id: grant.id,
        source: grant.source,
        view_id: grant.view_id,
        revoked: grant.revoke,
    })
}

pub(crate) fn authorize_view(
    db: &Connection,
    run: &str,
    token: &str,
    source: &SourceId,
    view_id: &ViewId,
) -> Result<()> {
    let denied = Code::ViewerAccessDenied.required(Some(run), "active_surface_viewer_grant");
    if token.len() != 64 {
        return Err(denied.into());
    }
    let digest = format!("{:x}", Sha256::digest(token.as_bytes()));
    ensure!(
        db.query_row(
            "SELECT EXISTS(SELECT 1 FROM surface_viewers WHERE run=? AND digest=?
             AND source=? AND view_id=? AND revoked=0)",
            params![run, digest, source.as_str(), view_id.as_str()],
            |row| row.get::<_, bool>(0),
        )?,
        denied
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::Context;

    fn grant(index: u32, revoke: bool) -> Result<ViewGrant> {
        Ok(ViewGrant {
            id: format!("viewer-{index}"),
            digest: format!("{:x}", Sha256::digest(index.to_be_bytes())),
            source: SourceId::try_from("job".to_owned()).map_err(anyhow::Error::msg)?,
            view_id: ViewId::try_from("panel".to_owned()).map_err(anyhow::Error::msg)?,
            revoke,
        })
    }

    #[test]
    fn revoked_viewers_free_their_seat() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE surface_sources(run TEXT,source TEXT,registration TEXT,seq INTEGER,
             PRIMARY KEY(run,source));",
        )?;
        db.execute_batch(SCHEMA)?;
        db.execute(
            "INSERT INTO surface_sources(run,source,registration,seq) VALUES('run','job','{}',1)",
            [],
        )?;
        for index in 0..VIEWER_LIMIT {
            grant_view(&mut db, "run", grant(index, false)?)?;
        }
        let full = grant_view(&mut db, "run", grant(VIEWER_LIMIT, false)?)
            .err()
            .context("a grant past the cap was admitted")?;
        let refusal = full.downcast_ref::<crate::fault::Refusal>().context("typed refusal")?;
        assert_eq!(refusal.failed_check, "surface_viewer_grants_lt");
        grant_view(&mut db, "run", grant(0, true)?)?;
        grant_view(&mut db, "run", grant(VIEWER_LIMIT, false)?)?;
        Ok(())
    }
}
