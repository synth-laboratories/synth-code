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

use std::collections::HashSet;
use std::fs::OpenOptions;
use std::io::{ErrorKind, Read};
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, bail, ensure};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;

use crate::edition::{EDITION, Edition, PUBLIC_BUNDLED_PACKS, require_bundled_pack};
use crate::files::Action;

/// Declared startup activation mode for a bundled pack (mirrors
/// `synth_code_plugins._sdk.contracts.Activation`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PackActivation {
    /// Always enabled and cannot be disabled. Never valid for isolated backend packs.
    Always,
    /// Enabled on a fresh session unless disabled by the user-level persistent preference
    /// or a committed per-run `pack-setting-*` disable effect; can be disabled and re-enabled.
    DefaultOn,
    /// Enabled only when matched from workspace detection.
    WorkspaceDetect,
    /// Starts off until explicitly enabled by the owner or an approved `enable_pack`.
    Explicit,
}

impl PackActivation {
    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn parse(raw: &str) -> Result<Self> {
        match raw {
            "always" => Ok(Self::Always),
            "default_on" => Ok(Self::DefaultOn),
            "workspace_detect" => Ok(Self::WorkspaceDetect),
            "explicit" => Ok(Self::Explicit),
            other => bail!("pack_manifest_invalid: unknown activation '{other}'"),
        }
    }
}

/// Bundled packs whose `plugin.toml` declares `activation = "default_on"` (SYN-6645).
pub(crate) const DEFAULT_ON_PACKS: &[&str] = &[
    "glyph",
    "pressure",
    "subagents",
    "tanha",
];

pub(crate) const PREFERENCE_FILENAME: &str = "side-agents-preference.json";
pub(crate) const PREFERENCE_SCHEMA: &str = "synth.side-agents-preference.v1";
const PREFERENCE_MAX_BYTES: u64 = 16_384;
const SIDE_AGENT_PACK: &str = "subagents";
const LEGACY_OFF_PACKS: &[&str] = &["glyph", "pressure", "subagents", "tanha"];

/// Default startup activation mode for bundled `pack`.
pub(crate) fn default_activation(pack: &str) -> PackActivation {
    match pack {
        "core" => PackActivation::Always,
        _ if DEFAULT_ON_PACKS.contains(&pack) => PackActivation::DefaultOn,
        _ => PackActivation::Explicit,
    }
}

