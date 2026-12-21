"""Editorial reading notes keyed to the exact FE192 Harbor drafts. See docs/TRAJECTORIES.md."""

from __future__ import annotations

__all__ = ["explain"]

_FIRST = "c76d3c824c4e91dd94da0432f2650b9147151a0b5c7bf9f9d656a6b101fd6cc4"
_SECOND = "0caa690cf87d70024c127a808e3096ae0076b7a87144648088b64eb55b34dba2"


def _text(label: str, value: str) -> dict:
    return {"kind": "text", "label": label, "value": value}


def explain(document: dict, digests: list[str]) -> None:
    """Only disclose notes when the entire relevant draft chain matches."""
    if digests not in ([], [_FIRST], [_FIRST, _SECOND]):
        return
    blocks = document["pages"][0]["blocks"]
    question = _text(
        "Tree conjecture",
        "Players pay for links and for distance to everyone else. When a link costs more than the number of players, must every equilibrium be a tree?",
    )
    if not digests:
        blocks.insert(1, question)
        blocks.insert(2, _text("Exploration", "No draft recorded yet."))
        return
    later = len(digests) == 2
    change = (
        "The draft uses a cut argument to rule out bipartite blocks where every vertex has degree three. At girth 12 both surviving orientations require a vertex of degree at least four. The size bound stays fixed."
        if later
        else "The draft reduces the search to finitely many weighted networks. A counterexample would need at least 33 players and no cycle shorter than eight edges."
    )
    summary = [
        _text(
            "New since draft 2 · unverified" if later else "First saved draft · unverified", change
        ),
        _text(
            "Solution sketch · partial",
            "Keep the weighted block and its 2¹⁹² bound. In a bipartite block, focus on the lightest vertices that receive a purchased edge. If all have degree three, removing the degree-two vertices that buy both links must split the block or leave a bridge. A cubic block has no such vertices to remove."
            if later
            else "Assume an equilibrium contains a cycle. Isolate one cyclic block and replace the branches hanging off it with weighted vertices. Track who buys each edge. If a player can save by changing links, discard that candidate. The proposed block bound is 2¹⁹² vertices.",
        ),
        _text(
            "Remaining crux",
            "Could every player weakly prefer to keep their links at the same price above the player count? Rule out every surviving weighted block or exhibit one that passes all deviations.",
        ),
        question,
    ]
    # Preserve the attributed extract for comparison with our editorial reading.
    extracts = blocks[1:-1]
    blocks[1:-1] = summary
    document["pages"].insert(
        1,
        {
            "id": "diagram",
            "name": "Diagram",
            "blocks": [
                _theta(),
                {
                    "kind": "table",
                    "label": "Three routes · four edges each",
                    "rows": [["U ─ A ─ B ─ C ─ V"], ["U ─ D ─ E ─ F ─ V"], ["U ─ G ─ H ─ I ─ V"]],
                },
                _text(
                    "Why this matters",
                    "Any two routes form an eight-edge cycle. The draft checks who could buy the edges on all three cycles at once. It claims this configuration is impossible when the shortest cycle has length eight.",
                ),
                _text(
                    "Source · Equal-arm theta exclusions",
                    "Unverified exclusion from draft 2. The edges show connectivity only. This graph is not a proposed equilibrium.",
                ),
            ],
        },
    )
    document["pages"].append(
        {
            "id": "extract",
            "name": "Excerpt",
            "blocks": [*extracts, _text("Draft SHA-256", digests[-1])],
        }
    )


def _theta() -> dict:
    nodes = [{"name": "U", "x": 0, "y": 50}, {"name": "V", "x": 100, "y": 50}]
    edges = []
    for names, y in zip(("ABC", "DEF", "GHI"), (0, 50, 100), strict=True):
        previous = 0
        for x, name in enumerate(names, 1):
            edges.append([previous, len(nodes)])
            previous = len(nodes)
            nodes.append({"name": name, "x": 25 * x, "y": y})
        edges.append([previous, 1])
    return {
        "kind": "graph",
        "directed": False,
        "nodes": nodes,
        "edges": edges,
        "label": "Excluded pattern · draft claim",
    }
