"""Operator-selected, project-local guides and run-scoped skill pins."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path

from . import edition
from .edition import EditionUnavailable, Feature, require_skill_action
from .limits import LIMITS
from .omission import clip_chars
from .rex_environment import rex_environment

# Skills every edition offers, and the edition-gated ones with the feature they belong to.
SHIPPED_SKILLS = ("synth-code", "rex")
_GLYPH_PACK = "synth_code_plugins.glyph"
_PLUGINS_PACKAGE = "synth_code_plugins"
# Match the shipped guide catalog's public pack ids. Python package names use underscores.
_PACK_GUIDES = (
    "containers", "core", "dspy", "econ", "gepa-ai", "glyph", "harbor",
    "hillclimb", "jobs", "pressure", "subagents", "tanha", "tracepress",
)
_GLYPH_SKILLS = ("glyph-emit", "glyph-views", "glyph-sources", "tui-control")
# Skills another bundled pack ships under `synth_code_plugins/<pack>/skills/<name>/SKILL.md`, by
# name; offered while `/skills` offers the pack's own guide (`plugin_guides`).
_PACK_SKILLS = {
    "choose-integration": "core",
    "dspy-build": "dspy",
    "econ-explain": "econ",
    "econ-formalize": "econ",
    "econ-intake": "econ",
    "econ-review": "econ",
    "econ-solve": "econ",
    "econ-statement": "econ",
    "econ-submit": "econ",
    "econ-teach": "econ",
    "gepa-ai-optimize": "gepa-ai",
    "hillclimb-launch": "hillclimb",
    "research-core": "subagents",
    "research-manager": "subagents",
    "research-advisor": "subagents",
    "research-visualizer": "subagents",
    "research-subagent": "subagents",
}
FEATURE_SKILLS: dict[str, Feature] = {"subagent-delegation": Feature.MULTI_AGENT}

_REX_GUIDE = """
## Open cited evidence in Rex
- Open a specific saved event in an explicitly selected Rex session and pane (required for background/non-interactive processes):
  `synth-code --workspace PATH --run RUN rex SEQ --session SESSION_ID --block BLOCK_ID`
"""

# The built-in guide, one line or section per entry. An entry names the features its
# commands need; an edition renders only the entries whose features it ships, so the public
# guide never names a command (CLI verb or slash command) that build does not register.
_GUIDE: tuple[tuple[frozenset[Feature], str], ...] = (
    (
        frozenset(),
        """---
name: synth-code
description: Work with the installed Synth Code runtime and its research evidence.
---

# Synth Code

Read the installed guide at any time with `synth-code skill show` (or `/skills read synth-code` in the TUI).

## Start, reattach, and inspect runs
- Start or reattach in the target workspace with `synth-code` or `synth-code --workspace PATH --run RUN attach`.
- Open a specific saved event directly in the TUI with `synth-code --workspace PATH --run RUN attach --event SEQ`.
- Inspect a saved run non-interactively (works cold without a running daemon):
  - `synth-code --workspace PATH --run RUN query` (JSONL events with seq, kind, cause, payload)
  - `synth-code --workspace PATH --run RUN inspect --after 0`
""",
    ),
    (frozenset({Feature.RESEARCH}), "  - `synth-code --workspace PATH --run RUN explain TURN`\n"),
    (
        frozenset(),
        "- In the TUI, open an event with `/event SEQ` and follow `/cause` to the event that caused it.\n",
    ),
    (
        frozenset({Feature.MULTI_AGENT, Feature.RESEARCH}),
        """
## Consult Side and compare paired seeds
- Ask Side for an advisory turn: `synth-code --workspace PATH --run RUN ask side MESSAGE`.
- In the TUI, follow `/grade` to paired scores and open a panel revision with `/panel SEQ`.
- From the CLI, inspect a paired-seed panel (run, source cursor, immutable SHA-256 artifact revision, paired scores, and summary) with `synth-code --workspace PATH --run RUN panel SEQ`.
- Check the seed, baseline/candidate policy hashes, and any missing measurements.
""",
    ),
    (
        frozenset(),
        _REX_GUIDE if sys.platform == "darwin" else "",
    ),
    (
        frozenset({Feature.RESEARCH}),
        """- Serve a single immutable HTML panel over an explicit Rex forward:
  `synth-code --workspace PATH --run RUN panel-serve SEQ --session SESSION_ID`
