#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::*;
use crate::models;

struct Fixture {
    dir: std::path::PathBuf,
    db: Connection,
    run: String,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

const SYNTH: &str = "inkling-2-mini";
const CHATGPT: &str = "chatgpt-subscription";

fn fixture(name: &str, core: &str) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!("model-lists-{name}-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let run = format!("lists-{name}");
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [&run])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [&run])?;
    crate::journal::append_test_fact(&tx, &run, "run.started", 0, serde_json::json!({}))?;
    tx.commit()?;
    let profile = serde_json::json!({"protocol": 1, "core": core, "side": SYNTH, "wake": "manual"});
    crate::profiles::configure(&mut db, &run, serde_json::from_value(profile)?, None)?;
    Ok(Fixture { dir, db, run })
}

fn model(id: &str, availability: AvailabilityReason) -> Listed {
    Listed { availability, ..unlisted(id) }
}

fn usable_now(ids: &[&str]) -> Vec<Listed> {
    ids.iter().map(|id| model(id, AvailabilityReason::Available)).collect()
}

impl Fixture {
    fn listed(&mut self, provider: &str, account: &str, models: Vec<Listed>) -> Result<()> {
        settle(&mut self.db, &self.run, provider, Answer::Listed { account: account.to_owned(), models })?;
        confirm(&self.run, provider, true);
        Ok(())
    }

    fn refused(&mut self, provider: &str, reason: ListFault, account: Option<&str>) -> Result<()> {
        confirm(&self.run, provider, false);
        settle(&mut self.db, &self.run, provider, Answer::Refused { reason, account: account.map(str::to_owned) })
    }

    fn ids(&self, provider: &str) -> Result<Vec<String>> {
        selectable_ids(&self.db, &self.run, provider)
    }

    fn shown(&self, provider: &str) -> Result<(CatalogOrigin, Option<ListFault>)> {
        let view = view(&self.db, &self.run, provider)?;
        assert_eq!(view.observed_at.is_some(), view.origin != CatalogOrigin::Bundled);
        Ok((view.origin, view.fault))
    }

    fn choose(&mut self, provider: models::Provider, model: &str, effort: Option<&str>) -> Result<()> {
        models::set_target(&mut self.db, &self.run, "core", provider, Some(model), effort, false).map(|_| ())
    }

    fn entries(&self, provider: &str) -> Result<Vec<ModelCatalogEntry>> {
        let request = serde_json::from_value(serde_json::json!({"scope": {"provider": provider}}))?;
        Ok(crate::model_catalog::catalog_list(&self.db, &self.run, &request)?.models)
    }

    fn updates(&self) -> Result<Vec<serde_json::Value>> {
        let mut query = self.db.prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?;
        let rows = query.query_map(params![self.run, UPDATED], |row| row.get::<_, String>(0))?;
        rows.map(|raw| Ok(serde_json::from_str(&raw?)?)).collect()
    }
}

fn check(error: anyhow::Error) -> Option<&'static str> {
    error.downcast_ref::<crate::fault::Refusal>().map(|refusal| refusal.failed_check)
}

fn entry<'a>(entries: &'a [ModelCatalogEntry], id: &str) -> Result<&'a ModelCatalogEntry> {
    entries.iter().find(|entry| entry.identity.model_id == id).ok_or_else(|| anyhow::anyhow!("no entry for {id}"))
}

#[test]
fn a_model_the_account_lists_can_be_chosen_and_then_withdrawn() -> Result<()> {
    let mut f = fixture("listed", SYNTH)?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Bundled, None));
    let unseen = f.choose(models::Provider::Inkling, "unseen-1", None).err().and_then(check);
    assert_eq!(unseen, Some("model_supported_for_provider"));

    f.listed(SYNTH, "a", usable_now(&[SYNTH, "ember-1.1", "unseen-1"]))?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Live, None));
    assert_eq!(f.ids(SYNTH)?, [SYNTH, "ember-1.1", "unseen-1"]);
    f.choose(models::Provider::Inkling, "unseen-1", None)?;
    let effort = f.choose(models::Provider::Inkling, "unseen-1", Some("low")).err().and_then(check);
    assert_eq!(effort, Some("provider_effort_verified"));

    // The next list drops it. The choice stays visible and the send check refuses it.
    f.listed(SYNTH, "a", vec![model(SYNTH, AvailabilityReason::Available), model("ember-1.1", AvailabilityReason::AllowanceExhausted)])?;
    assert_eq!(f.ids(SYNTH)?, [SYNTH]);
    assert_eq!(models::selected(&f.db, &f.run, "core", SYNTH)?.as_deref(), Some("unseen-1"));
    let refusal = crate::model_catalog::core_refusal(&f.db, &f.run, SYNTH, "unseen-1")?;
    assert_eq!(refusal.map(|refusal| refusal.failed_check), Some("model_dispatch_authorized"));
    let entries = f.entries(SYNTH)?;
    assert_eq!(entry(&entries, "ember-1.1")?.authorization.availability, AvailabilityReason::AllowanceExhausted);
    assert_eq!(entry(&entries, "unseen-1")?.authorization.availability, AvailabilityReason::Unavailable);
    Ok(())
}

