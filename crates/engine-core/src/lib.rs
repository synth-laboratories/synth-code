//! Deterministic workflow decisions and shell ports.
//!
//! See `docs/engine-v2/02-spec.md`, sections 3 and 5.

#![forbid(unsafe_code)]

pub mod decision;
pub mod effect_delivery;
pub mod input_queue;
pub mod lifecycle;
pub mod limits;
pub mod memory_store;
pub mod ports;
pub mod portal;
pub mod view_state;

pub use decision::{Decision, Effect, Fact, Input, State, Wake, apply, decide};
pub use lifecycle::{EntityId, Timestamp};

#[cfg(kani)]
mod proofs;
