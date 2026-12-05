//! Plugin package activation from discovery through teardown.
use super::{EntityKind, LifecycleError, confirm_destination};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Plugin {
    Discovered,
    Validated,
    Mounted,
    Active,
    Degraded,
    Unmounted,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum PluginChange {
    Validate,
    Mount,
    Activate,
    Degrade,
    Recover,
    Unmount,
}

impl Plugin {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Discovered => "discovered",
            Self::Validated => "validated",
            Self::Mounted => "mounted",
            Self::Active => "active",
            Self::Degraded => "degraded",
            Self::Unmounted => "unmounted",
        }
    }

    pub fn advance(&self, change: PluginChange) -> Result<Self, LifecycleError> {
        let (action, next) = match change {
            PluginChange::Validate => ("validate", Self::Validated),
            PluginChange::Mount => ("mount", Self::Mounted),
            PluginChange::Activate => ("activate", Self::Active),
            PluginChange::Degrade => ("degrade", Self::Degraded),
            PluginChange::Recover => ("recover", Self::Active),
            PluginChange::Unmount => ("unmount", Self::Unmounted),
        };
        confirm_destination(EntityKind::Plugin, self.phase(), action, next, Self::phase)
    }
}

#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    // Plugin dispatch compares keys no longer than "discovered" (10 bytes).
    #[kani::unwind(16)]
    fn activation_requires_mounted_plugin() {
        let index: u8 = kani::any();
        kani::assume(index < 6);
        let state = match index {
            0 => Plugin::Discovered,
            1 => Plugin::Validated,
            2 => Plugin::Mounted,
            3 => Plugin::Active,
            4 => Plugin::Degraded,
            _ => Plugin::Unmounted,
        };
        let activation = state.advance(PluginChange::Activate);
        assert_eq!(activation.is_ok(), state == Plugin::Mounted);
        if let Ok(state) = activation {
            assert_eq!(state, Plugin::Active);
        }
    }
}
