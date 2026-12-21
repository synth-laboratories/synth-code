"""A stdio reader sees only the owner's explicit frozen page selection."""

from mcp.server.fastmcp import FastMCP

from .release import static_snapshot


def reader(portal, rev, pages):
    snapshot = static_snapshot(portal, rev, pages)
    server = FastMCP("Synth Portal")

    @server.tool()
    def portal_inspect() -> dict:
        """Describe the pages available at this revision."""
        return {
            "revision": snapshot["revision"],
            "pages": [row["name"] for row in snapshot["pages"]],
        }

    @server.tool()
    def portal_page(index: int) -> dict:
        """Read a single selected page by zero-based index."""
        if not 0 <= index < len(snapshot["pages"]):
            raise ValueError("missing_page")
        return snapshot["pages"][index]

    return server
