"""Two authored views with equivalent plain text. Data never supplies markup or actions."""
from __future__ import annotations

import unicodedata
from decimal import Decimal


def safe(text):
    return "".join(c if c.isprintable() else " " for c in str(text))


def _line(text, width):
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
        return "No bound review"
    if budget["basis"] == "subscription":
        return f"Subscription · unpriced · {budget['remaining_steps']} steps left"
    def usd(k):
        return "$" + format(Decimal(budget[k + "_micros"]) / 1_000_000, "f")
    return f"{usd('charged')} used · {usd('held')} held · {usd('cap')} cap"


def _comparison(result, selected, prefs):
    lines = [f"{result['baseline']} → {result['candidate']} · {result['split']}"]
    ids = []
    if result["state"] != "matched":
        lines.extend(["Unmatched · no ranking · retest", " · ".join(result["reason"])])
        for tag, cohort in (("Missing", result["missing"]), ("Extra", result["extra"])):
            lines.extend(f"{tag} · {case} · seed {seed}" for case, seed in cohort)
        return lines, ids
    rows = list(result["rows"])
    if prefs["order"] == "regressions_first":
        rows.sort(key=lambda r: (not (r["protected"] and r["regression"]), r["delta"]))
    violation = len(result["violations"])
    noun = "regression" if violation == 1 else "regressions"
    lines.append(f"Mean {result['delta']:+.4g} · {violation} protected {noun} · {result['decision']}")
    if selected:
        rows.sort(key=lambda r: r["id"] != selected)
    magnitude = max(abs(r["delta"]) for r in rows)
    for item in rows:
        tag = "!" if item["protected"] and item["regression"] else "·"
        item_id = item["id"]
        marker = "›" if item_id == selected else " "
        line = f"{marker}{tag} {item['case']} #{item['seed']}  {item['delta']:+.4g}"
        if prefs["format"] == "chart":
            # A diverging, zero-centred strip with numeric labels on both sides of zero.
            n = round(6 * abs(item["delta"]) / magnitude) if magnitude else 0
            bar = "▰" * n
            left, right = (bar, "") if item["delta"] < 0 else ("", bar)
            line += f" {left:>6}│{right:<6}"
        if prefs["density"] != "compact" or selected == item_id:
            line += f"  {item['before']:.4g} → {item['after']:.4g}"
        if item["protected"]:
            line += "  protected"
        ids.append((len(lines), item_id))
        lines.append(line)
    if prefs["length"] == "full":
        lines.extend([f"Input {result['input']}", f"Evaluator {result['evaluator']}",
                      f"Evidence {result['proof']} · {result['producer']}"])
    return lines, ids


def _glyph(title, lines, label, width, height, identity):
    from synth_glyph.studio.ir import THEMES, CardNode, LinesNode, Scene, TextSpan
    from synth_glyph.studio.render import paint_buffer

    rows = tuple((TextSpan(text, bold=i == 0 or text.startswith("›")),) for i, text in enumerate(lines))
    card = CardNode(title=title, subtitle="", child=LinesNode(rows=rows), cursor_scope=identity)
    scene = Scene("Side Angel", (), "", "", card, label, "")
    buffer, _, _ = paint_buffer(scene, width, height, THEMES["mono"])
    return [line.rstrip() for line in buffer.to_plain_lines()]


def record_label(record):
    text = record.get("title") or record.get("task_id") or record.get("suite") or "Record"
    detail = record.get("outcome") or record.get("verdict") or record.get("category")
    return safe(text) + (" · " + safe(detail) if detail else "")


def record_lines(card):
    peer = card.get("peer")
    record = card["record"]
    lines = ["A · " + record_label(record)] if peer else [record_label(record)]
    if peer:
        other = peer["record"]
        lines.append("B · " + record_label(other))
        for field in ("baseline_score", "reward", "delta_score", "mode", "ts", "verdict"):
            if any(row.get(field) is not None for row in (record, other)):
                lines.append(f"{field} · A {record.get(field, '—')} · B {other.get(field, '—')}")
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


def render(card, prefs, width, height):
    title = "Question" if card["panel"] == "question" else "Comparison"
    title += " · " + card["status"]
    if card.get("pinned"):
        title += " · pinned"
    label = cost(card.get("budget"))
    ids = []
    if card["status"] in {"stale", "superseded", "unavailable", "expired"}:
        lines = ["No action available"]
    elif "question" in card:
        q = card["question"]
        lines = [q["prompt"], q["consequence"], "  ·  ".join(q["choices"]),
                 f"{q['caller']} · {q['task']} · " + ("blocked" if q["blocked"] else "continuing")]
        if "record" in card:
            lines.append(record_label(card["record"]))
        if "choice" in q:
            lines.insert(0, f"Answered · {q['choice']}")
        if prefs["length"] == "full":
            lines.append(f"Turn {q['turn']} · due {q['deadline']}")
    elif "comparison" in card:
        lines, ids = _comparison(card["comparison"], card["case"], prefs)
        if review := card.get("guidance"):
            why = [review["next"]["label"]]
            for item in review["reasons"]:
                support = ", ".join(uid[:10] for uid in item["support"]) or "owner"
                why.extend([f"{item['topic']} · {item['text']}", f"Evidence · {support}"])
            lines[2:2] = why
            ids = [(i + len(why) if i >= 2 else i, identity) for i, identity in ids]
        if card.get("decision"):
            lines.insert(0, "Recorded · " + card["decision"])
            ids = [(i + 1, identity) for i, identity in ids]
    else:
        lines = record_lines(card)
        title = ("Compare" if "peer" in card else "Evidence") + " · " + card["status"]
    ref = card.get("ref")
    if ref:
        lines += [f"{ref['producer']} · {ref['item']} · {ref['revision'][:12]}"]
        if prefs["length"] == "full":
            lines += [ref.get("citation", ref["sha256"])]
    glyph = prefs["format"] == "chart" and width >= 60 and height >= 14
    engine = "text"
    if glyph:
        try:
            trimmed = [_line(line, width - 10) for line in lines[:height - 7]]
            labels = _glyph(title, [line for line, _ in trimmed], _line(label, width - 6)[0],
                            width, height, card["logical"])
            if (len(labels) == height and all(any(line in shown for shown in labels) for line, _ in trimmed)
                    and all(not _line(line, width)[1] for line in labels)):
                engine = "glyph"
        except (ImportError, KeyError, ValueError, TypeError, AttributeError):
            pass
    if engine == "text":
        trimmed = [_line(line, width - 1) for line in lines[:height - 2]]
        labels = [_line(title, width - 1)[0], *(line for line, _ in trimmed), _line(label, width - 1)[0]]
    visible = [uid for index, uid in ids if index < len(trimmed)]
    return {"engine": engine, "width": width, "height": height, "labels": labels, "cases": visible,
            "omitted": max(0, len(lines) - len(trimmed)), "truncated": sum(cut for _, cut in trimmed)}
