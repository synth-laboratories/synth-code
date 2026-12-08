# MCP servers

Synth Code can use tools from MCP servers. Linear is the first curated server. You add a server once for your user account, sign in once, and then turn it on in each workspace where the agent should use it.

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

- **Reads run without asking you.** Listing or reading issues, for example, runs as soon as the agent calls it. The request still leaves your machine and goes to the server.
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
