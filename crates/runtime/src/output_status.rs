//! How a settled tool call ended, as `$.status` of its stored output.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum OutputStatus {
    Complete,
    Denied,
    Deferred,
    Refused,
}

impl OutputStatus {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Complete => "complete",
            Self::Denied => "denied",
            Self::Deferred => "deferred",
            Self::Refused => "refused",
        }
    }
}