/// Whether a pack with `mode` can be disabled by the owner.
pub(crate) const fn can_disable(mode: PackActivation) -> bool {
    !matches!(mode, PackActivation::Always)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SideAgentsPreference {
    schema: String,
    enabled: bool,
    disabled_packs: Vec<String>,
    updated_at: String,
    app_version: String,
    updated_by: String,
}

#[cfg(test)]
thread_local! {
    pub(crate) static TEST_PREFERENCE_DIR: std::cell::RefCell<Option<PathBuf>> =
        const { std::cell::RefCell::new(None) };
}

fn default_preference_dir() -> Option<PathBuf> {
    if let Some(dir) = std::env::var_os("SYNTH_CODE_STATE_DIR").filter(|value| !value.is_empty()) {
        return Some(PathBuf::from(dir));
    }
    if let Some(xdg) = std::env::var_os("XDG_STATE_HOME").filter(|value| !value.is_empty()) {
        return Some(PathBuf::from(xdg).join("synth-code"));
    }
    std::env::var_os("HOME")
        .filter(|value| !value.is_empty())
        .map(|home| PathBuf::from(home).join(".local/state/synth-code"))
}

/// Whether the user-level persistent preference file in `dir` allows `default_on` `pack`.
///
/// Missing state directories or files default to `true`. Symlinks, non-regular entries,
/// oversized files, unknown fields, and malformed JSON fail closed with an error.
pub(crate) fn preference_allows_pack_in(dir: &Path, pack: &str) -> Result<bool> {
    let dir_meta = match std::fs::symlink_metadata(dir) {
        Ok(meta) => meta,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(true),
        Err(error) => {
            return Err(error).with_context(|| {
                format!("preference_unreadable: {}", dir.display())
            });
        }
    };
    ensure!(
        dir_meta.file_type().is_dir(),
        "preference_path_invalid: state directory must be a real directory"
    );
    let path = dir.join(PREFERENCE_FILENAME);
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    let file = match options.open(&path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(true),
        #[cfg(unix)]
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            return Err(error).context("preference_symlink_refused: preference file must not be a symlink");
        }
        Err(error) => {
            return Err(error).with_context(|| {
                format!("preference_unreadable: {}", path.display())
            });
        }
    };
    let meta = file.metadata().context("preference_unreadable: failed to stat preference file")?;
    ensure!(
        meta.file_type().is_file(),
        "preference_not_regular: preference path must be a regular file"
    );
    ensure!(
        meta.len() <= PREFERENCE_MAX_BYTES,
        "preference_corrupt: preference file exceeds byte limit"
    );
    let mut raw = Vec::new();
    file.take(PREFERENCE_MAX_BYTES + 1)
        .read_to_end(&mut raw)
        .context("preference_unreadable: failed to read preference file")?;
    ensure!(
        (raw.len() as u64) <= PREFERENCE_MAX_BYTES,
        "preference_corrupt: preference file exceeds byte limit"
    );
    let pref: SideAgentsPreference =
        serde_json::from_slice(&raw).context("preference_corrupt: invalid JSON payload")?;
    ensure!(
        pref.schema == PREFERENCE_SCHEMA,
        "preference_schema_invalid: unsupported schema '{}'",
        pref.schema
    );
    ensure!(
        pref.updated_by == "owner",
        "preference_corrupt: updated_by must be 'owner'"
    );
    ensure!(
        !pref.updated_at.trim().is_empty(),
        "preference_corrupt: updated_at must be non-empty"
    );
    ensure!(
        !pref.app_version.trim().is_empty(),
        "preference_corrupt: app_version must be non-empty"
    );
    let mut seen = HashSet::with_capacity(pref.disabled_packs.len());
    for entry in &pref.disabled_packs {
        ensure!(
            !entry.is_empty() && seen.insert(entry.as_str()),
            "preference_corrupt: disabled_packs must contain unique non-empty pack names"
        );
    }
    if !pref.enabled {
        if pack == SIDE_AGENT_PACK {
            return Ok(false);
        }
        // Older clients generated this entire list from a single side-agent toggle.
        if seen.len() == LEGACY_OFF_PACKS.len()
            && LEGACY_OFF_PACKS.iter().all(|entry| seen.contains(entry))
        {
            return Ok(true);
        }
    }
    Ok(!seen.contains(pack))
}

fn db_state_dir(db: &Connection) -> Option<PathBuf> {
    let dir = crate::research_actions::state_directory(db).ok()?;
    (!dir.as_os_str().is_empty()).then_some(dir)
}

/// Whether the preference applicable to daemon `state_dir` allows `default_on` `pack`.
///
/// If `state_dir/side-agents-preference.json` exists (including as a symlink, so tampering fails
/// closed), it is authoritative for that state directory; otherwise the user-level state root
/// (`SYNTH_CODE_STATE_DIR`, `XDG_STATE_HOME/synth-code`, or `$HOME/.local/state/synth-code`) applies.
pub(crate) fn preference_allows_pack_for_state(state_dir: &Path, pack: &str) -> Result<bool> {
    let dir_meta = match std::fs::symlink_metadata(state_dir) {
        Ok(meta) => meta,
        Err(error) if error.kind() == ErrorKind::NotFound => return preference_allows_pack(pack),
        Err(error) => {
            return Err(error).with_context(|| {
                format!("preference_unreadable: {}", state_dir.display())
            });
        }
    };
    ensure!(
        dir_meta.file_type().is_dir(),
        "preference_path_invalid: state directory must be a real directory"
    );
    let path = state_dir.join(PREFERENCE_FILENAME);
    match std::fs::symlink_metadata(&path) {
        Ok(_) => preference_allows_pack_in(state_dir, pack),
        Err(error) if error.kind() == ErrorKind::NotFound => preference_allows_pack(pack),
        Err(error) => Err(error).with_context(|| {
            format!("preference_unreadable: {}", path.display())
        }),
    }
}

