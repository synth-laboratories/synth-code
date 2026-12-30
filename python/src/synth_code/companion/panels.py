"""Named mirrored views. Rendering, physical presence and human focus are separate facts."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from ..limits import LIMITS
from . import SOURCE_CONTEXT, cards, evidence, excerpt, preferences, questions
from .pairing import Sha
from .retest import Retest
from .state import Session
from .storage import Closed, decode, key

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
Target = Literal["tui", "floating", "rex", "text"]
Panel = Literal["comparison", "question", "excerpt", "script"]
ACTIONS = ("inspect", "mirror", "open_evidence", "dismiss", "wait")
PRESENCE_SECONDS = 18


class Position(Closed):
    display: Name
    x: float = Field(ge=0, le=1, allow_inf_nan=False)
    y: float = Field(ge=0, le=1, allow_inf_nan=False)


class Direction(Closed):
    direction: Literal["left", "right", "above", "below"]


def _location(target, position):
    if isinstance(position, Direction):
        if target == "rex":
            return position.model_dump()
        if target == "floating":
            x, y = {"left": (0., .5), "right": (1., .5), "above": (.5, 0.), "below": (.5, 1.)}[position.direction]
            return Position(display="main", x=x, y=y).model_dump()
    if isinstance(position, Position) and target == "floating":
        return position.model_dump()
    raise ValueError("position_target_invalid")


class Command(Closed):
    action: Literal["discover", "open", "split", "mirror", "position", "pin", "follow", "inspect",
                    "select", "open_evidence", "retest", "dismiss", "reorder", "wait", "focus", "blur",
                    "next", "previous", "search_again", "open_file", "add_to_message"]
    block: Name | None = None
    target: Target | None = None
    panel: Panel | None = None
    source: Name | None = None
    selection: Sha | None = None
    question: Sha | None = None
    document: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    case: Sha | None = None
    order: Literal["source", "regressions_first"] | None = None
    position: Position | Direction | None = None
    epoch: Sha | None = None
    frame: Sha | None = None
    width: int = Field(default=80, ge=20, le=200)
    height: int = Field(default=20, ge=5, le=80)
    timeout_ms: int = Field(default=1500, ge=0, le=5000)


def _block(data, name):
    placement = data.get("blocks", {}).get(name)
    if not placement:
        raise ValueError("block_missing")
    return placement


def _fresh(data, head, p):
    selected = p.get("pin") or data.get("selected", {})
    return selected.get("epoch") == head.epoch and p["epoch"] == head.epoch


def _selection(data, head, p, now):
    uid = p.get("question")
    if uid:
        row = data.get("questions", {}).get(uid)
        if not row:
            return {}, None
        return {"ref": row["ref"], "epoch": row["epoch"]}, row
    if p["panel"] == "excerpt" and "pin" not in p:
        return data.get("search_by_role", {}).get("owner", {}), None
    return p.get("pin") or data.get("selected", {}), None


def _excerpt(session, p, search, result, role):
    """The result of the owner's last search. Its query is the owner's, so nobody else reads this panel."""
    if role != "owner" or "query" not in search:
        return result | {"status": "unavailable"}
    found = excerpt.read(session.local, search)
    acts = found.actions(pinned="pin" in p)
    # Only the program of a Rex pane reads these keys. The terminal shows its one key below the panel, and the Mac has buttons.
    keys = acts if p["target"] == "rex" else ()
    allowed = [act.value for act in acts]
    held = ["mirror", "wait", "follow" if "pin" in p else "pin", "focus", "blur",
            *(["position"] if p["target"] in {"floating", "rex"} else [])]
    if p.get("movement", {}).get("status") == "in_doubt":
        held = ["mirror", "wait", "focus", "blur"]
    current = found.standing is excerpt.Standing.CURRENT
    return result | {"status": found.status, "ref": search["ref"], "excerpt": found.wire(), "keys": [act.value for act in keys],
                     "offers": [{"act": act.value, "title": excerpt.KEYS[act][1].capitalize()} for act in acts],
                     "actions": ["inspect", *(["open_evidence"] if current else []), *held, *allowed, *result["actions"]]}


def search_panel(head, data) -> dict | None:
    """The panel that the owner's last search can have, or None when it stands already."""
    search = data.get("search_by_role", {}).get("owner", {})
    stands = any(p["panel"] == "excerpt" and p["target"] == "floating" and p["epoch"] == head.epoch and "pin" not in p
                 for p in data.get("blocks", {}).values())
    if stands or search.get("epoch") != head.epoch:
        return None
    return {"block": "search-" + head.epoch[:10], "query": cards.safe(search["query"])}


