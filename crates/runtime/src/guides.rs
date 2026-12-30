//! The shipped guide catalog (SYN-6628): every plugin `SKILL.md` and Glyph skill compiled into
//! the runtime, with its name, pack, one-line description, body, size and sha256.
//!
//! This is the single source of truth for which guides exist. Core turns carry a compact index
//! of it ([`index`]), `read_guide(name)` returns one body in full, and the owner view lists it
//! for `/context`. Guide bodies are compiled in, so an installed runtime never reads the build
//! checkout.
//!
//! **Audience.** Each guide's frontmatter declares `audience: agent` or `audience: operator`
//! (docs/engine-v2/GUIDE_AUDIENCE.md). Only agent guides reach core: the index lists them and
//! `read_guide` serves them, and every core tool an agent guide names is in its `tools: [...]`
//! list, which the tests check against core's real tool set in each edition. Operator guides
//! (shell commands, slash commands, pack `*_manage` verbs core is never offered) stay in the
//! catalog for the owner's `/context` and `/skills`.
//!
//! **Edition gating.** The public export lists this file in `scoped_paths`: a [`SHIPPED`] line
//! tagged `release:<feature>` leaves the public tree with its feature, and the `guide!` prefix
//! is rewritten to the exported plugin tree (`export/public-manifest.toml`). Packs the public
//! export never ships (`docker`) live in [`BETA_ONLY`], which the `public-edition`
//! feature compiles out: a cfg-disabled item's `include_str!` is never expanded.

use sha2::{Digest, Sha256};

/// A guide body from the shipped plugin tree.
macro_rules! guide {
    ($path:literal) => {
        include_str!(concat!("../../../python/src/synth_code_plugins/", $path))
    };
}

/// Who a guide is written for: its frontmatter `audience:`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Audience {
    /// Core can follow every step with its own tools: listed in the index, served by `read_guide`.
    Agent,
    /// Written for the owner at a shell or in the TUI: listed only on owner surfaces.
    Operator,
}

impl Audience {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Agent => "agent",
            Self::Operator => "operator",
        }
    }

    fn parse(text: &str) -> Option<Self> {
        match text {
            "agent" => Some(Self::Agent),
            "operator" => Some(Self::Operator),
            _ => None,
        }
    }
}

/// One shipped guide.
#[derive(Debug)]
pub(crate) struct Guide {
    /// The name `read_guide` takes: the pack id for a pack's own guide, else the skill directory.
    pub(crate) name: &'static str,
    /// The bundled pack that ships the guide.
    pub(crate) pack: &'static str,
    /// The repository path of the guide, as `/context` reports it.
    pub(crate) path: &'static str,
    pub(crate) body: &'static str,
}

const fn entry(name: &'static str, pack: &'static str, path: &'static str, body: &'static str) -> Guide {
    Guide { name, pack, path, body }
}

