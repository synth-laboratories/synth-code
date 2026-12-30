//! Typed protocol replies carried between actors. Each variant is one receipt
//! type; `untagged` keeps the serialized shape identical to the receipt itself.
//! Only the gateway reply boundary serializes a reply.
use serde::Serialize;
use serde_json::value::{RawValue, to_raw_value};

macro_rules! command_reply {
    ($($variant:ident($ty:ty)),* $(,)?) => {
        #[derive(Serialize)]
        #[serde(untagged)]
        pub(crate) enum CommandReply {
            $($variant($ty),)*
            /// A malformed-but-recoverable frame acknowledged with `null`.
            Empty(()),
            /// Receipts that borrow from their request are encoded once, at construction.
            Encoded(Box<RawValue>),
        }

        $(impl From<$ty> for CommandReply {
            fn from(receipt: $ty) -> Self {
                Self::$variant(receipt)
            }
        })*
    };
}

command_reply! {
    Append(crate::journal::AppendReceipt),
    End(crate::lifecycle::EndReceipt),
    Input(crate::input_queue::InputReceipt),
    GivenInput(crate::input_queue::Given),
    InputPart(engine_core::input_queue::Part),
    InputResult(crate::history_views::InputResult),
    Revision(crate::documents::RevisionReceipt),
    Documents(Vec<crate::documents::Document>),
    Playbook(crate::playbooks::read::PlaybookHistory), // lane:playbook2
    ProviderApproval(crate::provider_approval::ResolutionReceipt),
    AdviceResumed(crate::advice::AdviceResumed),
    NoticeAcknowledged(crate::advice::NoticeAcknowledged),
    OpenedNode(crate::topology::OpenedNode),
    ClosedNode(crate::topology::ClosedNode),
    ActiveNodes(crate::topology::ActiveNodes),
    HillclimbResults(crate::campaign_read::Results),
    Assessment(crate::research::AssessmentReceipt),
    Configure(crate::profiles::ConfigureReceipt),
    Composition(crate::composition::ActiveComposition),
    View(crate::surface::ViewReply),
    Grant(crate::surface::GrantReceipt),
    Blob(crate::blobs::BlobPage),
    Trace(Vec<crate::history_contract::DurableEvent>),
    Delivery(crate::effect_delivery::DeliveryReceipt),
    RexDelivery(crate::rex_custody::delivery::DeliveryReceipt),
    EventPage(crate::stream::EventPage<crate::history_contract::DurableEvent>),
    PublicPage(crate::stream::EventPage<crate::stream::PublicEvent>),
    Checkpoint(crate::stream::CheckpointReceipt),
    Viewer(crate::stream::ViewerReceipt),
    OwnerView(crate::history_views::OwnerView),
    ApprovalsList(crate::history_views::ApprovalsList),
    PanelStandings(crate::surface::panel_standing::PanelStandings),
    InlineViews(crate::surface::inline_data::InlineViews),
    McpResults(crate::mcp_bridge::results::Results),
    WakeAuthority(crate::history_authority::BuildWakeAuthority),
    WakeFired(crate::wakes::WakeFireReceipt),
    SourceSnapshot(crate::surface::SourceSnapshotReply),
    SourceReceipt(crate::surface::SourceReceipt),
    Frame(crate::surface::FrameReceipt),
    TurnReservation(crate::roles::TurnReservation),
    ControlBatch(crate::turn_actor::ControlBatch),
    AdapterStarted(crate::turn_actor::AdapterStarted),
    SideControls(crate::side_angel::ControlReceipt),
    Cancel(crate::turn_settlement::CancelReceipt),
    ProviderResumed(crate::turn_settlement::ProviderResumed),
    Steering(crate::turn_settlement::SteeringReceipt),
    AwaitingApproval(crate::step_settle::AwaitingApprovalReceipt),
    EditRequest(crate::journal::EditRequestReceipt),
    Preview(crate::journal::EffectPreview),
    Initialized(crate::gateway::Initialized),
    Described(crate::gateway::Described),
    Subscribed(crate::gateway::Subscribed),
}

impl CommandReply {
    /// Test drivers inspect the exact JSON the gateway would frame.
    #[cfg(test)]
    #[expect(
        clippy::disallowed_types,
        reason = "tests compare replies against their wire JSON"
    )]
    pub(crate) fn into_wire(self) -> anyhow::Result<serde_json::Value> {
        Ok(serde_json::to_value(self)?)
    }

    /// Encodes a receipt that borrows from its request.
    pub(crate) fn encoded(receipt: &impl Serialize) -> anyhow::Result<Self> {
        Ok(Self::Encoded(to_raw_value(receipt)?))
    }
}
