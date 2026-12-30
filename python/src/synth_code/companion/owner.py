"""Owner operations reused by the CLI, terminal, and local app."""
from __future__ import annotations

from . import (
    CONTEXT_OPERATIONS,
    MEASUREMENT,
    MEASUREMENT_OPERATIONS,
    SOURCE_CONTEXT,
    catalog,
    codex_turn_view,
    codex_turns,
    decision_outcomes,
    evidence,
    foreground,
    harbor_pair,
    index_setup,
    manager,
    memory,
    pairing,
    panels,
    preferences,
    questions,
    readiness,
    registration,
    review_context,
    study,
)
from .state import Session, summarize
from .storage import Local, key

if SOURCE_CONTEXT:
    from . import guidance, intent, priorities


def _selection(session, head, data):
    current = data.get("selected", {})
    if not current:
        return None
    if current.get("epoch") != head.epoch:
        return {"status": "stale"}
    try:
        evidence.open_ref(session.local, current["ref"])
    except (ValueError, OSError):
        return {"status": "unavailable"}
    return {"status": "current", "ref": current["ref"], "case": data.get("case"),
            "decision": data.get("decisions", {}).get(key(current["ref"]))}


def snapshot(session: Session, owner, *, surface=None):
    client = session.client
    bound = client.companion("status")
    progress = summarize(client, owner, bound)
    result = {"run": client.run, "project": session.local.project, "binding": bound, **progress}
    if bound.get("status") in {"revoked", "paused"}:
        return result | {"epoch": None, "selection": None, "views": [], "questions": []}
    head, data = session.snapshot()
    manager = questions.manage(session)
    reports = []
    for name, placement in data.get("blocks", {}).items():
        if not surface or placement["target"] == surface:
            reports.append(panels.inspect(session, name))
    end, _ = session.snapshot()
    if end.epoch != head.epoch or end.revision != head.revision:
        raise ValueError("snapshot_changed")
    try:
        gate = intent.window_gate(session, head) if SOURCE_CONTEXT and surface == "floating" else None
    except (OSError, ValueError, KeyError, TypeError):
        gate = None
    turns = codex_turn_view.frame(session, data, cursor=progress["cursor"], checkpoint=bound.get("checkpoint_seq") or 0)
    if turns is not None:
        result["codex_turns"] = turns
    return result | {"epoch": head.epoch, "session": head.scope, "revision": head.revision,
                     "observation_gate": gate,
                     "selection": _selection(session, head, data), "views": reports,
                     "search": panels.search_panel(head, data),
                     **{k: manager[k] for k in ("questions", "waiting", "deferred", "blocked_tasks", "continuing_tasks")},
                     "submissions": foreground.recent(session), "preferences": preferences.current(session, head, data)}


def _stop(session, owner, *, turn, epoch):
    head, _ = session.snapshot()
    if head.epoch != epoch or not any(
        row["turn"] == turn and row["phase"] in {"running", "awaiting_approval"}
        for row in owner.get("side_activity", ())
    ):
        raise ValueError("turn_not_active")
    return session.client.send("cancel", id=turn)


