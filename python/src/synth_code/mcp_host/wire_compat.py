"""SEP-2127 / `2026-07-28` wire compatibility helpers for Server Card and `server/discover`.

Supports canonical Synth Code schemas AND well-typed sibling product wire shapes
(Paradigm, Hillclimb, Go `synth-backend-mcp`, and `synth-ai-mcp`) while keeping
strict fail-closed rejection of unknown arbitrary fields, deprecated primitives,
missing protocol versions/endpoints, and unsupported auth methods.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from .refusal import Code, McpRefusal, Stage

__all__ = (
    "ALLOWED_AUTH_METHODS",
    "DISCOVER_KNOWN_KEYS",
    "SERVER_CARD_KNOWN_KEYS",
    "check_deprecations",
    "check_known_keys",
    "extract_cache_scope",
    "extract_discover_version",
    "extract_extensions",
    "extract_knowledge_bundle_digest",
    "extract_server_card_auth",
    "extract_server_card_endpoint",
    "extract_server_card_info",
    "extract_server_card_ontology",
    "extract_server_card_openresearch",
    "extract_server_card_version",
)

ALLOWED_AUTH_METHODS: Final = frozenset(
    {"none", "bearer", "oauth2_cimd", "oauth2_dcr", "id_jag", "m2m_client_credentials"}
)
_ALLOWED_GRANT_TYPES: Final = frozenset(
    {
        "authorization_code",
        "refresh_token",
        "client_credentials",
        "urn:ietf:params:oauth:grant-type:device_code",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
    }
)
_EXTENSION_KEY_PREFIXES: Final = ("io.modelcontextprotocol/", "x-synth-")
_DEPRECATED_KEYS: Final = frozenset(
    {"sampling", "roots", "legacy_sse", "http_sse_legacy", "mcp_logging", "tasks/result"}
)
_SHA256_RE: Final = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")

SERVER_CARD_KNOWN_KEYS: Final = frozenset(
    {
        # Canonical Synth Code / SEP-2127 keys
        "schema_version",
        "protocolVersion",
        "serverInfo",
        "endpoints",
        "capabilities",
        "auth",
        "cacheControl",
        "toolsDigest",
        "extensions",
        # Well-typed SEP-2127 / 2026-07-28 sibling & extension metadata
        "schema",
        "schemaVersion",
        "contractVersion",
        "wellKnownPath",
        "name",
        "version",
        "defaultProtocolVersion",
        "supportedProtocolVersions",
        "supportedVersions",
        "endpoint",
        "transport",
        "transports",
        "stateless",
        "authentication",
        "cache",
        "catalogDigest",
        "interface_digest_sha256",
        "ontology",
        "openresearch",
        "surfaces",
        "publicSurface",
        "publicFrontDoor",
        "scopedToolsets",
        "catalogSummary",
        "integrity",
        "knowledgeBundleDigestSha256",
        "deprecations",
        "deprecatedPrimitivesExcluded",
    }
)

DISCOVER_KNOWN_KEYS: Final = frozenset(
    {
        # Canonical Synth Code keys
        "protocolVersion",
        "serverInfo",
        "instructions",
        "capabilities",
        "tools",
        "cacheControl",
        "toolsDigest",
        "extensions",
        # Well-typed 2026-07-28 sibling & extension metadata
        "_meta",
        "resultType",
        "supportedProtocolVersions",
        "supportedVersions",
        "stateless",
        "endpoint",
        "serverCardUrl",
        "serverCard",
        "mode",
        "ontology",
        "openresearch",
        "cache",
        "cacheScope",
        "interface_digest_sha256",
        "knowledgeBundleDigestSha256",
        "toolCatalogDigestSha256",
        "catalogDigest",
        "deterministicToolOrdering",
        "backgroundTools",
        "resources",
        "resourceTemplates",
        "skills",
        "apps",
        "events",
        "eventTopics",
        "session",
        "activeFeatures",
        "credentialClass",
        "readOnly",
        "scopedToolsets",
        "publicFrontDoor",
        "deprecations",
    }
)


def _is_namespaced_extension_key(key: str, value: Any) -> bool:
    if not any(key.startswith(prefix) for prefix in _EXTENSION_KEY_PREFIXES):
        return False
    if isinstance(value, (Mapping, str, bool)):
        return True
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def check_known_keys(raw: Mapping[str, Any], known: frozenset[str], *, label: str) -> None:
    """Reject unknown arbitrary keys fail-closed while permitting well-typed namespaced extensions."""
    unknown: list[str] = []
    for key in sorted(raw):
        if key in known:
            continue
        if isinstance(key, str) and _is_namespaced_extension_key(key, raw[key]):
            continue
        unknown.append(str(key))
    if unknown:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} has unknown fields: {', '.join(unknown)}")


def check_deprecations(raw: Mapping[str, Any], *, label: str) -> None:
    """Fail closed if a server advertises deprecated 2026-07-28 primitives as enabled."""
    deprecations = raw.get("deprecations")
    if deprecations is not None:
        if not isinstance(deprecations, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} deprecations must be an object")
        for key, val in deprecations.items():
            if key in _DEPRECATED_KEYS and val is True:
                raise McpRefusal(
                    Code.TRANSPORT_FAILED,
                    Stage.CATALOG,
                    f"{label} advertises deprecated primitive {key!r} as enabled",
                )
    transport = raw.get("transport")
    if isinstance(transport, Mapping) and transport.get("legacyHttpSse") is True:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} advertises deprecated legacyHttpSse")
    caps = raw.get("capabilities")
    if isinstance(caps, Mapping):
        if caps.get("legacy_sse") is True:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} advertises deprecated legacy_sse")
        if caps.get("deprecatedSampling") is True or caps.get("deprecatedRoots") is True:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} advertises deprecated sampling/roots")


def extract_server_card_version(raw: Mapping[str, Any], supported: frozenset[str]) -> str:
    version = raw.get("protocolVersion") or raw.get("defaultProtocolVersion")
    if not isinstance(version, str) or not version.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing or invalid string field 'protocolVersion'")
    clean = version.strip()
    if clean not in supported:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"unsupported MCP protocolVersion {clean!r}")
    return clean


def extract_discover_version(raw: Mapping[str, Any], supported: frozenset[str], preferred: str) -> str:
    explicit = raw.get("protocolVersion")
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing or invalid string field 'protocolVersion'")
        clean = explicit.strip()
        if clean not in supported:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"unsupported negotiated protocolVersion {clean!r}")
        return clean
    for key in ("supportedVersions", "supportedProtocolVersions"):
        versions = raw.get(key)
        if isinstance(versions, list):
            valid = [v.strip() for v in versions if isinstance(v, str) and v.strip() in supported]
            if preferred in valid:
                return preferred
            if valid:
                return valid[0]
    raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing or invalid string field 'protocolVersion'")


def extract_server_card_info(raw: Mapping[str, Any]) -> tuple[str, str]:
    info = raw.get("serverInfo")
    if info is not None:
        if not isinstance(info, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "serverInfo must be an object")
        name = info.get("name")
        version = info.get("version")
    else:
        name = raw.get("name")
        version = raw.get("version")
    if not isinstance(name, str) or not name.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing or invalid string field 'name'")
    if not isinstance(version, str) or not version.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing or invalid string field 'version'")
    return name.strip(), version.strip()


def extract_server_card_endpoint(raw: Mapping[str, Any]) -> str:
    endpoints = raw.get("endpoints")
    if endpoints is not None:
        if not isinstance(endpoints, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "endpoints must be an object")
        mcp_url = endpoints.get("mcp")
        if isinstance(mcp_url, str) and mcp_url.strip():
            return mcp_url.strip()
    top_endpoint = raw.get("endpoint")
    if isinstance(top_endpoint, str) and top_endpoint.strip():
        return top_endpoint.strip()
    transport = raw.get("transport")
    if isinstance(transport, Mapping):
        t_url = transport.get("endpointUrl")
        if isinstance(t_url, str) and t_url.strip():
            return t_url.strip()
    raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card missing required MCP endpoint URL")


def extract_server_card_auth(raw: Mapping[str, Any]) -> tuple[tuple[str, ...], bool]:
    auth = raw.get("auth")
    if auth is None:
        auth = raw.get("authentication")
    if auth is None:
        return ("none",), False
    if not isinstance(auth, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "auth must be an object")

    if "methods" in auth:
        raw_methods = auth["methods"]
        if not isinstance(raw_methods, list) or not raw_methods or not all(isinstance(m, str) and m.strip() for m in raw_methods):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "auth.methods must be a non-empty list of strings")
        bad = [m for m in raw_methods if m not in ALLOWED_AUTH_METHODS]
        if bad:
            raise McpRefusal(Code.AUTH_FAILED, Stage.CATALOG, f"unsupported auth methods in server card: {', '.join(bad)}")
        methods = tuple(raw_methods)
        primary_reg = str(auth.get("primaryClientRegistration") or auth.get("primaryRegistration") or "").lower()
        cimd_supported = bool(
            auth.get("cimdSupported") is True
            or auth.get("cimdPreferred") is True
            or auth.get("client_id_metadata_document_supported") is True
            or primary_reg == "cimd"
            or "oauth2_cimd" in methods
        )
        return methods, cimd_supported

    methods_list: list[str] = []
    supports_cimd = False
    if "grant_types_supported" in auth:
        grants = auth["grant_types_supported"]
        if not isinstance(grants, list) or not grants or not all(isinstance(g, str) and g.strip() for g in grants):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "auth.grant_types_supported must be a non-empty list of strings")
        bad_grants = [g for g in grants if g not in _ALLOWED_GRANT_TYPES]
        if bad_grants:
            raise McpRefusal(Code.AUTH_FAILED, Stage.CATALOG, f"unsupported auth grant types: {', '.join(bad_grants)}")
        if auth.get("client_id_metadata_document_supported") is True:
            methods_list.append("oauth2_cimd")
            supports_cimd = True
        if auth.get("dcr_legacy_fallback") is True or not supports_cimd:
            methods_list.append("oauth2_dcr")
        if "client_credentials" in grants:
            methods_list.append("m2m_client_credentials")
        if "urn:ietf:params:oauth:grant-type:jwt-bearer" in grants:
            methods_list.append("id_jag")
    else:
        primary_reg = str(auth.get("primaryClientRegistration") or auth.get("primaryRegistration") or "").lower()
        if primary_reg == "cimd" or auth.get("cimdPreferred") is True or auth.get("cimdSupported") is True:
            methods_list.append("oauth2_cimd")
            supports_cimd = True
        if auth.get("legacyDcrFallbackOnly") is True or auth.get("legacyDcrFallback") is True:
            methods_list.append("oauth2_dcr")
        ent = auth.get("enterpriseExtensions")
        if isinstance(ent, list):
            for item in ent:
                if item == "id-jag":
                    methods_list.append("id_jag")
                elif item == "m2m-client-credentials":
                    methods_list.append("m2m_client_credentials")
        if (
            auth.get("anonymousDiscoveryAllowed") is True
            or auth.get("anonymousPublicFrontDoor") is True
            or auth.get("publicDiscoveryAnonymous") is True
            or "none" in (auth.get("schemes") or [])
        ):
            methods_list.append("none")
    if not methods_list:
        methods_list.append("none")
    deduped = tuple(dict.fromkeys(methods_list))
    return deduped, supports_cimd


def extract_extensions(raw: Mapping[str, Any], caps: Mapping[str, Any]) -> tuple[str, ...]:
    names: set[str] = set()
    for container in (raw.get("extensions"), caps.get("extensions")):
        if container is None:
            continue
        if isinstance(container, list):
            if not all(isinstance(e, str) and e.strip() for e in container):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "extensions must be a list of strings or mapping")
            names.update(e.strip() for e in container)
        elif isinstance(container, Mapping):
            for key in container:
                if not isinstance(key, str) or not key.strip():
                    raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "extension keys must be non-empty strings")
                names.add(key.strip())
        else:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "extensions must be a list of strings or mapping")
    for key in raw:
        if isinstance(key, str) and any(key.startswith(prefix) for prefix in _EXTENSION_KEY_PREFIXES):
            names.add(key)
    return tuple(sorted(names))


def extract_cache_scope(
    raw: Mapping[str, Any],
    *,
    header: str | None,
    default_scope: str,
    parse_fn: Any,
    stage: Stage,
) -> str:
    if header is not None:
        return str(parse_fn(header, stage=stage))
    cc = raw.get("cacheControl")
    if isinstance(cc, str) and cc.strip():
        return str(parse_fn(cc, stage=stage))
    if isinstance(cc, Mapping):
        pub = cc.get("publicDiscovery")
        if isinstance(pub, str) and pub.strip():
            return str(parse_fn(pub, stage=stage))
        priv = cc.get("privateTenant")
        if isinstance(priv, str) and priv.strip():
            return str(parse_fn(priv, stage=stage))
    cs = raw.get("cacheScope")
    if isinstance(cs, str) and cs.strip():
        return str(parse_fn(cs, stage=stage))
    cache = raw.get("cache")
    if isinstance(cache, Mapping):
        for candidate in ("cacheControl", "discoveryCacheControl", "scope", "discoveryScope"):
            val = cache.get(candidate)
            if isinstance(val, str) and val.strip():
                return str(parse_fn(val, stage=stage))
    return str(parse_fn(default_scope, stage=stage))


def extract_tools_digest(raw: Mapping[str, Any]) -> str | None:
    for key in ("toolsDigest", "catalogDigest", "interface_digest_sha256"):
        val = raw.get(key)
        if val is not None:
            if not isinstance(val, str) or not _SHA256_RE.fullmatch(val):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card {key} must be a valid sha256 digest")
            return val
    return None


def extract_knowledge_bundle_digest(raw: Mapping[str, Any]) -> str | None:
    """Validate optional `knowledgeBundleDigestSha256` against canonical sha256 format."""
    val = raw.get("knowledgeBundleDigestSha256")
    if val is None:
        return None
    if not isinstance(val, str) or not _SHA256_RE.fullmatch(val):
        raise McpRefusal(
            Code.TRANSPORT_FAILED,
            Stage.CATALOG,
            "knowledgeBundleDigestSha256 must be a valid sha256 digest",
        )
    return val


def extract_server_card_ontology(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate optional SEP-2127 `ontology` metadata block (`synth.research.object.v1`)."""
    ont = raw.get("ontology")
    if ont is None:
        return None
    if not isinstance(ont, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card ontology must be an object")
    for schema_key in ("schema", "schema_version"):
        if schema_key in ont:
            val = ont[schema_key]
            if not isinstance(val, str) or not val.strip():
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card ontology.{schema_key} must be a non-empty string")
    for digest_key in ("root_digest_sha256", "manifest_root_sha256", "contract_digest_sha256"):
        if digest_key in ont and ont[digest_key] is not None:
            val = ont[digest_key]
            if not isinstance(val, str) or not _SHA256_RE.fullmatch(val):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card ontology.{digest_key} must be a valid sha256 digest")
    return dict(ont)


def extract_server_card_openresearch(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate optional Tier 4 `openresearch` metadata block (`synth.flow.v1`)."""
    block = raw.get("openresearch")
    if block is None:
        return None
    if not isinstance(block, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card openresearch must be an object")
    for schema_key in ("schema", "schema_version", "flow_schema", "events_schema"):
        if schema_key in block and block[schema_key] is not None:
            val = block[schema_key]
            if not isinstance(val, str) or not val.strip():
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card openresearch.{schema_key} must be a non-empty string")
    for digest_key in ("manifest_root_sha256", "root_digest_sha256", "flow_schema_root_sha256"):
        if digest_key in block and block[digest_key] is not None:
            val = block[digest_key]
            if not isinstance(val, str) or not _SHA256_RE.fullmatch(val):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card openresearch.{digest_key} must be a valid sha256 digest")
    if "stream_snapshot_equivalence" in block and type(block["stream_snapshot_equivalence"]) is not bool:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card openresearch.stream_snapshot_equivalence must be boolean")
    if block.get("wake_default") is True or block.get("wake") is True:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card openresearch must never advertise wake=true default")
    return dict(block)
