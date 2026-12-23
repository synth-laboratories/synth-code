"""Private, source-grounded lessons. The guide never awards a grade."""

from __future__ import annotations

import json
import re
from collections import Counter
from fractions import Fraction

from .backend.synth_econ_project import LESSON_ROLES, STAGES, EconError
from .backend.synth_econ_witness import QueueWitness

GUIDE = "local-guide"
PROMPTS = (
    "Which agents choose, and what do they observe?",
    "What varies, what stays fixed, and what would refute the claim?",
    "Which assumption makes the key comparison valid?",
    "How does the mechanism connect the change to the conclusion?",
    "Where could the formal model differ from the economic claim?",
)


def current(project, state, reader):
    return next(
        (
            lesson
            for lesson in reversed(state["lessons"])
            if lesson["reader"] == reader
            and lesson["basis"] == project._files(state, LESSON_ROLES)
            and lesson["revisions"] == project._revisions(state, LESSON_ROLES)
        ),
        None,
    )


def excerpt(project, state, key):
    if key not in state["artifacts"]:
        return ""
    return project.content(state["artifacts"][key]["sha256"]).decode("utf8", "replace")[:80000]


def paragraphs(text):
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip() and not p.startswith("#")]


def stage(project, state, index):
    page = paragraphs(excerpt(project, state, "explanation"))
    paper = paragraphs(excerpt(project, state, "manuscript"))
    source = excerpt(project, state, "source")
    parts = (page[:1], [state["question"], source], page[1:2], page[2:3], paper[3:5])
    passage = "\n\n".join(parts[index]).strip() or "\n".join((paper or page)[-1:])
    return f"{index + 1} · {STAGES[index]}\n{passage[:1800]}\n\n{PROMPTS[index]}"


def discuss(project, state, query):
    stop = {"what", "how", "why", "does", "the", "and", "are", "can", "for", "with", "that", "this"}

    def words(s):
        return Counter(word for word in re.findall(r"[\w-]{3,}", s.casefold()) if word not in stop)

    terms = words(query)
    candidates = []
    for role in ("explanation", "source", "manuscript", "argument"):
        for p in paragraphs(excerpt(project, state, role)):
            score = sum((terms & words(p)).values())
            if score:
                candidates.append((score, role, p))
    if not candidates:
        return "No matching passage. Which premise or definition is missing from the draft?"
    _, role, best = max(candidates, key=lambda entry: entry[0])
    return f"{role.title()} · passage\n{best[:1600]}\n\nWhich step would fail without this premise?"


def challenge(project, state):
    attempt = 1 + sum(
        t["action"] == "challenge" for lesson in state["lessons"] for t in lesson["turns"]
    )
    if "figure" in state["artifacts"]:
        from .figures import calculate

        spec = json.loads(project.content(state["artifacts"]["figure"]["sha256"]))
        calculate(spec)
        changes = {
            "auction": f"bidder 1 raises their bid by {attempt}",
            "equilibrium": f"the demand intercept increases by {attempt}",
            "comparative": f"a per-unit tax of {attempt} replaces zero tax",
            "distribution": f"the lowest outcome receives {attempt} additional units of weight",
            "matching": f"the first two choices of left agent {(attempt - 1) % len(spec.get('left', [0])) + 1} are reversed",
        }
        inputs = {key: value for key, value in spec.items() if key not in ("kind", "schema")}
        return (
            f"Case {attempt} · {spec['kind']}\n{json.dumps(inputs)}\n"
            f"If {changes[spec['kind']]}, what changes in the outcome and why? Show the calculation."
        )
    if "witness" in state["artifacts"]:
        w = QueueWitness.parse(json.loads(project.content(state["artifacts"]["witness"]["sha256"])))
        edge = w.edges[(attempt - 1) % len(w.edges)]
        factor = Fraction(attempt + 2, attempt + 1)
        return (
            f"Suppose capacity on {edge.key} rises from {edge.capacity} to {edge.capacity * factor}. "
            f"At a fixed positive backlog, how does waiting time change? "
            "Can you infer the new equilibrium completion time from that local change? Explain."
        )
    premises = paragraphs(excerpt(project, state, "source")) or paragraphs(
        excerpt(project, state, "explanation")
    )
    if not premises:
        raise EconError("A counterfactual needs a stated premise")
    variation = (
        "reverse the key inequality",
        "remove the information available to one agent",
        "replace strict preferences with ties",
        "drop the binding constraint",
    )
    return (
        f"{premises[(attempt - 1) % len(premises)][:500]}\n"
        f"Suppose we {variation[(attempt - 1) % len(variation)]}. Construct a case with "
        f"{attempt + 1} agents. Which step survives and where does the conclusion change?"
    )


def next_move(lesson):
    if not lesson or lesson["phase"] == "confirmed":
        return "New lesson", "new"
    phase = lesson["phase"]
    if phase == "discussion":
        n = sum(t["action"].startswith("stage-") for t in lesson["turns"])
        return (STAGES[n], f"stage-{n + 1}") if n < len(STAGES) else ("Blind recall", "recall")
    return {
        "teach-back answer": ("Teach back", "teach-back"),
        "teach-back grading": ("Independent review", "grade"),
        "counterfactual required": ("New scenario", "challenge"),
        "counterfactual answer": ("Answer", "answer"),
        "counterfactual grading": ("Independent review", "grade"),
        "confirmation": ("Confirm understanding", "confirm"),
    }[phase]