def _act(session, owner, action, args):
    local, client = session.local, session.client
    if action == "snapshot":
        return snapshot(session, owner, **args)
    if action == "status":
        return client.companion("status")
    if action == "stop":
        return _stop(session, owner, **args)
    if action in {"keys", "keys-refresh"}:
        return readiness.inspect(local, refresh=action == "keys-refresh")
    if action in {"outbox", "citation"}:
        model = pairing.Outbox if action == "outbox" else pairing.Citation
        return pairing.inspect_outbox(local, model.model_validate(args))
    if action == "usage":
        return readiness.steps(client)
    if action == "reconcile":
        return readiness.reconcile(local, period=args.get("period", "current"))
    if action in {"plugins", "experimental"}:
        return catalog.catalog(local, action == "experimental")
    if action == "plugin":
        return catalog.manage(local, **args)
    if action == "search":
        return {"hits": catalog.index(local).search(**args)}
    if action == "results":
        return evidence.return_to_results(session)
    if action == "compare":
        return evidence.register_pair(local, **args)
    if action == "compare-harbor":
        return harbor_pair.register(local, harbor_pair.Jobs.model_validate(args))
    if action == "open":
        return evidence.open_ref(local, args["ref"])
    if action == "show":
        return evidence.show(session, args["ref"], query=args.get("query"), peer=args.get("peer"),
                             expected=args.get("epoch"), limit=args.get("limit", 10))
    if action == "decide":
        return evidence.decision(session, **args)
    if action == "panels":
        from . import display

        return display.control(session, panels.Command.model_validate(args))
    if action == "pill":
        from ..surface_runtime import keep_pill

        keep_pill(client, args)
        return {"kept": "hide" not in args}
    if action == "present":
        return panels.present(session, **args)
    if action == "detach":
        return panels.detach(session, **args)
    if action == "ask":
        return questions.ask(session, questions.Ask.model_validate(args), caller="advisor")
    if action == "answer":
        return questions.answer(session, questions.Answer.model_validate(args))
    if action == "defer":
        return questions.defer(session, **args)
    if action in {"manager-agents", "manager-confirm"}:
        from . import team

        if action == "manager-agents":
            return team.list_agents(session, team.Watch.model_validate(args))
        return team.confirm(session, team.Confirm.model_validate(args))
    if action == "manager-send":
        return manager.send(session, owner, manager.Draft.model_validate(args))
    if action == "manager-thread":
        return manager.thread(session, **args)
    if action == "manager":
        if any(type(args.get(k, False)) is not bool for k in ("take", "recap")):
            raise ValueError("invalid_schedule")
        return questions.manage(session, **args)
    if action == "answers":
        return questions.inbox(session, "task", args["task"])
    if action == "ack":
        return questions.acknowledge(session, "task", args["uid"], args["task"])
    if action == "submit":
        return foreground.prepare(session, foreground.Submission.model_validate(args))
    if action == "submitted":
        return foreground.delivered(session, foreground.Complete.model_validate(args))
    if action == "window-review":
        return intent.window_review(session, intent.WindowReview.model_validate(args))
    if action == "priority":
        return priorities.review(session)
    if action == "priority-edit":
        return priorities.override(session, priorities.Override.model_validate(args))
    if action == "priority-prompt":
        return priorities.claim(session, **args)
    if action == "guidance-preview":
        return guidance.preview(session, guidance.Selection.model_validate(args))
    if action == "guidance-permit":
        return guidance.permit(session, guidance.Selection.model_validate(args["selection"]), args["confirmation"])
    if action == "preferences":
        preferences.adopt_session_settings(session)
        return preferences.current(session, interaction=args.get("interaction"))
    if action == "preference":
        preferences.adopt_session_settings(session)
        return preferences.choose(session, **args)
    if action == "measure":
        return study.measure(local, study.Trial.model_validate(args))
    if action == "study":
        return study.report(local) | {"sessions": decision_outcomes.report(local)}
    if action == "outcome":
        request = decision_outcomes.Settle.model_validate(args, strict=False)
        content = None if request.ref is None else evidence.open_ref(local, request.ref)
        return decision_outcomes.settle(local, request, content)
    if action == "history-preview":
        return review_context.preview(session, review_context.Review.model_validate(args))
    if action == "history-permit":
        return review_context.permit(session, review_context.Review.model_validate(args["review"]), args["confirmation"])
    if action == "plugin-context":
        return review_context.plugin(session, review_context.Selection.model_validate(args))
    if action == "history":
        return memory.configure(local, **args)
    if action == "edit-note":
        return memory.edit(local, **args)
    if action == "remember":
        return memory.remember(session, **args)
    if action == "recall":
        return memory.recall(local, **args)
    if action == "note":
        return memory.open_note(local, **args)
    raise ValueError("unknown_operation")


def execute(local: Local, action: str, args: dict):
    if local.client.viewer is not None:
        raise ValueError("owner_required")
    if not SOURCE_CONTEXT and (action in CONTEXT_OPERATIONS or action == "window-review"):
        raise ValueError("unsupported_operation")
    if not MEASUREMENT and action in MEASUREMENT_OPERATIONS:
        raise ValueError("unsupported_operation")
    # The Local Index grant is the owner's own file in this project's state; it needs no session.
    if action == "index-preview":
        return index_setup.preview(local, args)
    if action == "index-enable":
        return index_setup.enable(local, args)
    # Owner-local inspection and withdrawal remain available after disconnection.
    if action == "index-disable":
        return catalog.disable_index(local)
    if action == "withdraw":
        return evidence.revoke(local, args["ref"])
    if action == "history-withdraw":
        return review_context.withdraw(Session(local))
    if action == "history" and args.get("enabled") is False:
        return memory.configure(local, **args)
    if action == "edit-note" and args.get("action") in {"exclude", "forget", "erase_all"}:
        return memory.edit(local, **args)
    if action == "preference" and args.get("action") == preferences.PreferenceAction.MEASUREMENT_OFF:
        return preferences.change(local, **args)
    if action == "intent":
        return intent.inspect(Session(local))
    if action == "intent-edit":
        return intent.edit(Session(local), intent.Edit.model_validate(args))
    if action == "intent-choice":
        return intent.observe(Session(local), intent.Choice.model_validate(args))
    if action == "guidance-withdraw":
        return guidance.withdraw(Session(local), **args)
    if action == "install-preview":
        return registration.preview(local)
    if action == "install":
        return registration.install(local, args["confirmation"])
    if action == "manager-access":
        return manager.change_access(local, manager.Access.model_validate(args))
    if action == "manager-preview":
        return manager.preview(local, manager.Plan.model_validate(args))
    if action == "manager-start":
        return manager.start(local, manager.Start.model_validate(args))
    if action == "bind-preview":
        return pairing.preview(local, pairing.Agreement.model_validate(args))
    if action == "bind":
        return pairing.bind(local, pairing.Agreement.model_validate(args["agreement"]), args["confirmation"])
    if action == "codex-turns":
        return codex_turn_view.command(local, codex_turns.Change.model_validate(args))
    if action in {"disable", "enable", "disconnect"}:
        return pairing.lifecycle(local, action)
    if action == "uninstall":
        return registration.uninstall(local)
    revoked = pairing.revocation(local.get(local.binding_name))
    if revoked and action == "status":
        return revoked
    if revoked and action == "snapshot" and revoked["status"] != "revoked":
        raise ValueError("advisor_revocation_pending")
    owner = pairing.attach(local)
    return _act(Session(local), owner, action, args)
