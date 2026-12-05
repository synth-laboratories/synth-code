"""Command line and return-to-run terminal for Synth Code."""

import argparse
import json
import os
import shlex
import sys
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from uuid import uuid4

from .client import Client, bound_workspace
from .edition import (
    FEATURE_COMMANDS,
    FEATURE_SKILL_ACTIONS,
    EditionUnavailable,
    Feature,
    feature_available,
    require_feature,
    require_skill_action,
)
from . import approvals, history
from .operator import preview
from .runtime_refusal import RuntimeUnreachable
from .synth_extra import SynthExtraMissing
from .session import connect, edit, message, starter, state_for, validate_message
from .terminal import terminal
from .view import WorkspaceViewBusy, run_curses, workspace_view


# CLI commands that need the optional ``synth`` extra, keyed to the module it provides.
_SYNTH_EXTRA_MODULES = {
    "account": "synth_ai",
    "login": "synth_ai",
    "logout": "synth_ai",
}


def require_synth_extra(op):
    """Refuse a command whose ``synth`` extra module is not installed, naming the extra."""
    module = _SYNTH_EXTRA_MODULES.get(op)
    if module is not None and find_spec(module) is None:
        raise SynthExtraMissing(op)


def _view_command(
    launcher, workspace, client, *, explicit_state, opened_workspace, view
):
    command = list(launcher or [str(Path(sys.argv[0]).absolute())])
    command.extend(["--workspace", str(workspace), "--run", client.run])
    if explicit_state:
        command.extend(["--state", str(client.state)])
    command.extend(["--wire-version", str(client.version)])
    if not opened_workspace:
        command.append("attach")
    if view is not None and (not opened_workspace or view != "main"):
        if opened_workspace:
            command.append("open")
        command.extend(["--view", view])
    return command


