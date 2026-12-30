"""What the macOS app ships for the notebook, and the one function that stages it.

Every app builder uses this module: ``synth-code desktop install`` (`desktop.py`), the
distribution packager and the private candidate builder. Python dependencies follow
from the scripts and the isolated PDF process entry point.

* ``APP_SCRIPTS``: the scripts the Swift application starts;
* ``notebook_pdf_worker``: the process started by file path for static PDF copies;
* ``STUDIO_PANELS``: the interface scripts, in load order;
* ``HOST_ONLY``: imports the app never reaches, each with its reason.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .import_closure import COMPUTED, ImportSite, LeftOut, resolve
from .lua_host import APP_HOST, CHECKOUT_HOST, record_path, verified
from .pdf_wheel import PDF_WHEEL

__all__ = [
    "APP_SCRIPTS",
    "HOST_ONLY",
    "STUDIO_PANELS",
    "STUDIO_STYLES",
    "BundledFile",
    "NotebookBundleRefusal",
    "NotebookBundleRefused",
    "NotebookPlan",
    "NotebookSources",
    "plan",
    "render_formula_script",
    "render_studio_html",
    "source_files",
    "stage",
    "studio_files",
]

APP_SCRIPTS: tuple[str, ...] = (
    "notebook.py",
    "notebook_desktop.py",
    "notebook_navigation.py",
    "notebook_studio.py",
    "notebook_worker.py",
)
# What the conversation draws formulas with; `FormulaReader.swift` opens it by this name.
FORMULA_SCRIPT = "formulas.js"
# Load order: a panel may use only the panels above it.
# The stylesheets, in cascade order: what every page shares, then what one page alone draws.
STUDIO_STYLES: tuple[str, ...] = ("studio.css", "pages.css")
STUDIO_PANELS: tuple[str, ...] = (
    "studio",
    "parts",
    "macros",
    "math",
    "proof_repair",
    "inline_discussion",
    "block_kinds",
    "page_blocks",
    "outline",
    "quote",
    "ask",
    "source",
    "actions",
    "palette",
    "decision_cards",
    "inbox",
    "workflow_dag",
    "plan",
    "local_store",
    "providers_config",
    "access",
    "roam",
    "page_history",
    "review",
    "questions",
    "evidence",
    "experiment_compare",
    "experiment_outputs",
    "experiment_answer",
    "experiment_results",
    "experiment",
    "paper_source",
    "second_kernel",
    "theory_attempts",
    "theory_witness",
    "chautauqua",
    "theory",
    "views",
    "tool_script",
    "tool_panels",
    "widgets",
    "paper_prism",
    "paper",
    "writeup",
    "handoff",
    "repository",
    "community",
    "graph",
)

_CLI_ACCOUNT = "CLI account storage; the notebook reads its account in notebook_model_providers"
_CLI_PROFILES = "CLI account selection; the notebook passes its own request"
_PORTAL = "Portal screenshots exist only in a terminal session"
_INDEX_COMMANDS = "Synth Index commands are confirmed in a terminal, which the app does not have"
HOST_ONLY: tuple[LeftOut, ...] = (
    LeftOut("synth_code.codex_sub", "synth_code.auth_session.profiles", _CLI_ACCOUNT),
    LeftOut("synth_code.codex_sub", "synth_code.subscriptions", _CLI_PROFILES),
    LeftOut("synth_code.codex_sub", "synth_code.rex_protocol", "Rex sessions run in the CLI"),
    LeftOut("synth_code.codex_sub", "synth_code.side_agents_preference", _CLI_PROFILES),
    LeftOut("synth_code.shoal", "synth_code.enrollment", _CLI_ACCOUNT),
    LeftOut("synth_code.shoal", "synth_code.grant", _CLI_ACCOUNT),
    LeftOut("synth_code.shoal", "synth_code.side_enrollment", _CLI_ACCOUNT),
    LeftOut("synth_code.shoal", "synth_code.side_grant", "side grants pay only for the CLI's side agents"),
    LeftOut("synth_code.shoal", "synth_code.turn_account", _CLI_ACCOUNT),
    LeftOut("synth_code.shoal", "certifi", "optional; the system trust store is used without it"),
    LeftOut("synth_code.edition", COMPUTED, "CLI features; the app has no feature commands"),
    LeftOut("synth_code.lease_renewal", "synth_code.enrollment", _CLI_ACCOUNT),
    LeftOut("synth_code.model_access", "synth_code.core_accounts", _CLI_ACCOUNT),
    LeftOut("synth_code.portals.vision", "synth_code.panel_screenshot", _PORTAL),
    LeftOut("synth_code.portals.vision", "synth_code.panel_request", _PORTAL),
    LeftOut("synth_code.provider_fault", "synth_ai.errors", "hosted swarm faults, CLI only"),
    LeftOut(
        "synth_code.notebook_mcp",
        "mcp.types",
        "registering with a host's MCP server happens in the CLI",
    ),
    LeftOut("synth_code.notebook_graph_mcp", "pydantic", "only CLI MCP hosts build graph tool schemas"),
    LeftOut("synth_code.notebook_navigation", "synth_code_plugins.synth_index.notebook_cli", _INDEX_COMMANDS),
)
_CARRIED = {"pypdf": "read from the pinned wheel in vendor/"}
# A builder and the tree it packages must hold the same declaration.
_DECLARATION = ("import_closure.py", "desktop_notebook.py", "notebook_examples.py")


class NotebookBundleRefusal(StrEnum):
    SOURCE_MISSING = "notebook_bundle_source_missing"
    SOURCE_LINKED = "notebook_bundle_source_linked"
    PANEL_UNLISTED = "notebook_bundle_panel_unlisted"
    PANEL_ENDS_SCRIPT = "notebook_bundle_panel_ends_script"
    DECLARATION_DIFFERS = "notebook_bundle_declaration_differs"


class NotebookBundleRefused(ValueError):
    """The notebook cannot be staged completely: code and cause."""

    def __init__(self, code: NotebookBundleRefusal, cause: str) -> None:
        self.code, self.cause = code, cause
        super().__init__(f"{code}: {cause}")


@dataclass(frozen=True, slots=True)
class NotebookSources:
    """Where one source layout keeps the notebook's files."""

    package: Path
    scripts: Path
    studio: Path
    reader: Path
    examples: Path
    notices: Path
    pdf_wheel: Path
    lua_host: Path

    @classmethod
    def checkout(cls, root: Path, pdf_wheel: Path | None = None) -> NotebookSources:
        """The private repository. Git does not hold the PDF wheel; put a copy in ``vendor/``.

        ``scripts/build_lua_host.py`` builds the Lua host.
        """
        return cls(
            package=root / "python/synth_code",
            scripts=root / "scripts",
            studio=root / "macos/SideAngel/NotebookStudio",
            reader=root / "synth_code_plugins/econ/reader",
            examples=root / "tests/fixtures",
            notices=root / "docs/THIRD_PARTY_NOTICES.txt",
            pdf_wheel=pdf_wheel or root / "vendor" / PDF_WHEEL.filename,
            lua_host=root / "target" / "lua-host" / CHECKOUT_HOST.name,
        )

    @classmethod
    def distribution(
        cls, package: Path, pdf_wheel: Path | None = None, lua_host: Path | None = None
    ) -> NotebookSources:
        """The public export's ``synth_code`` folder, before or after installation.

        An installed platform wheel carries the PDF wheel and the Lua host; an export tree does not.
        """
        assets = package / "desktop_src"
        return cls(
            package=package,
            scripts=assets / "NotebookScripts",
            studio=assets / "NotebookStudio",
            reader=package.parent / "synth_code_plugins/econ/reader",
            examples=assets / "NotebookExamples",
            notices=package / "THIRD_PARTY_NOTICES.txt",
            pdf_wheel=pdf_wheel or assets / "NotebookVendor" / PDF_WHEEL.filename,
            lua_host=lua_host or assets / APP_HOST.name,
        )