""",
    ),
    (
        frozenset(),
        """
## Propose and approve edits
- Use `/edit FILE REQUEST` to propose an edit and `/review ID` to inspect it.
- Approve the exact digest and keep uncertain effects for reconciliation.
""",
    ),
)


def general_guide() -> str:
    """The `synth-code` guide for this edition: only the commands its build registers."""
    return "".join(
        text
        for features, text in _GUIDE
        if all(edition.feature_available(feature) for feature in features)
    )


def _rex_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    details: list[str] = []
    stdout = (result.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            details.append(clip_chars(stdout, LIMITS.skill_process_output_chars))
        else:
            steps = payload.get("steps") if isinstance(payload, dict) else None
            if isinstance(steps, list):
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    change = step.get("change")
                    kind = step.get("kind", "item")
                    path = step.get("path")
                    reason = step.get("reason")
                    if change == "conflict":
                        target = f" ({path})" if path else ""
                        details.append(
                            f"existing user-owned rex {kind} conflict{target}"
                        )
                    elif reason:
                        details.append(f"{kind} {change}: {reason}")
    stderr = (result.stderr or "").strip()
    if stderr and stderr not in details:
        details.append(clip_chars(stderr, LIMITS.skill_process_output_chars))
    return "; ".join(details) if details else "no diagnostic output"


def _hook_notes(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    notes: list[str] = []
    for step in payload.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("kind") == "hook" and step.get("change") in ("skipped", "pending"):
            reason = step.get("reason") or "hook approval required"
            notes.append(f"Rex hook {step['change']}: {reason}")
    return notes


# `rex skill setup` writes project files and may prompt hooks; past this it is stuck, and
# the owner gets a typed timeout instead of a crash (SYN-6442).
REX_TIMEOUT_S = LIMITS.rex_skill_timeout_seconds

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class RexRefusal(ValueError):
    """A typed reason the Rex skill could not be read or set up."""

    code: str
    stage = "rex_skill"


class RexTimedOut(RexRefusal):
    """The `rex skill` subprocess ran past `REX_TIMEOUT_S`."""

    code = "rex_timeout"

    def __init__(self, args: list[str], seconds: float) -> None:
        super().__init__(f"{self.code}: rex skill {' '.join(args)} did not finish within {seconds:g}s")
        self.seconds = seconds


class RexUnavailable(RexRefusal):
    """The Rex CLI is not on PATH, so the Rex skill cannot be read or set up."""

    code = "rex_unavailable"
    failed_check = "rex_cli_on_path"

    def __init__(self) -> None:
        super().__init__(
            f"{self.code}: Rex CLI not found on PATH; install Rex to set up the Rex skill"
        )


def rex(args, workspace, *, run: Runner = subprocess.run):
    try:
        result = run(
            ["rex", "skill", *args],
            cwd=workspace,
            env=rex_environment(),
            timeout=REX_TIMEOUT_S,
            text=True,
            check=False,
            capture_output=True,
        )
    except FileNotFoundError as error:
        raise RexUnavailable() from error
    except subprocess.TimeoutExpired as error:
        raise RexTimedOut(args, REX_TIMEOUT_S) from error
    if result.returncode:
        raise ValueError(f"Rex skill failed ({result.returncode}): {_rex_failure_detail(result)}")
    return result.stdout


def plugin_guides() -> tuple[str, ...]:
    """Bundled plugins whose `SKILL.md` `/skills` lists and reads, by plugin id (`/skills read hillclimb`).

    The runtime's compiled guide catalog (`src/guides.rs`, owner view `guides`) decides what
    reaches the core agent (its guide index and `read_guide`: agent guides only). Of these,
    only agent guides can be pinned; operator guides refuse (`operator_guides`).
    tests/test_skills_plugin_guides.py keeps every name here in that catalog under the same path.
    """
    if find_spec(_PLUGINS_PACKAGE) is None:
        return ()
    return tuple(
        name
        for name in _PACK_GUIDES
        if find_spec(_pack_module(name)) is not None and _pack_directory(name).joinpath("SKILL.md").is_file()
    )


def _pack_module(name: str) -> str:
    return f"{_PLUGINS_PACKAGE}.{name.replace('-', '_')}"


def _pack_directory(name: str):
    # Resolve the concrete pack; editable installs can add an importer marker to the namespace.
    return files(_pack_module(name))


def plugin_guide(name: str) -> str:
    """A bundled plugin's usage guide: its `SKILL.md`."""
    return _pack_directory(name).joinpath("SKILL.md").read_text(encoding="utf-8")


