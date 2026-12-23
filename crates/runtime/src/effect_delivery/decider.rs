//! Who took an approve or deny decision, as the decision fact records it.

use crate::run_facts::ActorRef;

#[derive(Clone, Copy)]
pub(crate) enum Decider {
    /// The owner decided this card.
    Owner,
    /// The owner's `plugin revoke` ended a read that was still waiting.
    OwnerRevoke,
    /// A standing approval or a beta session grant the owner gave (SUB-583, SYN-6659). Compiled
    /// into both editions; `approval_grants::standing` decides which of them offers one.
    SessionGrant,
    /// The owner's approval of an automation, whose card shows every command it will run.
    Automation,
    /// The owner's YOLO mode.
    #[cfg(not(feature = "public-edition"))]
    Yolo,
    /// The runtime's own rule for a command that writes nothing and keeps the network off.
    ReadOnlyCommand,
    /// The runtime closed the card: a newer proposal replaced it.
    Runtime,
}

impl Decider {
    /// The decision payload's `actor`.
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::Owner => "local_owner",
            Self::OwnerRevoke => "owner",
            Self::SessionGrant => crate::approval_grants::GRANT_ACTOR,
            Self::Automation => "approved_automation",
            #[cfg(not(feature = "public-edition"))]
            Self::Yolo => "yolo_policy",
            Self::ReadOnlyCommand => super::READ_ONLY_COMMAND_ACTOR,
            Self::Runtime => "runtime",
        }
    }

    /// The fact's own actor. The owner's grant, automation and YOLO mode are owner acts; a runtime rule is
    /// not, so its decision is never journaled as the owner's (q6149c15 03D, q6149c19 04B).
    pub(super) const fn actor(self) -> ActorRef<'static> {
        match self {
            Self::Owner | Self::OwnerRevoke | Self::SessionGrant | Self::Automation => ActorRef::Owner,
            #[cfg(not(feature = "public-edition"))]
            Self::Yolo => ActorRef::Owner,
            Self::ReadOnlyCommand | Self::Runtime => ActorRef::Engine,
        }
    }
}
