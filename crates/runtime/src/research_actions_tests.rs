//! Tests for Core's `enable_pack` tool and doomed-approval prevention on `glyph_mount` / `hillclimb_launch`.

use std::path::PathBuf;

use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, params};
use serde::Serialize;
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::{
    edition::{EDITION, Edition, PUBLIC_BUNDLED_PACKS},
    files::Action,
    journal::{append_explicit, append_test_fact},
    pack_activation::TEST_ENVS_ROOT,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface, refused},
    turn_steps::StepKey,
};

#[expect(
    clippy::disallowed_types,
    reason = "tests decode JSON tool outputs at the wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "enable-pack-run";
const TURN: &str = "turn-1";
const IDENTITY: &str = "enable-pack-run/turn-1";

#[derive(Serialize)]
struct Empty {}

struct Fixture {
    dir: PathBuf,
    envs: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        TEST_ENVS_ROOT.with(|cell| cell.borrow_mut().take());
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn fixture(label: &str) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!(
        "research-enable-pack-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    let envs = dir.join("envs");
    std::fs::create_dir_all(&envs)?;
    TEST_ENVS_ROOT.with(|cell| *cell.borrow_mut() = Some(envs.clone()));
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    tx.execute(
        "INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)",
        [dir.to_str().context("dir_utf8")?],
    )?;
    let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, TURN, cause])?;
    tx.execute("INSERT INTO turns VALUES(?,'side-turn','side',?,NULL)", params![RUN, cause])?;
    tx.commit()?;
    Ok(Fixture { dir, envs, db, cause })
}

fn core_step(cause: i64) -> StepContext<'static> {
    StepContext {
        run: RUN,
        identity: IDENTITY,
        step: 0,
        turn: TURN,
        actor: "core",
        cause,
    }
}

fn call<'a>(call_id: &'a str, name: &'a str, arguments: &'a str) -> ToolCall<'a> {
    ToolCall { call_id, name, arguments }
}

fn seal_env(envs: &std::path::Path, digest: &str) -> Result<()> {
    std::fs::create_dir_all(envs.join(digest))?;
    std::fs::write(envs.join(format!("{digest}.sha256")), "seal\n")?;
    Ok(())
}

