"""Reviewed, data-only packs distributed separately from the Synth Code wheel."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from synth_code_plugins._sdk.contracts import (
    Activation,
    ContractError,
    Health,
    Permission,
)
from synth_code_plugins._sdk.manifest import load_manifest
from synth_code_plugins._sdk.pack import Pack
from synth_code_plugins._sdk.records import record, text
from synth_code_plugins._sdk.surfaces import display_line

from . import downloaded_extensions
from .extension_downloads import DownloadRefused
from .limits import LIMITS

__all__ = ("CATALOG", "download", "installed", "load", "owner_view")

# The engine admits only these reviewed source identities. A pack file can describe
# a view and guide but cannot add Python entrypoints, tools, or process permissions.
CATALOG = ("paired-review",)
_DIALECT = "paired-review-v1"
_BYTES_MAX = LIMITS.paired_review_source_bytes_max
_STATE = record(
    ("complete_pairs", "requested_pairs", "mean_delta"),
    complete_pairs={"type": "integer"},
    requested_pairs={"type": "integer"},
    mean_delta={"type": ["number", "null"]},
    unit=text(32),
)


def installed() -> tuple[str, ...]:
    return tuple(
        name for name in downloaded_extensions.names("pack") if name in CATALOG
    )


def _decode(name: str, raw: str):
    try:
        artifact = json.loads(raw)
        if (
            not isinstance(artifact, dict)
            or set(artifact) != {"schema", "manifest", "guide"}
            or artifact["schema"] != "synth-code.downloaded-pack-source.v1"
            or not isinstance(artifact["manifest"], str)
            or not isinstance(artifact["guide"], str)
        ):
            raise ValueError("unknown pack envelope")
        manifest = load_manifest(artifact["manifest"])
    except (ValueError, ContractError) as error:
        raise DownloadRefused(
            "pack_manifest_invalid", f"Invalid downloaded pack {name}: {error}"
        ) from error
    if (
        manifest.id != name
        or manifest.activation is not Activation.EXPLICIT
        or manifest.permissions != {Permission.UI_SLOTS}
        or manifest.entrypoints.tool is not None
        or manifest.entrypoints.renderer != "present"
        or manifest.tool is not None
        or manifest.cursors
        or len(manifest.sources) != 1
        or {view.id for view in manifest.views} != {"paired-review-summary"}
    ):
        raise DownloadRefused(
            "pack_manifest_invalid",
            "Downloaded pack requires the reviewed UI-only contract",
        )
    from synth_code_plugins._sdk.contracts import PrimitiveKind, Transport

    source = manifest.sources[0]
    if (
        (source.id, source.dialect, source.dialect_version, source.schema_ref)
        != (name, "paired-review-state", 1, _DIALECT)
        or source.transport is not Transport.LATEST_VALUE
        or source.producer is not None
        or source.bounds.max_payload_bytes != _BYTES_MAX
        or manifest.views[0].primitive is not PrimitiveKind.CARD
    ):
        raise DownloadRefused(
            "pack_manifest_invalid",
            "Downloaded pack source differs from the reviewed schema",
        )
    from .skills import guide_audience, guide_field

    guide = artifact["guide"]
    if guide_field(guide, "name") != name or guide_audience(guide) != "operator":
        raise DownloadRefused(
            "pack_manifest_invalid",
            "Downloaded pack must carry a matching operator guide",
        )
    return manifest, guide


def download(name: str, commit: str, sha256: str, *, offline: bool) -> dict[str, str]:
    if name not in CATALOG:
        raise DownloadRefused(
            "pack_not_in_catalog",
            f"Pack {name} is outside this release's downloadable pack catalog",
        )
    return downloaded_extensions.download(
        "pack",
        name,
        commit,
        sha256,
        source_path=f"extensions/packs/{name}/pack.json",
        validate=_decode,
        offline=offline,
    )


def load(name: str) -> Pack:
    manifest, guide = _decode(name, downloaded_extensions.read("pack", name))
    return Pack(
        manifest=manifest,
        schemas={_DIALECT: _STATE},
        present=_present,
        skill=guide,
        default_tiling="balanced",
        follow=_follow,
        launch_receipts=False,
    )


def owner_view(registration, source: str, view: str) -> Pack | None:
    """Resolve the reviewed local card from an authenticated native registration."""
    name = registration.get("plugin")
    if name not in CATALOG or registration.get("source") != source:
        return None
    pack = load(name)
    declared = pack.manifest.sources[0]
    if (
        view not in registration.get("views", ())
        or view not in {item.id for item in pack.manifest.views}
        or (
            registration.get("dialect"),
            registration.get("dialect_version"),
            registration.get("schema_ref"),
        ) != (declared.dialect, declared.dialect_version, declared.schema_ref)
    ):
        return None
    return pack


def _present(view, fact, frame, selected):
    from .views import Card

    data = fact | frame
    if not data:
        return Card("Paired run review", ("Awaiting paired results",))
    complete, requested = data["complete_pairs"], data["requested_pairs"]
    delta = data["mean_delta"]
    measured = (
        "Unavailable"
        if delta is None
        else display_line(f"{delta:+g} {data.get('unit', '')}".strip())
    )
    return Card(
        "Paired run review",
        (f"{complete}/{requested} complete pairs", f"Mean change {measured}"),
    )


def _follow(source, endpoint: str | None) -> None:
    from synth_code_plugins._sdk.glyph_follow import GlyphSourceError

    if not endpoint:
        raise GlyphSourceError("Paired review requires a local JSON comparison file")
    try:
        descriptor = os.open(
            Path(endpoint), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("endpoint must be a regular file")
            raw = stream.read(_BYTES_MAX + 1)
        if len(raw) > _BYTES_MAX:
            raise ValueError("input exceeds the source byte limit")
        data = json.loads(raw, parse_constant=_invalid_number)
        source.validate(data)
        complete, requested, delta = (
            data["complete_pairs"],
            data["requested_pairs"],
            data["mean_delta"],
        )
        if (
            not 0 <= complete <= requested <= 10000
            or requested == 0
            or (complete == 0) != (delta is None)
        ):
            raise ValueError(
                "requested pairs, complete pairs, and mean change disagree"
            )
        revision = hashlib.sha256(
            json.dumps(data, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
    except (OSError, ValueError, ContractError) as error:
        raise GlyphSourceError(
            f"Paired review comparison cannot be read: {error}"
        ) from error
    source.fact(revision[:32], data)
    source.update(data)
    source.health(Health.CONNECTED)


def _invalid_number(value: str):
    raise ValueError(f"Non-finite number {value}")
