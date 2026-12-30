"""Two authored views with equivalent plain text. Data never supplies markup or actions."""
from __future__ import annotations

import math
import time
import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from statistics import stdev

from ..block_window import span
from ..cells import cell_width
from ..number_text import estimate, number_column
from ..transcript_markdown import one_line_formulas
from .excerpt import Act, Excerpt, Line, Part, hits_in, keys_line
from .excerpt import lines as excerpt_lines


def safe(text):
    return "".join(c if c.isprintable() else " " for c in str(text))


def _words(code):
    return safe(code).replace("_", " ").capitalize()


def fitted(text, width):
    result = ""
    used = 0
    for c in safe(text):
        cells = 0 if unicodedata.combining(c) else (2 if unicodedata.east_asian_width(c) in "FW" else 1)
        if used + cells > width:
            return result[:-1] + "…", True
        result += c
        used += cells
    return result, False


def cost(budget):
    if not budget:
        return "–  Not reported"
    if budget["basis"] == "subscription":
        return f"Subscription · unpriced · {budget['remaining_steps']} steps left"
    def usd(k):
        return "$" + format(Decimal(budget[k + "_micros"]) / 1_000_000, "f")
    return f"{usd('charged')} used · {usd('held')} held · {usd('cap')} cap"


# A sealed split is the one no candidate was tuned on. The notebook calls it held out.
_SPLITS = {"sealed": "Held out"}
_UNMATCHED = {
    "evaluator_sha256": "Different evaluators", "input_sha256": "Different inputs", "split": "Different splits",
    "same_candidate": "The same policy twice", "cohort": "Different cases",
    "unmeasured_protected_case": "A protected case was not measured", "incomplete": "A case has no score",
}


def _mean(result):
    """`Mean +0.04 ± 0.08 · 4 pairs`: the mean paired change and one standard error, as in the notebook."""
    deltas = [row["delta"] for row in result["rows"]]
    error = stdev(deltas) / math.sqrt(len(deltas)) if len(deltas) > 1 else None
    pairs = "1 pair" if len(deltas) == 1 else f"{len(deltas)} pairs"
    return f"Mean {estimate(result['delta'], error)} · {pairs}"


def _shown(values, signed=False):
    """A right-aligned column. Four significant digits, then the same decimals in every row."""
    texts = number_column([float(f"{value:.4g}") for value in values], signed=signed)
    width = max(map(len, texts))
    return [text.rjust(width) for text in texts]


def _pairs(rows, selected, prefs):
    """The aligned rows of a comparison: heading, then mark, case, change, scores and `Protected`."""
    names = [safe(row["case"]) if row["case"] == str(row["seed"]) else f"{safe(row['case'])} #{row['seed']}"
             for row in rows]
    label = max(cell_width(name) for name in [*names, "Case"])
    change = _shown([row["delta"] for row in rows], signed=True)
    before, after = _shown([row["before"] for row in rows]), _shown([row["after"] for row in rows])
    wide = max(len("Change"), len(change[0]))
    scores, chart = prefs["density"] != "compact", prefs["format"] == "chart"
    magnitude = max(abs(row["delta"]) for row in rows)
    heading = f"   {'Case':<{label}}  {'Change':>{wide}}" + " " * (15 if chart else 0)
    lines = [(heading + (f"  {'Base':>{len(before[0])}}   {'New':>{len(after[0])}}" if scores else ""), None)]
    for index, row in enumerate(rows):
        chosen, lost = row["id"] == selected, row["protected"] and row["regression"]
        line = f"{'›' if chosen else ' '}{'!' if lost else ' '} {names[index]}{' ' * (label - cell_width(names[index]))}"
        line += f"  {change[index]:>{wide}}"
        if chart:
            # A diverging, zero-centred strip with numeric labels on both sides of zero.
            bar = "▰" * (round(6 * abs(row["delta"]) / magnitude) if magnitude else 0)
            left, right = (bar, "") if row["delta"] < 0 else ("", bar)
            line += f"  {left:>6}│{right:<6}"
        if scores or chosen:
            line += f"  {before[index]} → {after[index]}"
        lines.append((line + ("  Protected" if row["protected"] else ""), row["id"]))
    return [(line.rstrip(), identity) for line, identity in lines]


