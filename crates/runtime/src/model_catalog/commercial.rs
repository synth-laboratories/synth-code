//! Who pays for a model, what it costs and what its provider keeps.

use super::SupportState;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum FundingSource {
    SynthFree,
    SynthAllowance,
    SynthPaid,
    ChatgptSubscription,
    Byok,
    Local,
    #[default]
    Unknown,
}

fn default_currency() -> String {
    "USD".to_owned()
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PriceUnits {
    pub unit: String,
    #[serde(default = "default_currency")]
    pub currency: String,
    #[serde(default)]
    pub input_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub output_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub cached_input_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub long_context_input_micros_per_unit: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PrivacyPolicyRef {
    pub policy_id: String,
    #[serde(default)]
    pub url: Option<String>,
    #[serde(default)]
    pub summary: Option<String>,
    #[serde(default)]
    pub zero_data_retention: SupportState,
    #[serde(default)]
    pub as_of: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CommercialMetadata {
    #[serde(default)]
    pub funding_source: FundingSource,
    #[serde(default)]
    pub price_units: Option<PriceUnits>,
    #[serde(default)]
    pub privacy_policy_ref: Option<PrivacyPolicyRef>,
}
