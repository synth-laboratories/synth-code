"""Deterministic 13-tool MCP `2026-07-28` workspace catalog schemas and app summaries."""

from __future__ import annotations

from typing import Any, Final

from .mcp_host.modern_client import SERVER_CARD_WELL_KNOWN_PATH
from .mcp_openresearch_flow import (
    FLOW_EVENTS_SCHEMA_VERSION,
    FLOW_SCHEMA_VERSION,
    ONTOLOGY_ROOT_DIGEST_SHA256,
    OPENRESEARCH_FLOW_ROOT_SHA256,
)
from .mcp_workspace_models import RESEARCH_OBJECT_SCHEMA_VERSION

__all__ = (
    "WORKSPACE_FLOW_APP_URI",
    "default_workspace_apps",
    "default_workspace_tools",
    "workspace_metadata",
)

WORKSPACE_FLOW_APP_URI: Final = "ui://synth-code/workspace-flow"

_RO_ANNOTATIONS: Final[dict[str, bool]] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def workspace_metadata(name: str, version: str, protocol_version: str) -> dict[str, Any]:
    return {
        "protocolVersion": protocol_version,
        "serverInfo": {"name": name, "version": version},
        "capabilities": {"tasks": True, "mrtr": True, "events": True, "apps": True, "skills": True},
        "ontology": {
            "schema": RESEARCH_OBJECT_SCHEMA_VERSION,
            "root_digest_sha256": ONTOLOGY_ROOT_DIGEST_SHA256,
        },
        "openresearch": {
            "schema": FLOW_SCHEMA_VERSION,
            "schema_version": FLOW_SCHEMA_VERSION,
            "events_schema": FLOW_EVENTS_SCHEMA_VERSION,
            "manifest_root_sha256": OPENRESEARCH_FLOW_ROOT_SHA256,
            "stream_snapshot_equivalence": True,
        },
        "extensions": [
            "synth.research.object.v1",
            "synth.flow.v1",
            "synth.flow.event.v1",
            "synth.plugin.event.v1",
            "synth.compute.job.v1",
            "sep-2127-server-card",
            "sep-3415-events",
        ],
    }


def _schema(
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        out["required"] = required
    return out


def _opt_str(desc: str) -> dict[str, Any]:
    return {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "description": desc}


def default_workspace_apps() -> list[dict[str, Any]]:
    """Return deterministic MCP App summaries advertised by `server/discover`."""
    return [
        {
            "uri": WORKSPACE_FLOW_APP_URI,
            "title": "Synth Code Workspace Flow",
            "mimeType": "text/html;profile=mcp-app",
            "wake": False,
        }
    ]


def default_workspace_tools() -> list[dict[str, Any]]:
    """Return all 13 local workspace MCP tools in strict lexicographical order with real JSON Schemas."""
    rows: list[tuple[str, str, dict[str, Any]]] = [
        (
            "chq_propose_preview",
            "Build a dry-run redacted CHQ contribution preview and stateless MRTR input_required challenge.",
            _schema(
                {
                    "contribution_id": _opt_str("Optional cnt_<ULID> contribution identifier."),
                    "title": {"type": "string", "default": "Workspace CHQ Contribution Preview"},
                    "summary": {"type": "string", "default": "Dry-run redacted contribution preview for public_chq promotion."},
                    "license_spdx": {"type": "string", "default": "CC-BY-4.0"},
                    "items": {"anyOf": [{"type": "array", "items": {"type": "object"}}, {"type": "null"}], "default": None},
                    "attribution": {"anyOf": [{"type": "array", "items": {"type": "object"}}, {"type": "null"}], "default": None},
                    "request_state": _opt_str("Optional opaque MRTR requestState token."),
                    "profile_id": _opt_str("Optional caller profile identifier."),
                }
            ),
        ),
        (
            "events_list",
            "List advertised local SEP-3415 event types (wake=false default).",
            _schema({}),
        ),
        (
            "events_poll",
            "Poll queued local events for a profile-authorized subscription.",
            _schema(
                {
                    "subscriber_id": {"type": "string", "description": "Active subscription identifier."},
                    "profile_id": _opt_str("Optional caller profile identifier."),
                    "max_events": {"type": "integer", "default": 50, "minimum": 1, "maximum": 256},
                },
                required=["subscriber_id"],
            ),
        ),
        (
            "events_subscribe",
            "Subscribe to local workspace events with anti-wake and visibility checks.",
            _schema(
                {
                    "subscriber_id": {"type": "string", "description": "Unique subscription identifier."},
                    "subscriber_kind": {"type": "string", "default": "view", "enum": ["block", "view", "projection", "agent_trigger"]},
                    "event_types": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None},
                    "allow_wake": {"type": "boolean", "default": False},
                    "target_roles": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None},
                    "profile_id": _opt_str("Optional caller profile identifier."),
                },
                required=["subscriber_id"],
            ),
        ),
        (
            "notebook_blocks_list",
            "List local notebook block projections visible to the caller profile.",
            _schema({"profile_id": _opt_str("Optional caller profile identifier.")}),
        ),
        (
            "proof_receipts_list",
            "List local Lean/Doppio proof receipts bound to SHA-256 digests.",
            _schema({"profile_id": _opt_str("Optional caller profile identifier.")}),
        ),
        (
            "research_object_get",
            "Read one typed synth.research.object.v1 object by SynthEntityRef.",
            _schema(
                {
                    "entity_id": {"type": "string", "description": "Typed ULID research object identifier."},
                    "kind": {"type": "string", "description": "ResearchObjectKind name."},
                    "revision": {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}], "default": None},
                    "content_digest_sha256": _opt_str("Optional pinned 64-hex SHA-256 content digest."),
                    "profile_id": _opt_str("Optional caller profile identifier."),
                },
                required=["entity_id", "kind"],
            ),
        ),
        (
            "research_objects_list",
            "List local synth.research.object.v1 objects visible to the caller profile.",
            _schema(
                {
                    "kind": _opt_str("Optional ResearchObjectKind filter."),
                    "profile_id": _opt_str("Optional caller profile identifier."),
                }
            ),
        ),
        (
            "server_card",
            f"Return the local {SERVER_CARD_WELL_KNOWN_PATH} Server Card.",
            _schema({}),
        ),
        (
            "server_discover",
            "Return 2026-07-28 server/discover metadata with deterministic tool order.",
            _schema({"public_only": {"type": "boolean", "default": False}}),
        ),
        (
            "skills_get",
            "Read an offline Synth skill with SHA-256 integrity manifest.",
            _schema(
                {"name": {"type": "string", "description": "Offline skill slug."}},
                required=["name"],
            ),
        ),
        (
            "skills_list",
            "List available offline Synth skills with SHA-256 digests.",
            _schema({}),
        ),
        (
            "workspace_flow_export",
            "Export a visibility-projected ADR-002 synth.flow.v1 FlowEnvelope for this workspace.",
            _schema(
                {
                    "visibility": {
                        "type": "string",
                        "default": "workspace",
                        "enum": ["private_local", "workspace", "team_shared", "public_chq"],
                    },
                    "flow_id": _opt_str("Optional canonical flw_<ULID> flow identifier."),
                    "profile_id": _opt_str("Optional caller profile identifier."),
                }
            ),
        ),
    ]
    return [
        {
            "name": name,
            "description": desc,
            "inputSchema": schema,
            "annotations": dict(_RO_ANNOTATIONS),
        }
        for name, desc, schema in sorted(rows, key=lambda row: row[0])
    ]
