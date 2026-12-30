"""Read-only rendering and schema export inside a host-confined worker."""

from __future__ import annotations

import importlib
import json
import sys

from synth_code.views import Density, RenderContext, TieredRenderContext
from synth_code.views.primitives import render_content

from .backend_environment import PUBLIC_PACKS
from .contracts import ContractError
from .render_wire import encode_render_result

__all__ = ["encode_render_result", "main", "render_context"]


def render_context(args) -> RenderContext:
    """Rebuild the host's render context, including the width its layout tier keys on."""
    tier = args.get("tier_columns")
    if (tier is None or tier == args["columns"]) and not (args.get("review_criterion") or args.get("review_checks")):
        return RenderContext(
            Density(args["density"]), args["columns"], args["rows"], args["selected"]
        )
    return TieredRenderContext(
        Density(args["density"]), args["columns"], args["rows"], args["selected"], tier,
        review_criterion=args.get("review_criterion"),
        review_checks=args.get("review_checks"),
    )

def main():
    request = json.load(sys.stdin)
    name = request["pack"]
    if name not in PUBLIC_PACKS:
        raise ValueError("unknown pack")
    pack = importlib.import_module("synth_code_plugins." + name).PACK
    if pack.manifest.id != name:
        raise ValueError("pack identity mismatch")
    if request["verb"] == "describe":
        result = {
            "schemas": pack.schemas,
            "wire": pack.source_wire_schemas,
            "tiling": pack.default_tiling,
            "receipts": pack.launch_receipts,
            **({"skill": pack.skill} if name == "econ" else {}),
        }
    elif request["verb"] == "sample":
        from .source_adapter import Sample, SampleReady, export_required, recorded_results

        args = request["arguments"]
        spec = next(item for item in pack.manifest.sources if item.id == args["spec"])
        recorded = recorded_results(name, spec.id, args["endpoint"])
        sample = Sample(args, spec, recorded=recorded)
        try:
            pack.follow(sample, args["endpoint"])
        except SampleReady:
            result = {"events": sample.events, "finished": False}
        except ContractError as error:
            refusal = error.refusal
            if (
                not recorded
                or sample.events
                or refusal.actual not in ("run directory", "legacy status")
                or refusal != export_required(refusal.actual).refusal
            ):
                raise
            result = {"export_required": refusal.actual}
        else:
            result = {"events": sample.events, "finished": True}
    elif request["verb"] == "render":
        args = request["arguments"]
        ctx = render_context(args)
        if pack.responsive:
            output = pack.responsive(args["view"], args["fact"], args["live"], ctx)
        else:
            widget = pack.present(
                args["view"], args["fact"], args["live"], ctx.selected_key
            )
            output = render_content(widget, ctx)
        result = encode_render_result(output, ctx.rows)
    else:
        raise ValueError("unknown adapter verb")
    print(
        json.dumps(
            {"version": 1, "result": result}, allow_nan=False, separators=(",", ":")
        )
    )


if __name__ == "__main__":
    try:
        main()
    except ContractError as error:
        print(json.dumps({"version": 1, "error": {"code": error.refusal.code.value}}))
