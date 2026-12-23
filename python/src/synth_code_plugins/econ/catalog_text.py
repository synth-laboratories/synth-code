"""The published results as `synth-econ explore` prints them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

__all__ = ["catalog_text"]


def _entry(result: Mapping[str, object]) -> list[str]:
    lines = [f"{result['title']} · {result['version']}", f"  {result['summary']}", f"  {result['review']}", f"  {result['url']}"]
    fetch = result.get("fetch")
    # A catalog file names pages only; the bundled one also says how to get the package.
    if isinstance(fetch, Mapping):
        lines += [f"  {fetch['clone']}", f"  Folder  {fetch['folder']}", f"  SHA-256 {fetch['manifest_sha256']}"]
    return lines


def catalog_text(results: Sequence[Mapping[str, object]]) -> str:
    if not results:
        return "No published results"
    return "\n\n".join("\n".join(_entry(result)) for result in results)