class _ProductVersion(argparse.Action):
    """Print the installed product version and release channel, then exit."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, argparse.SUPPRESS, nargs=0, default=argparse.SUPPRESS)

    def __call__(self, parser, namespace, values, option_string=None):
        from .native import NativeRuntimeRefused, version_line

        try:
            line = version_line()
        except NativeRuntimeRefused as refusal:
            parser.exit(1, f"{refusal}\n")
        print(line)
        parser.exit(0)


def main(*, launcher=None):
    try:
        return _main(launcher=launcher)
    except EditionUnavailable as refusal:
        error = {"code": refusal.code, "feature": refusal.feature.value, "detail": str(refusal)}
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except RuntimeUnreachable as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except approvals.ApprovalsUnavailable as refusal:
        cause = refusal.cause
        error = (cause.payload() if isinstance(cause, RuntimeUnreachable)
                 else {"code": refusal.code, "detail": str(refusal)})
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except SynthExtraMissing as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except Exception as failure:
        from .account_refusal import account_refusal

        refusal = account_refusal(failure)
        if refusal is None:
            raise
        print(json.dumps({"error": refusal}), file=sys.stderr)
        raise SystemExit(2) from failure


def _global_options() -> argparse.ArgumentParser:
    """Top-level options that take a value, shared by the parser and the command probe."""
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--state", type=Path)
    options.add_argument("--workspace", type=Path, default=Path.cwd())
    options.add_argument("--run", default="main")
    options.add_argument("--wire-version", dest="version", type=int, default=2)
    options.add_argument("--resume", dest="resume_view", metavar="VIEW")
    options.add_argument("--viewer-key", type=Path)
    return options


def _omitted_commands() -> frozenset[str]:
    return frozenset(
        name for name, feature in FEATURE_COMMANDS.items() if not feature_available(feature)
    )


def _refuse_omitted_command(argv, omitted) -> None:
    """Refuse typed when the command names a feature this edition omits.

    Runs before the full parser, which does not register omitted commands, and before
    any import of the feature's modules.
    """
    probe = argparse.ArgumentParser(parents=[_global_options()], add_help=False)
    probe.add_argument("op", nargs="?")
    probe.add_argument("verb", nargs="?")
    parsed = probe.parse_known_args(argv)[0]
    if parsed.op in omitted:
        raise EditionUnavailable(FEATURE_COMMANDS[parsed.op])
    if parsed.op == "skill":
        require_skill_action(parsed.verb)


def _main(*, launcher):
    omitted = _omitted_commands()
    _refuse_omitted_command(sys.argv[1:], omitted)
    parser = argparse.ArgumentParser(parents=[_global_options()])
    parser.add_argument("--version", action=_ProductVersion)
    subs = parser.add_subparsers(dest="op")
    opened = subs.add_parser("open")
    opened.add_argument("--view", default="main")
    opened.add_argument("--prompt", help="Send an initial message to Core")
    attach = subs.add_parser("attach")
    attach.add_argument("--view")
    attach.add_argument("--event", type=int)
    source_feed = subs.add_parser("source-feed")
    source_feed.add_argument("plugin")
    source_feed.add_argument("source")
    source_feed.add_argument("--endpoint")
    source_feed.add_argument("--turn")
    source_feed.add_argument("--tool-id")
    source_view = subs.add_parser("source-view")
    source_view.add_argument("--source", required=True)
    source_view.add_argument("--view", required=True)
    for op in ("start", "describe"):
        subs.add_parser(op)
    for op in ("trace", "inspect"):
        sub = subs.add_parser(op)
        sub.add_argument("--after", type=int, default=0)
    archive = subs.add_parser("convert-v1-history", help="Save a read-only HTML transcript of a legacy run")
    archive.add_argument("destination", type=Path)
    public_archive = subs.add_parser(
        "convert-v0.01-history", help="Save a read-only HTML transcript of a public v0.01 store"
    )
    public_archive.add_argument("store", type=Path)
    public_archive.add_argument("destination", type=Path)
    sub = subs.add_parser("propose")
    for key in ("effect", "name", "content"):
        sub.add_argument(key)
    sub.add_argument("--before")
    sub.add_argument(
        "--action", choices=["create", "replace", "count_bytes"], default="create"
    )
    subs.add_parser("read").add_argument("name")
    sub = subs.add_parser("search")
    sub.add_argument("name")
    sub.add_argument("query")
    subs.add_parser("approvals").add_argument("--json", action="store_true")
    sub = subs.add_parser("approve")
    sub.add_argument("effect")
    sub.add_argument("digest")
    subs.add_parser("execute").add_argument("effect")
    sub = subs.add_parser("record")
    for key in ("id", "kind", "summary"):
        sub.add_argument(key)
    sub.add_argument("cause", type=int)
    sub = subs.add_parser("configure")
    sub.add_argument("profile", type=Path)
    sub = subs.add_parser("turn")
    sub.add_argument("id")
    sub.add_argument("role")
    sub.add_argument("cause", type=int)
    sub = subs.add_parser("assess")
    sub.add_argument("id")
    sub.add_argument("constraint", type=int)
    sub.add_argument("pair", type=Path)
    sub = subs.add_parser("skills")
    sub.add_argument("skill_workspace", type=Path)
    sub.add_argument("--rex", action="store_true")
    sub = subs.add_parser("swarm-start")
    sub.add_argument("id")
    sub.add_argument("cause", type=int)
    sub.add_argument("ceiling")
    sub.add_argument("question")
    sub = subs.add_parser("swarm-result")
    sub.add_argument("remote_run")
    sub = subs.add_parser("index")
    sub.add_argument("arguments", type=Path)
    sub.add_argument("--id")
    sub.add_argument("--cause", type=int, default=1)
    subs.add_parser("account")
    login = subs.add_parser("login")
    login.add_argument("--device", action="store_true")
    login.add_argument(
        "--with-inkling",
        action="store_true",
        help="Authorize a bounded Inkling session",
    )
    if feature_available(Feature.INDEX):
        login.add_argument(
            "--with-index",
            action="store_true",
            help="Request Index read and search access",
        )
    login.add_argument("--ceiling-micros", type=int, default=50_000)
    login.add_argument(
        "--allow-paid",
        action="store_true",
        help="Allow paid or non-Free plan funding for Inkling",
    )
    login.add_argument(
        "--renew",
        action="store_true",
        help="Renew OAuth consent and inference lease",
    )
    subs.add_parser("html")
    for verb in ("logout", "snapshot", "export", "rpc"):
        subs.add_parser(verb)
    for verb in ("ask", "edit", "create"):
        sub = subs.add_parser(verb)
        sub.add_argument("subject")
        sub.add_argument("text")
        sub.add_argument("--id")
    sub = subs.add_parser("skill")
    sub.add_argument(
        "verb",
        choices=tuple(
            verb
            for verb in ("show", "read", "list", "search", "setup", "preview", "pin", "unpin")
            if verb not in FEATURE_SKILL_ACTIONS or feature_available(FEATURE_SKILL_ACTIONS[verb])
        ),
    )
    sub.add_argument("name", nargs="?")
    sub = subs.add_parser("note")
    for key in ("kind", "scope", "key"):
        sub.add_argument(key)
    sub.add_argument("expected", type=int)
    sub.add_argument("text")
    sub.add_argument("--id")
    sub = subs.add_parser("documents")
    sub.add_argument("scope")
    sub.add_argument("--id")
    sub.add_argument("--revision", type=int)
    sub.add_argument("--after", default="")
    sub = subs.add_parser("query")
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--actor")
    sub.add_argument("--turn")
    sub.add_argument("--cause", type=int)
    sub.add_argument("--until", type=int)
    for verb in ("preview", "cancel", "resume-provider"):
        subs.add_parser(verb).add_argument("subject")
    sub = subs.add_parser("iterate")
    sub.add_argument("game", choices=("nethack", "craftax_classic", "craftax_full"))
    sub.add_argument("arm", choices=("core", "pair"))
    sub.add_argument("id")
    sub.add_argument("filename")
    sub.add_argument("policy_sha")
    sub.add_argument("public_summary", type=Path)
    sub = subs.add_parser("end")
    sub.add_argument("id")
    sub.add_argument("--cancel", action="store_true")
    sub = subs.add_parser("rex")
    sub.add_argument("seq", type=int)
    sub.add_argument("--session", required=True)
    sub.add_argument("--block", required=True)
    rex_view = subs.add_parser("rex-view").add_subparsers(dest="action", required=True)
    rex_open = rex_view.add_parser("open")
    for field in ("effect_id", "source_id", "view_id", "session_id", "parent_block_id", "expected_label"):
        rex_open.add_argument(field)
    for action in ("lookup", "close"):
        rex_view.add_parser(action).add_argument("effect_id")
    sub = subs.add_parser("steer")
    sub.add_argument("id")
    sub.add_argument("message")
    sub.add_argument("--operation", default=None)
    sub = subs.add_parser("deny")
    sub.add_argument("effect")
    sub.add_argument("digest")
    sub = subs.add_parser("spawn")
    for field in ("id", "parent", "kind", "goal"):
        sub.add_argument(field)
    sub = subs.add_parser("close")
    sub.add_argument("id")
    sub.add_argument("result")
    sub.add_argument("--cancel", action="store_true")
    sub = subs.add_parser("publish")
    sub.add_argument("notebook")
    sub.add_argument("cursor", type=int)
    for verb in ("artifact", "share", "unshare", "swarm-file"):
        subs.add_parser(verb).add_argument("seq", type=int)
    # Research commands exist only where the edition ships them; elsewhere argparse
    # reports them as unknown choices.
    research = require_feature(Feature.RESEARCH) if feature_available(Feature.RESEARCH) else None
    if research is not None:
        research.parsers(subs)
    for verb in ("composition", "resume"):
        subs.add_parser(verb)
    sub = subs.add_parser("follow")
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--until", type=int)
    sub = subs.add_parser("checkpoint")
    sub.add_argument("id")
    sub.add_argument("through", type=int)
    sub.add_argument("summary")
    sub = subs.add_parser("viewer")
    sub.add_argument("id")
    sub.add_argument("file", type=Path)
    sub.add_argument("--revoke", action="store_true")
    sub = subs.add_parser("diagnostics")
    sub.add_argument("directory", type=Path)
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--ttl", type=int, default=3600)
    sub = subs.add_parser("purge-diagnostics")
    sub.add_argument("directory", type=Path)
    # Commands whose feature this edition omits are not registered, so neither usage,
    # choices nor help names them; _refuse_omitted_command already refused them typed.
    for name in omitted:
        del subs.choices[name]
    args = vars(parser.parse_args())
    prompt = args.pop("prompt", None)
    if prompt is not None:
        try:
            validate_message(prompt)
        except ValueError as error:
            parser.error(f"--prompt: {error}")
    viewer_key = args.pop("viewer_key")
    workspace = args.pop("workspace").resolve()
    state = args.pop("state")
    client = Client(
        state.resolve() if state else state_for(workspace),
        args.pop("run"),
        args.pop("version"),
        viewer_key.read_text().strip() if viewer_key else None,
    )
    resume_view = args.pop("resume_view")
    op = args.pop("op")
    if resume_view is not None:
        if op is not None:
            raise ValueError("--resume requires no subcommand")
        args["view"] = resume_view
        op = "attach"
    op = op or "open"
    if client.viewer is not None and op not in (
        "rpc",
        "follow",
        "query",
        "export",
        "html",
        "panel",
        "source-view",
    ):
        raise ValueError("Viewer scope is read-only")
    require_synth_extra(op)
    if op == "source-feed":
        from .pack_source import attach_source

        with client:
            attach_source(client, **args)
        return
    if op == "source-view":
        from .source_view import open_source_view

        with client:
            open_source_view(client, args["source"], args["view"])
        return
    if op == "convert-v1-history":
        from .legacy_history import convert

        archive = convert(client.state / "journal.sqlite", client.run, args["destination"])
        print(json.dumps({"rows": archive.rows, "unreadable": archive.unreadable}))
        return
    if op == "convert-v0.01-history":
        from .v001_history import V001Refusal, convert_v001

        try:
            public = convert_v001(args["store"], args["destination"])
        except V001Refusal as refusal:
            print(json.dumps({"error": {"code": refusal.code.value, "detail": refusal.detail}}), file=sys.stderr)
            raise SystemExit(2) from refusal
        print(json.dumps({
            "rows": public.rows,
            "unreadable": public.unreadable,
            "unsupported": [
                {"stream": r.stream, "sequence": r.sequence, "reason": r.reason.value, "label": r.label}
                for r in public.unsupported
            ],
        }))
        return
    if research is not None and op in research.COMMANDS:
        result = research.run(client, op, args)
        print(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "follow":
        from .stream import follow

        for row in follow(client, **args):
            print(json.dumps(row), flush=True)
        return
    if op == "viewer":
        from .stream import viewer

        print(json.dumps(viewer(client, args["id"], args["file"], args["revoke"])))
        return
    if op == "diagnostics":
        from .stream import diagnostic

        print(
            json.dumps(
                diagnostic(client, args["directory"], args["after"], args["ttl"])
            )
        )
        return
    if op == "purge-diagnostics":
        from .stream import purge

        print(json.dumps({"removed": purge(args["directory"])}))
        return
    opened_workspace = op == "open"
    if op == "open" or (op in ("ask", "edit", "create", "start") and not state):
        connect(client, workspace, starter())
        if op == "open":
            op = "attach"
            args.setdefault("view", "main")
    if op in ("ask", "edit", "create"):
        result = (
            message(client, args["subject"], args["text"], args["id"])
            if op == "ask"
            else edit(
                client,
                args["id"] or uuid4().hex,
                args["subject"],
                args["text"],
                create=op == "create",
            )
        )
        print(json.dumps(result))
        return
    if op == "note":
        from .session import revise

        print(
            json.dumps(
                revise(
                    client,
                    args["kind"],
                    args["scope"],
                    args["key"],
                    args["expected"],
                    args["text"],
                    args["id"],
                )
            )
        )
        return
    if op == "skill":
        from .skills import RexUnavailable, action

        try:
            result = action(client, args["verb"], args["name"], workspace)
        except RexUnavailable as refusal:
            error = {"code": refusal.code, "stage": refusal.stage, "detail": str(refusal)}
            print(json.dumps({"error": error}), file=sys.stderr)
            raise SystemExit(2) from refusal
        print(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "rpc":
        from .stdio import serve

        serve(client, sys.stdin.buffer, sys.stdout)
        return
    if op in ("query", "export"):
        from .history import export, query

        for row in query(client, **args) if op == "query" else export(client):
            print(json.dumps(row))
        return
    if op == "iterate":
        iteration = require_feature(Feature.ITERATION).iteration
        print(
            json.dumps(
                iteration(
                    client,
                    args["game"],
                    args["arm"],
                    args["id"],
                    args["filename"],
                    args["policy_sha"],
                    args["public_summary"].read_bytes(),
                )
            )
        )
        return
    if op == "rex-view":
        from .rex_view import custody

        print(json.dumps(custody(client, **args)))
        return
    if op == "rex":
        from .rex_view import show

        print(json.dumps(show(client, **args)))
        return
    if op == "publish":
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        print(json.dumps(artifacts.publish(client, **args)))
        return
    if op in ("share", "unshare"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        print(json.dumps(artifacts.share(client, args["seq"], revoke=op == "unshare")))
        return
    if op == "swarm-file":
        print(require_feature(Feature.HOSTED_SERVICES).swarm_file(client, args["seq"]))
        return
    if op == "artifact":
        print(require_feature(Feature.HOSTED_ARTIFACTS).fetch(client, args["seq"]))
        return
    if op == "preview":
        print(preview(client, args["subject"]))
        return
    if op == "approvals":
        data = approvals.listing(client, history.events(client))
        print(json.dumps(data) if args["json"] else approvals.format_listing(data))
        return
    if op == "cancel":
        args = {"id": args["subject"]}
    if op == "steer":
        args["operation"] = args["operation"] or uuid4().hex
    if op == "resume-provider":
        op = "resume_provider"
        args = {"provider": args["subject"]}
    if op == "logout":
        from .account import lifecycle

        print(json.dumps(lifecycle("logout")))
        return
    if op == "search":
        file = client.send("read", name=args["name"])
        print(
            json.dumps(
                {
                    "sha256": file["sha256"],
                    "lines": [
                        i
                        for i, line in enumerate(file["content"].splitlines(), 1)
                        if args["query"] in line
                    ],
                }
            )
        )
        return
    if op == "index":
        import asyncio

        index = require_feature(Feature.INDEX)
        lookup, remember = index.lookup, index.remember
        print(
            json.dumps(
                asyncio.run(
                    remember(
                        client,
                        json.loads(args["arguments"].read_text()),
                        args["id"],
                        args["cause"],
                    )
                    if args["id"]
                    else lookup(json.loads(args["arguments"].read_text()))
                )
            )
        )
        return
    if op == "account":
        if feature_available(Feature.HOSTED_SERVICES):
            status = require_feature(Feature.HOSTED_SERVICES).account_status()
        else:
            from .account import account_status

            status = account_status()
        print(json.dumps(status))
        return
    if op == "login":
        from .account import lifecycle

        print(
            json.dumps(
                lifecycle(
                    "login",
                    device=args["device"],
                    account_only=not args["with_inkling"],
                    ceiling_micros=args["ceiling_micros"],
                    allow_paid=args["allow_paid"],
                    renew=args["renew"],
                    with_index=args.get("with_index", False),
                )
            )
        )
        return
    if op == "swarm-start":
        identity = args.pop("id")
        seq = client.send(
            "record",
            id=identity + "-request",
            kind="swarms.request",
            cause=args.pop("cause"),
            summary=json.dumps(args, sort_keys=True),
        )
        print(
            json.dumps(
                client.send(
                    "turn", id=identity, role="swarm-dispatch", cause=seq["seq"]
                )
            )
        )
        return
    if op == "swarm-result":
        services = require_feature(Feature.HOSTED_SERVICES)
        print(json.dumps(services.remember_result(client, args["remote_run"])))
        return
    if op == "skills":
        from .skills import setup

        print(json.dumps(setup(args["skill_workspace"], args["rex"])))
        return
    if op == "html":
        from .report import report

        events = []
        while page := client.page(events[-1]["seq"] if events else 0):
            events.extend(page)
        print(report(events))
        return
    for field in ("profile", "pair"):
        if field in args:
            args[field] = json.loads(args[field].read_text())
    if op == "attach":
        workspace = bound_workspace(client)
        os.environ.setdefault("ESCDELAY", "25")
        while True:
            reload_state = {}
            try:
                with workspace_view(client.state, client.run, args["view"]) as (
                    saved,
                    save,
                ):
                    if args.get("event") is not None:
                        at = args["event"]
                        client.event(at)
                        saved = saved | {"event": at, "detail_offset": 0}
                    def save_for_reload(fields, retained=reload_state):
                        if args["view"] is None:
                            retained.update(fields)
                        save(fields)

                    next_run = run_curses(
                        partial(terminal, prompt=prompt, development=launcher is not None),
                        client, saved, save_for_reload, workspace,
                        mouse=True,
                        state_dir=client.state,
                    )
            except WorkspaceViewBusy as exc:
                command = _view_command(
                    launcher,
                    workspace,
                    client,
                    explicit_state=state is not None,
                    opened_workspace=opened_workspace,
                    view=f"terminal-{uuid4().hex[:12]}",
                )
                if args.get("event") is not None:
                    command.extend(["--event", str(args["event"])])
                raise SystemExit(
                    f"{exc} Return to the original terminal or open a separate view:\n"
                    f"{shlex.join(command)}"
                ) from exc
            from .terminal_surfaces import TerminalExit

            if next_run is TerminalExit.RELOAD:
                client.close()
                view = args["view"]
                if view is None:
                    view = f"terminal-{uuid4().hex[:12]}"
                    with workspace_view(client.state, client.run, view) as (_, save_reload):
                        save_reload(reload_state)
                command = list(launcher or [str(Path(sys.argv[0]).absolute())])
                command.extend([
                    "--workspace", str(workspace), "--state", str(client.state),
                    "--run", client.run, "--wire-version", str(client.version),
                    "--resume", view,
                ])
                os.execvp(command[0], command)
            if next_run is None:
                command = _view_command(
                    launcher,
                    workspace,
                    client,
                    explicit_state=state is not None,
                    opened_workspace=opened_workspace,
                    view=args["view"],
                )
                print(f"Resume this session:\n{shlex.join(command)}")
                return
            args["event"] = None
            client = Client(client.state, next_run, client.version)
            prompt = None
    result = (
        client.page(args["after"])
        if op == "inspect"
        else client.send(op, **args)
    )
    print(json.dumps(result, ensure_ascii=True))