/// Guides every edition ships, subject to the release scope's line tags.
#[rustfmt::skip]
const SHIPPED: &[Guide] = &[
    entry("containers", "containers", "synth_code_plugins/containers/SKILL.md", guide!("containers/SKILL.md")),
    entry("core", "core", "synth_code_plugins/core/SKILL.md", guide!("core/SKILL.md")),
    entry("choose-integration", "core", "synth_code_plugins/core/skills/choose-integration/SKILL.md", guide!("core/skills/choose-integration/SKILL.md")),
    entry("glyph", "glyph", "synth_code_plugins/glyph/SKILL.md", guide!("glyph/SKILL.md")),
    entry("glyph-emit", "glyph", "synth_code_plugins/glyph/skills/glyph-emit/SKILL.md", guide!("glyph/skills/glyph-emit/SKILL.md")),
    entry("glyph-sources", "glyph", "synth_code_plugins/glyph/skills/glyph-sources/SKILL.md", guide!("glyph/skills/glyph-sources/SKILL.md")),
    entry("glyph-views", "glyph", "synth_code_plugins/glyph/skills/glyph-views/SKILL.md", guide!("glyph/skills/glyph-views/SKILL.md")),
    entry("tui-control", "glyph", "synth_code_plugins/glyph/skills/tui-control/SKILL.md", guide!("glyph/skills/tui-control/SKILL.md")),
    entry("harbor", "harbor", "synth_code_plugins/harbor/SKILL.md", guide!("harbor/SKILL.md")),
    entry("hillclimb", "hillclimb", "synth_code_plugins/hillclimb/SKILL.md", guide!("hillclimb/SKILL.md")),
    entry("hillclimb-launch", "hillclimb", "synth_code_plugins/hillclimb/skills/hillclimb-launch/SKILL.md", guide!("hillclimb/skills/hillclimb-launch/SKILL.md")),
    entry("jobs", "jobs", "synth_code_plugins/jobs/SKILL.md", guide!("jobs/SKILL.md")),
    entry("pressure", "pressure", "synth_code_plugins/pressure/SKILL.md", guide!("pressure/SKILL.md")), // release:memory
    entry("tanha", "tanha", "synth_code_plugins/tanha/SKILL.md", guide!("tanha/SKILL.md")), // release:memory
    entry("subagents", "subagents", "synth_code_plugins/subagents/SKILL.md", guide!("subagents/SKILL.md")), // release:subagents
    entry("research-core", "subagents", "synth_code_plugins/subagents/skills/research-core/SKILL.md", guide!("subagents/skills/research-core/SKILL.md")), // release:subagents
    entry("research-manager", "subagents", "synth_code_plugins/subagents/skills/research-manager/SKILL.md", guide!("subagents/skills/research-manager/SKILL.md")), // release:subagents
    entry("research-advisor", "subagents", "synth_code_plugins/subagents/skills/research-advisor/SKILL.md", guide!("subagents/skills/research-advisor/SKILL.md")), // release:subagents
    entry("research-visualizer", "subagents", "synth_code_plugins/subagents/skills/research-visualizer/SKILL.md", guide!("subagents/skills/research-visualizer/SKILL.md")), // release:subagents
    entry("research-subagent", "subagents", "synth_code_plugins/subagents/skills/research-subagent/SKILL.md", guide!("subagents/skills/research-subagent/SKILL.md")), // release:subagents
    entry("dspy", "dspy", "synth_code_plugins/dspy/SKILL.md", guide!("dspy/SKILL.md")),
    entry("econ", "econ", "synth_code_plugins/econ/SKILL.md", guide!("econ/SKILL.md")),
    entry("econ-explain", "econ", "synth_code_plugins/econ/skills/econ-explain/SKILL.md", guide!("econ/skills/econ-explain/SKILL.md")),
    entry("econ-formalize", "econ", "synth_code_plugins/econ/skills/econ-formalize/SKILL.md", guide!("econ/skills/econ-formalize/SKILL.md")),
    entry("econ-intake", "econ", "synth_code_plugins/econ/skills/econ-intake/SKILL.md", guide!("econ/skills/econ-intake/SKILL.md")),
    entry("econ-review", "econ", "synth_code_plugins/econ/skills/econ-review/SKILL.md", guide!("econ/skills/econ-review/SKILL.md")),
    entry("econ-solve", "econ", "synth_code_plugins/econ/skills/econ-solve/SKILL.md", guide!("econ/skills/econ-solve/SKILL.md")),
    entry("econ-statement", "econ", "synth_code_plugins/econ/skills/econ-statement/SKILL.md", guide!("econ/skills/econ-statement/SKILL.md")),
    entry("econ-submit", "econ", "synth_code_plugins/econ/skills/econ-submit/SKILL.md", guide!("econ/skills/econ-submit/SKILL.md")),
    entry("econ-teach", "econ", "synth_code_plugins/econ/skills/econ-teach/SKILL.md", guide!("econ/skills/econ-teach/SKILL.md")),
    entry("gepa-ai", "gepa-ai", "synth_code_plugins/gepa_ai/SKILL.md", guide!("gepa_ai/SKILL.md")),
    entry("dspy-build", "dspy", "synth_code_plugins/dspy/skills/dspy-build/SKILL.md", guide!("dspy/skills/dspy-build/SKILL.md")),
    entry("gepa-ai-optimize", "gepa-ai", "synth_code_plugins/gepa_ai/skills/gepa-ai-optimize/SKILL.md", guide!("gepa_ai/skills/gepa-ai-optimize/SKILL.md")),
    entry("tracepress", "tracepress", "synth_code_plugins/tracepress/SKILL.md", guide!("tracepress/SKILL.md")),
];