/// Simulate owner approval + delivery settlement for a Core-proposed `Action::EnablePack` effect.
fn approve_and_settle_enable_pack(
    db: &mut Connection,
    envs: &std::path::Path,
    effect: &str,
    digest: &str,
    pack: &str,
    backend_digest: &str,
) -> Result<()> {
    let tx = db.transaction()?;
    crate::effect_delivery::approve(&tx, RUN, effect, digest)?;
    let seq: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    append_explicit(
        &tx,
        RUN,
        "effect.succeeded",
        seq - 1,
        json!({"effect": effect}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Effect(effect),
            subject: SubjectId::Effect(effect),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    tx.execute(
        "UPDATE effects SET phase=?1, cursor=?2 WHERE run=?3 AND id=?4",
        params![EffectPhase::Succeeded.as_str(), seq, RUN, effect],
    )?;
    let receipt = json!({
        "pack": pack,
        "enabled": true,
        "digest": backend_digest,
        "environment": backend_digest,
    })
    .to_string();
    tx.execute(
        "UPDATE file_actions SET output=?1 WHERE run=?2 AND id=?3",
        params![receipt, RUN, effect],
    )?;
    tx.commit()?;
    seal_env(envs, backend_digest)?;
    Ok(())
}

#[test]
fn enable_pack_advertised_only_to_core_and_validates_pack_eligibility() -> Result<()> {
    let mut f = fixture("advertise")?;
    let registry = ToolRegistry::for_edition();
    let tx = f.db.transaction()?;
    let core_tools = registry.step_definitions(&tx, &StepKey { run: RUN, turn: TURN, step: 0 }, "core")?;
    assert!(core_tools.iter().any(|tool| tool.name == "enable_pack"));
    let side_tools = registry.step_definitions(&tx, &StepKey { run: RUN, turn: "side-turn", step: 0 }, "side")?;
    assert!(!side_tools.iter().any(|tool| tool.name == "enable_pack"));

    // Non-Core caller is refused UnknownTool.
    let side_ctx = StepContext { actor: "side", turn: "side-turn", ..core_step(f.cause) };
    assert_eq!(
        registry.dispatch(&tx, &side_ctx, &call("c0", "enable_pack", r#"{"pack":"glyph"}"#))?,
        refused(ToolRefusalCode::UnknownTool)
    );

    // Malformed / extra-field arguments refuse ToolArgumentsInvalid.
    for bad in ["{}", r#"{"pack":"glyph","extra":true}"#, r#"{"pack":42}"#, "not-json"] {
        assert_eq!(
            registry.dispatch(&tx, &core_step(f.cause), &call("c1", "enable_pack", bad))?,
            refused(ToolRefusalCode::ToolArgumentsInvalid),
            "{bad}"
        );
    }

    // Unknown packs refuse typed PackUnknown.
    let unknown = registry.dispatch(&tx, &core_step(f.cause), &call("c2", "enable_pack", r#"{"pack":"not_a_pack"}"#))?;
    assert!(matches!(unknown, ToolDispatch::RefusedWith { code: ToolRefusalCode::PackUnknown, .. }), "{unknown:?}");
    let wire: WireJson = serde_json::from_str(&unknown.settled_output().context("settled")?)?;
    assert_eq!(wire["code"], "pack_unknown");
    assert_eq!(wire["refusal"]["code"], "plugin_not_bundled");

    // Edition-scoped packs follow PUBLIC_BUNDLED_PACKS on public edition.
    for pack in ["pressure", "tanha"] {
        let dispatched = registry.dispatch(&tx, &core_step(f.cause), &call(pack, "enable_pack", &format!(r#"{{"pack":"{pack}"}}"#)))?;
        let admitted = EDITION == Edition::Beta || PUBLIC_BUNDLED_PACKS.contains(&pack);
        if admitted {
            assert!(matches!(dispatched, ToolDispatch::AwaitingApproval { .. }), "{pack}: {dispatched:?}");
        } else {
            assert!(matches!(dispatched, ToolDispatch::RefusedWith { code: ToolRefusalCode::PackUnavailable, .. }), "{pack}: {dispatched:?}");
        }
    }
    Ok(())
}

#[test]
fn enable_pack_proposes_then_completes_already_enabled_and_unblocks_launch_and_mount() -> Result<()> {
    let _cwd = crate::step_loop::tests::CWD
        .lock()
        .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
    let mut f = fixture("e2e")?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let request_sha = "a".repeat(64);
    let launch_args = json!({
        "algorithm": "gepa",
        "request": format!("craftax-{}.toml", &request_sha[..16]),
        "request_sha256": request_sha,
        "cost_usd_max": "1.00",
    })
    .to_string();

    // Before enabling hillclimb, hillclimb_launch refuses BEFORE proposing any card.
    {
        let tx = f.db.transaction()?;
        let blocked = registry.dispatch(&tx, &core_step(f.cause), &call("l0", "hillclimb_launch", &launch_args))?;
        assert!(matches!(blocked, ToolDispatch::RefusedWith { code: ToolRefusalCode::PackNotEnabled, .. }), "{blocked:?}");
        let wire: WireJson = serde_json::from_str(&blocked.settled_output().context("settled")?)?;
        assert_eq!(wire["code"], "pack_not_enabled");
        assert_eq!(wire["refusal"]["code"], "plugin_disabled");
        assert!(wire["refusal"]["cause"].as_str().is_some_and(|c| c.contains("enable_pack") && c.contains("hillclimb")));
        let proposals: i64 = tx.query_row("SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed'", [RUN], |r| r.get(0))?;
        assert_eq!(proposals, 0, "doomed hillclimb_launch must never propose an approval card");
    }

    // Core calls enable_pack("hillclimb") -> proposes pack-setting-* card.
    let (effect_id, digest) = {
        let tx = f.db.transaction()?;
        let first = registry.dispatch(&tx, &core_step(f.cause), &call("e1", "enable_pack", r#"{"pack":"hillclimb"}"#))?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } = first else {
            anyhow::bail!("expected AwaitingApproval, got {first:?}");
        };
        assert!(effect_id.starts_with("pack-setting-"), "{effect_id}");
        let (name, action): (String, String) = tx.query_row(
            "SELECT e.name, f.action FROM effects e JOIN file_actions f USING(run,id) WHERE e.run=? AND e.id=?",
            params![RUN, effect_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_eq!(name, "synth-plugin-hillclimb.json");
        assert_eq!(serde_json::from_str::<Action>(&action)?, Action::EnablePack);
        tx.commit()?;
        (effect_id, digest)
    };

    // Owner approves and delivery succeeds with a sealed backend env.
    let hc_digest = "b".repeat(64);
    approve_and_settle_enable_pack(&mut f.db, &f.envs, &effect_id, &digest, "hillclimb", &hc_digest)?;

    // Calling enable_pack("hillclimb") again now completes immediately with already_enabled: true.
    {
        let tx = f.db.transaction()?;
        let already = registry.dispatch(&tx, &core_step(f.cause), &call("e2", "enable_pack", r#"{"pack":"hillclimb"}"#))?;
        let ToolDispatch::Completed { output_json } = already else {
            anyhow::bail!("expected Completed already_enabled, got {already:?}");
        };
        let wire: WireJson = serde_json::from_str(&output_json)?;
        assert_eq!(wire["status"], "complete");
        assert_eq!(wire["output"], json!({"pack": "hillclimb", "enabled": true, "already_enabled": true}));

        // Now hillclimb_launch proposes cleanly!
        let proposed = registry.dispatch(&tx, &core_step(f.cause), &call("l1", "hillclimb_launch", &launch_args))?;
        assert!(matches!(proposed, ToolDispatch::AwaitingApproval { .. }), "{proposed:?}");
        tx.commit()?;
    }

    // Verify glyph_mount refuses before glyph is enabled, then proposes once glyph is enabled.
    let previous_cwd = std::env::current_dir()?;
    std::env::set_current_dir(&f.dir)?;
    let glyph_result = (|| -> Result<()> {
        let spec = b"name = \"Craftax\"\n";
        std::fs::write(f.dir.join("synth-code-view.toml"), spec)?;
        let spec_sha = format!("{:x}", Sha256::digest(spec));
        let mount_args = json!({
            "request_sha256": request_sha,
            "view_spec_sha256": spec_sha,
        })
        .to_string();

        {
            let tx = f.db.transaction()?;
            let blocked = registry.dispatch(&tx, &core_step(f.cause), &call("m0", "glyph_mount", &mount_args))?;
            assert!(matches!(blocked, ToolDispatch::RefusedWith { code: ToolRefusalCode::PackNotEnabled, .. }), "{blocked:?}");
            let wire: WireJson = serde_json::from_str(&blocked.settled_output().context("settled")?)?;
            assert!(wire["refusal"]["cause"].as_str().is_some_and(|c| c.contains("enable_pack") && c.contains("glyph")));
        }

        let (glyph_effect, glyph_digest) = {
            let tx = f.db.transaction()?;
            let proposed = registry.dispatch(&tx, &core_step(f.cause), &call("eg1", "enable_pack", r#"{"pack":"glyph"}"#))?;
            let ToolDispatch::AwaitingApproval { effect_id, digest } = proposed else {
                anyhow::bail!("expected AwaitingApproval for glyph, got {proposed:?}");
            };
            tx.commit()?;
            (effect_id, digest)
        };
        approve_and_settle_enable_pack(&mut f.db, &f.envs, &glyph_effect, &glyph_digest, "glyph", &"c".repeat(64))?;

        let tx = f.db.transaction()?;
        let mounted = registry.dispatch(&tx, &core_step(f.cause), &call("m1", "glyph_mount", &mount_args))?;
        assert!(matches!(mounted, ToolDispatch::AwaitingApproval { .. }), "{mounted:?}");
        tx.commit()?;
        Ok(())
    })();
    std::env::set_current_dir(previous_cwd)?;
    glyph_result
}

/// The gepa11 terminal fact (seq 144), trimmed to the fields `hillclimb_results` projects plus
/// a map the projection must leave out (lane:hcread).
fn hillclimb_fact(producer_run: &str, lifecycle: &str, held_out: WireJson) -> WireJson {
    json!({
        "source": "craftax-src", "plugin": "glyph", "id": format!("job-{lifecycle}"),
        "dialect": "glyph-state", "dialect_version": 2, "kind": "state",
        "payload": {"run": producer_run, "status": "idle", "map": ["T....."],
            "hillclimb": {"lifecycle": lifecycle, "held_out": held_out,
                "paired_policies": {"seed": "sha256:seed", "selected": "sha256:seed"},
                "seed_score": 0.0, "selected_dev": 0.0, "rollouts_completed": 7,
                "failures": null, "spend_micros": 1902, "observed_dev_curve": [{"score": 0.0, "seq": 1}]}}
    })
}

fn results(registry: &ToolRegistry, db: &mut Connection, cause: i64, call_id: &str) -> Result<WireJson> {
    let tx = db.transaction()?;
    let dispatch = registry.dispatch(&tx, &core_step(cause), &call(call_id, "hillclimb_results", "{}"))?;
    let ToolDispatch::Completed { output_json } = dispatch else {
        anyhow::bail!("expected Completed, got {dispatch:?}");
    };
    tx.commit()?;
    let wire: WireJson = serde_json::from_str(&output_json)?;
    Ok(wire["output"]["campaigns"].clone())
}

#[test]
fn hillclimb_results_is_offered_and_dispatched_only_to_core_with_hillclimb_ready() -> Result<()> {
    let mut f = fixture("hcread-gate")?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let offered = |db: &mut Connection, turn: &str, actor: &str| -> Result<bool> {
        let tx = db.transaction()?;
        let tools = registry.step_definitions(&tx, &StepKey { run: RUN, turn, step: 0 }, actor)?;
        Ok(tools.iter().any(|tool| tool.name == "hillclimb_results"))
    };
    assert!(!offered(&mut f.db, TURN, "core")?, "not offered before hillclimb is enabled");
    {
        let tx = f.db.transaction()?;
        let blocked = registry.dispatch(&tx, &core_step(f.cause), &call("r0", "hillclimb_results", "{}"))?;
        assert!(matches!(blocked, ToolDispatch::RefusedWith { code: ToolRefusalCode::PackNotEnabled, .. }), "{blocked:?}");
    }
    let (effect, digest) = {
        let tx = f.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            registry.dispatch(&tx, &core_step(f.cause), &call("e1", "enable_pack", r#"{"pack":"hillclimb"}"#))?
        else {
            anyhow::bail!("enable_pack did not propose");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    approve_and_settle_enable_pack(&mut f.db, &f.envs, &effect, &digest, "hillclimb", &"b".repeat(64))?;
    assert!(offered(&mut f.db, TURN, "core")?, "offered once hillclimb is ready");
    assert!(!offered(&mut f.db, "side-turn", "side")?, "never offered to a side step");
    let tx = f.db.transaction()?;
    let side = StepContext { actor: "side", turn: "side-turn", ..core_step(f.cause) };
    assert_eq!(registry.dispatch(&tx, &side, &call("r1", "hillclimb_results", "{}"))?, refused(ToolRefusalCode::UnknownTool));
    assert_eq!(
        registry.dispatch(&tx, &core_step(f.cause), &call("r2", "hillclimb_results", r#"{"x":1}"#))?,
        refused(ToolRefusalCode::ToolArgumentsInvalid)
    );
    // Reading never proposes an approval card.
    registry.dispatch(&tx, &core_step(f.cause), &call("r3", "hillclimb_results", "{}"))?;
    let proposals: i64 = tx.query_row(
        "SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed' AND json_extract(payload,'$.action')<>'enable_pack'",
        [RUN],
        |r| r.get(0),
    )?;
    assert_eq!(proposals, 0);
    Ok(())
}

#[test]
fn hillclimb_results_projects_the_launched_campaign_and_replays_its_recorded_output() -> Result<()> {
    let mut f = fixture("hcread-read")?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let (effect, digest) = {
        let tx = f.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            registry.dispatch(&tx, &core_step(f.cause), &call("e1", "enable_pack", r#"{"pack":"hillclimb"}"#))?
        else {
            anyhow::bail!("enable_pack did not propose");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    approve_and_settle_enable_pack(&mut f.db, &f.envs, &effect, &digest, "hillclimb", &"b".repeat(64))?;
    assert_eq!(results(&registry, &mut f.db, f.cause, "none")?, json!([]), "no launch in this session");

    let request_sha = "a".repeat(64);
    let launch_args = json!({"algorithm": "gepa", "request": format!("craftax-{}.toml", &request_sha[..16]),
        "request_sha256": request_sha, "cost_usd_max": "1.00"})
    .to_string();
    let launch = {
        let tx = f.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id, .. } =
            registry.dispatch(&tx, &core_step(f.cause), &call("l1", "hillclimb_launch", &launch_args))?
        else {
            anyhow::bail!("launch did not propose");
        };
        tx.commit()?;
        effect_id
    };
    let pending = results(&registry, &mut f.db, f.cause, "pending")?;
    assert_eq!(pending[0]["state"], "launch_pending");
    assert_eq!(pending[0]["launch_effect"], json!(launch));

    let producer = "01a25393-ffeb-7ca3-950a-dbbf2dc25f86";
    {
        let tx = f.db.transaction()?;
        tx.execute("UPDATE effects SET phase=?1 WHERE run=?2 AND id=?3", params![EffectPhase::Succeeded.as_str(), RUN, launch])?;
        append_test_fact(&tx, RUN, "view.mounted", f.cause,
            json!({"plugin": "glyph", "source": "craftax-src", "producer_run": producer, "request_sha256": request_sha}))?;
        // Another producer run's fact on the same source is never this campaign's.
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact("other-run", "completed", json!({"mean_delta": 9.0, "ci_low": 9.0, "ci_high": 9.0, "pairs": 2})))?;
        tx.commit()?;
    }
    let awaiting = results(&registry, &mut f.db, f.cause, "awaiting")?;
    assert_eq!(awaiting[0]["state"], "awaiting_first_fact");
    assert_eq!(awaiting[0]["progress"], json!(null));

    {
        let tx = f.db.transaction()?;
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "running", json!(null)))?;
        tx.commit()?;
    }
    let running = results(&registry, &mut f.db, f.cause, "running")?;
    assert_eq!(running[0]["state"], "running");
    assert_eq!(running[0]["terminal"], false);
    assert_eq!(running[0]["progress"]["held_out"], json!(null), "no measurement is null, never 0");

    let terminal_seq = {
        let tx = f.db.transaction()?;
        let seq = append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "completed",
            json!({"mean_delta": 0.0523, "ci_low": -0.0344, "ci_high": 0.1389, "ci_method": "paired_t_95_gepa_live_v1", "pairs": 2})))?;
        tx.commit()?;
        seq
    };
    let done = results(&registry, &mut f.db, f.cause, "done")?;
    assert_eq!(done[0]["state"], "completed");
    assert_eq!(done[0]["terminal"], true);
    assert_eq!(done[0]["producer_run"], producer);
    let progress = &done[0]["progress"];
    assert_eq!(progress["fact_seq"], terminal_seq);
    assert_eq!(progress["held_out"], json!({"mean_delta": 0.0523, "ci_low": -0.0344, "ci_high": 0.1389, "ci_method": "paired_t_95_gepa_live_v1", "pairs": 2}));
    assert_eq!(progress["paired_policies"]["selected"], "sha256:seed");
    assert_eq!(progress["spend_micros"], 1902);
    assert_eq!(progress["rollouts_completed"], 7);
    assert!(progress.get("map").is_none() && progress.get("observed_dev_curve").is_none());

    // Replay: the same call returns its recorded output even after newer facts land.
    {
        let tx = f.db.transaction()?;
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "failed", json!(null)))?;
        tx.commit()?;
    }
    assert_eq!(results(&registry, &mut f.db, f.cause, "running")?, running, "a replayed call is journal-deterministic");
    assert_eq!(results(&registry, &mut f.db, f.cause, "later")?[0]["state"], "failed");
    Ok(())
}

#[test]
fn campaign_state_terminal_set_matches_the_observer() {
    use crate::campaign_read::CampaignState;
    for (lifecycle, terminal) in [("completed", true), ("failed", true), ("cancelled", true), ("in_doubt", true), ("running", false), ("queued", false)] {
        assert_eq!(CampaignState::from_lifecycle(lifecycle).terminal(), terminal, "{lifecycle}");
    }
}

/// Guard (lane:hcread): the production ticker pass journals one `research.campaign.terminal`
/// fact and queues one engine input to Core when a campaign Core launched turns terminal, and
/// never for a running one or twice for the same launch.
#[test]
fn a_terminal_campaign_wakes_core_once_through_the_ticker() -> Result<()> {
    let mut f = fixture("hcread-wake")?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let (effect, digest) = {
        let tx = f.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            registry.dispatch(&tx, &core_step(f.cause), &call("e1", "enable_pack", r#"{"pack":"hillclimb"}"#))?
        else {
            anyhow::bail!("enable_pack did not propose");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    approve_and_settle_enable_pack(&mut f.db, &f.envs, &effect, &digest, "hillclimb", &"b".repeat(64))?;
    let request_sha = "a".repeat(64);
    let launch_args = json!({"algorithm": "gepa", "request": format!("craftax-{}.toml", &request_sha[..16]),
        "request_sha256": request_sha, "cost_usd_max": "1.00"})
    .to_string();
    let producer = "01a25393-ffeb-7ca3-950a-dbbf2dc25f86";
    {
        let tx = f.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id: launch, .. } =
            registry.dispatch(&tx, &core_step(f.cause), &call("l1", "hillclimb_launch", &launch_args))?
        else {
            anyhow::bail!("launch did not propose");
        };
        tx.execute("UPDATE effects SET phase=?1 WHERE run=?2 AND id=?3", params![EffectPhase::Succeeded.as_str(), RUN, launch])?;
        append_test_fact(&tx, RUN, "view.mounted", f.cause,
            json!({"plugin": "glyph", "source": "craftax-src", "producer_run": producer, "request_sha256": request_sha}))?;
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "running", json!(null)))?;
        tx.commit()?;
    }
    let pass = |db: &mut Connection, at: i64| -> Result<()> {
        let tx = db.transaction()?;
        crate::wakes::ticker::journal_pass(&tx, at)?;
        tx.commit()?;
        Ok(())
    };
    let notices = |db: &Connection| -> Result<(i64, Vec<(String, String, String)>)> {
        let facts: i64 = db.query_row("SELECT COUNT(*) FROM events WHERE run=? AND kind='research.campaign.terminal'", [RUN], |r| r.get(0))?;
        let mut statement = db.prepare("SELECT id, target, entry FROM input_queue WHERE run=? AND id LIKE 'campaign-terminal-%'")?;
        let inputs = statement
            .query_map([RUN], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok((facts, inputs))
    };
    pass(&mut f.db, 1_000)?;
    assert_eq!(notices(&f.db)?.0, 0, "a running campaign wakes nobody");
    {
        let tx = f.db.transaction()?;
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "completed", json!(null)))?;
        tx.commit()?;
    }
    pass(&mut f.db, 1_500)?;
    assert_eq!(notices(&f.db)?.0, 0, "completed before its held-out result lands wakes nobody yet");
    {
        let tx = f.db.transaction()?;
        append_test_fact(&tx, RUN, "source.fact", f.cause, hillclimb_fact(producer, "completed",
            json!({"mean_delta": 0.0, "ci_low": 0.0, "ci_high": 0.0, "pairs": 2})))?;
        tx.commit()?;
    }
    pass(&mut f.db, 2_000)?;
    pass(&mut f.db, 3_000)?;
    let (facts, inputs) = notices(&f.db)?;
    assert_eq!(facts, 1, "one terminal fact per launch");
    assert_eq!(inputs.len(), 1, "one Core input per launch: {inputs:?}");
    assert_eq!(inputs[0].1, "core");
    assert!(inputs[0].2.contains("hillclimb_results") && inputs[0].2.contains("completed"), "{}", inputs[0].2);
    Ok(())
}
