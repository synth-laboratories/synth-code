# MCP servers

## Control Synth Code headlessly

Run `synth-code serve` in the workspace to start or reuse its local daemon. The command prints
a JSON readiness receipt. For a process supervisor, use `synth-code serve --foreground`;
the native daemon owns the process and exits when the supervisor stops it. Session clients
can connect and disconnect independently. Both modes use the workspace’s existing private
Unix sockets and journal. To open the terminal on the same run, use `synth-code attach`
with the same global workspace and run options.

Configure a local MCP client to launch `synth-code mcp serve` over stdio. By default it
uses the current directory and run `main`. Here is a client configuration for that case:

```json
{
  "mcpServers": {
    "synth-code": {
      "command": "synth-code",
      "args": ["--run", "main", "mcp", "serve"]
    }
  }
}
```

Set the client's working directory to the intended workspace or pass the absolute directory
with the global `--workspace` option. Each MCP connection binds to one run. An owner connection
can bootstrap a missing server. A viewer connects to an existing server using the global
`--viewer-key` option and an issued key file. Viewer tools expose the journal and Glyph
source snapshots permitted by that grant. Owner connections can send messages to the agent, change
the session and its settings, and refuse effects. Give that configuration only to clients you trust
to act for you.

A connected client does not approve effects until you allow it. You answer in Synth Code. To let
clients approve what this run's agent asks for, run `synth-code --run main mcp approvals on` in a
terminal and confirm. `off` takes it back from the next decision on. `/mcp` in the terminal,
`synth-code --run main mcp approvals` and `session_info` show the setting. It holds for one run of
one workspace. An effect that a client proposed itself always waits for you.

| Task | MCP interface |
| --- | --- |
| Identify the run and server | `session_info` |
| Inspect current state | `session_state` or the `synth://session/state` resource |
| Read the transcript, agents, or panels | `session_history`, `active_nodes`, `session_panels` |
| Inspect the evidence in a mounted Glyph view | Pass its source and view IDs to `source_snapshot` |
| Follow the journal across disconnects | Call `session_events` with the last consumed sequence as `after`. Set `wait_ms` up to 8000 to wait for new events. |
| Send a prompt and follow its result | `send_message` with a stable `input_id`, then `input_result` |
| Intervene in a turn | `steer_turn`, `cancel_turn` |
| Review and refuse effects | `pending_approvals`, then `decide_effect` with the reviewed digest. It approves only while you allow it. |
| Invoke another native operation | `session_command` with its wire operation name and argument object. Use `execute` with an approved effect ID to apply it. Your settings, models and folders are refused with `person_command_required`. |

Journal sequence numbers and Glyph source cursors belong to their respective streams.
Closing an MCP client leaves the daemon and the run available for another client.

## Inspect Glyph Studio panels

An owner connection discovers live panels opened by `synth-code rex-view studio` with the
same workspace, run, and state directory. Use `glyph_panels_list` to find panel IDs,
`glyph_panel_snapshot` to read a rendered view, and `glyph_panel_set_params` or
`glyph_panel_step` to change that panel's cursor and display state.

For a panel launched with a custom `--control-sock`, add
`--glyph-panel PANEL_ID=/absolute/socket/path` after `mcp serve`. Use the `panel_id`
and `control_sock` fields from the Studio JSON receipt. Repeat the option to select
multiple sockets. When supplied, this list is the only set of panels that connection exposes.

## Search saved runs from Python

`LocalIndex` reads one research log or Hillclimb ledger in your project. It is the reader behind
Local Index, so its citations are the ones the agent's tools give. It works offline and writes
nothing.

```python
from pathlib import Path

from synth_code_plugins.hillclimb.local_index import LocalIndex, source

project = Path("/path/to/your/project")
log = source(project, "research_log", "research_log.jsonl", "craftax-1")
index = LocalIndex(project, lambda: log | {"generation": "python"})
for hit in index.search("dead end"):
    print(hit["ref"]["citation"], index.open(hit["ref"])["record"]["title"])
```

`craftax-1` is the run that wrote the log. For a ledger, pass `"ledger"` and its path, and no run.
A search without a match returns an empty list. A missing file, or a reference whose text has
changed since, raises `IndexRefused` with `source_missing` or `source_changed` as its `code`.

## Use external MCP servers

Synth Code can use tools from MCP servers. Linear is the first curated server. You add a server once for your user account, sign in once, and then turn it on in each workspace where the agent should use it.

## Add a local server

```sh
synth-code mcp add --id notes --write ~/notes --stdio /path/to/server
```

A local server runs in a sandbox. It reads your files except the ones that hold sign-ins, and has no
network. It changes files only in its own temporary folder, which is removed when it stops, and in
each folder you name with `--write`. The answer to `add`, `enable` and `synth-code mcp list` shows
those folders. A server added before v0.0.7 that has to change other files, for example a download
cache, needs to be added again with `--write`.

