"""Typed stdio agent tools for one explicitly bound Synth Code Rex block."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .limits import LIMITS
from .native import installed_runtime
from .research_jobs import Job
from .rex_lua import RexLuaRefused, _binding_path, _jobs, _read_binding, _select_trial
from .rex_protocol import OSC7577_TOKEN_ENV, scrub_osc7577_env
from .rex_view import _native_job_runner

# Values enter this fixed script as JSON data.
_PICK = "return rex.ui.pick{ title=rex.args.title, items=rex.args.items }"


async def _stop(process):
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            process.kill()
            await process.wait()


def pick_items(title, choices):
    """The Rex picker items for `choices`; refuses a title or choice set outside the caps."""
    if not 1 <= len(choices) <= LIMITS.rex_pick_choices_max or not all(
        1 <= len(value) <= LIMITS.rex_pick_choice_chars_max and value.isprintable()
        for value in [title, *choices]
    ):
        raise ValueError("Invalid Rex picker title or choices")
    return [{"id": str(index), "title": value} for index, value in enumerate(choices)]


def server(client, session, block):
    from mcp.server.fastmcp import FastMCP

    lease = _binding_path(session, block)
    initial = _read_binding(lease)
    workspace = Path(initial["workspace"])
    tunnels = {}
    opening = asyncio.Lock()

    def authorize():
        binding = _read_binding(lease)
        if (
            binding != initial
            or binding["state"] != str(client.state)
            or binding["run"] != client.run
        ):
            raise RexLuaRefused(
                "foreign_binding", "agent", "The active listener belongs to another run"
            )
        anchor = _native_job_runner(block)("anchor", client.state)
        if (anchor["session_id"], anchor["block_id"]) != (session, block):
            raise RexLuaRefused(
                "foreign_block", "agent", "Rex anchor no longer matches the listener"
            )

    authorize()

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            for process, _ in tunnels.values():
                await _stop(process)

    api = FastMCP("Synth Code Rex", lifespan=lifespan)

    @api.tool()
    def float_job(operation: str) -> dict:
        """Float a running research job owned by this Rex session."""
        authorize()
        return _jobs(
            client,
            workspace,
            session,
            block,
            {"action": "float_job", "operation": operation},
        )

    @api.tool()
    def open_evidence_pane(trial: str, revision: int) -> dict:
        """Inspect an immutable trial revision from this run."""
        authorize()
        return _select_trial(
            client, session, block, f"synth://trial/{client.run}/{trial}@rev={revision}"
        )

    @api.tool()
    async def prompt_pick(title: str, choices: list[str]) -> dict:
        """Ask the Rex operator to choose one supplied option."""
        authorize()
        items = pick_items(title, choices)
        process = await asyncio.create_subprocess_exec(
            "rex",
            "--autostart=false",
            "do",
            "-s",
            session,
            "-b",
            block,
            "-e",
            _PICK,
            "--args",
            json.dumps({"title": title, "items": items}),
            "--json",
            "--timeout=60s",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                key: value
                for key, value in os.environ.items()
                if key not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
            },
        )
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), 65)
        finally:
            await _stop(process)
        if process.returncode:
            raise RexLuaRefused(
                "picker_unavailable", "pick", "Rex could not complete the picker"
            )
        selected = json.loads(raw) if raw.strip() else None
        if selected is None:
            return {"choice": None}
        if selected not in [item["id"] for item in items]:
            raise ValueError("Unexpected Rex picker result")
        return {"choice": choices[int(selected)]}

    @api.tool()
    async def open_tunnel(operation: str) -> dict:
        """Forward a listening port from an owned job until this connection closes."""
        authorize()
        async with opening:
            running = _jobs(client, workspace, session, block, {"action": "jobs"})[
                "jobs"
            ]
            if operation not in [job["operation"] for job in running]:
                raise RexLuaRefused(
                    "foreign_job", "tunnel", "Expected an active job in this session"
                )
            for key in list(tunnels):
                if tunnels[key][0].returncode is not None:
                    del tunnels[key]
            if operation in tunnels:
                return {"url": tunnels[operation][1]}
            if len(tunnels) >= 8:
                raise ValueError("Eight session tunnels are already open")
            job = Job(client.state, client.run, workspace, operation)
            process = await asyncio.create_subprocess_exec(
                installed_runtime().path,
                "rex-job",
                "tunnel",
                job.directory,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=scrub_osc7577_env() | {"REX_BLOCK": block},
                limit=LIMITS.rex_tunnel_url_line_bytes_max,
            )
            try:
                url = (
                    (await asyncio.wait_for(process.stdout.readline(), 8))
                    .decode()
                    .strip()
                )
                endpoint = urlsplit(url)
                if endpoint.scheme != "http" or endpoint.hostname not in {
                    "localhost",
                    "127.0.0.1",
                    "::1",
                }:
                    raise ValueError(
                        "Rex tunnel did not return a loopback HTTP endpoint"
                    )
                tunnels[operation] = process, url
            finally:
                if operation not in tunnels:
                    await _stop(process)
            return {"url": url}

    return api