#[test]
fn one_account_never_sees_or_uses_another_ones_list() -> Result<()> {
    let mut f = fixture("accounts", SYNTH)?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "only-a"]))?;
    f.choose(models::Provider::Inkling, "only-a", None)?;
    f.listed(SYNTH, "b", usable_now(&[SYNTH, "only-b"]))?;
    assert_eq!(f.ids(SYNTH)?, [SYNTH, "only-b"]);
    assert!(entry(&f.entries(SYNTH)?, "only-a").is_err());
    let refusal = crate::model_catalog::core_refusal(&f.db, &f.run, SYNTH, "only-a")?;
    assert_eq!(refusal.map(|refusal| refusal.failed_check), Some("model_supported_for_provider"));

    // Account A again, and its provider does not answer: A's own list, kept from then.
    f.refused(SYNTH, ListFault::Unreachable, Some("a"))?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Cached, Some(ListFault::Unreachable)));
    assert_eq!(f.ids(SYNTH)?, [SYNTH, "only-a"]);
    // An account that never had a list, and a reply that came after the account changed.
    for (reason, account) in [(ListFault::Unreachable, Some("c")), (ListFault::AccountChanged, None)] {
        f.refused(SYNTH, reason, account)?;
        assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Bundled, Some(reason)));
        assert_eq!(f.ids(SYNTH)?, [SYNTH, "ember-1.1"]);
    }
    Ok(())
}

#[test]
fn a_restart_keeps_the_list_and_stops_calling_it_live() -> Result<()> {
    let mut f = fixture("restart", SYNTH)?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "unseen-1"]))?;
    confirm(&f.run, SYNTH, false);
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Cached, None));
    let entries = f.entries(SYNTH)?;
    let kept = &entry(&entries, "unseen-1")?.authorization;
    assert_eq!((kept.authorized, kept.availability), (false, AvailabilityReason::NotChecked));
    assert_eq!(f.shown(CHATGPT)?, (CatalogOrigin::Bundled, None));
    Ok(())
}

#[test]
fn a_damaged_list_is_named_and_the_built_in_one_stands_until_a_fetch() -> Result<()> {
    let mut f = fixture("damaged", SYNTH)?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "unseen-1"]))?;
    f.db.execute("UPDATE model_catalog_dynamic SET record_json='{' WHERE model_id='unseen-1'", [])?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Bundled, Some(ListFault::Damaged)));
    assert_eq!(f.ids(SYNTH)?, [SYNTH, "ember-1.1"]);
    assert!(f.entries(SYNTH)?.iter().all(|entry| !entry.authorization.authorized));
    let refusal = crate::model_catalog::core_refusal(&f.db, &f.run, SYNTH, "unseen-1")?;
    assert_eq!(refusal.map(|refusal| refusal.failed_check), Some("model_supported_for_provider"));

    f.db.execute("UPDATE model_lists SET body='['", [])?;
    f.refused(SYNTH, ListFault::Unreachable, Some("a"))?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Bundled, Some(ListFault::Damaged)));
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "unseen-1"]))?;
    assert_eq!(f.shown(SYNTH)?, (CatalogOrigin::Live, None));
    assert_eq!(f.ids(SYNTH)?, [SYNTH, "unseen-1"]);
    Ok(())
}

#[test]
fn signing_out_says_so_on_every_model() -> Result<()> {
    let mut f = fixture("signed-out", SYNTH)?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "unseen-1"]))?;
    f.refused(SYNTH, ListFault::SignedOut, None)?;
    let entries = f.entries(SYNTH)?;
    assert_eq!(entries.len(), 2);
    for entry in &entries {
        assert_eq!(entry.authorization.availability, AvailabilityReason::SignInNeeded);
        assert_eq!(entry.commercial.funding_source, FundingSource::SynthFree);
    }
    Ok(())
}

