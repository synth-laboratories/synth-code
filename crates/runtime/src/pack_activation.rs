//! Authoritative pack activation state and edition eligibility for bundled packs.
//!
//! One authority shared by `surface::scoped_snapshot`, `agent_tools::memory`, `research_actions`,
//! and Core's `enable_pack` tool: the latest committed `pack-setting-*` effect for
//! `synth-plugin-<pack>.json` in a run decides whether the pack is enabled (disable wins).
//! An activation is admitted only when EITHER:
//! - the owner proposed it directly (`plugins enable|disable|undo`), OR
//! - Core proposed `Action::EnablePack`, the owner approved that exact digest, and delivery
//!   settled `succeeded` with a typed receipt naming the pack, `enabled: true`, and its 64-hex
//!   backend environment digest.

use std::path::{Path, PathBuf};

use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;

use crate::edition::{EDITION, Edition, PUBLIC_BUNDLED_PACKS, require_bundled_pack};
use crate::files::Action;

/// Every bundled pack that carries an isolated backend environment (`PUBLIC_PACKS` in
/// `synth_code_plugins/_sdk/backend_environment.py`).
pub(crate) const ENABLEABLE_PACKS: &[&str] = &[
    "containers",
    "glyph",
    "harbor",
    "hillclimb",
    "pressure",
    "tanha",
];

/// Whether `pack` can be enabled through `enable_pack` in the compiled edition.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum PackEligibility {
    Admitted,
    Unknown,
    EditionUnavailable,
}

/// Bundled packs the compiled edition offers for `enable_pack`.
pub(crate) fn offered_packs() -> Vec<&'static str> {
    ENABLEABLE_PACKS
        .iter()
        .copied()
        .filter(|pack| EDITION == Edition::Beta || PUBLIC_BUNDLED_PACKS.contains(pack))
        .collect()
}

/// Classify `pack` against `ENABLEABLE_PACKS` and the compiled edition's release scope.
pub(crate) fn eligibility(run: &str, pack: &str) -> PackEligibility {
    if !ENABLEABLE_PACKS.contains(&pack) {
        return PackEligibility::Unknown;
    }
    if require_bundled_pack(run, pack).is_ok() {
        PackEligibility::Admitted
    } else {
        PackEligibility::EditionUnavailable
    }
}

/// The latest committed pack-setting record for a pack in one run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PackSetting {
    pub(crate) enabled: bool,
    pub(crate) digest: Option<String>,
}

#[derive(Deserialize)]
struct OwnerSettingBody {
    pack: String,
    enabled: bool,
    #[serde(default)]
    digest: Option<String>,
}

#[derive(Deserialize)]
struct EnablePackReceipt {
    pack: String,
    enabled: bool,
    digest: String,
}

