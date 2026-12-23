"""Read one immutable source fact through a source/view grant."""

from __future__ import annotations

import curses
import json
from typing import Any

from .edition import Feature, feature_available
from .view import fit_cells, run_curses

_PIN_CONTEXT_KEYS = ("job", "harbor_job_id", "glyph_run_id", "status")


class EvidencePinRefused(ValueError):
    """Typed refusal when projecting a pinned source fact or trial alias."""

    def __init__(
        self,
        code: str,
        cause: str,
        detail: str,
        *,
        stage: str = "pin_projection",
        next_action: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.cause = cause
        self.detail = detail
        self.next_action = next_action


def _evidence_aliases(entry: dict[str, Any]) -> set[str]:
    identity = entry.get("identity")
    candidates: list[object] = [entry.get("attempt_id")]
    if isinstance(identity, dict):
        candidates.extend((identity.get("trial_name"), identity.get("id")))
    return {value for value in candidates if isinstance(value, str) and value}


def _project_pinned_trial(payload: dict[str, Any], trial: object) -> tuple[str, dict[str, Any]]:
    if not isinstance(trial, str) or not trial:
        raise EvidencePinRefused(
            "pin_trial_invalid",
            "empty_trial_selector",
            "Trial selector must be a non-empty string",
        )
    raw_trials = payload.get("trials")
    if not isinstance(raw_trials, list):
        if payload.get("trial_id") != trial:
            raise EvidencePinRefused(
                "pin_trial_not_found",
                "trial_mismatch",
                "Pinned revision belongs to another trial",
            )
        return trial, payload

    trial_rows = [row for row in raw_trials if isinstance(row, dict)]
    raw_evidence = payload.get("evidence")
    evidence_rows = (
        [entry for entry in raw_evidence if isinstance(entry, dict)]
        if isinstance(raw_evidence, list)
        else []
    )
    direct_rows = [row for row in trial_rows if row.get("id") == trial]
    if len(direct_rows) > 1:
        raise EvidencePinRefused(
            "pin_trial_ambiguous",
            "duplicate_trial_id",
            f"Multiple trials matched {trial!r} in the pinned revision",
            next_action="Inspect the whole pinned revision to disambiguate duplicate trial IDs.",
        )
    if len(direct_rows) == 1:
        canonical_id = trial
        matched_row = direct_rows[0]
        matched_evidence = [entry for entry in evidence_rows if entry.get("attempt_id") == canonical_id]
        if len(matched_evidence) > 1:
            raise EvidencePinRefused(
                "pin_trial_ambiguous",
                "duplicate_trial_evidence",
                f"Multiple evidence records matched {trial!r} in the pinned revision",
                next_action="Inspect the whole pinned revision to disambiguate duplicate evidence.",
            )
    else:
        alias_evidence = [entry for entry in evidence_rows if trial in _evidence_aliases(entry)]
        if len(alias_evidence) > 1:
            raise EvidencePinRefused(
                "pin_trial_ambiguous",
                "ambiguous_trial_alias",
                f"Trial alias {trial!r} matched {len(alias_evidence)} trials in the pinned revision",
                next_action="Pin the trial using its unique canonical attempt_id.",
            )
        if len(alias_evidence) == 1:
            entry = alias_evidence[0]
            attempt_id = entry.get("attempt_id")
            linked_rows = [
                row for row in trial_rows if isinstance(attempt_id, str) and row.get("id") == attempt_id
            ]
            if len(linked_rows) != 1:
                raise EvidencePinRefused(
                    "pin_trial_not_found",
                    "missing_linked_trial_row",
                    "Expected one matching trial in the pinned revision",
                )
            canonical_id = attempt_id
            matched_row = linked_rows[0]
            matched_evidence = [entry]
        else:
            name_rows = [row for row in trial_rows if row.get("trial_name") == trial]
            if len(name_rows) > 1:
                raise EvidencePinRefused(
                    "pin_trial_ambiguous",
                    "ambiguous_trial_alias",
                    f"Trial alias {trial!r} matched {len(name_rows)} trials in the pinned revision",
                    next_action="Pin the trial using its unique canonical attempt_id.",
                )
            if len(name_rows) != 1:
                raise EvidencePinRefused(
                    "pin_trial_not_found",
                    "trial_not_in_revision",
                    "Expected one matching trial in the pinned revision",
                )
            matched_row = name_rows[0]
            row_id = matched_row.get("id")
            canonical_id = row_id if isinstance(row_id, str) and row_id else trial
            matched_evidence = [
                entry for entry in evidence_rows if entry.get("attempt_id") == canonical_id
            ]
            if len(matched_evidence) > 1:
                raise EvidencePinRefused(
                    "pin_trial_ambiguous",
                    "duplicate_trial_evidence",
                    f"Multiple evidence records matched {canonical_id!r} in the pinned revision",
                    next_action="Inspect the whole pinned revision to disambiguate duplicate evidence.",
                )

    projected: dict[str, Any] = {
        "trial_id": canonical_id,
        "trials": [matched_row],
    }
    for key in _PIN_CONTEXT_KEYS:
        if key in payload:
            projected[key] = payload[key]
    if trial != canonical_id:
        projected["requested_trial"] = trial
    if matched_evidence:
        projected["evidence"] = matched_evidence
    return canonical_id, projected


def revision_lines(client, source, view_id, revision, trial=None):
    if client.viewer is None or type(revision) is not int or not 0 < revision < 2**63:
        raise ValueError("A scoped viewer and positive source revision are required")
    page = client.send(
        "source.events", source=source, view_id=view_id, after=revision - 1, limit=1
    )
    rows = page["events"]
    if not rows or rows[0]["seq"] != revision or rows[0]["kind"] != "source.fact":
        raise ValueError("Unknown source fact revision")
    fact = rows[0]["payload"]
    if fact.get("source") != source:
        raise ValueError("Evidence source differs from viewer grant")
    payload = fact["payload"]
    heading = f"{source} · revision {revision}"
    if trial is not None:
        if not isinstance(payload, dict):
            raise EvidencePinRefused(
                "pin_payload_invalid",
                "payload_not_object",
                "Pinned revision payload must be an object",
            )
        canonical_id, payload = _project_pinned_trial(payload, trial)
        label = canonical_id if trial == canonical_id else f"{trial} ({canonical_id})"
        heading = f"{label} · {heading}"
    return (
        heading,
        *json.dumps(payload, indent=2, ensure_ascii=True).splitlines(),
    )


def show_revision(client, source, view_id, revision, trial=None):
    lines = revision_lines(client, source, view_id, revision, trial)
    import webbrowser

    from .rex_canvas import open_canvas

    canvas = None

    def show_canvas(*, tunnel=False):
        nonlocal canvas
        if canvas is None:
            canvas = open_canvas(client, source, view_id, revision, trial)
        if tunnel:
            return canvas[1].rsplit("/", 1)[1], canvas[0].server_port
        webbrowser.open(canvas[1])

    try:
        run_curses(_card, lines, show_canvas, state_dir=client.state)
    finally:
        if canvas:
            canvas[0].shutdown()
            canvas[0].server_close()


def _card(screen, lines, show_canvas):
    first = 0
    offer = None
    remote = feature_available(Feature.REX_REMOTE)
    while True:
        height, width = screen.getmaxyx()
        capacity = max(1, height - (4 if offer else 1))
        first = min(first, max(0, len(lines) - capacity))
        screen.erase()
        for row, line in enumerate(lines[first : first + capacity]):
            if width > 1:
                screen.addstr(row, 0, fit_cells(line, width - 1))
        if height >= 2 and width > 12:
            screen.addnstr(height - 1, 0, "c  Canvas   t  Tunnel" if remote else "c  Canvas", width - 1)
        if offer and height >= 5 and width >= 32:
            token, port = offer
            screen.addstr(height - 4, 0, "Canvas A " + token[:22])
            screen.addstr(height - 3, 0, "Canvas B " + token[22:])
            screen.addstr(height - 2, 0, f"Canvas port {port}")
        screen.refresh()
        key = screen.getch()
        if key == ord("t") and remote:
            offer = show_canvas(tunnel=True)
        if key == ord("c"):
            show_canvas()
        if key in (3, 4, 27, ord("q")):
            return
        if key in (curses.KEY_DOWN, curses.KEY_NPAGE):
            first += capacity if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, curses.KEY_PPAGE):
            first = max(0, first - (capacity if key == curses.KEY_PPAGE else 1))
