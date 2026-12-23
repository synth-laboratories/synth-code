//! Translate legacy role names in user-supplied profile documents.

use serde::{Deserialize, Deserializer, de};

use crate::composition::Machine;
use crate::models::Provider;
use crate::profiles::{AttentionConfig, Profile, WorkspacePermissions};

pub(crate) fn role(value: &str) -> &str {
    match value {
        "horst" => "core",
        "hengis" => "side",
        _ => value,
    }
}

pub(crate) fn event_kind(value: &str) -> String {
    match value.split_once('.') {
        Some((actor, event)) if role(actor) != actor => format!("{}.{event}", role(actor)),
        _ => value.to_owned(),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProfileWire {
    protocol: u8,
    #[serde(default, deserialize_with = "present_provider")]
    core: Option<Provider>,
    #[serde(default, deserialize_with = "present_provider")]
    side: Option<Provider>,
    horst: Option<LegacyProvider>,
    hengis: Option<LegacyProvider>,
    wake: String,
    attention: Option<AttentionConfig>,
    advisor: Option<bool>,
    machines: Option<Vec<Machine>>,
    plugins: Option<Vec<String>>,
    hillclimb_wake: Option<bool>,
    permissions: Option<WorkspacePermissions>,
    agents: Option<Vec<crate::profile_agents::AgentEntry>>,
    subagents: Option<crate::profiles::PackSwitch>, // lane:grants
    trace: Option<crate::model_io::TraceConfig>, // lane:traces
}

#[derive(Deserialize)]
#[serde(untagged)]
enum LegacyProvider {
    Assignment(Provider),
    Ignored(de::IgnoredAny),
}

impl LegacyProvider {
    fn assignment(self) -> Option<Provider> {
        match self {
            Self::Assignment(provider) => Some(provider),
            Self::Ignored(_invalid) => None,
        }
    }
}

fn present_provider<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Provider>, D::Error> {
    Provider::deserialize(deserializer).map(Some)
}

pub fn profile(raw: &str) -> serde_json::Result<Profile> {
    let mut deserializer = serde_json::Deserializer::from_str(raw);
    let profile = deserialize_profile(&mut deserializer)?;
    deserializer.end()?;
    Ok(profile)
}

pub fn deserialize_profile<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Profile, D::Error> {
    let mut wire = ProfileWire::deserialize(deserializer)?;
    if let Some(machines) = &mut wire.machines {
        machines
            .iter_mut()
            .for_each(Machine::normalize_legacy_roles);
    }
    Ok(Profile {
        protocol: wire.protocol,
        core: wire
            .core
            .or_else(|| wire.horst.and_then(LegacyProvider::assignment))
            .ok_or_else(|| de::Error::missing_field("core"))?,
        side: wire
            .side
            .or_else(|| wire.hengis.and_then(LegacyProvider::assignment))
            .ok_or_else(|| de::Error::missing_field("side"))?,
        wake: wire.wake,
        attention: wire.attention,
        advisor: wire.advisor,
        machines: wire.machines,
        plugins: wire.plugins,
        hillclimb_wake: wire.hillclimb_wake,
        permissions: wire.permissions,
        agents: wire.agents,
        subagents: wire.subagents, // lane:grants
        trace: wire.trace, // lane:traces
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn legacy_profile_roles_normalize_without_rewriting_machine_data() -> serde_json::Result<()> {
        let decoded = serde_json::to_value(profile(
            r#"{
                "protocol":1,"core":"codex","horst":"retired-provider","hengis":"codex",
                "wake":"manual","machines":[{
                    "name":"observer","goal":"Track a source","initial":"horst","limit":1,"requires":[],
                    "transitions":[{
                        "from":"horst","to":"hengis","on":"horst.node.complete","field":"document",
                        "equals":"horst",
                        "action":{"kind":"message","recipient":"hengis","text":"Keep horst literal"}
                    }]
                }]
            }"#,
        )?)?;
        assert_eq!(decoded["core"], "codex");
        assert_eq!(decoded["side"], "codex");
        assert!(decoded.get("horst").is_none());
        let rule = &decoded["machines"][0]["transitions"][0];
        assert_eq!(rule["from"], "horst");
        assert_eq!(rule["to"], "hengis");
        assert_eq!(rule["on"], "core.node.complete");
        assert_eq!(
            rule["action"],
            json!({"kind":"message","recipient":"side","text":"Keep horst literal"})
        );
        assert_eq!(rule["equals"], "horst");
        Ok(())
    }
}