@dataclass(frozen=True, slots=True)
class BundledFile:
    """One file copied into ``Resources/Notebook`` at ``target``, and the import that needs it."""

    source: Path
    target: str
    needed_by: ImportSite | None = None
    executable: bool = False


@dataclass(frozen=True, slots=True)
class NotebookPlan:
    """Every byte the app needs, checked present before a build starts."""

    files: tuple[BundledFile, ...]
    studio: Path
    studio_files: tuple[Path, ...]
    katex: Path


def _regular(path: Path) -> Path:
    if path.is_symlink():
        raise NotebookBundleRefused(NotebookBundleRefusal.SOURCE_LINKED, str(path))
    if not path.is_file():
        raise NotebookBundleRefused(NotebookBundleRefusal.SOURCE_MISSING, str(path))
    return path


def _lua_host(path: Path) -> Path:
    """The host; a checkout has none before its script has run once."""
    if not path.is_file() and path.parts[-3:] == CHECKOUT_HOST.parts[-3:]:
        raise NotebookBundleRefused(NotebookBundleRefusal.SOURCE_MISSING, f"{path}; run: python scripts/build_lua_host.py")
    return _regular(path)


def studio_files(studio: Path) -> tuple[Path, ...]:
    """The stylesheets, then every panel in load order; an undeclared file is refused."""
    unlisted = sorted({path.name for path in studio.iterdir() if path.suffix in {".js", ".css"}}
                      - {*STUDIO_STYLES, *(f"{panel}.js" for panel in STUDIO_PANELS)})
    if unlisted:
        raise NotebookBundleRefused(
            NotebookBundleRefusal.PANEL_UNLISTED,
            f"{', '.join(unlisted)} in {studio}; add to STUDIO_PANELS or STUDIO_STYLES in desktop_notebook.py",
        )
    return tuple(_regular(studio / name) for name in (*STUDIO_STYLES, *(f"{p}.js" for p in STUDIO_PANELS)))