#[test]
fn the_account_s_list_narrows_efforts_and_never_adds_one() -> Result<()> {
    use ReasoningEffort::{High, Low, Max, Medium, Minimal, None as NoEffort, Xhigh};
    let mut f = fixture("efforts", CHATGPT)?;
    let chatgpt = models::Provider::ChatGptSubscription;
    let own = |id: &str, levels: &[ReasoningEffort], default| Listed {
        efforts: Some(ListedEfforts { levels: levels.to_vec(), default }),
        ..model(id, AvailabilityReason::Available)
    };
    f.listed(CHATGPT, "a", vec![
        own("gpt-7-new", &[Low, High, Minimal], Some(High)),
        own("gpt-6.2-sol", &[Low, Medium], None),
        model("gpt-6.3-astra", AvailabilityReason::Available),
        model("gpt-7-silent", AvailabilityReason::Available),
        own("gpt-7-none", &[], None),
    ])?;
    let offered = |f: &Fixture, id: &str| efforts(&f.db, &f.run, CHATGPT, id);
    assert_eq!(offered(&f, "gpt-7-new")?, OfferedEfforts::Offered { levels: vec![Low, High], default: Some(High) });
    assert_eq!(offered(&f, "gpt-6.2-sol")?, OfferedEfforts::Offered { levels: vec![Low, Medium], default: Some(Medium) });
    let route = OfferedEfforts::Offered {
        levels: vec![NoEffort, Low, Medium, High, Xhigh, Max],
        default: Some(Medium),
    };
    assert_eq!(offered(&f, "gpt-6.3-astra")?, route);
    assert_eq!(offered(&f, "gpt-7-silent")?, OfferedEfforts::Unverified);
    assert_eq!(offered(&f, "gpt-7-none")?, OfferedEfforts::Unsupported);
    for (id, effort, expected) in [
        ("gpt-7-new", "minimal", "reasoning_effort_supported"),
        ("gpt-7-silent", "low", "provider_effort_verified"),
        ("gpt-7-none", "low", "provider_accepts_reasoning_effort"),
    ] {
        assert_eq!(f.choose(chatgpt, id, Some(effort)).err().and_then(check), Some(expected), "{id} {effort}");
    }
    // What the list offers is what a selection accepts, for every model.
    for listed in f.entries(CHATGPT)?.iter().filter(|entry| entry.authorization.authorized) {
        for level in ["none", "minimal", "low", "medium", "high", "xhigh", "max"] {
            let offers = listed.efforts.supported.iter().flatten().any(|known| known.as_str() == level);
            let accepts = f.choose(chatgpt, &listed.identity.model_id, Some(level)).is_ok();
            assert_eq!(offers, accepts, "{} {level}", listed.identity.model_id);
        }
    }

    // A level withdrawn on an unchanged model is never sent again.
    f.choose(chatgpt, "gpt-7-new", Some("high"))?;
    f.listed(CHATGPT, "a", vec![own("gpt-7-new", &[Low], Some(Low))])?;
    let target = crate::effort_policy::Target { run: &f.run, role: "core", provider: CHATGPT, model: "gpt-7-new" };
    assert_eq!(crate::effort_policy::reserve(&f.db, target, Some("high"))?.effort, Some(Low));
    Ok(())
}

#[test]
fn a_change_is_announced_once_with_its_reason() -> Result<()> {
    let mut f = fixture("updated", SYNTH)?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "ember-1.1"]))?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "ember-1.1"]))?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "ember-1.1", "unseen-1"]))?;
    f.listed(SYNTH, "a", usable_now(&[SYNTH, "ember-1.1"]))?;
    f.listed(SYNTH, "b", usable_now(&[SYNTH, "ember-1.1"]))?;
    // The same models on another account are still another account's list.
    f.listed(SYNTH, "c", usable_now(&[SYNTH, "ember-1.1"]))?;
    f.refused(SYNTH, ListFault::SignedOut, None)?;
    let updates = f.updates()?;
    let reasons: Vec<_> = updates.iter().map(|event| event["reason"].as_str()).collect();
    assert_eq!(reasons, [
        Some("account_changed"), Some("refresh"), Some("revoked"), Some("account_changed"), Some("account_changed"),
        Some("account_changed"),
    ]);
    assert_eq!(updates[1]["added"][0]["model_id"], "unseen-1");
    assert_eq!(updates[2]["removed"][0]["model_id"], "unseen-1");
    assert!(updates.iter().all(|event| event["scope"]["session"] == f.run.as_str() && event["scope"]["provider"] == SYNTH));
    Ok(())
}

#[test]
fn a_price_is_the_provider_s_or_absent() -> Result<()> {
    let mut f = fixture("price", SYNTH)?;
    let price = PriceUnits {
        unit: "per_1m_tokens".to_owned(),
        currency: "USD".to_owned(),
        input_micros_per_unit: Some(400_000),
        output_micros_per_unit: None,
        cached_input_micros_per_unit: None,
        long_context_input_micros_per_unit: None,
    };
    let paid = Listed { funding: FundingSource::SynthPaid, price: Some(price.clone()), ..model(SYNTH, AvailabilityReason::Available) };
    f.listed(SYNTH, "a", vec![paid, model("unseen-1", AvailabilityReason::Available)])?;
    let entries = f.entries(SYNTH)?;
    let known = &entry(&entries, SYNTH)?.commercial;
    assert_eq!((known.funding_source, known.price_units.as_ref()), (FundingSource::SynthPaid, Some(&price)));
    let silent = &entry(&entries, "unseen-1")?.commercial;
    assert_eq!((silent.funding_source, silent.price_units.as_ref()), (FundingSource::Unknown, None));
    Ok(())
}