fn preference_allows_pack_for_db(db: &Connection, pack: &str) -> Result<bool> {
    match db_state_dir(db) {
        Some(dir) => preference_allows_pack_for_state(&dir, pack),
        None => preference_allows_pack(pack),
    }
}

fn default_on_sealed_digest(db: &Connection, pack: &str) -> Result<Option<String>> {
    if default_activation(pack) != PackActivation::DefaultOn {
        return Ok(None);
    }
    if !preference_allows_pack_for_db(db, pack)? {
        return Ok(None);
    }
    let Some(dir) = db_state_dir(db) else {
        return Ok(None);
    };
    crate::default_pack_seals::read_sealed_digest_in(&dir, pack)
}

fn preference_allows_pack(pack: &str) -> Result<bool> {
    #[cfg(test)]
    if let Some(dir) = TEST_PREFERENCE_DIR.with(|cell| cell.borrow().clone()) {
        return preference_allows_pack_in(&dir, pack);
    }
    let Some(dir) = default_preference_dir() else {
        return Ok(true);
    };
    preference_allows_pack_in(&dir, pack)
}

/// Every bundled pack that carries an isolated backend environment (`PUBLIC_PACKS` in
/// `synth_code_plugins/_sdk/backend_environment.py`).
pub(crate) const ENABLEABLE_PACKS: &[&str] = &[
    "containers",
    "econ",
    "glyph",
    "harbor",
    "hillclimb",
    "pressure",
    "tanha",
];

/// Shipped in-process adapters enabled by an owner settings effect. They do
/// not use the isolated backend or add a Core `enable_pack` grant.
const OWNER_INLINE_PACKS: &[&str] = &["dspy", "gepa-ai", "tracepress"];

/// Journal-backed owner approval for an inline pack. The CLI verifies the
/// current installed wheel RECORD before using the granted adapter.
pub(crate) fn owner_inline_approval(db: &Connection, run: &str, pack: &str) -> Result<Option<bool>> {
    if !OWNER_INLINE_PACKS.contains(&pack) || !PUBLIC_BUNDLED_PACKS.contains(&pack) {
        return Ok(None);
    }
    Ok(Some(active_render_digest(db, run, pack)?.is_some()))
}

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
    cursor: i64,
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
    let row: Option<(Option<String>, String, Option<String>, i64)> = db
        .query_row(
            "SELECT f.action, e.body, f.output, e.cursor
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
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .optional()?;
    let Some((action, body, output, cursor)) = row else {
        return Ok(None);
    };
    if action.as_deref() == Some(enable_action.as_str()) {
        // An inline adapter can only be enabled by the owner's own setting.
        // A migrated or replayed backend receipt cannot confer that permission.
        if OWNER_INLINE_PACKS.contains(&pack) {
            return Ok(None);
        }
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
            cursor,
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
        cursor,
        enabled: parsed.enabled,
        digest,
    }))
}

/// Whether `pack` is effectively enabled in `run`.
///
/// Edition eligibility applies first. `PackActivation::Always` packs stay enabled. When `run`
/// holds an authorized committed `pack-setting-*` record it is authoritative (so a per-run
/// disable overrides `default_on` and a per-run enable overrides a persisted off-switch). With
/// no committed setting, `PackActivation::DefaultOn` follows the user-level persistent
/// preference (defaulting to enabled when absent and failing closed on symlink or corruption).
pub(crate) fn is_enabled(db: &Connection, run: &str, pack: &str) -> Result<bool> {
    if require_bundled_pack(run, pack).is_err() {
        return Ok(false);
    }
    let mode = default_activation(pack);
    if !can_disable(mode) {
        return Ok(true);
    }
    if let Some(setting) = latest_setting(db, run, pack)? {
        return Ok(setting.enabled);
    }
    match mode {
        PackActivation::Always => Ok(true),
        PackActivation::DefaultOn => preference_allows_pack_for_db(db, pack),
        PackActivation::WorkspaceDetect | PackActivation::Explicit => Ok(false),
    }
}