# How `/skills list` marks a guide written for the owner (readable, never given to core).
OPERATOR_MARK = "(operator-only)"


class GuideOperatorOnly(ValueError):
    """A pin of an operator guide: a pin reaches core's turns, and core cannot follow it.

    `code` matches the runtime's `read_guide` refusal (`src/guides.rs`).
    """

    code = "guide_operator_only"

    def __init__(self, name: str, audience: str):
        super().__init__(f"{self.code}: guide {name} has audience {audience}; read it with /skills read {name}")
        self.name = name
        self.audience = audience


def guide_audience(text: str) -> str | None:
    """A guide's frontmatter `audience:` (`agent` or `operator`), else `None`."""
    return guide_field(text, "audience")


def guide_field(text: str, field: str) -> str | None:
    if not text.startswith("---\n"):
        return None
    head, found, _ = text[4:].partition("\n---")
    if not found:
        return None
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon and key.strip() == field:
            return value.strip().strip('"') or None
    return None


def pack_skills() -> tuple[str, ...]:
    """Skills bundled under a pack's `skills/` directory whose pack `/skills` offers."""
    offered = plugin_guides()
    return tuple(name for name, pack in _PACK_SKILLS.items() if pack in offered)


def _downloaded_names() -> tuple[str, ...]:
    # Terminal startup only needs the built-in commands. Load the SDK on demand.
    from . import downloaded_packs, downloaded_skills

    return (*downloaded_packs.installed(), *downloaded_skills.names())


def operator_guides() -> tuple[str, ...]:
    """Bundled plugin and Glyph guides written for the owner, not core (docs/engine-v2/GUIDE_AUDIENCE.md).

    The owner can still list and read them (`/skills read NAME`); they are never pinned into a
    core turn, and the runtime's guide index and `read_guide` never serve them.
    """
    glyph = _GLYPH_SKILLS if find_spec(_GLYPH_PACK) is not None else ()
    names = (*glyph, *plugin_guides(), *pack_skills(), *_downloaded_names())
    return tuple(name for name in names if guide_audience(guide(name)) != "agent")


def available_skills() -> tuple[str, ...]:
    """Skills this edition offers; a gated skill appears only where its feature ships."""
    return tuple(dict.fromkeys((*bundled_skills(), *_downloaded_names())))


def bundled_skills() -> tuple[str, ...]:
    glyph_skills = _GLYPH_SKILLS if find_spec(_GLYPH_PACK) is not None else ()
    return SHIPPED_SKILLS + glyph_skills + tuple(
        name for name, feature in FEATURE_SKILLS.items() if edition.feature_available(feature)
    ) + plugin_guides() + pack_skills()


