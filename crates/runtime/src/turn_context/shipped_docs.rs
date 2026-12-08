//! The shipped pack: the role context docs and playbook seeds compiled into the runtime
//! (SYN-6435, release blocker B8).
//!
//! An installed runtime runs on a machine without the build checkout, so the pack is the bodies
//! themselves, never a build-host path. The keys are the relative paths `synth-code.toml` names
//! (`[temper.roles.<role>] context_doc` and `playbook`); which role reads which doc stays profile
//! data. A workspace copy of the same path still wins ([`super::docs::DocRoots`]).
//!
//! The public export lists this file in `scoped_paths`: entries tagged `release:<feature>` leave
//! the public tree with their feature, and the `playbook!` prefix is rewritten to the exported
//! plugin tree (`export/public-manifest.toml`).

/// A shipped playbook seed from the `subagents` pack.
#[allow(unused_macros)] // unused when the public scope drops `subagents`
macro_rules! playbook {
    ($name:literal) => {
        include_str!(concat!("../../../../python/src/synth_code_plugins/subagents/playbooks/", $name))
    };
}

/// `(relative path, body)` of every shipped doc.
const SHIPPED: &[(&str, &str)] = &[
    ("agents/core.md", include_str!("../../agents/core.md")),
    ("agents/subagent.md", include_str!("../../agents/subagent.md")), // release:subagents
    ("agents/manager.md", include_str!("../../agents/manager.md")), // release:subagents
    ("agents/advisor.md", include_str!("../../agents/advisor.md")), // release:subagents
    ("agents/visualizer.md", include_str!("../../agents/visualizer.md")), // release:subagents
    ("synth_code_plugins/subagents/playbooks/manager.md", playbook!("manager.md")), // release:subagents
    ("synth_code_plugins/subagents/playbooks/advisor.md", playbook!("advisor.md")), // release:subagents
    ("synth_code_plugins/subagents/playbooks/visualizer.md", playbook!("visualizer.md")), // release:subagents
];

/// The shipped body of `path`, or `None` when the pack has no such doc.
pub(crate) fn body(path: &str) -> Option<&'static str> {
    SHIPPED.iter().find(|(key, _)| *key == path).map(|(_, body)| *body)
}

/// Every shipped path, in table order.
#[cfg(test)]
pub(crate) fn paths() -> impl Iterator<Item = &'static str> {
    SHIPPED.iter().map(|(key, _)| *key)
}
