"""Live Econ workspace & 5-stage Rune Tutor bridge for Synth Code SurfaceRuntime / PanelMux.

Projects a private Synth Econ project (`synth_econ_project.Project`) into the unified
`SurfaceRuntime` (`SurfaceGraphStore`, `MacPillHostAdapter`, `RexHostAdapter`,
`TuiHostAdapter`, `SupervisedPanelManager`, and sandboxed Lua 5.x `panels.lua`):

- ``econ.research`` (`glyph`): research verdict, checkpoints, bound artifact roles.
- ``econ.proof_review`` (`glyph`): exact target file SHA-256 binding, strict 5-way trust
  separation (`compiled_only` vs `semantically_verified`), compiled curve/witness points,
  and numeric sparkline series.
- ``econ.learn_publish`` (`glyph`): exact manuscript & target SHA-256 binding, didactic
  review, teach-back/transfer understanding, timed credit, and human publication gate.
- ``econ.proof_tutor`` (`local_app`): loopback `127.0.0.1:<ephemeral>` nonce-gated local
  reader/tutor server, kept `hidden_warm` by default so toggling from the Mac Pill,
  Rex, or TUI `/panels show econ.proof_tutor` opens instantly with zero cold start.

Strict invariants:
- Zero credentials required; zero CDN URLs; loopback-only local tutor server.
- Zero private text leakage: private lesson transcripts, objections, raw document bodies,
  and credential-shaped strings never enter surface payloads, snapshots, or PNGs.
- Strict trust separation: compilation alone NEVER promotes beyond `compiled_only`.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, Literal, Self

from synth_code.panel_mux_runner import PanelNotFoundError
from synth_code.surface_adapters import HostSyncResult
from synth_code.surface_graph import (
    ActorKind,
    FocusPolicy,
    SceneApplyResult,
    SurfaceEvidence,
    SurfaceIntent,
    SurfaceKind,
    SurfaceNotFoundError,
    SurfaceRecord,
    SurfaceRole,
    SurfaceVisibility,
    TargetDigest,
    TrustState,
    compute_file_sha256,
)
from synth_code.surface_lua import redact_surface_mapping, redact_surface_text
from synth_code.surface_runtime import (
    RuntimeDispatchResult,
    SurfaceRuntime,
    TargetInvalidationResult,
)

from . import PANELS_LUA_PATH
from .backend.synth_econ_backend import PUBLIC_EXAMPLES
from .backend.synth_econ_project import (
    LESSON_ROLES,
    SHA,
    STAGES,
    EconError,
    Project,
    digest,
    encode,
)
from .panel import panel_markup
from .projection import snapshot as econ_snapshot
from .reader_server import Reader
from .rune_session import Session as RuneSession

__all__ = [
    "ECON_SURFACE_IDS",
    "ECON_WORKSPACE_MODES",
    "LEARN_PUBLISH_SURFACE_ID",
    "PROOF_REVIEW_SURFACE_ID",
    "PROOF_TUTOR_SURFACE_ID",
    "RESEARCH_SURFACE_ID",
    "EconModeSwitchResult",
    "EconPanelMuxSession",
    "EconSyncResult",
    "EconTargetInvalidationResult",
    "EconWorkspaceMode",
]

RESEARCH_SURFACE_ID: Final[str] = "econ.research"
PROOF_REVIEW_SURFACE_ID: Final[str] = "econ.proof_review"
LEARN_PUBLISH_SURFACE_ID: Final[str] = "econ.learn_publish"
PROOF_TUTOR_SURFACE_ID: Final[str] = "econ.proof_tutor"

ECON_SURFACE_IDS: Final[tuple[str, ...]] = (
    RESEARCH_SURFACE_ID,
    PROOF_REVIEW_SURFACE_ID,
    LEARN_PUBLISH_SURFACE_ID,
    PROOF_TUTOR_SURFACE_ID,
)

EconWorkspaceMode = Literal["research", "proof_review", "tutor", "learn_publish"]

ECON_WORKSPACE_MODES: Final[tuple[EconWorkspaceMode, ...]] = (
    "research",
    "proof_review",
    "tutor",
    "learn_publish",
)

_MODE_TO_SCENE: Final[Mapping[str, str]] = {
    "research": "econ.research",
    "proof_review": "econ.proof_review",
    "tutor": "econ.tutor",
    "learn_publish": "econ.learn_publish",
}

_MODE_TO_SURFACE: Final[Mapping[str, str]] = {
    "research": RESEARCH_SURFACE_ID,
    "proof_review": PROOF_REVIEW_SURFACE_ID,
    "tutor": PROOF_TUTOR_SURFACE_ID,
    "learn_publish": LEARN_PUBLISH_SURFACE_ID,
}

_PROOF_GATES: Final[tuple[str, ...]] = (
    "statement",
    "compile",
    "replay",
    "economic",
    "mathematical",
)


# ---------------------------------------------------------------------------
# Frozen Structured Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EconSyncResult:
    """Redacted result of projecting a live Econ project into ``SurfaceRuntime``."""

    project_id: str
    revision: int
    surface_ids: tuple[str, ...]
    trust_states: Mapping[str, str]
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    mac_pill_projection: Mapping[str, Any] | None = None
    export_mac_pill_path: str | None = None
    tutor_url: str | None = None
    graph_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        safe_proj: dict[str, Any] | None = None
        if self.mac_pill_projection is not None:
            safe_proj, _, _ = redact_surface_mapping(dict(self.mac_pill_projection))
        return {
            "project_id": self.project_id,
            "revision": self.revision,
            "surface_ids": list(self.surface_ids),
            "trust_states": dict(self.trust_states),
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "mac_pill_projection": safe_proj,
            "export_mac_pill_path": self.export_mac_pill_path,
            "tutor_url_bound": self.tutor_url is not None,
            "graph_revision": self.graph_revision,
        }


@dataclass(frozen=True, slots=True)
class EconTargetInvalidationResult:
    """Redacted result of exact-file SHA-256 target invalidation across Econ surfaces."""

    target_path: str
    new_sha256: str
    invalidated_surface_ids: tuple[str, ...]
    invalidation_result: TargetInvalidationResult
    lua_result: RuntimeDispatchResult | None = None
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    mac_pill_projection: Mapping[str, Any] | None = None
    export_mac_pill_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        safe_proj: dict[str, Any] | None = None
        if self.mac_pill_projection is not None:
            safe_proj, _, _ = redact_surface_mapping(dict(self.mac_pill_projection))
        return {
            "target_path": self.target_path,
            "new_sha256": self.new_sha256,
            "invalidated_surface_ids": list(self.invalidated_surface_ids),
            "invalidation_result": self.invalidation_result.to_dict(),
            "lua_result": self.lua_result.to_redacted_dict() if self.lua_result is not None else None,
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "mac_pill_projection": safe_proj,
            "export_mac_pill_path": self.export_mac_pill_path,
        }


@dataclass(frozen=True, slots=True)
class EconModeSwitchResult:
    """Structured result of switching the active Econ workspace mode via ``panels.lua`` scenes."""

    mode: EconWorkspaceMode
    scene_name: str
    active_surface_id: str
    scene_result: SceneApplyResult
    host_sync: Mapping[str, HostSyncResult] = field(default_factory=dict)
    mac_pill_projection: Mapping[str, Any] | None = None
    export_mac_pill_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        safe_proj: dict[str, Any] | None = None
        if self.mac_pill_projection is not None:
            safe_proj, _, _ = redact_surface_mapping(dict(self.mac_pill_projection))
        return {
            "mode": self.mode,
            "scene_name": self.scene_name,
            "active_surface_id": self.active_surface_id,
            "shown": list(self.scene_result.shown),
            "badged": list(self.scene_result.badged),
            "hidden_warm": list(self.scene_result.hidden_warm),
            "host_sync": {aid: res.to_dict() for aid, res in sorted(self.host_sync.items())},
            "mac_pill_projection": safe_proj,
            "export_mac_pill_path": self.export_mac_pill_path,
        }


# ---------------------------------------------------------------------------
# Ephemeral Loopback Nonce-Gated Local Reader / Tutor Server
# ---------------------------------------------------------------------------


class _LocalTutorServer:
    """Loopback-only (`127.0.0.1:<ephemeral>`) nonce-gated HTTP server for ``econ.proof_tutor``."""

    def __init__(
        self,
        project: Project,
        *,
        catalog: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._capability = secrets.token_urlsafe(32)
        handler = partial(
            Reader,
            project=project,
            catalog=list(catalog) if catalog is not None else list(PUBLIC_EXAMPLES),
            capability=self._capability,
        )
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._server.publish = None  # type: ignore[attr-defined]
        self._port = int(self._server.server_port)
        self._closed = False
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name=f"econ-proof-tutor-{self._port}",
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/{self._capability}/"

    @property
    def state_url(self) -> str:
        return f"{self.url}state"

    @property
    def is_running(self) -> bool:
        return not self._closed and self._thread.is_alive()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
            self._thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# Projection Helpers (Strictly Free of Private Text & Secrets)
# ---------------------------------------------------------------------------


def _canonical_path_str(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve(strict=False))


def _extract_curve_and_witness_metrics(
    project: Project,
) -> tuple[list[float], dict[str, Any]]:
    """Compile bounded figure/witness points and a numeric sparkline from ``project``."""
    try:
        projected = econ_snapshot(project)
    except (EconError, ValueError, KeyError, OSError):
        return [], {}

    metrics: dict[str, Any] = {}
    sparkline: list[float] = []

    raw_series = projected.get("series")
    if isinstance(raw_series, list) and raw_series:
        labels: list[str] = []
        total_points = 0
        for entry in raw_series:
            if not isinstance(entry, Mapping):
                continue
            label = str(entry.get("label") or "").strip()
            if label:
                labels.append(redact_surface_text(label)[0])
            pts = entry.get("points")
            if isinstance(pts, list):
                total_points += len(pts)
                if not sparkline and len(pts) >= 2:
                    ys = [
                        round(float(p["y"]), 4)
                        for p in pts[:48]
                        if isinstance(p, Mapping)
                        and isinstance(p.get("y"), (int, float))
                        and not isinstance(p.get("y"), bool)
                    ]
                    if len(ys) >= 2:
                        sparkline = ys
        if labels:
            metrics["witness_series"] = ", ".join(labels[:4])
        if total_points:
            metrics["witness_points"] = total_points

    raw_cursor = projected.get("cursor")
    if isinstance(raw_cursor, Mapping):
        edge = raw_cursor.get("edge")
        clock = raw_cursor.get("clock")
        if edge is not None:
            metrics["queue_edge"] = redact_surface_text(str(edge))[0]
        if isinstance(clock, (int, float)) and not isinstance(clock, bool):
            metrics["queue_clock"] = round(float(clock), 4)
        cases = raw_cursor.get("cases")
        if not sparkline and isinstance(cases, list) and cases:
            first_case = cases[0]
            if isinstance(first_case, Mapping) and isinstance(first_case.get("history"), list):
                hist = [
                    round(float(v), 4)
                    for v in first_case["history"][:48]
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                ]
                if len(hist) >= 2:
                    sparkline = hist

    raw_figure = projected.get("figure")
    if isinstance(raw_figure, (list, tuple)) and len(raw_figure) >= 3:
        metrics["figure_kind"] = redact_surface_text(str(raw_figure[0]))[0]
        metrics["figure_title"] = redact_surface_text(str(raw_figure[1]))[0]
        metrics["figure_focus"] = redact_surface_text(str(raw_figure[2]))[0]

    return sparkline, metrics


def _derive_tutor_metrics(
    state: Mapping[str, Any],
    status: Mapping[str, Any],
    rune_session: RuneSession | None,
) -> dict[str, Any]:
    """Compute bounded 5-stage tutor progress metrics without exposing any private transcript text."""
    lessons = state.get("lessons") if isinstance(state.get("lessons"), list) else []
    artifacts = state.get("artifacts") if isinstance(state.get("artifacts"), Mapping) else {}
    current_files = Project._files(dict(state), LESSON_ROLES) if artifacts else {}
    current_revisions = Project._revisions(dict(state), LESSON_ROLES) if artifacts else {}
    current_lessons = [
        item
        for item in lessons
        if isinstance(item, Mapping)
        and (
            not artifacts
            or (
                item.get("basis") == current_files
                and item.get("revisions") == current_revisions
            )
        )
    ]
    latest_lesson = current_lessons[-1] if current_lessons else None

    completed_stages = 0
    active_phase = "ready"
    confirmed = False
    if latest_lesson is not None:
        active_phase = str(latest_lesson.get("phase") or "discussion")
        confirmed = bool(latest_lesson.get("confirmed", False))
        turns = latest_lesson.get("turns") if isinstance(latest_lesson.get("turns"), list) else []
        seen_stages = {
            str(t.get("action"))
            for t in turns
            if isinstance(t, Mapping) and str(t.get("action") or "").startswith("stage-")
        }
        completed_stages = min(len(STAGES), len(seen_stages))

    rune_mastery = "unstarted"
    rune_pending: str | None = None
    rune_turns = 0
    if rune_session is not None:
        project_bound = (
            SHA.fullmatch(rune_session.lesson.id) is not None
            and rune_session.lesson.source == rune_session.lesson.id
            and "manuscript" in artifacts
        )
        expected_key = (
            digest(encode({k: artifacts[k] for k in LESSON_ROLES if k in artifacts}))
            if project_bound
            else None
        )
        if expected_key is not None and rune_session.lesson.id != expected_key:
            rune_mastery = "stale"
        else:
            try:
                rstate = rune_session.read()
                rune_mastery = str(rstate.get("mastery") or "study")
                rune_pending = str(rstate["pending"]) if rstate.get("pending") else None
                msgs = rstate.get("messages")
                rune_turns = len(msgs) if isinstance(msgs, list) else 0
            except (EconError, OSError, ValueError, KeyError):
                rune_mastery = "unavailable"

    if confirmed or rune_mastery == "mastered":
        progress = 1.0
    elif rune_mastery == "counterfactual" or active_phase.startswith("counterfactual"):
        progress = 0.85
    elif completed_stages > 0:
        progress = round(min(0.8, completed_stages / float(len(STAGES))), 2)
    else:
        progress = 0.0

    metrics: dict[str, Any] = {
        "view": "proof_tutor",
        "tutor_stages": len(STAGES),
        "completed_stages": completed_stages,
        "understanding": str(status.get("understanding") or "pending"),
        "active_phase": redact_surface_text(active_phase)[0],
        "lesson_count": len(lessons),
        "rune_mastery": redact_surface_text(rune_mastery)[0],
        "rune_turns": rune_turns,
        "progress": progress,
        "credentials_required": False,
        "loopback_bound": True,
        "nonce_gated": True,
    }
    if rune_pending is not None:
        metrics["rune_pending"] = redact_surface_text(rune_pending)[0]
    return metrics


# ---------------------------------------------------------------------------
# Unified Econ × SurfaceRuntime / PanelMux Bridge Session
# ---------------------------------------------------------------------------


class EconPanelMuxSession:
    """Wires a live Synth Econ project + 5-stage Rune Tutor into ``SurfaceRuntime`` / ``PanelMux``.

    Manages all 4 canonical Econ surfaces (`econ.research`, `econ.proof_review`,
    `econ.learn_publish`, and warm-hidden `econ.proof_tutor` backed by an ephemeral
    loopback nonce-gated local reader/tutor server), synchronizes attached
    `MacPillHostAdapter`, `RexHostAdapter`, `TuiHostAdapter`, and `SupervisedPanelManager`,
    routes `panels.lua` scenes & `econ.target_changed` invalidation, and captures
    `0o600` PNG screenshots via `SurfaceRuntime.capture_screenshot`.
    """

    def __init__(
        self,
        project_dir: str | Path | Project,
        runtime: SurfaceRuntime,
        *,
        run_id: str | None = None,
        target_path: str | Path | None = None,
        manuscript_path: str | Path | None = None,
        target_paths: Mapping[str, str | Path] | None = None,
        initial_mode: EconWorkspaceMode = "proof_review",
        launch_tutor_server: bool = True,
        tutor_url: str | None = None,
        rune_session: RuneSession | None = None,
        load_panels_lua: bool = True,
        export_mac_pill_path: str | Path | None = None,
    ) -> None:
        if initial_mode not in _MODE_TO_SCENE:
            raise ValueError(
                f"Unsupported Econ workspace mode {initial_mode!r}; expected one of {ECON_WORKSPACE_MODES}."
            )
        self.project: Project = (
            project_dir if isinstance(project_dir, Project) else Project(Path(project_dir))
        )
        self.runtime: SurfaceRuntime = runtime
        state = self.project.read()
        self.run_id: str = run_id or f"econ-{state['id']}"
        self.rune_session: RuneSession | None = rune_session
        self.export_mac_pill_path: Path | None = (
            Path(export_mac_pill_path) if export_mac_pill_path is not None else None
        )
        self._active_mode: EconWorkspaceMode = initial_mode

        self._target_paths: dict[str, str] = {}
        if target_paths is not None:
            for role_key, raw_path in target_paths.items():
                self._target_paths[str(role_key)] = _canonical_path_str(raw_path)
        if target_path is not None:
            self._target_paths["target"] = _canonical_path_str(target_path)
        if manuscript_path is not None:
            self._target_paths["manuscript"] = _canonical_path_str(manuscript_path)

        self._tutor_server: _LocalTutorServer | None = None
        self._explicit_tutor_url: str | None = tutor_url
        if launch_tutor_server and tutor_url is None:
            self._tutor_server = _LocalTutorServer(self.project)

        self._lua_loaded = False
        if load_panels_lua:
            self._ensure_panels_lua_loaded()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Deterministically shut down the local loopback tutor HTTP server (if owned)."""
        if self._tutor_server is not None:
            self._tutor_server.close()
            self._tutor_server = None

    @property
    def active_mode(self) -> EconWorkspaceMode:
        return self._active_mode

    @property
    def tutor_url(self) -> str | None:
        if self._tutor_server is not None and self._tutor_server.is_running:
            return self._tutor_server.url
        return self._explicit_tutor_url

    @property
    def tutor_port(self) -> int | None:
        if self._tutor_server is not None and self._tutor_server.is_running:
            return self._tutor_server.port
        return None

    def start_tutor_server(self) -> str:
        """Start the ephemeral loopback nonce-gated local reader/tutor server if not running."""
        if self._tutor_server is None or not self._tutor_server.is_running:
            self._tutor_server = _LocalTutorServer(self.project)
        return self._tutor_server.url

    def bind_target_path(self, role: str, path: str | Path) -> str:
        """Bind a logical Econ artifact role (`target`, `manuscript`, etc.) to a concrete path."""
        canonical = _canonical_path_str(path)
        self._target_paths[str(role)] = canonical
        return canonical

    def _ensure_panels_lua_loaded(self) -> None:
        if self._lua_loaded:
            return
        required_scenes = set(_MODE_TO_SCENE.values())
        if not required_scenes <= set(self.runtime.scenes.keys()):
            self.runtime.load_lua_script(
                PANELS_LUA_PATH,
                origin="pack",
                apply_registration_ops=False,
            )
        self._lua_loaded = True

    def _resolve_role_digest(
        self,
        state: Mapping[str, Any],
        role: str,
    ) -> TargetDigest | None:
        artifacts = state.get("artifacts") if isinstance(state.get("artifacts"), Mapping) else {}
        bound_path = self._target_paths.get(role)
        sha: str | None = None
        if role in artifacts and isinstance(artifacts[role], Mapping):
            raw_sha = artifacts[role].get("sha256")
            if isinstance(raw_sha, str) and len(raw_sha) == 64:
                sha = raw_sha.lower()
        if sha is None and bound_path is not None:
            candidate = Path(bound_path)
            if candidate.is_file() and not candidate.is_symlink():
                sha = compute_file_sha256(candidate)
        if sha is None:
            return None
        return TargetDigest(path=bound_path or role, sha256=sha)

    def _surface_exists(self, surface_id: str) -> bool:
        try:
            rec = self.runtime.store.get_surface(surface_id)
            return rec.is_live
        except SurfaceNotFoundError:
            return False

    def _panel_exists(self, panel_id: str) -> bool:
        pm = self.runtime.panel_manager
        if pm is None:
            return False
        try:
            state = pm.poll_panel(panel_id)
            return state.get("visibility") != "retired" and state.get("status") != "retired"
        except PanelNotFoundError:
            return False

    def _upsert_surface(
        self,
        *,
        surface_id: str,
        title: str,
        kind: SurfaceKind,
        role: SurfaceRole,
        initial_visibility: SurfaceVisibility,
        trust_state: TrustState,
        actor_kind: ActorKind,
        evidence: SurfaceEvidence,
        summary: str,
        diagnostics: Sequence[str],
        payload: Mapping[str, Any],
        local_url: str | None = None,
        target_digests: tuple[TargetDigest, ...] | None = None,
    ) -> SurfaceRecord:
        safe_summary, _ = redact_surface_text(summary)
        safe_payload, _, _ = redact_surface_mapping(payload)
        safe_diags = tuple(redact_surface_text(d)[0] for d in diagnostics)
        if kind is SurfaceKind.GLYPH:
            target = evidence.targets[0].short_sha256 if evidence.targets else None
            safe_payload["inline_html"] = panel_markup(safe_payload, target=target)

        if not self._surface_exists(surface_id):
            record = self.runtime.store.register_surface(
                surface_id=surface_id,
                title=title,
                kind=kind,
                owner_role="econ",
                intent=SurfaceIntent(
                    visibility=initial_visibility,
                    role=role,
                    anchor="beside_pill",
                    focus_policy=FocusPolicy.NEVER_STEAL,
                ),
                trust_state=trust_state,
                evidence=evidence,
                summary=safe_summary,
                diagnostics=safe_diags,
                payload=safe_payload,
                local_url=local_url,
                actor_kind=actor_kind,
                target_digests=target_digests,
                replace_retired=True,
            )
        else:
            record = self.runtime.store.update_surface(
                surface_id,
                title=title,
                summary=safe_summary,
                diagnostics=safe_diags,
                payload=safe_payload,
                evidence=evidence,
                trust_state=trust_state,
                local_url=local_url,
                actor_kind=actor_kind,
                target_digests=target_digests,
            )

        self._mirror_to_panel_manager(record, actor_kind=actor_kind)
        return record

    def _mirror_to_panel_manager(
        self,
        record: SurfaceRecord,
        *,
        actor_kind: ActorKind,
    ) -> None:
        pm = self.runtime.panel_manager
        if pm is None:
            return
        evidence_identity: dict[str, Any] | None = None
        if record.evidence is not None:
            on_disk_targets = {
                t.path: t.sha256
                for t in record.evidence.targets
                if Path(t.path).is_file() and not Path(t.path).is_symlink()
            }
            evidence_identity = {
                "run_id": record.evidence.run_id,
                "target_files": on_disk_targets,
                "source_label": record.evidence.source_label,
            }
            if record.evidence.cursor is not None:
                evidence_identity["cursor"] = record.evidence.cursor
        allow_privileged = actor_kind in {ActorKind.VERIFIER, ActorKind.HUMAN}
        payload_dict = dict(record.to_dict()["payload"])
        spec_dict = {
            "view": str(payload_dict.get("view") or record.surface_id),
            "project": str(payload_dict.get("project") or self.run_id),
        }
        if not self._panel_exists(record.surface_id):
            pm.register(
                panel_id=record.surface_id,
                title=record.title,
                kind=record.kind.value,  # type: ignore[arg-type]
                owner_role=record.owner_role,
                spec=spec_dict,
                evidence_identity=evidence_identity,
                trust_state=record.trust_state.value,  # type: ignore[arg-type]
                allow_privileged_trust=allow_privileged,
            )
            pm.update(
                record.surface_id,
                cursor=record.evidence.cursor if record.evidence is not None else None,
                payload=payload_dict,
            )
        else:
            pm.update(
                record.surface_id,
                title=record.title,
                spec=spec_dict,
                cursor=record.evidence.cursor if record.evidence is not None else None,
                payload=payload_dict,
                evidence_identity=evidence_identity,
                trust_state=record.trust_state.value,  # type: ignore[arg-type]
                allow_privileged_trust=allow_privileged,
            )
        if record.intent.visibility is SurfaceVisibility.VISIBLE:
            pm.show(record.surface_id, placement="beside_pill", focus=False)
        else:
            pm.hide(
                record.surface_id,
                minimized=(record.intent.visibility is SurfaceVisibility.MINIMIZED),
            )

    def _effective_export_path(
        self, export_mac_pill_path: str | Path | None
    ) -> Path | None:
        if export_mac_pill_path is not None:
            return Path(export_mac_pill_path)
        return self.export_mac_pill_path

    # ------------------------------------------------------------------
    # Public Bridge Methods
    # ------------------------------------------------------------------

    def sync_project_state(
        self,
        *,
        export_mac_pill_path: str | Path | None = None,
    ) -> EconSyncResult:
        """Project current Econ project state, figure/witness metrics, and trust gates into ``SurfaceRuntime``."""
        self._ensure_panels_lua_loaded()
        state = self.project.read()
        status = self.project.status(state)
        project_id = str(status["project"])
        revision = int(status["revision"])
        checks = dict(status["checks"])
        cursor = f"rev:{revision}"

        sparkline, witness_metrics = _extract_curve_and_witness_metrics(self.project)
        tutor_metrics = _derive_tutor_metrics(state, status, self.rune_session)

        target_digest = self._resolve_role_digest(state, "target")
        manuscript_digest = self._resolve_role_digest(state, "manuscript")
        source_digest = self._resolve_role_digest(state, "source")

        active_surface = _MODE_TO_SURFACE[self._active_mode]

        # 1. `econ.research` (`glyph`) — research verdict, checkpoints, bound artifact roles.
        research_targets = (source_digest,) if source_digest is not None else ()
        artifact_roles = sorted(state.get("artifacts", {}).keys())
        research_payload: dict[str, Any] = {
            "view": "research",
            "project": project_id,
            "revision": revision,
            "research_verdict": str(status["research"]),
            "checkpoint_count": len(state.get("checkpoints", ())),
            "artifact_count": len(artifact_roles),
            "artifact_roles": ", ".join(artifact_roles),
            "open_objections": int(status["objections"]),
            "display_trust": "unverified",
            "credentials_required": False,
        }
        if "figure_title" in witness_metrics:
            research_payload["figure_title"] = witness_metrics["figure_title"]
        research_rec = self._upsert_surface(
            surface_id=RESEARCH_SURFACE_ID,
            title="Research · Econ",
            kind=SurfaceKind.GLYPH,
            role=SurfaceRole.INSPECTOR,
            initial_visibility=(
                SurfaceVisibility.VISIBLE
                if active_surface == RESEARCH_SURFACE_ID
                else SurfaceVisibility.HIDDEN_WARM
            ),
            trust_state=TrustState.COMPILED_ONLY,
            actor_kind=ActorKind.SYSTEM,
            evidence=SurfaceEvidence(
                run_id=self.run_id,
                cursor=cursor,
                targets=research_targets,
                source_label="econ_research",
            ),
            summary=(
                f"Project {project_id} r{revision} · verdict={status['research']} · "
                f"{len(artifact_roles)} artifacts"
            ),
            diagnostics=(
                f"checkpoints={len(state.get('checkpoints', ()))}",
                f"open_objections={status['objections']}",
            ),
            payload=research_payload,
        )

        # 2. `econ.proof_review` (`glyph`) — exact target SHA-256, strict compiled_only vs
        #    semantically_verified separation, curve/witness points + sparkline series.
        proof_targets = (target_digest,) if target_digest is not None else ()
        is_semantically_verified = (
            target_digest is not None
            and checks.get("statement") == "accepted"
            and checks.get("replay") == "accepted"
            and checks.get("economic") == "accepted"
            and checks.get("mathematical") == "accepted"
        )
        proof_trust = (
            TrustState.SEMANTICALLY_VERIFIED
            if is_semantically_verified
            else TrustState.COMPILED_ONLY
        )
        proof_actor = ActorKind.VERIFIER if is_semantically_verified else ActorKind.SYSTEM
        proof_passed = sum(1 for g in _PROOF_GATES if checks.get(g) == "accepted")
        proof_payload: dict[str, Any] = {
            "view": "proof_review",
            "project": project_id,
            "revision": revision,
            "statement": checks.get("statement", "pending"),
            "compile": checks.get("compile", "pending"),
            "replay": checks.get("replay", "pending"),
            "economic_audit": checks.get("economic", "pending"),
            "math_audit": checks.get("mathematical", "pending"),
            "progress": round(proof_passed / float(len(_PROOF_GATES)), 2),
            "badge": "VERIFIED" if is_semantically_verified else "COMPILED ONLY",
            "credentials_required": False,
        }
        proof_payload.update(witness_metrics)
        if sparkline:
            proof_payload["sparkline"] = sparkline

        proof_rec = self._upsert_surface(
            surface_id=PROOF_REVIEW_SURFACE_ID,
            title="Proof & Review · Econ",
            kind=SurfaceKind.GLYPH,
            role=SurfaceRole.INSPECTOR,
            initial_visibility=(
                SurfaceVisibility.VISIBLE
                if active_surface == PROOF_REVIEW_SURFACE_ID
                else SurfaceVisibility.HIDDEN_WARM
            ),
            trust_state=proof_trust,
            actor_kind=proof_actor,
            evidence=SurfaceEvidence(
                run_id=self.run_id,
                cursor=cursor,
                targets=proof_targets,
                source_label="econ_proof_review",
            ),
            summary=(
                f"Project {project_id} r{revision} · compile={checks.get('compile')} · "
                f"replay={checks.get('replay')} · econ={checks.get('economic')} · "
                f"math={checks.get('mathematical')}"
            ),
            diagnostics=(
                f"gates_accepted={proof_passed}/{len(_PROOF_GATES)}",
                (
                    f"target_sha256={target_digest.short_sha256}"
                    if target_digest is not None
                    else "target_unbound"
                ),
            ),
            payload=proof_payload,
            target_digests=proof_targets if is_semantically_verified else None,
        )

        # 3. `econ.learn_publish` (`glyph`) — manuscript & target SHA-256 bound, didactic
        #    review, teach-back/transfer status, orthogonal timed credit, human approval gate.
        learn_targets_list: list[TargetDigest] = []
        if manuscript_digest is not None:
            learn_targets_list.append(manuscript_digest)
        if target_digest is not None and (
            manuscript_digest is None or target_digest.path != manuscript_digest.path
        ):
            learn_targets_list.append(target_digest)
        learn_targets = tuple(learn_targets_list)

        is_human_approved = (
            bool(learn_targets)
            and checks.get("publication") == "accepted"
            and checks.get("economic") == "accepted"
            and checks.get("mathematical") == "accepted"
            and checks.get("didactic") == "accepted"
            and int(status["objections"]) == 0
        )
        learn_trust = (
            TrustState.HUMAN_APPROVED
            if is_human_approved
            else TrustState.PROVISIONAL_UNDERSTANDING
        )
        learn_actor = ActorKind.HUMAN if is_human_approved else ActorKind.SYSTEM
        learn_payload: dict[str, Any] = {
            "view": "learn_publish",
            "project": project_id,
            "revision": revision,
            "understanding": str(status["understanding"]),
            "didactic_review": checks.get("didactic", "pending"),
            "timed_credit": str(status["timed_credit"]),
            "publication_gate": checks.get("publication", "pending"),
            "open_objections": int(status["objections"]),
            "publication_ready": is_human_approved,
            "visibility_policy": str(status["visibility"]),
            "credentials_required": False,
        }
        learn_rec = self._upsert_surface(
            surface_id=LEARN_PUBLISH_SURFACE_ID,
            title="Learn & Publish · Econ",
            kind=SurfaceKind.GLYPH,
            role=SurfaceRole.INSPECTOR,
            initial_visibility=(
                SurfaceVisibility.VISIBLE
                if active_surface == LEARN_PUBLISH_SURFACE_ID
                else SurfaceVisibility.HIDDEN_WARM
            ),
            trust_state=learn_trust,
            actor_kind=learn_actor,
            evidence=SurfaceEvidence(
                run_id=self.run_id,
                cursor=cursor,
                targets=learn_targets,
                source_label="econ_learn_publish",
            ),
            summary=(
                f"Understanding={status['understanding']} · didactic={checks.get('didactic')} · "
                f"publication={checks.get('publication')} · objections={status['objections']}"
            ),
            diagnostics=(
                f"timed_credit={status['timed_credit']}",
                f"publication_ready={str(is_human_approved).lower()}",
            ),
            payload=learn_payload,
            target_digests=learn_targets if is_human_approved else None,
        )

        # 4. `econ.proof_tutor` (`local_app`) — ephemeral loopback nonce-gated reader/tutor
        #    URL, `hidden_warm` by default for instant zero-cold-start popup toggling.
        tutor_payload = {"project": project_id, "revision": revision, **tutor_metrics}
        if self.tutor_port is not None:
            tutor_payload["loopback_port"] = self.tutor_port
        tutor_rec = self._upsert_surface(
            surface_id=PROOF_TUTOR_SURFACE_ID,
            title="Proof Tutor · Econ",
            kind=SurfaceKind.LOCAL_APP,
            role=SurfaceRole.COMPANION,
            initial_visibility=(
                SurfaceVisibility.VISIBLE
                if active_surface == PROOF_TUTOR_SURFACE_ID
                else SurfaceVisibility.HIDDEN_WARM
            ),
            trust_state=TrustState.PROVISIONAL_UNDERSTANDING,
            actor_kind=ActorKind.SYSTEM,
            evidence=SurfaceEvidence(
                run_id=self.run_id,
                cursor=cursor,
                targets=learn_targets,
                source_label="econ_proof_tutor",
            ),
            summary=(
                f"5-stage Rune Tutor · phase={tutor_metrics['active_phase']} · "
                f"mastery={tutor_metrics['rune_mastery']} · "
                f"understanding={status['understanding']}"
            ),
            diagnostics=(
                f"stages={tutor_metrics['completed_stages']}/{len(STAGES)}",
                f"loopback_ready={str(self.tutor_url is not None).lower()}",
            ),
            payload=tutor_payload,
            local_url=self.tutor_url,
        )

        host_sync: dict[str, HostSyncResult] = {}
        if self.runtime.adapters:
            host_sync = self.runtime.sync_all()

        eff_export = self._effective_export_path(export_mac_pill_path)
        mac_pill_proj: dict[str, Any] | None = None
        if eff_export is not None:
            mac_pill_proj = self.runtime.export_mac_pill_snapshot(
                out_path=eff_export,
                sync_first=True,
            )

        graph_snap = self.runtime.store.redacted_snapshot()
        records = (research_rec, proof_rec, learn_rec, tutor_rec)
        return EconSyncResult(
            project_id=project_id,
            revision=revision,
            surface_ids=tuple(r.surface_id for r in records),
            trust_states={r.surface_id: r.trust_state.value for r in records},
            host_sync=host_sync,
            mac_pill_projection=mac_pill_proj,
            export_mac_pill_path=str(eff_export) if eff_export is not None else None,
            tutor_url=self.tutor_url,
            graph_revision=int(graph_snap.get("revision", 0)),
        )

    def on_target_edited(
        self,
        target_path: str | Path,
        new_sha256: str | None = None,
        *,
        reason: str | None = None,
        export_mac_pill_path: str | Path | None = None,
    ) -> EconTargetInvalidationResult:
        """Invalidate downstream Econ surfaces via ``SurfaceRuntime.invalidate_target_file`` + ``econ.target_changed`` Lua hook."""
        self._ensure_panels_lua_loaded()
        raw_str = str(target_path)
        effective_path = self._target_paths.get(raw_str, _canonical_path_str(target_path))
        if new_sha256 is not None:
            effective_sha = str(new_sha256).strip().lower()
        else:
            effective_sha = compute_file_sha256(Path(effective_path))

        # 1. Exact target SHA-256 invalidation across SurfaceGraphStore + SupervisedPanelManager.
        inv_res = self.runtime.invalidate_target_file(
            effective_path,
            new_sha256=effective_sha,
            reason=reason or "target_modified",
            emit_lua_event=True,
        )

        # 2. Fire `econ.target_changed` in `panels.lua` so downstream Econ hooks update
        #    badges/invalidated_checks and snapshot `econ.proof_review`.
        lua_res = self.runtime.dispatch_event(
            "econ.target_changed",
            {
                "target": effective_path,
                "path": effective_path,
                "sha256": effective_sha,
                "new_sha256": effective_sha,
            },
        )

        # 3. Re-sync all attached host adapters and export atomic 0o600 Mac Pill snapshot.
        host_sync: dict[str, HostSyncResult] = {}
        if self.runtime.adapters:
            host_sync = self.runtime.sync_all()

        eff_export = self._effective_export_path(export_mac_pill_path)
        mac_pill_proj: dict[str, Any] | None = None
        if eff_export is not None:
            mac_pill_proj = self.runtime.export_mac_pill_snapshot(
                out_path=eff_export,
                sync_first=True,
            )

        return EconTargetInvalidationResult(
            target_path=effective_path,
            new_sha256=effective_sha,
            invalidated_surface_ids=inv_res.invalidated_surface_ids,
            invalidation_result=inv_res,
            lua_result=lua_res,
            host_sync=host_sync,
            mac_pill_projection=mac_pill_proj,
            export_mac_pill_path=str(eff_export) if eff_export is not None else None,
        )

    def switch_mode(
        self,
        mode: EconWorkspaceMode,
        *,
        user_typing: bool = False,
        host_id: str | None = None,
        export_mac_pill_path: str | Path | None = None,
    ) -> EconModeSwitchResult:
        """Apply the corresponding ``panels.lua`` scene (`research` | `proof_review` | `tutor` | `learn_publish`)."""
        if mode not in _MODE_TO_SCENE:
            raise ValueError(
                f"Unsupported Econ workspace mode {mode!r}; expected one of {ECON_WORKSPACE_MODES}."
            )
        self._ensure_panels_lua_loaded()
        if not all(self._surface_exists(sid) for sid in ECON_SURFACE_IDS):
            self.sync_project_state()

        scene_name = _MODE_TO_SCENE[mode]
        scene_result = self.runtime.apply_scene(
            scene_name,
            user_typing=user_typing,
            host_id=host_id,
        )

        # Keep `econ.proof_tutor` warm-hidden when switching to any of the 3 Glyph scenes
        # (their scenes omit `econ.proof_tutor` so standalone 3-surface callers stay compatible).
        if mode != "tutor" and self._surface_exists(PROOF_TUTOR_SURFACE_ID):
            tutor_rec = self.runtime.store.get_surface(PROOF_TUTOR_SURFACE_ID)
            if tutor_rec.intent.visibility is SurfaceVisibility.VISIBLE:
                self.runtime.store.hide_surface(PROOF_TUTOR_SURFACE_ID)
                if self.runtime.panel_manager is not None and self._panel_exists(
                    PROOF_TUTOR_SURFACE_ID
                ):
                    self.runtime.panel_manager.hide(PROOF_TUTOR_SURFACE_ID, minimized=False)

        self._active_mode = mode

        host_sync: dict[str, HostSyncResult] = {}
        if self.runtime.adapters:
            host_sync = self.runtime.sync_all()

        eff_export = self._effective_export_path(export_mac_pill_path)
        mac_pill_proj: dict[str, Any] | None = None
        if eff_export is not None:
            mac_pill_proj = self.runtime.export_mac_pill_snapshot(
                out_path=eff_export,
                sync_first=True,
            )

        return EconModeSwitchResult(
            mode=mode,
            scene_name=scene_name,
            active_surface_id=_MODE_TO_SURFACE[mode],
            scene_result=scene_result,
            host_sync=host_sync,
            mac_pill_projection=mac_pill_proj,
            export_mac_pill_path=str(eff_export) if eff_export is not None else None,
        )

    def capture_workspace_screenshots(
        self,
        out_dir: str | Path,
        *,
        surface_id: str | None = None,
        overview: bool = False,
        include_base64: bool = False,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        """Capture a ``0o600`` secret-redacted PNG screenshot for one Econ surface or the full overview."""
        receipt = self.runtime.capture_screenshot(
            surface_id=surface_id,
            overview=overview,
            out_dir=out_dir,
            include_base64=include_base64,
            width=width,
            height=height,
        )
        state = self.project.read()
        receipt["project_id"] = str(state["id"])
        receipt["project_revision"] = int(state["revision"])
        receipt["active_mode"] = self._active_mode
        return receipt