/// Guides of packs the public export never ships.
#[cfg(not(feature = "public-edition"))]
#[rustfmt::skip]
const BETA_ONLY: &[Guide] = &[
    entry("cloud-swarms", "cloud-swarms", "synth_code_plugins/cloud_swarms/SKILL.md", guide!("cloud_swarms/SKILL.md")),
    entry("docker", "docker", "synth_code_plugins/docker/SKILL.md", guide!("docker/SKILL.md")),
    entry("remote-compute", "remote-compute", "synth_code_plugins/remote_compute/SKILL.md", guide!("remote_compute/SKILL.md")),
    entry("synth-index", "synth-index", "synth_code_plugins/synth_index/SKILL.md", guide!("synth_index/SKILL.md")),
];
#[cfg(feature = "public-edition")]
const BETA_ONLY: &[Guide] = &[];

/// Longest one-line description the index carries, in characters.
const DESCRIPTION_CHARS_MAX: usize = 160;

/// Every guide the compiled edition ships, in catalog order.
pub(crate) fn catalog() -> impl Iterator<Item = &'static Guide> {
    SHIPPED.iter().chain(BETA_ONLY)
}

/// The guide named `name`, or `None`.
pub(crate) fn find(name: &str) -> Option<&'static Guide> {
    catalog().find(|guide| guide.name == name)
}

/// Every guide name, in catalog order.
#[cfg(test)]
pub(crate) fn names() -> Vec<&'static str> {
    catalog().map(|guide| guide.name).collect()
}

/// The guides core may read, in catalog order.
pub(crate) fn agent_guides() -> impl Iterator<Item = &'static Guide> {
    catalog().filter(|guide| guide.audience() == Some(Audience::Agent))
}

/// Every agent guide name, in catalog order.
pub(crate) fn agent_names() -> Vec<&'static str> {
    agent_guides().map(|guide| guide.name).collect()
}

impl Guide {
    /// Whether every edition ships the guide (not a beta-only pack's).
    #[cfg(test)]
    pub(crate) fn ships_in_every_edition(&self) -> bool {
        SHIPPED.iter().any(|guide| guide.name == self.name)
    }

    pub(crate) fn bytes(&self) -> u64 {
        self.body.len() as u64
    }

    pub(crate) fn sha256(&self) -> String {
        format!("{:x}", Sha256::digest(self.body.as_bytes()))
    }