def _verdict(result):
    """`Reject · 1 protected regression`: what the comparison decided, and what stands against the candidate."""
    lost = len(result["violations"])
    against = f" · {lost} protected {'regression' if lost == 1 else 'regressions'}" if lost else ""
    return _words(result["decision"]) + against


def _comparison(result, selected, prefs, *, lifted):
    sides = f"{result['baseline']} → {result['candidate']} · {_SPLITS.get(result['split'], _words(result['split']))}"
    ids = []
    if result["state"] != "matched":
        lines = ["Unmatched · no ranking",
                 " · ".join(_UNMATCHED.get(reason, _words(reason)) for reason in result["reason"]), sides]
        unscored = result["unscored"]
        for tag, cohort in (("Missing", result["missing"]), ("Extra", result["extra"]),
                            (f"No score · {result['baseline']}", unscored["baseline"]),
                            (f"No score · {result['candidate']}", unscored["candidate"])):
            lines.extend(f"{tag} · {case} · seed {seed}" for case, seed in cohort)
        return lines, ids
    rows = list(result["rows"])
    if prefs["order"] == "regressions_first":
        rows.sort(key=lambda r: (not (r["protected"] and r["regression"]), r["delta"]))
    lines = [_verdict(result), _mean(result), sides]
    if selected and lifted:
        rows.sort(key=lambda r: r["id"] != selected)
    for line, identity in _pairs(rows, selected, prefs):
        if identity is not None:
            ids.append((len(lines), identity))
        lines.append(line)
    if prefs["length"] == "full":
        lines.extend([f"Input {result['input']}", f"Evaluator {result['evaluator']}",
                      f"Evidence {result['proof']} · {result['producer']}"])
    return lines, ids


def _spans(text, bold, marks):
    """The text of one row for Glyph, with the searched words in bold."""
    from synth_glyph.studio.ir import TextSpan

    spans, at = [], 0
    for start, end in marks:
        spans += [TextSpan(text[at:start], bold=bold), TextSpan(text[start:end], bold=True)]
        at = end
    return tuple(span for span in (*spans, TextSpan(text[at:], bold=bold)) if span.text) or (TextSpan(""),)


def _glyph(title, lines, label, width, height, identity, marks=()):
    from synth_glyph.studio.ir import THEMES, CardNode, LinesNode, Scene
    from synth_glyph.studio.render import paint_buffer

    marked = marks or [()] * len(lines)
    rows = tuple(_spans(text, not marks and (i == 0 or text.startswith("›")), found)
                 for i, (text, found) in enumerate(zip(lines, marked, strict=True)))
    card = CardNode(title=title, subtitle="", child=LinesNode(rows=rows), cursor_scope=identity)
    scene = Scene("Synth Code", (), "", "", card, label, "")
    buffer, _, _ = paint_buffer(scene, width, height, THEMES["mono"])
    return [line.rstrip() for line in buffer.to_plain_lines()]


def record_label(record):
    text = record.get("title") or record.get("task_id") or record.get("suite") or "Record"
    detail = record.get("outcome") or record.get("verdict") or record.get("category")
    return safe(text) + (" · " + safe(detail) if detail else "")


