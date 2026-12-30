//! What each account's model list said, and which list the run shows now (SUB-613, SUB-614).
//!
//! A list is kept per run, provider and account, so one account never sees another's. A run
//! belongs to one workspace. `view` says whether the list shown was fetched now, kept from an
//! earlier time or built in, and why it is not fresh.
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::Mutex,
};

use anyhow::Result;
use engine_core::limits::{
    MODEL_DISCOVERY_MODELS_MAX, MODEL_LIST_ACCOUNTS_KEPT_MAX, MODEL_LIST_FRESH_SECONDS_MAX,
};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    domain_refusal::DomainRefusalCode,
    journal::append_explicit,
    model_catalog::{
        AuthoritySource, AvailabilityReason, CatalogFreshness, CatalogOrigin, CatalogScope, CatalogUpdateReason,
        DispatchAuthorization, DynamicCatalogRecord, EffortSupport, FundingSource, KeptRecords, ListFault,
        MODEL_CATALOG_SCHEMA_VERSION, Modality, ModelCatalogEntry, ModelIdentity, ModelLifecycle, ModelUpdatedEvent,
        PriceUnits, ReasoningEffort, bundled_documented_entries, default_route_affordances, kept_records,
        replace_records, table_exists,
    },
    model_routes::{self, Efforts, ProviderRoutes},
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS model_lists(
    run TEXT NOT NULL REFERENCES runs, provider_id TEXT NOT NULL, account TEXT NOT NULL,
    observed_at TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(run, provider_id, account));
    CREATE TABLE IF NOT EXISTS model_list_views(
    run TEXT NOT NULL REFERENCES runs, provider_id TEXT NOT NULL,
    account TEXT, observed_at TEXT, fault TEXT,
    PRIMARY KEY(run, provider_id));";
const UPDATED: &str = "model/updated";

/// One model as the provider reported it to the account. An absent field was not reported.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Listed {
    pub(crate) id: String,
    pub(crate) availability: AvailabilityReason,
    pub(crate) funding: FundingSource,
    pub(crate) display_name: Option<String>,
    pub(crate) efforts: Option<ListedEfforts>,
    pub(crate) inputs: Option<Vec<Modality>>,
    pub(crate) context_tokens: Option<u64>,
    pub(crate) price: Option<PriceUnits>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ListedEfforts {
    pub(crate) levels: Vec<ReasoningEffort>,
    pub(crate) default: Option<ReasoningEffort>,
}

/// What the provider process learned. `account` is an opaque key, never a name or a token.
#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Answer {
    Listed { account: String, models: Vec<Listed> },
    /// `account` is set when the account is known but its list could not be read.
    Refused { reason: ListFault, account: Option<String> },
}

pub(crate) struct ListView {
    pub(crate) freshness: CatalogFreshness,
    pub(crate) origin: CatalogOrigin,
    pub(crate) observed_at: Option<String>,
    pub(crate) fault: Option<ListFault>,
    pub(crate) account: Option<String>,
}

impl ListView {
    pub(crate) fn account_confirmed(&self) -> bool {
        self.origin == CatalogOrigin::Live
            && self.account.is_some()
            && self.observed_at.is_some()
            && self.freshness == CatalogFreshness::Fresh
    }

    /// Nobody asked a provider for a list.
    pub(crate) const fn unasked() -> Self {
        Self::built_in(None)
    }

    const fn built_in(fault: Option<ListFault>) -> Self {
        Self {
            origin: CatalogOrigin::Bundled,
            freshness: CatalogFreshness::Unknown,
            observed_at: None,
            fault,
            account: None,
        }
    }
}

/// The efforts a request for one model may carry.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum OfferedEfforts {
    Offered { levels: Vec<ReasoningEffort>, default: Option<ReasoningEffort> },
    Unsupported,
    /// Nobody has verified that this route or model takes one.
    Unverified,
}

/// Lists the provider confirmed since this process started and has not refused since.
static CONFIRMED: Mutex<BTreeSet<(String, String)>> = Mutex::new(BTreeSet::new());

pub(crate) fn confirm(run: &str, provider: &str, live: bool) {
    let key = (run.to_owned(), provider.to_owned());
    if let Ok(mut confirmed) = CONFIRMED.lock() {
        if live { confirmed.insert(key); } else { confirmed.remove(&key); }
    }
}