def published(session: Session):
    """The blocks of this session as they were last published. Reading them runs no script and claims no panel."""
    from ..block_document import documents
    from ..surface_runtime import session_panel_directory

    return documents(session_panel_directory(session.client, session.client.companion("status")))


def _script(session, p, result, role):
    """A block that the person's script drives. It stands on its own, whatever evidence is selected."""
    found = next((item for item in published(session) if item.id == p["document"]), None) if role == "owner" else None
    if found is None:
        return result | {"status": "unavailable"}
    now = datetime.fromtimestamp(session.clock(), UTC)
    return result | {"status": found.state.standing.value, "document": found.id,
                     "script": [[line.kind.value, line.text] for line in found.lines(now)],
                     "actions": ["inspect", "mirror", "wait", "focus", "blur",
                                 *(["position"] if p["target"] in {"floating", "rex"} else []), *result["actions"]]}


def _base(session, data, head, p, role, now):
    selected, row = _selection(data, head, p, now)
    pin_by = p["pin"].get("by", "owner") if "pin" in p else None
    mutable = role == "owner" or (p["by"] == role and pin_by in (None, role))
    moving = p.get("movement", {}).get("status") == "in_doubt"
    result = {"logical": p["logical"], "panel": p["panel"], "pinned": "pin" in p, "status": "stale",
              "by": p["by"], "pin_by": pin_by,
              "actions": ["dismiss"] if mutable and (not moving or role == "owner") else []}
    if p["panel"] == "script":
        return _script(session, p, result, role)
    if selected.get("epoch") != head.epoch or p["epoch"] != head.epoch:
        return result
    if p["panel"] == "excerpt":
        return _excerpt(session, p, selected, result, role)
    ref = selected.get("ref")
    try:
        content = evidence.open_ref(session.local, ref, role)
        if peer := selected.get("peer"):
            content["peer"] = evidence.open_ref(session.local, peer, role)
    except (ValueError, OSError):
        return result | {"status": "unavailable"}
    actions = ["inspect", "mirror", "open_evidence", "wait"]
    actions.extend(result["actions"])
    if mutable and not moving and (role == "owner" or data.get("focus") != p["name"]):
        actions.append("follow" if "pin" in p else "pin")
        if p["target"] in {"floating", "rex"} and ("pin" not in p or role == "owner"):
            actions.append("position")
    if role == "owner":
        actions.extend(["focus", "blur"])
    if row:
        question = questions.describe(session, row, head, now, role)
        if question["status"] in {"unavailable", "stale", "superseded", "expired"}:
            return result | {"status": question["status"]}
        if role == "owner" and question["status"] in {"waiting", "deferred"}:
            actions.extend(["answer", "defer"])
        if "record" in content:
            result["record"] = content["record"]
        return result | {"status": question["status"], "actions": actions, "ref": ref, "question": question}
    if "comparison" in content:
        decision = data.get("decisions", {}).get(key(ref))
        if not decision and role == "owner" and data.get("selected", {}).get("ref") == ref:
            actions.append("decide")
        if "pin" not in p and (role == "owner" or not data.get("focus")):
            actions.extend(["reorder", "select"])
        if role == "owner" and (retest := Retest.of(content["comparison"])) is not None:
            actions.append("retest")
            result["retest"] = retest.label
        if SOURCE_CONTEXT and role == "owner" and session.local.get("intent").get("notes"):
            from .priorities import compare
            check = compare(session, content["comparison"])
            if check["reasons"]:
                result["guidance"] = check
        return result | content | {"status": content["comparison"]["state"], "actions": actions,
                                   "case": p["pin"].get("case") if "pin" in p else data.get("case"),
                                   "decision": decision.get("decision") if decision else None,
                                   # Absent from a decision that 0.0.6 saved.
                                   "decided_at": decision.get("decided_at") if decision else None}
    if role == "owner":
        from .memory import links
        result["findings"] = links(session.local, ref)
    return result | content | {"status": "selected", "actions": actions}


