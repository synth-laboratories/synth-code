//! Resolve enabled declarations and publish the active composition.
use super::{BASE, Machine};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::Refusal;
use crate::hillclimb::{self, SchemaVersion};
use crate::journal::identifier;
use crate::models::Provider;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Requirement {
    name: String,
    major: u16,
    minor_min: u16,
    minor_max: u16,
}

#[derive(Debug)]
pub struct Unavailable {
    pub requirement: Requirement,
    pub refusal: Refusal,
}

impl std::fmt::Display for Unavailable {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            formatter,
            "capability_unavailable: Required capability {} is unavailable",
            self.requirement.name
        )
    }
}

impl std::error::Error for Unavailable {}

pub fn installed_capabilities() -> Vec<SchemaVersion> {
    hillclimb::CAPABILITIES
        .iter()
        .copied()
        .map(hillclimb::version)
        .collect()
}

fn resolve(run: &str, requirements: &[Requirement], hillclimb: bool) -> Result<Vec<SchemaVersion>> {
    const MAX_REQUIREMENTS: u64 = 16;
    let count = requirements.len() as u64;
    ensure!(
        count <= MAX_REQUIREMENTS,
        DomainRefusalCode::CapabilityRequirementLimit.limit(
            Some(run),
            "capability_requirements_lte",
            MAX_REQUIREMENTS,
            count
        )
    );
    let active_names: Vec<_> = crate::hillclimb::CAPABILITIES
        .iter()
        .copied()
        .filter(|name| *name == "core.wake" || hillclimb)
        .collect();
    for requirement in requirements {
        let code = DomainRefusalCode::InvalidCapabilityRequirement;
        let bytes = requirement.name.len() as u64;
        ensure!(
            bytes <= 96,
            code.limit(Some(run), "capability_name_bytes_lte", 96, bytes)
        );
        ensure!(
            requirement.name.split('.').all(identifier),
            code.required(Some(run), "qualified_capability_name")
        );
        ensure!(
            requirement.minor_min <= requirement.minor_max,
            code.limit(
                Some(run),
                "capability_minor_min_lte_requested_max",
                requirement.minor_max.into(),
                requirement.minor_min.into()
            )
        );
        let code = DomainRefusalCode::CapabilityUnavailable;
        let refusal = if !active_names.contains(&requirement.name.as_str()) {
            code.required(Some(run), "capability_active")
        } else if requirement.major != 1 {
            code.limit(
                Some(run),
                "capability_major_eq",
                1,
                requirement.major.into(),
            )
        } else if requirement.minor_min != 0 {
            code.limit(
                Some(run),
                "capability_minor_min_lte_available",
                0,
                requirement.minor_min.into(),
            )
        } else {
            continue;
        };
        return Err(Unavailable {
            requirement: requirement.clone(),
            refusal,
        }
        .into());
    }
    Ok(active_names
        .into_iter()
        .map(crate::hillclimb::version)
        .collect())
}
#[derive(Serialize)]
pub struct ActiveComposition {
    profile: Option<String>,
    plugins: Vec<ActiveManifest>,
    capabilities: Vec<SchemaVersion>,
    grants: Vec<WakeGrant>,
    machines: Vec<ActiveMachine>,
    roles: ActiveRoles,
    wake: Option<String>,
    advisor: Option<bool>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum ActiveManifest {
    Builtin(BuiltinManifest),
    Hillclimb(hillclimb::Manifest),
}

#[derive(Serialize)]
struct BuiltinManifest {
    name: &'static str,
    provides: &'static [&'static str],
    requires: &'static [&'static str],
    #[serde(skip_serializing_if = "Option::is_none")]
    subscriptions: Option<&'static [&'static str]>,
}

#[derive(Serialize)]
struct WakeGrant {
    actor: &'static str,
    action: &'static str,
    capability: SchemaVersion,
    target: &'static str,
    run: String,
    profile: String,
    remaining: Remaining,
}

#[derive(Serialize)]
struct Remaining {
    wakes: u64,
}

#[derive(Serialize)]
struct ActiveMachine {
    name: String,
    state: String,
    transitions_used: u32,
    definition: Machine,
}

#[derive(Serialize)]
struct ActiveRoles {
    core: Option<Provider>,
    side: Option<Provider>,
}

fn manifest(name: &'static str) -> ActiveManifest {
    let (provides, requires): (&[&str], &[&str]) = match name {
        hillclimb::PLUGIN => return ActiveManifest::Hillclimb(hillclimb::manifest()),
        "research" => (&["paired_grade", "panel", "wake"], &["journal"]),
        "memory" => (&["pressure", "tanha", "research_log"], &["journal"]),
        "skills" => (&["skill.pin"], &["journal"]),
        "swarms" => (
            &["swarms.dispatch", "swarms.result"],
            &["journal", "customer_grant"],
        ),
        _ => unreachable!("unknown built-in manifest"),
    };
    ActiveManifest::Builtin(BuiltinManifest {
        name,
        provides,
        requires,
        subscriptions: (name == "research").then_some(&["experiment.paired_grade"]),
    })
}

pub fn active(
    db: &Connection,
    run: &str,
    requirements: &[Requirement],
) -> Result<ActiveComposition> {
    let profile = db
        .query_row(
            "SELECT rev,config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
        .map(|(revision, raw)| {
            crate::role_migration::profile(&raw).map(|profile| (revision, profile))
        })
        .transpose()?;
    let mut result = ActiveComposition {
        profile: profile.as_ref().map(|(revision, _)| revision.clone()),
        capabilities: resolve(
            run,
            requirements,
            profile
                .as_ref()
                .is_some_and(|(_, config)| config.plugin_enabled(hillclimb::PLUGIN)),
        )?,
        grants: Vec::new(),
        machines: Vec::new(),
        plugins: BASE
            .iter()
            .copied()
            .filter(|name| match &profile {
                Some((_, config)) => config.plugin_enabled(name),
                None => *name != hillclimb::PLUGIN,
            })
            .map(manifest)
            .collect(),
        roles: ActiveRoles {
            core: None,
            side: None,
        },
        wake: None,
        advisor: None,
    };
    if let Some((revision, config)) = profile {
        if config.plugin_enabled(hillclimb::PLUGIN) && config.hillclimb_wake == Some(true) {
            let wakes = hillclimb::remaining_wakes(db, run, &revision, &config)?;
            result.grants.push(WakeGrant {
                actor: hillclimb::PLUGIN,
                action: "wake",
                capability: hillclimb::version("core.wake"),
                target: "side",
                run: run.into(),
                profile: revision,
                remaining: Remaining { wakes },
            });
        }
        result.roles = ActiveRoles {
            core: Some(config.core),
            side: Some(config.side),
        };
        result.wake = Some(config.wake);
        result.advisor = config.advisor;
    }
    let rows = db
        .prepare("SELECT name,state,count,definition FROM machines WHERE run=? ORDER BY name")?
        .query_map([run], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, u32>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (name, state, transitions_used, raw) in rows {
        result.machines.push(ActiveMachine {
            name,
            state,
            transitions_used,
            definition: serde_json::from_str(&raw)?,
        });
    }
    Ok(result)
}