`--no-sandbox` lets a server do everything you can do. Use it only for a server you wrote yourself.

## Connect Linear

```sh
synth-code mcp add linear      # saves the server for your user
synth-code mcp login linear    # opens a browser to sign in to Linear
```

In the terminal, `/mcp` opens a picker of your servers. Each row shows whether you are signed in, how many tools the server offers, and whether this workspace has it on. A row marked **enabled in repo · not trusted** is a server the workspace's `synth-code.toml` turns on that you have not trusted here yet; the agent can't use it until you choose `enable`. Use ↑↓ to choose a server and ←→ to choose an action, then press Enter:

| Action | What it does |
| --- | --- |
| `login` | Signs in. The terminal steps aside while your browser finishes the sign-in, then comes back. |
| `tools` | Lists the server's tools and whether each one is a read or a write. |
| `enable` | Turns the server on for this workspace (for the core agent) and records that you trust it here. |
| `disable` | Turns it off for this workspace and drops your trust record. |
| `logout` | Deletes your saved sign-in for the server. |

You can also type the commands directly: `/mcp enable linear`, `/mcp tools linear`, and so on. `/login mcp linear` signs in from `/login`.

Turning a server on writes a table to the workspace's `synth-code.toml`:

```toml
[mcp.servers.linear]
roles = ["core"]
```

To narrow what the agent may call, add `tools.allow` or `tools.deny` lists under the same table.

Outside the terminal, `synth-code mcp enable linear` and `synth-code mcp disable linear` do the same in the current directory (or pass `--workspace DIR`).

## Repositories and trust

A repository can't add a server or sign you in: servers and sign-ins live in your user directory. A repository can commit a `synth-code.toml` that names a server, but that alone does not turn the server on. Synth Code uses a server in a workspace only when the workspace's `synth-code.toml` enables it **and** you have trusted it there yourself.

`/mcp enable` (or `synth-code mcp enable`) writes that trust to `~/.synth-code/mcp/trust.json`, readable only by you. Each record names the workspace's real path, the server and the server's URL. Trust doesn't carry over to another checkout of the same repository, and if the server's URL changes you are asked again. Until then, the agent's calls to that server are refused with `mcp_workspace_untrusted`, and the run continues without it.

## Reads and writes

Synth Code keeps its own read/write table for each curated server, so it does not rely on a server describing its own tools.

- **Reads run without asking you.** Listing or reading issues, for example, runs as soon as the agent calls it. The words of the request leave your machine and go to the server.
- **A read with a lot to say asks first.** When a read to a server elsewhere carries text that looks like a key or a password, or more than 1,024 bytes of text, you get an approval card with the exact text. Side agents and scripts are refused with `mcp_text_needs_approval`. This catches an accident or a crude attempt. It can't see a secret in ordinary words, or one that is sent in small parts. A server that runs on your machine is not checked.
- **Writes always ask.** Creating, updating or deleting anything shows an approval card with the server, the tool and the exact arguments. Nothing is written until you approve it.
- A tool that Synth Code can't classify is treated as a write.

## Scripts over reads (`mcp_run`)

To answer a question that needs several reads, such as "which of my open issues have no estimate", the agent can write a short Python script instead of calling tools one at a time. In the script, the server's read tools are plain functions:

```python
issues = linear.list_issues(team="SYN", limit=50)
print(len(issues), "open issues")
```

- **Reads only.** Only tools Synth Code classifies as reads, and that this workspace allows, are functions. A script that tries a write is stopped with `mcp_run_write_refused`; writes still go through an approval card.
- **Sandboxed.** The script runs in a separate process with no network, no access to your files, and no credentials. Synth Code makes each call on the script's behalf and checks the workspace's grants and your trust record on every call.
- **Bounded.** A script gets 30 seconds of wall time, 10 seconds of CPU and 20 tool calls. Past those it is stopped with `mcp_run_timeout` or `mcp_run_call_limit`. If the script raises, the agent sees `mcp_run_script_error` with the exception and a short traceback.
- **Only printed output returns.** The tool results stay inside the script. The agent sees what the script prints (up to 16 KiB; anything longer is saved to a file readable only by you) and the number of calls it made.

## Sign-in and logout

Sign-in uses OAuth with PKCE in your browser. Your tokens stay on this machine in `~/.synth-code/mcp/credentials/`, readable only by you. They never go into the run journal, into a model request, or to Synth.

`/mcp` → `logout` (or `synth-code mcp logout linear`) deletes the saved tokens. `synth-code mcp remove linear` also deletes the server entry.

## Unattended runs

A run with no one at the terminal never opens a browser. If a server needs you to sign in again, the tool call is refused with `mcp_auth_required`, and the run continues without that server. Sign in again from `/mcp` or with `synth-code mcp login linear`.