def record_lines(card, details=True):
    peer = card.get("peer")
    record = card["record"]
    lines = ["A · " + record_label(record)] if peer else [record_label(record)]
    if peer:
        other = peer["record"]
        lines.append("B · " + record_label(other))
        for field in ("baseline_score", "reward", "delta_score", "mode", "ts", "verdict"):
            if any(row.get(field) is not None for row in (record, other)):
                lines.append(f"{_words(field)} · A {record.get(field, '–')} · B {other.get(field, '–')}")
        if details:
            lines.extend(f"{label} · {row['ref']['item']} · {row['ref']['revision'][:12]}"
                         for label, row in [("A", card), ("B", peer)])
    if card.get("findings"):
        lines.append("Saved · " + ", ".join(f"{item['id'][:12]} v{item['revision']}" for item in card["findings"]))
    if not peer:
        lines.extend(f"{safe(k)}  {safe(v)}" for k, v in record.items() if v not in (None, ""))
    else:
        for label, row in [("A", record), ("B", peer["record"])]:
            if text := row.get("text"):
                lines.append(f"{label} · {safe(text)}")
    return lines


def _excerpt(card, prefs, width, height):
    """The excerpt with its parts and the place of each searched word, so that no display searches the text again."""
    found = Excerpt.of(card["excerpt"])
    keys = keys_line(map(Act, card["keys"]))
    chart = prefs["format"] == "chart" and width >= 60 and height >= 14
    room, rows = (width - 10, height - 7) if chart else (width - 1, height - 1 - 2 * bool(keys))
    title, *body = excerpt_lines(found, room)
    if card.get("pinned"):
        title = Line(Part.TITLE, title.text + " · Pinned")
    kept = body[:rows]
    if len(body) > len(kept) and kept:
        kept[-1] = Line(kept[-1].part, fitted(kept[-1].text, room - 2)[0].rstrip() + " …")
    trimmed = [(line.part, *fitted(line.text, room)) for line in kept]
    marks = [hits_in(text, found.query) if part in (Part.HIT, Part.NAME, Part.TEXT) else () for part, text, _ in trimmed]
    top = fitted(title.text, width - 6 if chart else room)[0]
    engine, labels, first, inset = "text", [top, *(text for _, text, _ in trimmed)], 1, 0
    if chart:
        try:
            drawn = _glyph(top, [text for _, text, _ in trimmed], "", width, height, card["logical"], marks)
            at = next(i for i, shown in enumerate(drawn) if i and trimmed[0][1] in shown)
            if len(drawn) == height and all(text in shown for (_, text, _), shown in zip(trimmed, drawn[at:], strict=False)):
                engine, labels, first, inset = "glyph", drawn, at, drawn[at].index(trimmed[0][1])
        except (ImportError, KeyError, ValueError, TypeError, AttributeError, StopIteration):
            pass
    if keys:
        labels = [*(labels[:height - 1] if engine == "glyph" else [*labels, ""]), fitted(keys, width - 1)[0]]
    return {"engine": engine, "width": width, "height": height, "labels": labels, "cases": [],
            "parts": {str(first + i): part.value for i, (part, _, _) in enumerate(trimmed)},
            "marks": [[first + i, inset + start, inset + end] for i, spans in enumerate(marks) for start, end in spans],
            "keys": bool(keys), "omitted": len(body) - len(kept), "truncated": sum(cut for _, _, cut in trimmed)}


def _script(card, width, height):
    """The lines that every display of this block draws."""
    lines = [text for _, text in card.get("script", [["title", "Unavailable"]])]
    trimmed = [fitted(text, width - 1) for text in lines[:height - 1]]
    return {"engine": "text", "width": width, "height": height, "labels": [text for text, _ in trimmed], "cases": [],
            "omitted": len(lines) - len(trimmed), "truncated": sum(cut for _, cut in trimmed)}