def _require_same_declaration(package: Path) -> None:
    own = Path(__file__).resolve().parent
    for name in _DECLARATION:
        if _regular(package / name).read_bytes() != (own / name).read_bytes():
            raise NotebookBundleRefused(
                NotebookBundleRefusal.DECLARATION_DIFFERS,
                f"{package / name} is not the {name} this builder runs; use one commit for both",
            )


def source_files(sources: NotebookSources) -> tuple[BundledFile, ...]:
    """Every file taken from the source tree, or refuse with the first one that is absent."""
    from .notebook_examples import EXAMPLE_FILES

    _require_same_declaration(sources.package)
    scripts = tuple(_regular(sources.scripts / name) for name in APP_SCRIPTS)
    modules = resolve(
        sources.package, modules=("synth_code.notebook_pdf_worker",), scripts=scripts,
        left_out=HOST_ONLY, external=_CARRIED,
    )
    return (
        *(
            BundledFile(_regular(item.path), f"python/synth_code/{item.relative}", item.needed_by)
            for item in modules
        ),
        *(BundledFile(path, f"scripts/{path.name}") for path in scripts),
        *(
            BundledFile(_regular(sources.examples / folder / name), f"tests/fixtures/{folder}/{name}")
            for folder, names in EXAMPLE_FILES.items()
            for name in names
        ),
        BundledFile(_regular(sources.reader / "KaTeX-LICENSE"), "KaTeX-LICENSE"),
        BundledFile(_regular(sources.notices), "THIRD_PARTY_NOTICES.txt"),
    )


def plan(sources: NotebookSources) -> NotebookPlan:
    """Name every file the app ships, and check each one before the build starts."""
    wheel = BundledFile(PDF_WHEEL.require(sources.pdf_wheel), f"vendor/{PDF_WHEEL.filename}")
    files = source_files(sources)
    lua = BundledFile(_lua_host(sources.lua_host), f"vendor/{APP_HOST.name}", executable=True)
    verified(sources.lua_host)
    record = BundledFile(record_path(sources.lua_host), f"vendor/{record_path(APP_HOST).name}")
    return NotebookPlan(
        files=(*files, wheel, lua, record),
        studio=sources.studio,
        studio_files=studio_files(sources.studio),
        katex=_regular(sources.reader / "katex.min.js"),
    )


def render_studio_html(studio: Path, katex: Path) -> str:
    """Return the interface as one page: KaTeX, every panel, and a policy pinned to them."""
    files = studio_files(studio)
    styles = "\n".join(path.read_text(encoding="utf-8") for path in files if path.suffix == ".css")
    panels = [path for path in files if path.suffix == ".js"]
    scripts = [_regular(katex).read_text(encoding="utf-8") + ";"]
    scripts += [path.read_text(encoding="utf-8") for path in panels]
    javascript = "\n".join(scripts) + "\nStudio.ready();\n"
    if "</script" in javascript.lower():
        raise NotebookBundleRefused(
            NotebookBundleRefusal.PANEL_ENDS_SCRIPT, f"closing script tag in {studio}"
        )
    pin = base64.b64encode(hashlib.sha256(javascript.encode("utf-8")).digest()).decode("ascii")
    csp = (
        "default-src 'none'; base-uri 'none'; object-src 'none'; frame-src 'none'; "
        "form-action 'none'; connect-src 'none'; img-src data:; style-src 'unsafe-inline'; "
        f"script-src 'sha256-{pin}'"
    )
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f"<title>Synth Code</title><style>{styles}</style></head>\n"
        f'<body><header id="toolbar" hidden></header><main id="main"></main>\n'
        f'<div id="notice" role="status" aria-live="polite" hidden></div>\n'
        f"<script>{javascript}</script></body></html>"
    )


def render_formula_script(studio: Path, katex: Path) -> str:
    """KaTeX and the notebook's formula reader, which the app's conversation runs without a page."""
    # math.js also registers the Reading page; there is no Studio to show it here.
    parts = (_regular(katex).read_text(encoding="utf-8") + ";", "const Studio = {register() {}};",
             _regular(studio / "macros.js").read_text(encoding="utf-8"),
             _regular(studio / "math.js").read_text(encoding="utf-8"))
    return "\n".join(parts)


def stage(planned: NotebookPlan, resources: Path, configuration: Mapping[str, str]) -> Path:
    """Write ``resources/Notebook``; ``configuration`` is the builder's ``local.json``."""
    engine = resources / "Notebook"
    engine.mkdir()
    for item in planned.files:
        target = engine / item.target
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item.source, target)
        if item.executable:
            target.chmod(0o755)
    (engine / "studio.html").write_text(
        render_studio_html(planned.studio, planned.katex), encoding="utf-8"
    )
    (engine / FORMULA_SCRIPT).write_text(
        render_formula_script(planned.studio, planned.katex), encoding="utf-8"
    )
    (engine / "local.json").write_text(
        json.dumps(dict(configuration), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return engine