#[test]
fn a_new_morph_model_is_chosen_from_the_accounts_list_and_its_loss_is_not_hidden() -> Result<()> {
    const MORPH: &str = "morph-subscription";
    let mut f = fixture("morph-new", MORPH)?;
    let refused = f.choose(models::Provider::MorphSubscription, "vendor-new-1", None).expect_err("nobody listed it");
    assert_eq!(check(refused), Some("model_supported_for_provider"));

    let own = Listed { context_tokens: Some(65_536), ..model("vendor-new-1", AvailabilityReason::Available) };
    f.listed(MORPH, "key-1", vec![own])?;
    assert_eq!(f.ids(MORPH)?, ["vendor-new-1"]);
    assert_eq!(listed_context(&f.db, &f.run, MORPH, "vendor-new-1")?, Some(65_536));
    assert_eq!(efforts(&f.db, &f.run, MORPH, "vendor-new-1")?, OfferedEfforts::Unverified);
    let entry = f.entries(MORPH)?.into_iter().find(|entry| entry.identity.model_id == "vendor-new-1").expect("listed");
    assert_eq!((entry.modalities.inputs, entry.efforts.supported), (None, None), "nothing is guessed");
    f.choose(models::Provider::MorphSubscription, "vendor-new-1", None)?;

    f.listed(MORPH, "key-1", usable_now(&["vendor-new-2"]))?;
    assert_eq!(f.ids(MORPH)?, ["vendor-new-2"]);
    let lost = f.choose(models::Provider::MorphSubscription, "vendor-new-1", None).expect_err("it was withdrawn");
    assert!(check(lost).is_some());
    Ok(())
}

#[test]
fn an_account_only_model_needs_current_confirmation_but_remains_visible() -> Result<()> {
    let mut f = fixture("account-current", CHATGPT)?;
    let offered = ["gpt-6.3-astra", "fixture-catalogue-only"];
    let [builtin, extra] = offered;
    let request = serde_json::from_value(serde_json::json!({
        "scope": {"role": "core", "provider": CHATGPT}, "provider_id": CHATGPT, "model_id": extra
    }))?;
    f.listed(CHATGPT, "a", usable_now(&offered))?;
    crate::model_catalog::catalog_select(&mut f.db, &f.run, &request)?;
    confirm(&f.run, CHATGPT, false);
    for state in ["restart", "unreachable", "aged"] {
        if state == "unreachable" {
            f.refused(CHATGPT, ListFault::Unreachable, Some("a"))?;
        } else if state == "aged" {
            f.listed(CHATGPT, "a", usable_now(&offered))?;
            f.db.execute(
                "UPDATE model_list_views SET observed_at='2000-01-01T00:00:00Z' WHERE run=?1 AND provider_id=?2",
                params![f.run, CHATGPT],
            )?;
        }
        let entries = f.entries(CHATGPT)?;
        let displayed = entry(&entries, extra)?;
        assert_eq!(displayed.authorization.availability, AvailabilityReason::NotChecked, "{state}");
        assert!(!displayed.authorization.authorized, "{state}");
        assert!(displayed.authorization.grant_scope.is_none(), "{state}");
        let inspect = serde_json::from_value(serde_json::json!({"provider_id": CHATGPT, "model_id": extra}))?;
        let inspected = crate::model_catalog::catalog_inspect(&f.db, &f.run, &inspect)?;
        assert_eq!(inspected.freshness, CatalogFreshness::Stale, "{state}");
        assert_eq!(inspected.model.authorization, displayed.authorization, "{state}");
        let denied = Some("model_dispatch_authorized");
        let refusal = crate::model_catalog::core_refusal(&f.db, &f.run, CHATGPT, extra)?;
        assert_eq!(refusal.map(|value| value.failed_check), denied, "{state}");
        let chosen = crate::model_catalog::catalog_select(&mut f.db, &f.run, &request);
        assert_eq!(chosen.err().and_then(check), denied, "{state}");
        let target = f.choose(models::Provider::ChatGptSubscription, extra, None);
        assert_eq!(target.err().and_then(check), denied, "{state}");
        f.choose(models::Provider::ChatGptSubscription, builtin, None)?;
    }
    f.listed(CHATGPT, "a", usable_now(&offered))?;
    crate::model_catalog::catalog_select(&mut f.db, &f.run, &request)?;
    assert!(entry(&f.entries(CHATGPT)?, extra)?.authorization.authorized);
    assert!(crate::model_catalog::core_refusal(&f.db, &f.run, CHATGPT, extra)?.is_none());
    Ok(())
}