/// Where the list a client shows for `provider` came from, when, and why it is not fresh.
pub(crate) fn view(db: &Connection, run: &str, provider: &str) -> Result<ListView> {
    let kept = kept_records(db, run, provider)?;
    let KeptRecords::Read(records) = kept else {
        return Ok(ListView::built_in(Some(ListFault::Damaged)));
    };
    let shown = shown_list(db, run, provider)?;
    if records.is_empty() {
        return Ok(ListView::built_in(shown.and_then(|(_, _, fault)| fault)));
    }
    let (account, observed_at, fault) = shown.unwrap_or_default();
    let key = (run.to_owned(), provider.to_owned());
    let live = fault.is_none() && CONFIRMED.lock().is_ok_and(|confirmed| confirmed.contains(&key));
    let origin = if live { CatalogOrigin::Live } else { CatalogOrigin::Cached };
    let freshness = freshness(db, origin, observed_at.as_deref())?;
    Ok(ListView { origin, freshness, observed_at, fault, account })
}

type Shown = (Option<String>, Option<String>, Option<ListFault>);

fn shown_list(db: &Connection, run: &str, provider: &str) -> Result<Option<Shown>> {
    if !table_exists(db, "model_list_views")? {
        return Ok(None);
    }
    let row: Option<(Option<String>, Option<String>, Option<String>)> = db
        .query_row(
            "SELECT account, observed_at, fault FROM model_list_views WHERE run=?1 AND provider_id=?2",
            params![run, provider],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    // A fault this build cannot read still means the list is not fresh.
    Ok(row.map(|(account, observed_at, fault)| {
        let fault = fault.map(|name| serde_json::from_str(&name).unwrap_or(ListFault::Damaged));
        (account, observed_at, fault)
    }))
}

fn freshness(db: &Connection, origin: CatalogOrigin, observed_at: Option<&str>) -> Result<CatalogFreshness> {
    Ok(match (origin, observed_at) {
        (CatalogOrigin::Bundled, _) => CatalogFreshness::Unknown,
        (CatalogOrigin::Cached, _) => CatalogFreshness::Stale,
        (CatalogOrigin::Live, None) => CatalogFreshness::Fresh,
        (CatalogOrigin::Live, Some(at)) => {
            let age: Option<i64> = db.query_row(
                "SELECT CAST(strftime('%s','now') AS INTEGER) - CAST(strftime('%s',?1) AS INTEGER)",
                [at],
                |row| row.get(0),
            )?;
            if age.is_some_and(|age| (0..=MODEL_LIST_FRESH_SECONDS_MAX).contains(&age)) {
                CatalogFreshness::Fresh
            } else {
                CatalogFreshness::Stale
            }
        }
    })
}

/// Make `answer` the list the run shows, and journal `model/updated` when the choices change.
pub(crate) fn settle(db: &mut Connection, run: &str, provider: &str, answer: Answer) -> Result<()> {
    let tx = db.transaction()?;
    tx.execute_batch(SCHEMA)?;
    let previous = view(&tx, run, provider)?;
    let before = usable(&tx, run, provider)?;
    let revision = crate::model_catalog::revision(&tx, run)?;
    match answer {
        Answer::Listed { account, models } => {
            let earlier = kept_list(&tx, run, provider, &account)?;
            let merged = with_withdrawn(models, earlier);
            keep(&tx, run, provider, &account, &merged)?;
            let at = now(&tx)?;
            show(&tx, run, provider, Some((account.as_str(), at.as_str())), None, &merged)?;
        }
        Answer::Refused { reason, account } => {
            let kept = match account.as_deref() {
                Some(account) => kept_list(&tx, run, provider, account)?,
                None => KeptList::Missing,
            };
            match (kept, account) {
                (KeptList::Read { observed_at, models }, Some(account)) => {
                    show(&tx, run, provider, Some((account.as_str(), observed_at.as_str())), Some(reason), &models)?;
                }
                (KeptList::Damaged, _) => show(&tx, run, provider, None, Some(ListFault::Damaged), &[])?,
                (_, _) => show(&tx, run, provider, None, Some(reason), &[])?,
            }
        }
    }
    announce(&tx, run, provider, &previous, &before, &revision)?;
    tx.commit()?;
    Ok(())
}

enum KeptList {
    Missing,
    Damaged,
    Read { observed_at: String, models: Vec<Listed> },
}

fn kept_list(db: &Connection, run: &str, provider: &str, account: &str) -> Result<KeptList> {
    let row: Option<(String, String)> = db
        .query_row(
            "SELECT observed_at, body FROM model_lists WHERE run=?1 AND provider_id=?2 AND account=?3",
            params![run, provider, account],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((observed_at, body)) = row else { return Ok(KeptList::Missing) };
    Ok(match serde_json::from_str(&body) {
        Ok(models) => KeptList::Read { observed_at, models },
        Err(_) => KeptList::Damaged,
    })
}

/// A model this account listed before and does not list now stays named, as unavailable.
fn with_withdrawn(mut models: Vec<Listed>, earlier: KeptList) -> Vec<Listed> {
    let KeptList::Read { models: earlier, .. } = earlier else { return models };
    let listed: BTreeSet<String> = models.iter().map(|model| model.id.clone()).collect();
    let room = MODEL_DISCOVERY_MODELS_MAX.saturating_sub(models.len());
    let withdrawn = earlier.into_iter().filter(|model| !listed.contains(&model.id)).take(room);
    models.extend(withdrawn.map(|model| Listed { availability: AvailabilityReason::Unavailable, ..model }));
    models
}

fn keep(tx: &Transaction<'_>, run: &str, provider: &str, account: &str, models: &[Listed]) -> Result<()> {
    tx.execute(
        "INSERT INTO model_lists VALUES(?1,?2,?3,?4,?5) ON CONFLICT(run,provider_id,account)
         DO UPDATE SET observed_at=excluded.observed_at, body=excluded.body",
        params![run, provider, account, now(tx)?, serde_json::to_string(models)?],
    )?;
    tx.execute(
        "DELETE FROM model_lists WHERE run=?1 AND provider_id=?2 AND account NOT IN(
         SELECT account FROM model_lists WHERE run=?1 AND provider_id=?2
         ORDER BY account=?3 DESC, observed_at DESC LIMIT ?4)",
        params![run, provider, account, MODEL_LIST_ACCOUNTS_KEPT_MAX],
    )?;
    Ok(())
}

/// Replace what the run knows about `provider` with one account's list, or with nothing.
fn show(
    tx: &Transaction<'_>,
    run: &str,
    provider: &str,
    source: Option<(&str, &str)>,
    fault: Option<ListFault>,
    models: &[Listed],
) -> Result<()> {
    let listed: BTreeSet<&str> = models.iter().map(|model| model.id.as_str()).collect();
    let mut records: Vec<DynamicCatalogRecord> = models.iter().map(|model| record(provider, model)).collect();
    if source.is_some() {
        let missing = built_in(provider).filter(|id| !listed.contains(id));
        records.extend(missing.map(|id| record(provider, &unlisted(id))));
    }
    replace_records(tx, run, provider, &records)?;
    let fault = fault.map(|fault| serde_json::to_string(&fault)).transpose()?;
    tx.execute(
        "INSERT INTO model_list_views VALUES(?1,?2,?3,?4,?5) ON CONFLICT(run,provider_id)
         DO UPDATE SET account=excluded.account, observed_at=excluded.observed_at, fault=excluded.fault",
        params![run, provider, source.map(|(account, _)| account), source.map(|(_, at)| at), fault],
    )?;
    Ok(())
}

fn unlisted(id: &str) -> Listed {
    Listed {
        id: id.to_owned(),
        availability: AvailabilityReason::Unavailable,
        funding: FundingSource::Unknown,
        display_name: None,
        efforts: None,
        inputs: None,
        context_tokens: None,
        price: None,
    }
}

fn now(db: &Connection) -> Result<String> {
    Ok(db.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now')", [], |row| row.get(0))?)
}

fn announce(
    tx: &Transaction<'_>,
    run: &str,
    provider: &str,
    previous: &ListView,
    before: &BTreeMap<String, bool>,
    previous_revision: &str,
) -> Result<()> {
    let after = usable(tx, run, provider)?;
    let revision = crate::model_catalog::revision(tx, run)?;
    let current = view(tx, run, provider)?;
    if revision == previous_revision && (&previous.account, previous.fault) == (&current.account, current.fault) {
        return Ok(());
    }
    let Some(cause) = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))?
    else {
        return Ok(());
    };
    let identity = |id: &String| ModelIdentity {
        provider_id: provider.to_owned(),
        model_id: id.clone(),
        snapshot_id: None,
        alias_of: None,
    };
    let can = |models: &BTreeMap<String, bool>, id: &String| models.get(id).copied().unwrap_or(false);
    let added: Vec<_> = after.keys().filter(|id| can(&after, *id) && !can(before, *id)).map(identity).collect();
    let removed: Vec<_> = before.keys().filter(|id| can(before, *id) && !can(&after, *id)).map(identity).collect();
    let reason = if previous.account != current.account {
        CatalogUpdateReason::AccountChanged
    } else if removed.is_empty() {
        CatalogUpdateReason::Refresh
    } else {
        CatalogUpdateReason::Revoked
    };
    let scope = CatalogScope {
        provider: Some(provider.to_owned()),
        account: current.account.clone(),
        session: Some(run.to_owned()),
        ..CatalogScope::default()
    };
    let origin = if current.fault.is_none() { CatalogOrigin::Live } else { current.origin };
    let event = ModelUpdatedEvent {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope,
        revision,
        previous_revision: Some(previous_revision.to_owned()),
        freshness: if current.fault.is_none() { CatalogFreshness::Fresh } else { current.freshness },
        origin,
        observed_at: match current.observed_at { Some(at) => at, None => now(tx)? },
        expires_at: None,
        reason,
        added,
        removed,
        changed: Vec::new(),
    };
    append_explicit(
        tx,
        run,
        UPDATED,
        cause,
        event,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("model_list_refresh"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}

pub(crate) fn built_in(provider: &str) -> impl Iterator<Item = &'static str> + use<> {
    model_routes::provider(provider).map(ProviderRoutes::model_ids).unwrap_or_default().into_iter()
}

/// Every model the run can name for `provider`, and whether it may be chosen.
fn usable(db: &Connection, run: &str, provider: &str) -> Result<BTreeMap<String, bool>> {
    let mut models: BTreeMap<String, bool> = built_in(provider).map(|id| (id.to_owned(), true)).collect();
    if let KeptRecords::Read(records) = kept_records(db, run, provider)? {
        models.extend(records.into_iter().map(|kept| {
            (kept.entry.identity.model_id, kept.entry.authorization.authorized)
        }));
    }
    Ok(models)
}

/// The models a role on `provider` may select: the built-in list, corrected by the account's.
pub(crate) fn selectable_ids(db: &Connection, run: &str, provider: &str) -> Result<Vec<String>> {
    let mut models = usable(db, run, provider)?;
    let mut ids: Vec<String> =
        built_in(provider).filter(|id| models.remove(*id).unwrap_or(true)).map(str::to_owned).collect();
    ids.extend(models.into_iter().filter_map(|(id, may)| may.then_some(id)));
    Ok(ids)
}

/// The efforts requests for `model` may carry now. The account's list can narrow a route's
/// levels; it can never add one the route does not take.
pub(crate) fn efforts(db: &Connection, run: &str, provider: &str, model: &str) -> Result<OfferedEfforts> {
    let KeptRecords::Read(records) = kept_records(db, run, provider)? else {
        return Ok(route_efforts(provider, model, None));
    };
    let kept = records.into_iter().find(|kept| kept.entry.identity.model_id == model);
    Ok(route_efforts(provider, model, kept.as_ref().map(|kept| &kept.entry.efforts)))
}

/// The context window the account's list reports for `model`.
pub(crate) fn listed_context(db: &Connection, run: &str, provider: &str, model: &str) -> Result<Option<u64>> {
    let KeptRecords::Read(records) = kept_records(db, run, provider)? else { return Ok(None) };
    let kept = records.into_iter().find(|kept| kept.entry.identity.model_id == model);
    Ok(kept.and_then(|kept| kept.entry.limits.context_tokens))
}

pub(crate) fn route_efforts(provider: &str, model: &str, listed: Option<&EffortSupport>) -> OfferedEfforts {
    let (levels, default) = match model_routes::provider(provider).map(|routes| &routes.efforts) {
        Some(Efforts::Supported { levels, default }) => (levels, *default),
        Some(Efforts::Unsupported {}) => return OfferedEfforts::Unsupported,
        Some(Efforts::Unknown {}) | None => return OfferedEfforts::Unverified,
    };
    let Some((reported, preferred)) = listed.and_then(|own| own.supported.as_ref().map(|levels| (levels, own.default)))
    else {
        // The route list speaks for the models it names and for no other.
        return if model_routes::model(provider, model).is_some() {
            OfferedEfforts::Offered { levels: levels.clone(), default: Some(default) }
        } else {
            OfferedEfforts::Unverified
        };
    };
    let levels: Vec<_> = levels.iter().copied().filter(|level| reported.contains(level)).collect();
    if levels.is_empty() {
        return OfferedEfforts::Unsupported;
    }
    let default = preferred.filter(|level| levels.contains(level)).or_else(|| levels.contains(&default).then_some(default));
    OfferedEfforts::Offered { levels, default }
}

/// Refuse an effort requests for `model` cannot carry. Each cause has its own code: a level the
/// model does not list, a model without the control, and one nobody has verified.
pub(crate) fn validate_effort(
    db: &Connection,
    run: &str,
    provider: &str,
    model: &str,
    effort: Option<&str>,
) -> Result<()> {
    let Some(level) = effort else { return Ok(()) };
    let refusal = match efforts(db, run, provider, model)? {
        OfferedEfforts::Offered { levels, .. } if levels.iter().any(|known| known.as_str() == level) => return Ok(()),
        OfferedEfforts::Offered { .. } => {
            DomainRefusalCode::InvalidReasoningEffort.required(Some(run), "reasoning_effort_supported")
        }
        OfferedEfforts::Unsupported => {
            DomainRefusalCode::ReasoningEffortUnsupported.required(Some(run), "provider_accepts_reasoning_effort")
        }
        OfferedEfforts::Unverified => {
            DomainRefusalCode::ReasoningEffortUnverifiedRoute.required(Some(run), "provider_effort_verified")
        }
    };
    Err(refusal.into())
}

/// The record clients read, as this run may use it now.
pub(crate) fn present(view: &ListView, mut entry: ModelCatalogEntry) -> ModelCatalogEntry {
    let (provider, model) = (entry.identity.provider_id.clone(), entry.identity.model_id.clone());
    if model_routes::provider(&provider).is_some() {
        entry.efforts = match route_efforts(&provider, &model, Some(&entry.efforts)) {
            OfferedEfforts::Offered { levels, default } => {
                EffortSupport { supported: Some(levels), default, rejected: Vec::new() }
            }
            OfferedEfforts::Unsupported => EffortSupport { supported: Some(Vec::new()), ..EffortSupport::default() },
            OfferedEfforts::Unverified => EffortSupport::default(),
        };
    }
    let waiting = match (view.origin, view.fault) {
        (CatalogOrigin::Live, _) if entry.authorization.authorized
            && entry.authorization.grant_scope.as_deref() == Some("account_model_list")
            && !view.account_confirmed() => AvailabilityReason::NotChecked,
        (CatalogOrigin::Live, _) => return entry,
        _ if entry.visibility.lifecycle == ModelLifecycle::ShutDown => return entry,
        (CatalogOrigin::Cached, _) if !entry.authorization.authorized => return entry,
        (_, Some(ListFault::SignedOut)) => AvailabilityReason::SignInNeeded,
        (_, Some(ListFault::NotEligible)) => AvailabilityReason::Excluded,
        (_, Some(ListFault::AllowanceExhausted)) => AvailabilityReason::AllowanceExhausted,
        _ => AvailabilityReason::NotChecked,
    };
    entry.authorization = DispatchAuthorization { availability: waiting, ..DispatchAuthorization::default() };
    entry
}

fn record(provider: &str, listed: &Listed) -> DynamicCatalogRecord {
    let documented = bundled_documented_entries()
        .into_iter()
        .find(|entry| entry.identity.provider_id == provider && entry.identity.model_id == listed.id);
    let mut entry = documented.unwrap_or_else(|| ModelCatalogEntry {
        identity: ModelIdentity {
            provider_id: provider.to_owned(),
            model_id: listed.id.clone(),
            snapshot_id: None,
            alias_of: None,
        },
        display_name: listed.id.clone(),
        description: None,
        visibility: Default::default(),
        authorization: Default::default(),
        efforts: Default::default(),
        service_tiers: Default::default(),
        modalities: Default::default(),
        features: Default::default(),
        limits: Default::default(),
        commercial: Default::default(),
    });
    if let Some(name) = &listed.display_name {
        entry.display_name.clone_from(name);
    }
    if let Some(inputs) = &listed.inputs {
        entry.modalities.inputs = Some(inputs.clone());
    }
    if let Some(tokens) = listed.context_tokens {
        entry.limits.context_tokens = Some(tokens);
    }
    if listed.funding != FundingSource::Unknown {
        entry.commercial.funding_source = listed.funding;
    }
    entry.commercial.price_units.clone_from(&listed.price);
    // Only what the account's list says about efforts counts here; `route_efforts` adds the rest.
    entry.efforts = match &listed.efforts {
        Some(own) => EffortSupport { supported: Some(own.levels.clone()), default: own.default, rejected: Vec::new() },
        None => EffortSupport::default(),
    };
    let available = listed.availability == AvailabilityReason::Available;
    entry.authorization = DispatchAuthorization {
        authorized: available,
        availability: listed.availability,
        authority_source: AuthoritySource::RuntimePolicy,
        reason_detail: (!available).then(|| "not_in_account_model_list".to_owned()),
        grant_scope: available.then(|| "account_model_list".to_owned()),
    };
    DynamicCatalogRecord { affordances: default_route_affordances(&entry), entry, is_dynamic: true }
}

#[cfg(test)]
#[path = "model_lists_tests.rs"]
mod tests;