/// The active 64-hex backend digest when `pack` is currently enabled in `run`.
pub(crate) fn active_render_digest(db: &Connection, run: &str, pack: &str) -> Result<Option<String>> {
    if require_bundled_pack(run, pack).is_err() {
        return Ok(None);
    }
    if let Some(setting) = latest_setting(db, run, pack)? {
        return Ok(setting.enabled.then_some(setting.digest).flatten());
    }
    default_on_sealed_digest(db, pack)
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

fn plugin_envs_root(configured: Option<&std::ffi::OsStr>, home: Option<&Path>) -> Option<PathBuf> {
    let state_home = match configured.filter(|path| !path.to_string_lossy().trim().is_empty()) {
        Some(path) => {
            let path = Path::new(path);
            match path.strip_prefix("~") {
                Ok(suffix) => home?.join(suffix),
                Err(_) => path.to_path_buf(),
            }
        }
        None => home?.join(".synth-code"),
    };
    Some(state_home.join("plugins").join("envs"))
}

/// Whether the first-party plugin runtime environment for this digest is sealed.
pub(crate) fn environment_sealed(digest: &str) -> bool {
    #[cfg(test)]
    if let Some(root) = TEST_ENVS_ROOT.with(|cell| cell.borrow().clone()) {
        return environment_sealed_in(&root, digest);
    }
    let configured = std::env::var_os("SYNTH_CODE_HOME");
    let home = std::env::var_os("HOME");
    plugin_envs_root(configured.as_deref(), home.as_deref().map(Path::new))
        .is_some_and(|root| environment_sealed_in(&root, digest))
}

/// Whether `pack` is both enabled in `run` (by committed setting or offline-sealed `default_on`
/// bootstrap) with a valid digest AND materialized on disk.
pub(crate) fn is_ready(db: &Connection, run: &str, pack: &str) -> Result<bool> {
    if require_bundled_pack(run, pack).is_err() {
        return Ok(false);
    }
    let (cursor, digest) = if let Some(setting) = latest_setting(db, run, pack)? {
        if !setting.enabled {
            return Ok(false);
        }
        let Some(digest) = setting.digest else {
            return Ok(false);
        };
        (setting.cursor, digest)
    } else {
        let Some(digest) = default_on_sealed_digest(db, pack)? else {
            return Ok(false);
        };
        (0, digest)
    };
    if !environment_sealed(&digest) {
        return Ok(false);
    }
    let (action, stage, cause) = match pack {
        "glyph" => (Action::GlyphMount, "mount", "approved_glyph_enable_required"),
        "hillclimb" => (Action::HillclimbLaunch, "dispatch", "approved_enable_required"),
        _ => return Ok(true),
    };
    // A worker using the current bundle can invalidate the old environment's seal.
    // Compare the dispatch cursor so a delayed refusal cannot undo a newer approval.
    let refused: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM events e JOIN file_actions f
         ON f.run=e.run AND f.id=json_extract(e.payload,'$.effect')
         WHERE e.run=?1 AND f.action=?5 AND seq>?2 AND kind='effect.refused'
           AND json_extract(payload,'$.dispatch_seq')>?2
           AND json_extract(payload,'$.refusal.code')='plugin_disabled'
           AND json_extract(payload,'$.refusal.stage')=?3
           AND json_extract(payload,'$.refusal.cause')=?4)",
        params![run, cursor, stage, cause, serde_json::to_string(&action)?], |row| row.get(0),
    )?;
    Ok(!refused)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::{append_explicit, append_test_fact};
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
    use serde::Serialize;
    use serde_json::json;

    const RUN: &str = "pack-activation-run";

    #[test]
    fn plugin_runtime_root_uses_configured_home_before_process_home() {
        use std::ffi::OsStr;

        let home = Path::new("/operator");
        assert_eq!(
            plugin_envs_root(Some(OsStr::new("/isolated")), Some(home)),
            Some(PathBuf::from("/isolated/plugins/envs")),
        );
        assert_eq!(
            plugin_envs_root(Some(OsStr::new("~/isolated")), Some(home)),
            Some(PathBuf::from("/operator/isolated/plugins/envs")),
        );
        assert_eq!(
            plugin_envs_root(Some(OsStr::new("  ")), Some(home)),
            Some(PathBuf::from("/operator/.synth-code/plugins/envs")),
        );
        assert_eq!(plugin_envs_root(None, None), None);
    }

    #[derive(Serialize)]
    struct Empty {}

    struct JournalFixture {
        dir: PathBuf,
        db: Connection,
    }

    impl Drop for JournalFixture {
        fn drop(&mut self) {
            TEST_ENVS_ROOT.with(|cell| cell.borrow_mut().take());
            TEST_PREFERENCE_DIR.with(|cell| cell.borrow_mut().take());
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
        TEST_PREFERENCE_DIR.with(|cell| *cell.borrow_mut() = Some(dir.join("user-state")));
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

    fn record_owner_setting(db: &mut Connection, pack: &str, effect: &str, enabled: bool, cursor: i64) -> Result<()> {
        let target = format!("synth-plugin-{pack}.json");
        let tx = db.transaction()?;
        append_explicit(
            &tx,
            RUN,
            "effect.proposed",
            1,
            json!({"effect": effect, "target": target}),
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::System("owner_proposal"),
                subject: SubjectId::Effect(effect),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES(?,?,?,?,?,?,?)",
            params![
                RUN,
                effect,
                target,
                json!({"pack": pack, "enabled": enabled}).to_string(),
                format!("owner-{cursor}"),
                EffectPhase::Succeeded.as_str(),
                cursor
            ],
        )?;
        tx.commit()?;
        Ok(())
    }

    #[test]
    fn inline_owner_approval_tracks_enable_and_disable_without_core_grant() -> Result<()> {
        let mut fixture = fixture("owner-inline")?;
        for (index, pack) in OWNER_INLINE_PACKS.iter().enumerate() {
            assert_eq!(eligibility(RUN, pack), PackEligibility::Unknown);
            assert_eq!(owner_inline_approval(&fixture.db, RUN, pack)?, Some(false));

            let effect = format!("pack-setting-inline-enable-{index}");
            record_owner_setting(&mut fixture.db, pack, &effect, true, 10)?;
            assert_eq!(owner_inline_approval(&fixture.db, RUN, pack)?, Some(false));
            fixture.db.execute(
                "UPDATE effects SET body=?1 WHERE run=?2 AND id=?3",
                params![
                    json!({"pack": pack, "enabled": true, "digest": "a".repeat(64)}).to_string(),
                    RUN,
                    effect,
                ],
            )?;
            assert_eq!(owner_inline_approval(&fixture.db, RUN, pack)?, Some(true));

            let disable = format!("pack-setting-inline-disable-{index}");
            record_owner_setting(&mut fixture.db, pack, &disable, false, 20)?;
            assert_eq!(owner_inline_approval(&fixture.db, RUN, pack)?, Some(false));
        }
        assert_eq!(owner_inline_approval(&fixture.db, RUN, "glyph")?, None);
        Ok(())
    }

    #[test]
    fn approved_backend_receipt_does_not_activate_inline_adapters() -> Result<()> {
        let mut fixture = fixture("inline-backend")?;
        let digest = "a".repeat(64);
        record_core_enable(&mut fixture.db, &CoreEnable {
            pack: "gepa-ai", effect: "pack-setting-00000000000000000000000000000001",
            effect_digest: "approved", approved_digest: Some("approved"), approved_by_owner: true,
            backend_digest: &digest, cursor: 10,
        })?;
        assert_eq!(owner_inline_approval(&fixture.db, RUN, "gepa-ai")?, Some(false));
        assert_eq!(active_render_digest(&fixture.db, RUN, "gepa-ai")?, None);
        Ok(())
    }

    #[test]
    fn core_enable_pack_requires_owner_approval_and_yields_to_disable() -> Result<()> {
        let mut f = fixture("core-enable")?;
        let backend_digest = "a".repeat(64);
        // `hillclimb` stays explicit (starts off); `glyph` starts enabled via `default_on`
        // with no committed setting or render digest until explicitly approved and sealed.
        assert!(!is_enabled(&f.db, RUN, "hillclimb")?);
        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(latest_setting(&f.db, RUN, "glyph")?, None);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);

        // Unapproved Core enable_pack is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000001",
            effect_digest: "d1", approved_digest: None, approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 10,
        })?;
        assert_eq!(latest_setting(&f.db, RUN, "glyph")?, None);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);

        // Self-approved by Core (not owner) is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000002",
            effect_digest: "d2", approved_digest: Some("d2"), approved_by_owner: false,
            backend_digest: &backend_digest, cursor: 20,
        })?;
        assert_eq!(latest_setting(&f.db, RUN, "glyph")?, None);

        // Owner-approved with mismatched digest is ignored.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000003",
            effect_digest: "d3", approved_digest: Some("wrong"), approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 30,
        })?;
        assert_eq!(latest_setting(&f.db, RUN, "glyph")?, None);

        // Owner-approved with matching digest records the enable and exposes its render digest.
        record_core_enable(&mut f.db, &CoreEnable {
            pack: "glyph", effect: "pack-setting-00000000000000000000000000000004",
            effect_digest: "d4", approved_digest: Some("d4"), approved_by_owner: true,
            backend_digest: &backend_digest, cursor: 40,
        })?;
        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, Some(backend_digest));

        // A subsequent owner disable overrides both the committed enable and `default_on`.
        record_owner_setting(&mut f.db, "glyph", "pack-setting-disable-1", false, 50)?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);
        Ok(())
    }

    #[test]
    fn default_on_honors_preference_committed_override_and_fails_closed() -> Result<()> {
        assert_eq!(PackActivation::parse("always")?, PackActivation::Always);
        assert_eq!(PackActivation::parse("default_on")?, PackActivation::DefaultOn);
        assert_eq!(PackActivation::parse("workspace_detect")?, PackActivation::WorkspaceDetect);
        assert_eq!(PackActivation::parse("explicit")?, PackActivation::Explicit);
        assert!(PackActivation::parse("poll").is_err());
        assert!(!can_disable(PackActivation::Always));
        assert!(can_disable(PackActivation::DefaultOn));
        assert!(can_disable(PackActivation::Explicit));

        let mut f = fixture("default-on")?;
        assert!(!is_enabled(&f.db, RUN, "econ")?);
        let state_dir = f.dir.join("user-state");
        assert!(is_enabled(&f.db, RUN, "core")?);
        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert!(!is_enabled(&f.db, RUN, "containers")?);
        assert!(!is_enabled(&f.db, RUN, "harbor")?);

        // An explicit pack preference is independent of the role toggle.
        std::fs::create_dir_all(&state_dir)?;
        let pref_path = state_dir.join(PREFERENCE_FILENAME);
        std::fs::write(
            &pref_path,
            json!({
                "schema": PREFERENCE_SCHEMA,
                "enabled": false,
                "disabled_packs": ["glyph", "subagents"],
                "updated_at": "2026-12-09T06:00:00Z",
                "app_version": "0.0.4",
                "updated_by": "owner"
            })
            .to_string(),
        )?;
        assert!(is_enabled(&f.db, RUN, "core")?);
        assert!(!is_enabled(&f.db, RUN, "glyph")?);

        // Committed per-run owner enable takes precedence over the persisted off-switch.
        record_owner_setting(&mut f.db, "glyph", "pack-setting-enable-1", true, 10)?;
        assert!(is_enabled(&f.db, RUN, "glyph")?);

        // Committed per-run owner disable takes precedence back over the enable.
        record_owner_setting(&mut f.db, "glyph", "pack-setting-disable-2", false, 20)?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);

        // Corrupt JSON fails closed for a pack without a committed per-run setting.
        std::fs::write(&pref_path, "{not-json")?;
        assert!(preference_allows_pack_in(&state_dir, "glyph").is_err());

        // Unknown field fails closed (`deny_unknown_fields`).
        std::fs::write(
            &pref_path,
            json!({
                "schema": PREFERENCE_SCHEMA,
                "enabled": true,
                "disabled_packs": [],
                "updated_at": "2026-12-09T06:00:00Z",
                "app_version": "0.0.4",
                "updated_by": "owner",
                "extra": 1
            })
            .to_string(),
        )?;
        assert!(preference_allows_pack_in(&state_dir, "glyph").is_err());

        // Symlinked preference file fails closed.
        let target = f.dir.join("real-pref.json");
        std::fs::write(&target, "{}")?;
        std::fs::remove_file(&pref_path)?;
        std::os::unix::fs::symlink(&target, &pref_path)?;
        assert!(preference_allows_pack_in(&state_dir, "glyph").is_err());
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
        for pack in ["containers", "econ", "glyph", "harbor", "hillclimb"] {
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

    #[test]
    fn default_on_bootstrap_seal_sets_ready_and_respects_state_opt_out_and_disable() -> Result<()> {
        let mut f = fixture("default-on-seal")?;
        let envs = f.dir.join("envs");
        let digest = "d".repeat(64);
        std::fs::create_dir_all(envs.join(&digest))?;
        std::fs::write(envs.join(format!("{digest}.sha256")), "seal\n")?;
        TEST_ENVS_ROOT.with(|cell| *cell.borrow_mut() = Some(envs));

        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert!(!is_ready(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);

        let mut seals = std::collections::BTreeMap::new();
        seals.insert(
            "glyph".to_owned(),
            crate::default_pack_seals::DefaultPackSeal::Sealed {
                digest: digest.clone(),
            },
        );
        crate::default_pack_seals::write_seals_in(&f.dir, &seals)?;
        assert!(is_ready(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, Some(digest.clone()));
        assert!(!is_enabled(&f.db, RUN, "hillclimb")?);
        assert!(!is_ready(&f.db, RUN, "hillclimb")?);

        // The legacy role opt-out retains a default-on Glyph seal and disables subagents.
        let state_pref = f.dir.join(PREFERENCE_FILENAME);
        std::fs::write(
            &state_pref,
            json!({
                "schema": PREFERENCE_SCHEMA,
                "enabled": false,
                "disabled_packs": ["glyph", "pressure", "subagents", "tanha"],
                "updated_at": "2026-12-09T14:00:00Z",
                "app_version": "0.0.4",
                "updated_by": "owner"
            })
            .to_string(),
        )?;
        assert!(!preference_allows_pack_in(&f.dir, "subagents")?);
        assert!(is_enabled(&f.db, RUN, "glyph")?);
        assert!(is_ready(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, Some(digest));

        // A per-run owner disable still overrides the default seal.
        record_owner_setting(&mut f.db, "glyph", "pack-setting-disable-default", false, 15)?;
        assert!(!is_enabled(&f.db, RUN, "glyph")?);
        assert!(!is_ready(&f.db, RUN, "glyph")?);
        assert_eq!(active_render_digest(&f.db, RUN, "glyph")?, None);
        Ok(())
    }
}