def render(card, prefs, width, height, first=None):
    """FIRST is the first line of a display that pages. Without it, what does not fit is only counted."""
    if "excerpt" in card:
        return _excerpt(card, prefs, width, height)
    if card["panel"] == "script":
        return _script(card, width, height)
    if card["panel"] == "excerpt":
        # The search belongs to an earlier state of the session, or there was none since.
        return {"engine": "text", "width": width, "height": height, "labels": ["Local Index", "", "No result"], "cases": [],
                "parts": {"2": Part.STATE.value}, "marks": [], "keys": False, "omitted": 0, "truncated": 0}
    title = "Question" if card["panel"] == "question" else "Comparison"
    title += " · " + _words(card["status"])
    details = prefs["length"] == "full"
    if card.get("pinned"):
        title += " · Pinned"
    label = cost(card["budget"]) if card.get("budget") else ""
    ids = []
    if card["status"] in {"stale", "superseded", "unavailable", "expired"}:
        lines = ["No action available"]
    elif "question" in card:
        q = card["question"]
        listed = first is not None and "answer" in card["actions"]  # a pane that takes the answer lists the choices itself
        lines = [*map(one_line_formulas, (q["prompt"], q["consequence"], *([] if listed else [" · ".join(q["choices"])]))),
                 f"{_words(q['caller'])} · {q['task']} · " + ("Blocked" if q["blocked"] else "Continuing")]
        if "record" in card:
            lines.append(record_label(card["record"]))
        if "choice" in q:
            lines.insert(0, f"Answered · {q['choice']}")
        if details:
            due = time.strftime("%d %b %H:%M", time.localtime(q["deadline"]))
            lines.append(f"Turn {q['turn']} · Due {due}")
    elif "comparison" in card:
        lines, ids = _comparison(card["comparison"], card["case"], prefs, lifted=first is None)
        if review := card.get("guidance"):
            why = [review["next"]["label"]]
            for item in review["reasons"]:
                support = ", ".join(uid[:10] for uid in item["support"]) or "owner"
                why.append(f"{_words(item['topic'])} · {item['text']}")
                if details:
                    why.append(f"Evidence · {support}")
            lines[3:3] = why
            ids = [(i + len(why) if i >= 3 else i, identity) for i, identity in ids]
        if card.get("decision"):
            at = card.get("decided_at")
            dated = [] if at is None else [f"{datetime.fromtimestamp(at, UTC).astimezone():%Y-%m-%d}"]
            lines.insert(0, " · ".join(["Recorded", _words(card["decision"]), *dated]))
            ids = [(i + 1, identity) for i, identity in ids]
    else:
        lines = record_lines(card, details)
        title = ("Compare" if "peer" in card else "Evidence") + " · " + _words(card["status"])
    if details and (ref := card.get("ref")):
        lines += [f"{ref['producer']} · {ref['item']} · {ref['revision'][:12]}", ref.get("citation", ref["sha256"])]
    glyph = prefs["format"] == "chart" and width >= 60 and height >= 14 and (first is None or len(lines) <= height - 7)
    engine, window = "text", None if first is None else span(len(lines), height - 2, first)
    if glyph:
        try:
            trimmed = [fitted(line, width - 10) for line in lines[:height - 7]]
            labels = _glyph(title, [line for line, _ in trimmed], fitted(label, width - 6)[0],
                            width, height, card["logical"])
            if (len(labels) == height and all(any(line in shown for shown in labels) for line, _ in trimmed)
                    and all(not fitted(line, width)[1] for line in labels)):
                engine = "glyph"
        except (ImportError, KeyError, ValueError, TypeError, AttributeError):
            pass
    if engine == "text":
        start, end = (0, height - 2) if window is None else (window.first, window.end)
        trimmed = [fitted(line, width - 1) for line in lines[start:end]]
        sign = "" if window is None else fitted(window.more, width - 1)[0]
        labels = [text for text in (fitted(title, width - 1)[0], *(line for line, _ in trimmed), sign,
                                    fitted(label, width - 1)[0]) if text]
        ids = [(index - start, uid) for index, uid in ids]
    visible = [uid for index, uid in ids if 0 <= index < len(trimmed)]
    paged = {} if window is None else {"window": [window.first, window.end, window.total]}
    return paged | {"engine": engine, "width": width, "height": height, "labels": labels, "cases": visible,
            "omitted": max(0, len(lines) - len(trimmed)), "truncated": sum(cut for _, cut in trimmed)}
