//! The one list of selectable models and what each provider route is known to do (SUB-614).
//!
//! `schema/model_routes.json` also ships in the Python package, so the runtime, the adapters and
//! the clients read the same document. A capability is supported, unsupported or unknown, and
//! names its evidence. Callers handle the three states separately: unknown never enables a
//! feature and is never reported as unsupported.
use std::sync::LazyLock;

use serde::Deserialize;

use crate::model_catalog::{Modality, ReasoningEffort, SupportState};

const SCHEMA: &str = "synth.model-routes.v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Document {
    schema: String,
    providers: Vec<ProviderRoutes>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProviderRoutes {
    id: String,
    default_model: String,
    /// What Synth Code can send on these routes, whatever a model itself reads.
    pub(crate) inputs: Vec<Modality>,
    pub(crate) efforts: Efforts,
    models: Vec<ModelRoute>,
}

/// Whether requests on a provider's routes carry a reasoning effort.
#[derive(Deserialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Efforts {
    Supported { levels: Vec<ReasoningEffort>, default: ReasoningEffort },
    Unsupported {},
    Unknown {},
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ModelRoute {
    id: String,
    pub(crate) cache_preserving_effort_change: Capability,
    pub(crate) reasoning_replay: Capability,
    pub(crate) async_tool_calls: Capability,
    pub(crate) persistent_reasoning: Capability,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Capability {
    pub(crate) state: SupportState,
    evidence: String,
}

impl ProviderRoutes {
    pub(crate) fn id(&'static self) -> &'static str {
        &self.id
    }

    pub(crate) fn default_model(&'static self) -> &'static str {
        &self.default_model
    }

    pub(crate) fn model_ids(&'static self) -> Vec<&'static str> {
        self.models.iter().map(|model| model.id.as_str()).collect()
    }

    pub(crate) fn model(&'static self, id: &str) -> Option<&'static ModelRoute> {
        self.models.iter().find(|model| model.id == id)
    }
}

impl ModelRoute {
    fn capabilities(&self) -> [&Capability; 4] {
        [
            &self.cache_preserving_effort_change,
            &self.reasoning_replay,
            &self.async_tool_calls,
            &self.persistent_reasoning,
        ]
    }
}

static ROUTES: LazyLock<Vec<ProviderRoutes>> = LazyLock::new(|| {
    let Ok(document) = serde_json::from_str::<Document>(include_str!("../schema/model_routes.json")) else {
        panic!("invalid embedded model routes");
    };
    assert_eq!(document.schema, SCHEMA);
    let mut providers = std::collections::BTreeSet::new();
    for provider in &document.providers {
        assert!(providers.insert(provider.id.clone()), "duplicate provider route");
        let mut models = std::collections::BTreeSet::new();
        assert!(provider.models.iter().any(|model| model.id == provider.default_model));
        if let Efforts::Supported { levels, default } = &provider.efforts {
            assert!(levels.contains(default));
        }
        for model in &provider.models {
            assert!(models.insert(model.id.as_str()), "duplicate model route");
            assert!(model.capabilities().iter().all(|capability| !capability.evidence.is_empty()));
        }
    }
    document.providers
});

/// The routes of `provider`, or `None` for a provider that offers no selectable model.
pub(crate) fn provider(id: &str) -> Option<&'static ProviderRoutes> {
    ROUTES.iter().find(|provider| provider.id == id)
}

pub(crate) fn providers() -> impl Iterator<Item = (&'static str, &'static ProviderRoutes)> {
    ROUTES.iter().map(|provider| (provider.id.as_str(), provider))
}

pub(crate) fn model(provider_id: &str, model_id: &str) -> Option<&'static ModelRoute> {
    provider(provider_id).and_then(|provider| provider.model(model_id))
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    /// One more provider is one more entry here and one more name in the two provider lists.
    #[test]
    fn every_provider_can_be_chosen_and_dispatched() {
        for (id, _) in providers() {
            let chosen: crate::models::Provider = serde_json::from_value(serde_json::json!(id)).unwrap();
            assert_eq!(chosen.id(), id);
            let dispatched = crate::roles::DispatchProvider::from_assignment(id).unwrap();
            assert!(dispatched.is_stepped() && dispatched.id() == id);
        }
    }

    /// The descriptive inventory (limits, modalities) may not name a model the route list lacks.
    #[test]
    fn documented_entries_and_routes_name_the_same_models() {
        let documented: BTreeSet<_> = crate::model_catalog::bundled_documented_entries()
            .into_iter()
            .map(|entry| (entry.identity.provider_id, entry.identity.model_id))
            .collect();
        let routes: BTreeSet<_> = providers()
            .flat_map(|(id, provider)| {
                provider.model_ids().into_iter().map(move |model| (id.to_owned(), model.to_owned()))
            })
            .collect();
        assert_eq!(documented, routes);
    }
}