    /// The value of frontmatter key `key`, trimmed and unquoted; `None` without frontmatter or key.
    fn field(&self, key: &str) -> Option<&'static str> {
        let body: &'static str = self.body;
        let rest = body.strip_prefix("---\n")?;
        let head = &rest[..rest.find("\n---")?];
        head.lines().find_map(|line| Some(line.trim().strip_prefix(key)?.strip_prefix(':')?.trim().trim_matches('"')))
    }

    /// The declared audience; `None` when the frontmatter declares none or an unknown one, which
    /// every surface treats as operator-only (a test keeps every shipped guide declared).
    pub(crate) fn audience(&self) -> Option<Audience> {
        self.field("audience").and_then(Audience::parse)
    }

    /// The frontmatter `tools: [a, b]`: the core tools an agent guide tells core to call.
    pub(crate) fn tools(&self) -> Vec<&'static str> {
        let Some(list) = self.field("tools").and_then(|text| text.strip_prefix('[')?.strip_suffix(']')) else {
            return Vec::new();
        };
        list.split(',').map(|name| name.trim().trim_matches('"')).filter(|name| !name.is_empty()).collect()
    }

    /// The frontmatter `offer:` of a pack's own guide: the words and the work that call for the pack.
    fn offer(&self) -> Option<&'static str> {
        self.field("offer").filter(|_| self.name == self.pack)
    }

    /// The frontmatter `description:`, else the first prose line (headings and blank lines
    /// skipped), on one line and at most [`DESCRIPTION_CHARS_MAX`] characters.
    pub(crate) fn description(&self) -> String {
        let prose = self.body.strip_prefix("---\n").and_then(|rest| rest.find("\n---").map(|end| &rest[end + 4..]));
        let text = self
            .field("description")
            .map(str::to_owned)
            .or_else(|| {
                prose.unwrap_or(self.body).lines().map(str::trim).find(|line| !line.is_empty() && !line.starts_with('#')).map(str::to_owned)
            })
            .unwrap_or_default();
        match text.char_indices().nth(DESCRIPTION_CHARS_MAX) {
            Some((cut, _)) => format!("{}…", text[..cut].trim_end()),
            None => text,
        }
    }
}

/// The compact guide index a core turn carries: one line per agent guide and how to read one.
/// Operator guides are never listed: core has no tool to follow them. It ends with what calls for
/// each of the `off` packs, so core offers the pack before it looks for the pack's commands.
pub(crate) fn index(off: &[&str]) -> String {
    let mut text = String::from(
        "Agent guides, one per line as `name (bytes, pack): description`. Call read_guide with a name for the full text before using that pack.\n",
    );
    for guide in agent_guides() {
        text.push_str(&format!("- {} ({} B, {}): {}\n", guide.name, guide.bytes(), guide.pack, guide.description()));
    }
    let mut offers = catalog().filter(|guide| off.contains(&guide.pack)).filter_map(|guide| Some((guide.pack, guide.offer()?))).peekable();
    if offers.peek().is_some() {
        text.push_str("Packs that are off. If the request names or needs one, call enable_pack for it first, before any search.\n");
    }
    for (pack, offer) in offers {
        text.push_str(&format!("- {pack}: {offer}\n"));
    }
    text
}

/// The `turn_context_docs.path` of the guide index row.
pub(crate) const INDEX_PATH: &str = "guides/index";

/// The core tool that returns one guide in full.
pub(crate) const TOOL: &str = "read_guide";

pub(crate) const TOOL_DESCRIPTION: &str = "Read one agent guide in full by its name in the guide index, and open the tools it names. Read a pack's guide before using that pack: glyph-views before writing synth-code-view.toml for a staged Hillclimb launch, tui-control before changing the terminal with ui.";

pub(crate) const TOOL_SCHEMA: &str = r#"{"type":"object","properties":{"name":{"type":"string","description":"A guide name from the guide index."}},"required":["name"],"additionalProperties":false}"#;

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadArgs {
    name: String,
}