pub(crate) fn is_hex64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// Latest committed pack setting for `pack` in `run`, or `None` when none has been committed.
///
/// Selects the latest succeeded authorized effect (`ORDER BY e.cursor DESC LIMIT 1`) before
/// decoding its enabled flag, so a later owner disable or undo always wins over an earlier enable.
pub(crate) fn latest_setting(db: &Connection, run: &str, pack: &str) -> Result<Option<PackSetting>> {
    let target = format!("synth-plugin-{pack}.json");
    let enable_action = serde_json::to_string(&Action::EnablePack)?;
    let row: Option<(Option<String>, String, Option<String>)> = db
        .query_row(
            "SELECT f.action, e.body, f.output
             FROM effects e
             LEFT JOIN file_actions f USING(run, id)
             WHERE e.run = ?1
               AND e.name = ?2
               AND e.phase = ?3
               AND e.id GLOB 'pack-setting-*'
               AND (
                 EXISTS (
                   SELECT 1 FROM events p JOIN fact_metadata m USING(run, seq)
                   WHERE p.run = e.run AND p.kind = 'effect.proposed'
                     AND json_extract(p.payload, '$.effect') = e.id
                     AND json_extract(p.payload, '$.target') = e.name
                     AND json_extract(m.actor, '$.kind') = 'owner'
                 )
                 OR (
                   f.action = ?4
                   AND EXISTS (
                     SELECT 1 FROM events p JOIN fact_metadata m USING(run, seq)
                     WHERE p.run = e.run AND p.kind = 'effect.proposed'
                       AND json_extract(p.payload, '$.effect') = e.id
                       AND json_extract(p.payload, '$.target') = e.name
                       AND json_extract(p.payload, '$.action') = 'enable_pack'
                       AND json_extract(m.actor, '$.kind') = 'agent'
                       AND json_extract(m.actor, '$.id') = 'core'
                   )
                   AND EXISTS (
                     SELECT 1 FROM events a JOIN fact_metadata m USING(run, seq)
                     WHERE a.run = e.run AND a.kind = 'effect.approved'
                       AND json_extract(a.payload, '$.effect') = e.id
                       AND json_extract(a.payload, '$.digest') = e.digest
                       AND json_extract(m.actor, '$.kind') = 'owner'
                   )
                 )
               )
             ORDER BY e.cursor DESC LIMIT 1",
            params![run, target, EffectPhase::Succeeded.as_str(), enable_action],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((action, body, output)) = row else {
        return Ok(None);
    };
    if action.as_deref() == Some(enable_action.as_str()) {
        let Some(raw) = output.as_deref() else {
            return Ok(None);
        };
        let Ok(receipt) = serde_json::from_str::<EnablePackReceipt>(raw) else {
            return Ok(None);
        };
        if receipt.pack != pack || !receipt.enabled || !is_hex64(&receipt.digest) {
            return Ok(None);
        }
        return Ok(Some(PackSetting {
            enabled: true,
            digest: Some(receipt.digest),
        }));
    }
    let Ok(parsed) = serde_json::from_str::<OwnerSettingBody>(&body) else {
        return Ok(None);
    };
    if parsed.pack != pack {
        return Ok(None);
    }
    let digest = parsed.digest.filter(|value| is_hex64(value));
    Ok(Some(PackSetting {
        enabled: parsed.enabled,
        digest,
    }))
}

/// Whether the latest authorized committed setting for `pack` in `run` enables it.
pub(crate) fn is_enabled(db: &Connection, run: &str, pack: &str) -> Result<bool> {
    Ok(latest_setting(db, run, pack)?.is_some_and(|setting| setting.enabled))
}

/// The active 64-hex backend digest when `pack` is currently enabled in `run`.
pub(crate) fn active_render_digest(db: &Connection, run: &str, pack: &str) -> Result<Option<String>> {
    Ok(latest_setting(db, run, pack)?.and_then(|setting| setting.enabled.then_some(setting.digest).flatten()))
}

/// Whether `envs_root/<digest>` is materialized and sealed (`envs_root/<digest>.sha256` regular
/// file and `envs_root/<digest>` directory, neither a symlink).
pub(crate) fn environment_sealed_in(envs_root: &Path, digest: &str) -> bool {
    if !is_hex64(digest) {
        return false;
    }
    let seal = envs_root.join(format!("{digest}.sha256"));
    let env = envs_root.join(digest);
    let seal_ok = std::fs::symlink_metadata(&seal)
        .is_ok_and(|meta| meta.file_type().is_file());
    let env_ok = std::fs::symlink_metadata(&env)
        .is_ok_and(|meta| meta.file_type().is_dir());
    seal_ok && env_ok
}

#[cfg(test)]
thread_local! {
    pub(crate) static TEST_ENVS_ROOT: std::cell::RefCell<Option<PathBuf>> =
        const { std::cell::RefCell::new(None) };
}

/// Whether `$HOME/.synth-code/plugins/envs/<digest>` is materialized and sealed.
pub(crate) fn environment_sealed(digest: &str) -> bool {
    #[cfg(test)]
    if let Some(root) = TEST_ENVS_ROOT.with(|cell| cell.borrow().clone()) {
        return environment_sealed_in(&root, digest);
    }
    let Some(home) = std::env::var_os("HOME") else {
        return false;
    };
    environment_sealed_in(&PathBuf::from(home).join(".synth-code/plugins/envs"), digest)
}

/// Whether `pack` is both enabled in `run`'s journal with a valid digest AND materialized on disk.
pub(crate) fn is_ready(db: &Connection, run: &str, pack: &str) -> Result<bool> {
    Ok(active_render_digest(db, run, pack)?.is_some_and(|digest| environment_sealed(&digest)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::{append_explicit, append_test_fact};
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
    use serde::Serialize;
    use serde_json::json;

    const RUN: &str = "pack-activation-run";

    #[derive(Serialize)]
    struct Empty {}

    struct JournalFixture {
        dir: PathBuf,
        db: Connection,
    }

    impl Drop for JournalFixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn fixture(label: &str) -> Result<JournalFixture> {
        let dir = std::env::temp_dir().join(format!(
            "pack-activation-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        tx.commit()?;
        Ok(JournalFixture { dir, db })
    }

    struct CoreEnable<'a> {
        pack: &'a str,
        effect: &'a str,
        effect_digest: &'a str,
        approved_digest: Option<&'a str>,
        approved_by_owner: bool,
        backend_digest: &'a str,
        cursor: i64,
    }

    fn record_core_enable(db: &mut Connection, entry: &CoreEnable<'_>) -> Result<()> {
        let target = format!("synth-plugin-{}.json", entry.pack);
        let tx = db.transaction()?;
        append_explicit(
            &tx,
            RUN,
            "effect.proposed",
            1,
            json!({"effect": entry.effect, "target": target, "action": "enable_pack", "digest": entry.effect_digest}),
            FactMetadata {
                actor: ActorRef::Agent("core"),
                cause: CauseRef::Turn("turn-1"),
                subject: SubjectId::Effect(entry.effect),
                turn: Some("turn-1"),
                kind_version: 1,
            },
        )?;
        if let Some(digest) = entry.approved_digest {
            append_explicit(
                &tx,
                RUN,
                "effect.approved",
                1,
                json!({"effect": entry.effect, "digest": digest}),
                FactMetadata {
                    actor: if entry.approved_by_owner { ActorRef::Owner } else { ActorRef::Agent("core") },
                    cause: CauseRef::Effect(entry.effect),
                    subject: SubjectId::Effect(entry.effect),
                    turn: Some("turn-1"),
                    kind_version: 1,
                },
            )?;
        }
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES(?,?,?,?,?,?,?)",
            params![
                RUN,
                entry.effect,
                target,
                json!({"pack": entry.pack, "verb": "enable", "approval": "native_approval", "arguments": {"pack": entry.pack}}).to_string(),
                entry.effect_digest,
                EffectPhase::Succeeded.as_str(),
                entry.cursor
            ],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action,before,output) VALUES(?,?,?,NULL,?)",
            params![
                RUN,
                entry.effect,
                serde_json::to_string(&Action::EnablePack)?,
                json!({"pack": entry.pack, "enabled": true, "digest": entry.backend_digest, "environment": entry.backend_digest}).to_string()
            ],
        )?;
        tx.commit()?;
        Ok(())
    }

    #[test]
    fn core_enable_pack_requires_owner_approval_and_yields_to_disable() -> Result<()> {
        let mut f = fixture("core-enable")?;
        let backend_digest = "a".repeat(64);
        assert!(!is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);

        // Unapproved Core enable_pack is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000001",
            effect_digest: "d1", approved_digest: None, approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 10,
        })?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);

        // Self-approved by Core (not owner) is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000002",
            effect_digest: "d2", approved_digest: Some("d2"), approved_by_owner: false,
            backend_digest: &backend_digest, cursor: 20,
        })?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);

        // Owner-approved with mismatched digest is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000003",
            effect_digest: "d3", approved_digest: Some("wrong"), approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 30,
        })?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);

        // Owner-approved with matching digest enables the pack and exposes its render digest.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000004",
            effect_digest: "d4", approved_digest: Some("d4"), approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 40,
        })?;
        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, Some(backend_digest.clone()));

        // A subsequent owner disable wins.
        let tx = f.db.transaction()?;
        append_explicit(
            &tx,
            RUN,
            "effect.proposed",
            1,
            json!({"effect": "pack-setting-disable-1", "target": "synth-plugin-glyph.json"}),
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::System("owner_proposal"),
                subject: SubjectId::Effect("pack-setting-disable-1"),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES(?,?,?,?,?,?,?)",
            params![
                RUN,
                "pack-setting-disable-1",
                "synth-plugin-glyph.json",
                json!({"pack": "glyph", "enabled": false}).to_string(),
                "d5",
                EffectPhase::Succeeded.as_str(),
                50
            ],
        )?;
        tx.commit()?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);
        Ok(())
    }

    #[test]
    fn environment_seal_requires_regular_seal_and_real_directory() -> Result<()> {
        let f = fixture("seal")?;
        let envs = f.dir.join("envs");
        std::fs::create_dir_all(&envs)?;
        let digest = "b".repeat(64);
        assert!(!environment_sealed_in(&envs, "short"));
        assert!(!environment_sealed_in(&envs, &digest));

        // Directory without seal is not ready.
        std::fs::create_dir_all(envs.join(&digest))?;
        assert!(!environment_sealed_in(&envs, &digest));

        // Regular seal + real directory is ready.
        std::fs::write(envs.join(format!("{digest}.sha256")), "seal\n")?;
        assert!(environment_sealed_in(&envs, &digest));

        // Symlinked directory is refused.
        let other = "c".repeat(64);
        std::os::unix::fs::symlink(envs.join(&digest), envs.join(&other))?;
        std::fs::write(envs.join(format!("{other}.sha256")), "seal\n")?;
        assert!(!environment_sealed_in(&envs, &other));
        Ok(())
    }

    #[test]
    fn eligibility_classifies_unknown_and_edition_scoped_packs() {
        for pack in ["containers", "glyph", "harbor", "hillclimb"] {
            assert_eq!(eligibility(RUN, pack), PackEligibility::Admitted, "{pack}");
        }
        for unknown in ["", "bogus", "docker", "subagents", "core"] {
            assert_eq!(eligibility(RUN, unknown), PackEligibility::Unknown, "{unknown}");
        }
        for scoped in ["pressure", "tanha"] {
            let expected = if EDITION == Edition::Beta || PUBLIC_BUNDLED_PACKS.contains(&scoped) {
                PackEligibility::Admitted
            } else {
                PackEligibility::EditionUnavailable
            };
            assert_eq!(eligibility(RUN, scoped), expected, "{scoped}");
        }
    }
}
