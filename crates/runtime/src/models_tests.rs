use super::*;
use crate::profiles;
use anyhow::Context as _;

fn ids(provider: &str) -> Result<Vec<&'static str>> {
    Ok(model_routes::provider(provider).context("provider routes")?.model_ids())
}

#[test]
fn snapshot_reports_effort_for_chatgpt_subscription_and_omits_it_for_inkling() -> Result<()> {
    let dir = std::env::temp_dir().join(format!(
        "models-snapshot-test-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let result = (|| -> Result<()> {
        let mut db = crate::journal::open(&dir)?;
        let run = "models-run";
        {
            let tx = db.transaction()?;
            tx.execute("INSERT INTO runs VALUES(?)", [run])?;
            tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
            crate::journal::append_test_fact(&tx, run, "run.started", 0, serde_json::json!({}))?;
            tx.commit()?;
        }
        let profile_json = serde_json::json!({
            "protocol": 1,
            "core": "chatgpt-subscription",
            "side": "inkling-2-mini",
            "wake": "manual"
        });
        profiles::configure(&mut db, run, serde_json::from_value(profile_json.clone())?, None)?;
        let profile: Profile = serde_json::from_value(profile_json)?;
        set(
            &mut db,
            run,
            "core",
            Provider::ChatGptSubscription,
            Some("gpt-6.2-sol"),
            Some("high"),
        )?;

        let snap = snapshot(&db, run, Some(&profile))?;
        let core = snap
            .targets
            .iter()
            .find(|t| t.role == "core")
            .context("core target missing")?;
        let side = snap
            .targets
            .iter()
            .find(|t| t.role == "side")
            .context("side target missing")?;
        assert_eq!(core.effort, Some(ReasoningEffort::High));
        assert_eq!(side.effort, None);

        let core_json = serde_json::to_value(core)?;
        let side_json = serde_json::to_value(side)?;
        assert_eq!(core_json.get("effort"), Some(&serde_json::json!("high")));
        assert_eq!(side_json.get("effort"), None);
        assert_eq!(core_json["supported_model_ids"], serde_json::json!(ids("chatgpt-subscription")?));
        validate(&db, run, Provider::ChatGptSubscription, "gpt-6.3-astra")?;
        assert_eq!(side_json["supported_model_ids"], serde_json::json!(ids("inkling-2-mini")?));
        for model in ids("inkling-2-mini")? {
            validate(&db, run, Provider::Inkling, model)?;
        }
        for model in ids("chatgpt-subscription")? {
            validate(&db, run, Provider::ChatGptSubscription, model)?;
        }
        assert!(validate(&db, run, Provider::ChatGptSubscription, "unknown").is_err());
        assert!(validate(&db, run, Provider::Inkling, "muse-ember-1.1").is_err());

        let mut shoal_profile = serde_json::to_value(&profile)?;
        shoal_profile["core"] = serde_json::json!("inkling-2-mini");
        let shoal_profile: Profile = serde_json::from_value(shoal_profile)?;
        let shoal_snapshot = snapshot(&db, run, Some(&shoal_profile))?;
        let shoal_core = shoal_snapshot.targets.iter().find(|t| t.role == "core")
            .context("Shoal Core target missing")?;
        assert_eq!(shoal_core.supported_model_ids, ["inkling-2-mini", "ember-1.1"]);
        validate(&db, run, Provider::Inkling, "ember-1.1")?;

        // Without a chosen effort the target names the route default, never null.
        set(
            &mut db,
            run,
            "core",
            Provider::ChatGptSubscription,
            Some("gpt-6.2-sol"),
            None,
        )?;
        let default_snap = snapshot(&db, run, Some(&profile))?;
        let default_core = default_snap
            .targets
            .iter()
            .find(|t| t.role == "core")
            .context("core target missing")?;
        assert_eq!(default_core.effort, Some(ReasoningEffort::Medium));

        let mut side_profile = serde_json::to_value(&profile)?;
        side_profile["side"] = serde_json::json!("chatgpt-subscription");
        side_profile["subagents"] = serde_json::json!("on");
        profiles::configure(
            &mut db,
            run,
            serde_json::from_value(side_profile.clone())?,
            None,
        )?;
        let side_profile: Profile = serde_json::from_value(side_profile)?;
        {
            let tx = db.transaction()?;
            crate::wakes::policy::start(&tx, run, 0)?;
            tx.commit()?;
        }
        for (role, effort) in [("manager", "high"), ("visualizer", "low")] {
            set(
                &mut db,
                run,
                role,
                Provider::ChatGptSubscription,
                Some("gpt-6.2-sol"),
                Some(effort),
            )?;
        }
        let snapshot = snapshot(&db, run, Some(&side_profile))?;
        for (role, effort) in [("manager", "high"), ("visualizer", "low")] {
            let mut targets = snapshot.targets.iter().filter(|target| target.role == role);
            let target = targets.next().context("profile agent target missing")?;
            assert_eq!(target.model, "gpt-6.2-sol");
            assert_eq!(
                target.effort.map(ReasoningEffort::as_str),
                Some(effort),
            );
            assert!(targets.next().is_none());
        }
        Ok(())
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result
}