/// `read_guide(name)`: the full body of an agent guide as the tool result, recorded as a `guide`
/// context doc in state `read`. An unknown name refuses `guide_unknown` and an operator guide
/// refuses `guide_operator_only` (nothing recorded); both causes list the guides core can read.
pub(crate) fn read(
    tx: &rusqlite::Transaction<'_>,
    step: &crate::tool_registry::StepContext<'_>,
    arguments: &str,
) -> anyhow::Result<crate::tool_registry::ToolDispatch> {
    use crate::tool_registry::{ToolRefusalCode, complete, refused, refused_with};
    let Ok(args) = serde_json::from_str::<ReadArgs>(arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Some(guide) = find(&args.name) else {
        return Ok(refused_with(
            ToolRefusalCode::GuideUnknown,
            crate::effect_refusal::EffectRefusal {
                code: "guide_unknown".into(),
                stage: TOOL.into(),
                cause: format!("valid guides: {}", agent_names().join(", ")),
            },
        ));
    };
    if guide.audience() != Some(Audience::Agent) {
        let audience = guide.audience().map_or("undeclared", Audience::as_str);
        return Ok(refused_with(
            ToolRefusalCode::GuideOperatorOnly,
            crate::effect_refusal::EffectRefusal {
                code: "guide_operator_only".into(),
                stage: TOOL.into(),
                cause: format!(
                    "guide {} has audience {audience}: its steps need owner commands core is not offered; valid guides: {}",
                    guide.name,
                    agent_names().join(", ")
                ),
            },
        ));
    }
    crate::turn_context::docs::record_guide_read(tx, step.run, step.turn, step.actor, guide)?;
    complete(&serde_json::json!({
        "name": guide.name,
        "pack": guide.pack,
        "path": guide.path,
        "bytes": guide.bytes(),
        "sha256": guide.sha256(),
        "content": guide.body,
    }))
}

/// The core tools named by the guide a `read_guide` call asked for; none for a guide it refuses.
pub(crate) fn named_tools(arguments: &str) -> Vec<&'static str> {
    serde_json::from_str::<ReadArgs>(arguments).ok().and_then(|args| find(&args.name))
        .filter(|guide| guide.audience() == Some(Audience::Agent)).map(Guide::tools).unwrap_or_default()
}

