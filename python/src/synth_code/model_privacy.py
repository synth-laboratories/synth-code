"""Free-plan inference disclosures for the model picker and public docs (SYN-6770)."""

from dataclasses import dataclass

from .agent_accounts import SYNTH

INKLING = SYNTH.provider

SYNTH_RETENTION = "Shoal keeps Free-plan prompts and outputs temporarily in memory."
SOURCES_READ = "2026-12-11"
OPENROUTER_RETENTION_POLICY = "https://openrouter.ai/docs/guides/features/zdr"
DOCS_BEGIN = "<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->"
DOCS_END = "<!-- model-privacy:end -->"


@dataclass(frozen=True, slots=True)
class ModelRetention:
    label: str
    upstream: tuple[str, ...]

    @property
    def summary(self) -> str:
        return " ".join(self.lines)

    @property
    def lines(self) -> tuple[str, ...]:
        """Return the retention and serving route on separate rows."""
        return (SYNTH_RETENTION, *self.upstream)


INKLING_RETENTION = ModelRetention(
    "Inkling 2 Mini",
    (
        "Served by Synth or Prime Intellect via OpenRouter.",
        "Shoal requests zero retention and no data collection on OpenRouter.",
    ),
)

# Model picker details may describe models eligible under a future Shoal catalog.
BY_MODEL = {
    INKLING: INKLING_RETENTION,
    "ember-1.1": ModelRetention(
        "Ember 1.1",
        ("Upstream retention follows the serving provider's policy.",),
    ),
}


def privacy(model_id: str) -> ModelRetention | None:
    """Disclosure for a model after catalog eligibility is established."""
    return BY_MODEL.get(model_id)


def docs_block() -> str:
    """The Markdown block every public doc's Privacy section carries between the markers."""
    return "\n".join((
        DOCS_BEGIN,
        "",
        (
            f"**{INKLING_RETENTION.label}**. {INKLING_RETENTION.summary} OpenRouter's policy and "
            f"exceptions apply. [OpenRouter retention policy]({OPENROUTER_RETENTION_POLICY}) "
            f"(read {SOURCES_READ})."
        ),
        "",
        "Shoal may retain usage metadata. Synth Code saves run history locally.",
        "",
        DOCS_END,
    ))