def _presence(session, head, p):
    return session.local.get("surfaces-" + head.scope).get("seen", {}).get(p["name"], {})


_MONITOR_SCOPES = {
    "own_only": "Own monitors",
    "cross_agent": "All monitors",
    "none": "No monitors",
}


def _bound_label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:LIMITS.agent_wake_name_chars]


def _nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _delegation_capacity(open_count: int, limit: int | None, *, refused: bool = False) -> dict:
    open_n = max(0, int(open_count))
    if limit is None:
        return {
            "delegation_open": open_n,
            "delegation_limit": None,
            "agent_assignment_limit": None,
            "state": "refused" if refused else "unbounded",
            "warning": bool(refused),
            "at_limit": bool(refused),
            "label": "Capacity full" if refused else "",
        }
    limit_n = max(0, int(limit))
    at_limit = refused or (limit_n == 0 and open_n > 0) or (limit_n > 0 and open_n >= limit_n)
    near_limit = limit_n > 0 and not at_limit and (limit_n - open_n <= 1 and open_n > 0)
    if at_limit:
        state = "full"
        label = f"Capacity full ({open_n}/{limit_n})" if limit_n > 0 else "Capacity full"
    elif near_limit:
        state = "near_limit"
        label = f"Slots: {open_n}/{limit_n} · Near limit"
    else:
        state = "ok"
        label = f"Slots: {open_n}/{limit_n}"
    return {
        "delegation_open": open_n,
        "delegation_limit": limit_n,
        "agent_assignment_limit": limit_n,
        "state": state,
        "warning": at_limit or near_limit,
        "at_limit": at_limit,
        "label": label,
    }


def _scope_label(raw: object) -> str:
    text = _bound_label(raw)
    return _MONITOR_SCOPES.get(text.lower(), text) if text else ""