/// The transcript target of a `read_guide` call: the guide name, or the tool name when the
/// arguments name no guide.
pub(crate) fn transcript_target(arguments: &str) -> &'static str {
    serde_json::from_str::<ReadArgs>(arguments).ok().and_then(|args| find(&args.name)).map_or(TOOL, |guide| guide.name)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_unique_and_every_guide_has_a_one_line_description() {
        let names = names();
        let mut sorted = names.clone();
        sorted.sort_unstable();
        sorted.dedup();
        assert_eq!(sorted.len(), names.len(), "duplicate guide name");
        for guide in catalog() {
            let description = guide.description();
            assert!(!description.is_empty(), "{} has no description", guide.name);
            assert!(!description.contains('\n'), "{} description spans lines", guide.name);
            assert!(description.chars().count() <= DESCRIPTION_CHARS_MAX + 1, "{}", guide.name);
            assert!(!description.starts_with('#'), "{} description is a heading", guide.name);
            // A pack id may hold a hyphen (`gepa-ai`); its package directory uses an underscore.
            assert!(guide.path.ends_with("SKILL.md") && guide.path.contains(&guide.pack.replace('-', "_")));
            assert_eq!(guide.sha256().len(), 64);
        }
    }

    #[test]
    fn frontmatter_description_wins_and_headings_are_skipped() {
        let fronted = entry("a", "a", "a/SKILL.md", "---\nname: x\ndescription: Do the thing.\n---\n\nBody.\n");
        assert_eq!(fronted.description(), "Do the thing.");
        let headed = entry("b", "b", "b/SKILL.md", "# Title\n\nFirst prose line.\nSecond.\n");
        assert_eq!(headed.description(), "First prose line.");
        let long = "x".repeat(DESCRIPTION_CHARS_MAX + 20);
        let capped = entry("c", "c", "c/SKILL.md", Box::leak(long.into_boxed_str()));
        assert_eq!(capped.description().chars().count(), DESCRIPTION_CHARS_MAX + 1);
    }

    #[test]
    fn index_lists_every_agent_guide_once_and_no_operator_guide() {
        let index = index(&[]);
        for guide in catalog() {
            let listed = index.matches(&format!("- {} (", guide.name)).count();
            let expected = usize::from(guide.audience() == Some(Audience::Agent));
            assert_eq!(listed, expected, "{} ({:?})", guide.name, guide.audience());
        }
        assert!(index.contains("read_guide"));
        assert!(agent_guides().count() < catalog().count(), "operator guides exist and stay out of the index");
    }

    #[test]
    fn index_says_what_calls_for_each_pack_that_is_off() {
        let known = index(&["econ", "glyph"]);
        let Some((guides, offers)) = known.split_once("Packs that are off.") else { panic!("no offers follow the guides: {known}") };
        assert_eq!(guides, index(&[]), "nothing is offered while every pack is on");
        assert!(offers.contains("enable_pack") && offers.contains("\n- econ: synth-econ; "));
        assert_eq!(offers.lines().count(), 2, "a pack that is on by default has no offer: {offers}");
    }

    /// Every pack core can switch on, and that starts off, says what calls for it in one short line.
    #[test]
    fn every_pack_that_starts_off_declares_its_offer() {
        for pack in crate::pack_activation::offered_packs() {
            let offer = find(pack).and_then(Guide::offer);
            let starts_off = crate::pack_activation::default_activation(pack) == crate::pack_activation::PackActivation::Explicit;
            assert_eq!(offer.is_some(), starts_off, "{pack}");
            assert!(offer.is_none_or(|text| text.chars().count() <= 90), "{pack}");
        }
    }

    #[test]
    fn frontmatter_declares_audience_and_tools() {
        let agent = entry("a", "a", "a/SKILL.md", "---\nname: a\ndescription: D.\naudience: agent\ntools: [read_file, \"glyph_mount\"]\n---\nBody.\n");
        assert_eq!(agent.audience(), Some(Audience::Agent));
        assert_eq!(agent.tools(), ["read_file", "glyph_mount"]);
        let operator = entry("b", "b", "b/SKILL.md", "---\naudience: operator\n---\n\nFirst prose line.\n");
        assert_eq!((operator.audience(), operator.tools().len()), (Some(Audience::Operator), 0));
        assert_eq!(operator.description(), "First prose line.", "prose after frontmatter without a description");
        let bare = entry("c", "c", "c/SKILL.md", "# Title\naudience: agent\n");
        assert_eq!(bare.audience(), None, "a body line is not frontmatter");
        let unknown = entry("d", "d", "d/SKILL.md", "---\naudience: everyone\n---\n");
        assert_eq!(unknown.audience(), None);
    }

    /// Every shipped guide declares its audience; only agent guides declare tools, and every
    /// agent guide declares at least one (a guide core follows with no tool is an operator guide).
    #[test]
    fn every_catalog_entry_declares_an_audience() {
        for guide in catalog() {
            match guide.audience() {
                Some(Audience::Agent) => assert!(!guide.tools().is_empty(), "{} names no core tool", guide.name),
                Some(Audience::Operator) => assert!(guide.tools().is_empty(), "{} is operator but lists tools", guide.name),
                None => panic!("{} declares no audience: agent or operator", guide.name),
            }
        }
    }

    /// The `read_guide` description names only guides core can read.
    #[test]
    fn tool_description_names_only_agent_guides() {
        for guide in catalog() {
            if TOOL_DESCRIPTION.contains(&format!("{} before", guide.name)) {
                assert_eq!(guide.audience(), Some(Audience::Agent), "{}", guide.name);
            }
        }
    }

    /// Every SKILL.md the beta tree ships is in the catalog, so a new guide cannot go unlisted.
    #[cfg(not(feature = "public-edition"))]
    #[test]
    fn catalog_covers_every_shipped_skill_file() -> anyhow::Result<()> {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("synth_code_plugins");
        let mut found = Vec::new();
        for pack in std::fs::read_dir(&root)? {
            let pack = pack?.path();
            if pack.join("SKILL.md").is_file() {
                found.push(pack.join("SKILL.md"));
            }
            if let Ok(skills) = std::fs::read_dir(pack.join("skills")) {
                for skill in skills {
                    let file = skill?.path().join("SKILL.md");
                    if file.is_file() {
                        found.push(file);
                    }
                }
            }
        }
        let listed: Vec<&str> = catalog().map(|guide| guide.path).collect();
        for file in found {
            let rel = file.strip_prefix(env!("CARGO_MANIFEST_DIR"))?.to_string_lossy().trim_start_matches('/').to_owned();
            assert!(listed.contains(&rel.as_str()), "{rel} is not in the guide catalog");
        }
        Ok(())
    }
}