def guide(name, *, run: Runner = subprocess.run):
    if name in FEATURE_SKILLS and not edition.feature_available(FEATURE_SKILLS[name]):
        raise EditionUnavailable(FEATURE_SKILLS[name])
    if name == "synth-code":
        return general_guide()
    if name == "rex":
        return rex(["show"], None, run=run)
    if name in _GLYPH_SKILLS and find_spec(_GLYPH_PACK) is not None:
        return _pack_directory("glyph").joinpath("skills", name, "SKILL.md").read_text(encoding="utf-8")
    if name == "subagent-delegation":
        return (Path(__file__).parent / "guides/subagent-delegation/SKILL.md").read_text(
            encoding="utf-8"
        )
    if name in plugin_guides():
        return plugin_guide(name)
    if name in pack_skills():
        return _pack_directory(_PACK_SKILLS[name]).joinpath("skills", name, "SKILL.md").read_text(encoding="utf-8")
    from . import downloaded_packs, downloaded_skills

    if name in downloaded_packs.installed():
        return downloaded_packs.load(name).skill
    return downloaded_skills.read(name)


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


def setup_one(root, name, *, preview=False, run: Runner = subprocess.run):
    root = Path(root).resolve(strict=True)
    if name == "rex":
        flags = ["setup", "--agent", "codex", "--project", "--json"]
        proposed = json.loads(rex([*flags, "--dry-run"], root, run=run))
        if preview:
            notes = _hook_notes(proposed)
            return proposed | ({"notes": notes} if notes else {})
        applied = json.loads(rex(flags, root, run=run))
        status = json.loads(rex(["status", "--project", "--json"], root, run=run))
        notes = _hook_notes(applied)
        result = {"apply": applied, "status": status}
        if notes:
            result["notes"] = notes
        return result
    if name != "synth-code":
        raise ValueError("Unknown skill")
    guide_text = general_guide()
    path = root / ".agents/skills/synth-code/SKILL.md"
    if any(p.is_symlink() for p in [path, *path.parents] if root in p.parents):
        raise ValueError("Symlink in skill destination")
    if path.exists() and path.read_text() != guide_text:
        raise ValueError("Existing user-owned synth-code guide")
    if not preview:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x") as out:
                out.write(guide_text)
        except FileExistsError:
            if path.read_text() != guide_text:
                raise ValueError("Concurrent skill conflict") from None
    return {
        "general": str(path.relative_to(root)),
        "revision": revision(guide_text),
        "preview": preview,
    }


def setup(workspace: Path, rex: bool):
    result = setup_one(workspace, "synth-code")
    if rex:
        result["rex"] = setup_one(workspace, "rex")["apply"]
    return result


def action(client, verb, name=None, workspace=None, operation=None, *, run: Runner = subprocess.run):
    from .session import latest, revise

    if verb in ("list", "search"):
        operator = operator_guides()
        return [
            f"{skill} {OPERATOR_MARK}" if skill in operator else skill
            for skill in available_skills()
            if not name or name.lower() in skill
        ]
    require_skill_action(verb)
    name = name or "synth-code"
    if verb in ("read", "show"):
        return guide(name, run=run)
    if verb in ("preview", "setup"):
        return setup_one(workspace, name, preview=verb == "preview", run=run)
    if verb not in ("pin", "unpin") or name not in (
        *SHIPPED_SKILLS, *_GLYPH_SKILLS, *plugin_guides(), *pack_skills(), *_downloaded_names()
    ):
        raise ValueError("Unknown skill operation")
    if verb == "pin" and name in operator_guides():
        # A pin reaches core's turns; core has no tool to follow an operator guide.
        raise GuideOperatorOnly(name, guide_audience(guide(name)) or "undeclared")
    key = "skill-" + name
    prior = latest(client, client.run, key)
    text = "unpinned"
    if verb == "pin":
        content = guide(name)
        text = json.dumps(
            {"skill": name, "sha256": revision(content), "excerpt": clip_chars(content, LIMITS.skill_excerpt_chars)},
            ensure_ascii=False,
        )
    if prior and prior["text"] == text:
        return prior
    return revise(
        client,
        "skill.pin",
        client.run,
        key,
        prior["revision"] if prior else 0,
        text,
        operation,
    )