def _next_label(raw: object) -> str:
    if isinstance(raw, str):
        return _bound_label(raw)
    if type(raw) is int and raw > 0:
        try:
            return datetime.fromtimestamp(raw / 1000).strftime("%H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return ""
    return ""


def _wake_text(raw: object) -> str:
    if isinstance(raw, dict):
        raw = raw.get("reason") or raw.get("label") or raw.get("kind")
    return _bound_label(raw)


def _status_limit(mapping: dict | None) -> int | None:
    if not isinstance(mapping, dict):
        return None
    for field in ("agent_assignment_limit", "delegation_limit", "concurrent", "limit"):
        value = _nonneg_int(mapping.get(field))
        if value is not None:
            return value
    for nested_key in ("delegation_capacity", "delegation", "limits"):
        nested = mapping.get(nested_key)
        if isinstance(nested, dict):
            found = _status_limit(nested)
            if found is not None:
                return found
    return None


def _status_open(mapping: dict | None) -> int | None:
    if not isinstance(mapping, dict):
        return None
    for field in ("delegation_open", "open"):
        value = _nonneg_int(mapping.get(field))
        if value is not None:
            return value
    nested = mapping.get("delegation_capacity")
    if isinstance(nested, dict):
        return _status_open(nested)
    return None


def side_agent_provenance(status: dict | None) -> dict | None:
    """Project bounded side-agent provenance and delegation capacity from companion status."""
    if not isinstance(status, dict):
        return None
    wake_reason = _wake_text(status.get("wake_reason"))
    monitor_scope = _scope_label(status.get("monitor_scope") or status.get("monitors"))
    next_scheduled = _next_label(status.get("next_scheduled") or status.get("due_ms"))
    open_count = _status_open(status)
    limit = _status_limit(status)
    refused = bool(
        status.get("delegation_refused")
        or status.get("refusal_code") == "agent_assignment_limit"
    )
    raw_agents = status.get("side_agents")
    agents: list[dict] = []
    if isinstance(raw_agents, list):
        for item in raw_agents[:LIMITS.agent_history_rows]:
            if not isinstance(item, dict):
                continue
            item_open = _status_open(item)
            item_limit = _status_limit(item)
            eff_open = item_open if item_open is not None else (open_count or 0)
            eff_limit = item_limit if item_limit is not None else limit
            item_cap = _delegation_capacity(eff_open, eff_limit, refused=refused)
            entry = {
                "role": _bound_label(item.get("role") or item.get("id") or item.get("name")),
                "wake_reason": _wake_text(item.get("wake_reason")),
                "monitor_scope": _scope_label(item.get("monitor_scope") or item.get("monitors")),
                "next_scheduled": _next_label(item.get("next_scheduled") or item.get("due_ms")),
                "delegation_open": item_cap["delegation_open"],
                "delegation_limit": item_cap["delegation_limit"],
                "agent_assignment_limit": item_cap["agent_assignment_limit"],
                "delegation_capacity": item_cap,
            }
            if any((entry["role"], entry["wake_reason"], entry["monitor_scope"], entry["next_scheduled"])):
                agents.append(entry)
    has_cap = limit is not None or open_count is not None or refused
    if not any((wake_reason, monitor_scope, next_scheduled, has_cap, agents)):
        return None
    cap = _delegation_capacity(open_count or 0, limit, refused=refused)
    return {
        "wake_reason": wake_reason,
        "monitor_scope": monitor_scope,
        "next_scheduled": next_scheduled,
        "delegation_open": cap["delegation_open"],
        "delegation_limit": cap["delegation_limit"],
        "agent_assignment_limit": cap["agent_assignment_limit"],
        "delegation_capacity": cap,
        "side_agents": agents,
    }


def _project(session, data, head, p, role, width, height, now, first=None):
    base = _base(session, data, head, p, role, now)
    if role != "owner" and base["status"] in {"unavailable", "stale", "expired", "superseded"}:
        raise ValueError("panel_unavailable")
    status = session.client.companion("status")
    base["budget"] = status.get("budget")
    provenance = side_agent_provenance(status)
    prefs = preferences.current(session, head, data,
                                order=data["order"] if data.get("order_epoch") == head.epoch else None,
                                pin=p.get("pin", {}).get("style"))
    rendered = cards.render(base, preferences.panel_style(prefs["effective"]), width, height, first)
    identity = {k: base[k] for k in ("logical", "panel", "status", "ref", "peer", "case", "decision", "question", "document")
                if k in base}
    # Owner-only delivery metadata must not change what a host can observe.
    if "question" in identity:
        identity["question"] = {k: v for k, v in identity["question"].items() if k != "delivery"}
    frame = key([p, head.epoch, identity, rendered])
    seen = _presence(session, head, p)
    visible = bool(seen and seen["frame"] == frame and 0 <= now - seen["at"] < PRESENCE_SECONDS)
    summary = {"block": p["name"], "target": p["target"], "epoch": head.epoch,
               "focus": data.get("focus") == p["name"], "position": p.get("position"),
               "movement": p.get("movement", {}).get("status"),
               "frame": frame, "visible": visible, "requested": rendered,
               "observed": rendered if visible else None, "display": seen.get("display") if visible else None}
    if provenance is not None:
        summary["side_provenance"] = provenance
        summary["delegation_capacity"] = provenance["delegation_capacity"]
    if role == "owner":
        summary["preferences"] = prefs
        # Reordering a comparison must not relabel a different row as the same button.
        # Only the owner's visible cases supply controls. The full row ID authorizes selection.
        if rendered["cases"]:
            visible = set(rendered["cases"])
            summary["case_labels"] = {
                row["id"]: cards.safe(f"Case {row['case']}" if row["case"] == str(row["seed"])
                                      else f"Case {row['case']} · #{row['seed']}")
                for row in base["comparison"]["rows"] if row["id"] in visible
            }
    if "question" in base:
        summary["question"] = base["question"]
    if "record" in base:
        summary["record"] = base["record"]
    return summary | {k: v for k, v in base.items() if k not in ("comparison", "record", "question", "keys", "script")}


def inspect(session: Session, block, *, role="owner", width=None, height=None, first=None):
    """The panel as it stands. FIRST is the first line, for a display that pages through a long one."""
    head, data = session.snapshot()
    p = _block(data, block)
    seen = _presence(session, head, p)
    return _project(session, data, head, p, role, width or seen.get("width", 80), height or seen.get("height", 20),
                    int(session.clock()), seen.get("first") if width is None and first is None else first)


def present(session: Session, block, target, frame, width, height, *, display=None, first=None):
    """Only a local rendering adapter can attest that it flushed this exact viewport."""
    viewport = Command(action="inspect", block=block, target=target, width=width, height=height, frame=frame)
    head, data = session.snapshot()
    p = _block(data, block)
    if p["target"] != target or display is not None and (not isinstance(display, str) or len(display) > 64):
        raise ValueError("wrong_display")
    if target == "rex":
        receipt = p.get("rex", {})
        if not display or receipt.get("status") != "created" or receipt.get("child") != display:
            raise ValueError("rex_block_unconfirmed")
    now = int(session.clock())
    proof = _project(session, data, head, p, "owner", viewport.width, viewport.height, now, first)
    if proof["frame"] != frame:
        raise ValueError("redraw_required")
    observation = {"width": width, "height": height, "display": display, "frame": frame, "first": first}
    with session.local.edit("surfaces-" + head.scope) as store:
        seen = store.setdefault("seen", {})
        prior = seen.get(block, {})
        if any(prior.get(k) != v for k, v in observation.items()) or now - prior["at"] >= PRESENCE_SECONDS // 2:
            seen[block] = observation | {"at": now}
        store["seen"] = {k: v for k, v in seen.items() if k in data["blocks"]}
    return {"block": block, "frame": frame, "observed": True}


def detach(session: Session, block, frame):
    head, _ = session.snapshot()
    with session.local.edit("surfaces-" + head.scope) as store:
        seen = store.get("seen", {})
        if seen.get(block, {}).get("frame") == frame:
            del seen[block]
    return {"block": block, "observed": False}


def standings(session: Session) -> dict[str, dict]:
    """What each panel of the owner stands for now, by its name. Nothing is drawn and no panel is claimed."""
    head, data = session.snapshot()
    now = int(session.clock())
    return {name: _base(session, data, head, p, "owner", now) for name, p in data.get("blocks", {}).items()}


def discover(session, role="owner"):
    head, data = session.snapshot()
    reports = []
    for name in data.get("blocks", {}):
        try:
            info = inspect(session, name, role=role)
        except (ValueError, OSError):
            continue
        reports.append({k: info[k] for k in ("block", "target", "logical", "panel", "pinned",
                                             "status", "visible", "focus", "actions", "frame", "epoch",
                                             "by", "pin_by", "movement", "position")}
                           | {k: info[k] for k in ("case", "ref") if k in info})
    result = {"session": head.scope, "run": head.run, "epoch": head.epoch, "position": head.position,
              "focus": data.get("focus") if role == "owner" else bool(data.get("focus")),
              "blocks": reports, "targets": ["rex", "floating", "tui", "text"]}
    try:
        provenance = side_agent_provenance(session.client.companion("status"))
    except (ValueError, OSError, KeyError, AttributeError):
        provenance = None
    if provenance is not None:
        result["side_provenance"] = provenance
        result["delegation_capacity"] = provenance["delegation_capacity"]
    return result


def _open(session, data, head, op, role, now, pin=None):
    blocks = data.setdefault("blocks", {})
    if op.selection:
        selected = data.get("selected", {})
        if (role != "owner" or op.action != "open" or op.panel != "comparison"
                or selected.get("epoch") != head.epoch or key(selected.get("ref")) != op.selection
                or blocks.get(op.block, {}).get("pin")):
            raise ValueError("selection_changed")
    if op.source:
        if op.action not in {"split", "mirror"} or op.source == op.block:
            raise ValueError("invalid_source")
        source = _block(data, op.source)
        panel, uid, document = source["panel"], source.get("question"), source.get("document")
        if op.question not in (None, uid) or op.panel not in (None, panel):
            raise ValueError("mirror_conflict")
    elif op.action == "open":
        panel, uid, document, source = op.panel, op.question, op.document, {} if pin is None else {"pin": pin}
    else:
        raise ValueError("source_required")
    if panel is None or (panel == "question") != bool(uid) or (panel == "script") != bool(document):
        raise ValueError("invalid_panel")
    target = op.target or preferences.panel_style(preferences.current(session, head, data)["effective"])["placement"]
    proposed = {"name": op.block, "panel": panel, "target": target, "by": role, "question": uid,
                "epoch": head.epoch, "logical": key([head.scope, panel, document or uid])}
    if document:
        proposed["document"] = document
    if "pin" in source:
        proposed["pin"] = source["pin"] | {"by": role}
    if op.position:
        proposed["position"] = _location(target, op.position)
    if op.block in blocks:
        existing = blocks[op.block]
        if panel == "script" and existing["panel"] == panel:
            existing["epoch"] = head.epoch  # a block belongs to the session, not to one selection of evidence
        if (any(existing.get(k) != proposed.get(k) for k in ("panel", "target", "question", "document", "epoch"))
                or role != "owner" and existing["by"] != role
                or op.position and proposed["position"] != existing.get("position")):
            raise ValueError("block_conflict")
        proposed = existing
    elif len(blocks) >= 12:
        raise ValueError("too_many_blocks")
    card = _base(session, data, head, proposed, role, now)
    # A result whose file changed still has its place and one way on, so its panel opens and says so.
    if card["status"] in {"stale", "unavailable", "superseded", "expired"} and not card.keys() & {"excerpt", "script"}:
        raise ValueError("panel_unavailable")
    blocks[op.block] = proposed


def pin_on(session: Session, block: str, ref: dict, case: str | None):
    """Keep a comparison panel on evidence that need not be selected now. Opens the panel when it is missing."""
    def update(data, head, now):
        content = evidence.open_ref(session.local, ref)
        if case is not None and not any(row["id"] == case for row in content["comparison"]["rows"]):
            raise ValueError("case_missing")
        settings = preferences.current(session, head, data,
            order=data["order"] if data.get("order_epoch") == head.epoch else None)
        pin = {"ref": ref, "case": case, "epoch": head.epoch,
               "style": preferences.panel_style(settings["effective"]), "by": "owner"}
        if row := data.get("blocks", {}).get(block):
            if row["panel"] != "comparison" or row["epoch"] != head.epoch:
                raise ValueError("block_conflict")
            row["pin"] = pin
        else:
            _open(session, data, head, Command(action="open", block=block, panel="comparison", target="rex",
                                               epoch=head.epoch), "owner", now, pin)

    session.apply(update, expected=session.snapshot()[0].epoch)


def retest(session: Session, ref: dict) -> Retest:
    """What the comparison that `ref` pins still lacks. The person sends it, or not."""
    found = Retest.of(evidence.open_ref(session.local, ref)["comparison"])
    if found is None:
        raise ValueError("action_unavailable")
    return found


def _move(session: Session, op: Command, role: str):
    """Show another result of the owner's search, and only from the result that the caller has on screen."""
    head, data = session.snapshot()
    size = {"width": op.width, "height": op.height} | {
        side: value for side, value in _presence(session, head, _block(data, op.block)).items() if side in ("width", "height")}
    card = inspect(session, op.block, role=role, **size)
    if op.frame != card["frame"]:
        raise ValueError("frame_changed")
    if op.action not in card["actions"]:
        raise ValueError("action_unavailable")
    search = session.snapshot()[1]["search_by_role"]["owner"]
    if search["ref"] != card["ref"]:
        raise ValueError("result_changed")
    excerpt.move(session, search, excerpt.Act(op.action), op.epoch)
    return inspect(session, op.block, role=role, **size)


def command(session: Session, op: Command, role="owner"):
    if role not in ("owner", "codex"):
        raise ValueError("unsupported_caller")
    if op.action == "discover":
        return discover(session, role)
    if not op.block:
        raise ValueError("block_required")
    if op.action in ("inspect", "wait"):
        end = time.monotonic() + op.timeout_ms / 1000
        while True:
            report = inspect(session, op.block, role=role)
            if op.action == "inspect" or report["visible"] or time.monotonic() >= end:
                return report
            time.sleep(.08)
    if not op.epoch:
        raise ValueError("epoch_required")
    if op.action in excerpt.MOVES:
        return _move(session, op, role)

    def update(data, head, now):
        if op.action in ("open", "split", "mirror"):
            _open(session, data, head, op, role, now)
            return
        p = _block(data, op.block)
        seen = _presence(session, head, p)
        card = _project(session, data, head, p, role, seen.get("width", op.width),
                        seen.get("height", op.height), now, seen.get("first"))
        if op.frame != card["frame"]:
            raise ValueError("frame_changed")
        if op.action not in card["actions"]:
            raise ValueError("action_unavailable")
        if op.action == "dismiss":
            if data.get("focus") == op.block:
                if role != "owner":
                    raise ValueError("human_focus")
                data.pop("focus")
            del data["blocks"][op.block]
            return {"dismissed": op.block}
        if op.action == "open_evidence":
            content = evidence.open_ref(session.local, card["ref"], role)
            if peer := card.get("peer"):
                content["peer"] = evidence.open_ref(session.local, peer["ref"], role)
            return content | {"case": card.get("case"), "epoch": head.epoch}
        if op.action == excerpt.Act.OPEN_FILE:
            path, line = excerpt.file_of(session.local, excerpt.Excerpt.of(card["excerpt"]))
            return {"path": card["excerpt"]["path"], **excerpt.page(path, line)}
        if op.action == excerpt.Act.ADD:
            return {"text": excerpt.Excerpt.of(card["excerpt"]).draft()}
        if op.action == "retest":
            return retest(session, card["ref"]).wire()
        if op.action == "pin":
            settings = preferences.current(session, head, data,
                order=data["order"] if data.get("order_epoch") == head.epoch else None)
            p["pin"] = {"ref": card["ref"], "case": card.get("case"), "epoch": head.epoch,
                        "style": preferences.panel_style(settings["effective"]), "by": role}
            if "peer" in card:
                p["pin"]["peer"] = card["peer"]["ref"]
            if "excerpt" in card:
                p["pin"] |= {field: data["search_by_role"]["owner"][field] for field in ("query", "limit")}
        elif op.action == "follow":
            p.pop("pin", None)
        elif op.action == "position" and op.position:
            if data.get("focus") == op.block and role != "owner":
                raise ValueError("human_focus")
            if p["target"] == "rex":
                raise ValueError("rex_placement_required")
            p["position"] = _location(p["target"], op.position)
        elif op.action == "focus":
            data["focus"] = op.block
        elif op.action == "blur" and data.get("focus") == op.block:
            data.pop("focus")
        elif op.action == "select" and op.case:
            content = evidence.open_ref(session.local, card["ref"], role)
            if not any(r["id"] == op.case for r in content["comparison"]["rows"]):
                raise ValueError("case_missing")
            data["case"] = op.case
        elif op.action == "reorder" and op.order:
            data["order"] = op.order
            data["order_epoch"] = head.epoch
        else:
            raise ValueError("invalid_action")

    response = session.apply(update, expected=op.epoch)
    return response if response is not None else inspect(session, op.block, role=role)


def retained_core_delegation(client, before: int) -> list[dict]:
    """Recover sticky Core refusal facts preceding a new desktop history page."""
    state = getattr(client, "state", None)
    if state is None or getattr(client, "viewer", None) is not None:
        return []
    journal = Path(state) / "journal.sqlite"
    try:
        if not journal.is_absolute() or not journal.is_file() or journal.resolve() != journal:
            return []
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as database:
            database.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 0.1
            database.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            events = []
            for scope in ("per_run", "turns"):
                row = database.execute(
                    """
                    SELECT seq,payload FROM events
                    WHERE run=? AND seq<? AND kind='delegation.refused'
                      AND json_extract(payload,'$.parent')='core'
                      AND json_extract(payload,'$.scope')=?
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (client.run, before, scope),
                ).fetchone()
                if row is not None:
                    events.append({"kind": "delegation.refused", "seq": row[0], "payload": decode(row[1])})
            return events
    except (OSError, ValueError, sqlite3.Error):
        # Continue with live native facts when an older runtime or busy journal cannot replay.
        return []
