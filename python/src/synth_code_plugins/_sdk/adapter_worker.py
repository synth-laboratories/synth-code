"""Read-only rendering and schema export inside a host-confined worker."""

from __future__ import annotations

import importlib
import json
import sys
from itertools import islice

from synth_code.views import Density, RenderContext
from synth_code.views.primitives import render_content

from .backend_environment import PUBLIC_PACKS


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
        }
    elif request["verb"] == "sample":
        from .source_adapter import Sample, SampleReady

        args = request["arguments"]
        spec = next(item for item in pack.manifest.sources if item.id == args["spec"])
        sample = Sample(args, spec)
        finished = True
        try:
            pack.follow(sample, args["endpoint"])
        except SampleReady:
            finished = False
        result = {"events": sample.events, "finished": finished}
    elif request["verb"] == "render":
        args = request["arguments"]
        ctx = RenderContext(
            Density(args["density"]), args["columns"], args["rows"], args["selected"]
        )
        if pack.responsive:
            lines = pack.responsive(args["view"], args["fact"], args["live"], ctx)
        else:
            widget = pack.present(
                args["view"], args["fact"], args["live"], ctx.selected_key
            )
            lines = render_content(widget, ctx)
        result = {
            "lines": [
                [line.text, line.style.value, line.key]
                for line in islice(lines, ctx.rows)
            ]
        }
    else:
        raise ValueError("unknown adapter verb")
    print(json.dumps({"version": 1, "result": result}, allow_nan=False))


if __name__ == "__main__":
    from .contracts import ContractError

    try:
        main()
    except ContractError as error:
        print(json.dumps({"version": 1, "error": {"code": error.refusal.code.value}}))
