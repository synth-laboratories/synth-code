# Data and network

Synth Code sends no automatic client telemetry or crash reports. This page lists every host it contacts and what it sends. For what you can decide, see [Stay in control of a project](SECURITY_GUIDE.md).

## Synth hosts

Synth Code contacts Synth hosts for sign-in, account checks, Inkling turns, and what you choose to share or send as feedback.

| Host | Used for |
| --- | --- |
| `api.usesynth.ai` | Synth sign-in, account status, balance, feedback, shared pages and packages |
| `mcp.usesynth.ai` | Synth OAuth sign-in |
| `shoal.usesynth.ai` | Inkling model inference |
| `www.usesynth.ai` | Installer and release files; the repository pages that the app opens in your browser |

All use HTTPS.

Synth records a successful new Synth Code OAuth sign-in with your account ID,
organization ID, time, and sign-in method. `/feedback MESSAGE` and
`synth-code feedback MESSAGE` send only the text you enter, a report ID, the
installed version, and your operating system (`macos`, `linux`, or `other`) to
`https://api.usesynth.ai/v1/synth-code/feedback` when you are signed in to Synth.
Reports contain no automatically attached transcripts, workspace files, or logs.

## What you share

Nothing is shared by itself. These are the ways to share, each at `https://api.usesynth.ai`:

| What you do | Address | What is sent | Who can see it |
| --- | --- | --- | --- |
| `synth-code publish`, `/publish` | `/v1/notebooks/ID/artifacts` | The page, notebook name, title and description | Your organization |
| `synth-code pin`, `/pin` | `/v1/notebooks/ID/artifacts` | The panel, its view state and trial receipt as a page | Your organization |
| `synth-code share` | `/v1/artifacts/ID/share` | A link to a page you published; the page itself is there already | Your organization |
| Repository in the app, if your build has it | `/v1/repository/pairs`, `/v1/repository/transfers/...` | First the size and SHA-256 of the package you chose, then the package | Anyone, once you publish it in the browser |
| `synth-code feedback`, `/feedback` | `/v1/synth-code/feedback` | Your message, report ID, version and operating system | The people at Synth |

Before content leaves, one check runs for all of them:

- A project set to No training or Local only shares nothing, and neither does one where you stopped Synth.
- A project or file in an off-limits folder is refused, and so is text that names a path in one.
- A scan for keys and passwords always runs. If it finds one, nothing is sent and you see the file and line, not the value.
- You see what is sent and who can see it, and say yes to exactly that. If it changes, you are asked again. `/feedback MESSAGE` in the terminal is its own yes, because the message is all you send.
- The share is noted on this Mac, so `/security` shows it.

The command line needs a terminal for this. An agent's command cannot share by making its own terminal: the sandbox keeps
it from your saved sign-in and from the running session (including in beta-only auto-approve mode). A program that you start yourself outside
the sandbox has your rights and is not stopped. The scan knows the shapes of keys. It
does not find every secret, and it cannot look into pictures or packed files; the card names those. What was sent cannot
be called back.

The research brief in the app, if your build has it, reads public items from `/v1/community/feed`. A paired community
agent sends its ID, its pairing secret and the ID of a public question to follow. Neither sends notebook text.

## Every address, and which check covers it

Two checks can stop your project's text. The **share check** is described above. The **model check** follows the
project's rule in `/security` and your yes for each model. Neither runs for an address that gets no project text.

Right before a model request of an agent or the notebook leaves, Synth Code takes out what has the shape of a key or a
sign-in, and a named password that looks random, and puts `[REDACTED:...]` in its place. `/security` and `/leak` show how many were taken
out, never the value. If this check breaks, nothing is sent. It misses secrets without a known shape: a password
made of letters or words only, such as `password = "correcthorsebattery"`, a password in a sentence, a key in a picture
or cut in parts, and personal data such as names and e-mail addresses. Now and then it takes out ordinary text that
looks random. It does not run for swarms, commands, connected tools or the hosted Index.

An agent that did not see a secret cannot write `[REDACTED:...]` over it: such a change of a file, a command that names
the files it changes, or a script is refused. A command can still change the file in another way.

## Packages that agents install

When an agent installs with pip, uv or npm, Synth Code asks `pypi.org` or `registry.npmjs.org` about each package that is
new in the project, before there is a card. It sends the package name, chosen by the agent, and nothing else. A name
that does not exist is refused. A package that is new in the project, a version younger than three days, an install
script, or a registry that does not answer waits for your yes, including with always-allow (and in beta-only auto-approve mode). The install then
runs in the command sandbox, without install scripts, and reaches that registry only.

This does not say that a package is good: an old and well known one can be bad too. You see the packages that are named,
not the further ones that a new package needs; those are held to the same age, except with a pip older than 26, and the
card says so. Plain commands with network that install are recognised in their usual forms: pip, uv and npm are sent to
the checked way, and npx, pnpm, yarn and others wait for your yes. An install inside a script, a Makefile or another
package manager, such as cargo or brew, is not recognised.

## If something got out

If something got out, `/leak` or `synth-code leak` lists what agents, the notebook, swarms and shares sent to each
company, from every project. `/leak block COMPANY` then stops that company in every project, from its next request on.
To let it in again takes your yes. `/leak` also names the keys that Synth Code holds for the company and removes them
after your yes. It neither lists nor stops commands with network, connected tools, the hosted Index and other
companies' programs.

| Address | What goes there | Check |
| --- | --- | --- |
| `https://api.usesynth.ai`: `/v1/notebooks/ID/artifacts`, `/v1/artifacts`, `/v1/artifacts/ID/share`, `/v1/repository/...`, `/v1/synth-code/feedback` | What you share | Share check |
| `https://shoal.usesynth.ai`: `/v1/responses`, `/v1/responses/ID/cancel` | Model requests through Synth | Model check |
| `https://chatgpt.com/backend-api/codex/responses` | Model requests through ChatGPT | Model check |
| `https://api.morphllm.com/v1` as a model for agents | Model requests through Morph | Model check |
| `api.openai.com`, `api.anthropic.com`, `openrouter.ai`, `api.reflection.ai`, `api.morphllm.com`, or your own address, as a model for the notebook | Notebook text | Model check, and the notebook's own review of the words |
| `https://api.usesynth.ai`: `/v1/runs`, `/v1/runs/ID/...` | Your question to a cloud swarm, and its results, if your build has them | Neither. `/security` stops it only for swarms that show their own card. `/leak block synth` stops it |
| `https://api.usesynth.ai`: `/v1/index/...`, `/v2/index/...`; `https://mcp.usesynth.ai/mcp` | Your search words for the hosted Index, if your build has it. Lite Index searches on this Mac | Neither |
| `https://mcp.linear.app/mcp` and MCP servers you add | The tool calls the agent makes | Neither. MCP tools ask in their own way |
| `api.openai.com`, `api.anthropic.com`, `openrouter.ai`, from a command whose card names your key | What the command asks the model | Model check, for each request and each model it names |
| `api.github.com`, from a command whose card names your key | Issues, comments and pull requests it writes, and what it reads | The project's rule, for each request. See below |
| `github.com` and `api.github.com`, from a card "Write to GitHub" that you allowed | The commits of one branch, or one issue, comment or pull request | The project's rule and the search for secrets, before the card and again before it is sent |
| Any address, from a command or script with network | What the command sends | Neither. The card says that it has network |
| `https://api.usesynth.ai`: `/v1/hillclimb/auth/whoami`, `/v1/hillclimb/auth/checkout-key`, `/v1/account`, `/v1/billing/...`, `/v1/usage/...`, `/v1/alpha-access/...`, `/v1/synth-code/inference/...` | Sign-in, account, balance and usage. No project text | Neither |
| `https://shoal.usesynth.ai`: `/v1/sessions`, `/v1/session-budget`, `/v1/models`, `/v1/receipts/ID` | Model lists, budget and receipts. No project text | Neither |
| `https://mcp.usesynth.ai`: `/.well-known/oauth-authorization-server`, `/oauth/...` and the device sign-in page | Synth sign-in. No project text | Neither |
| `https://chatgpt.com/backend-api/wham/usage`, `https://api.openai.com/v1/models` | Usage and model list. The `codex` program itself does the ChatGPT sign-in. No project text | Neither |
| `https://www.usesynth.ai/synth-code/...`, also at `usesynth.ai` | Installer, release files, the app's update list and the MCP sign-in document. The update check sends the app's version | Neither |
| `https://api.usesynth.ai/v1/community/...` | Public items, and the pairing of a community agent | Neither |
| `https://arxiv.org/abs/ID` | One look at a citation, after you allow it for that one identifier. No project text | Neither |
| `https://pypi.org`, `https://raw.githubusercontent.com` | Release check, packages, skills, packs and the Doppio checker. No project text | Neither |

A side agent that runs another company's program reaches that company's own addresses. Those are not in this table.

## ChatGPT / Codex subscription host

When you assign a role to Codex, Synth Code can check subscription usage at startup. It also contacts ChatGPT for status checks and turns on that role. These requests use the local OAuth session from `codex login`.

| Host | Used for |
| --- | --- |
| `chatgpt.com` | Codex subscription model inference and subscription usage status |

Uses HTTPS:

- `https://chatgpt.com/backend-api/codex/responses` (turn inference)
- `https://chatgpt.com/backend-api/wham/usage` (subscription usage and status)

To list the models of your ChatGPT account, Synth Code reads `https://api.openai.com/v1/models`. That request holds no project text.

## Morph and the notebook's own providers

These are contacted only after you connect them with a key.

| Host | Used for |
| --- | --- |
| `api.morphllm.com` | Model inference with your Morph account |
| `api.openai.com`, `api.anthropic.com`, `openrouter.ai`, `api.reflection.ai`, or the address you enter | Model inference for the notebook |

They get what a turn sends, described below. A side agent that runs another company's program, such as Codex, contacts that company's own hosts.

## Calls on each turn

Before each Synth turn, Synth Code checks your account and lease:

- `https://api.usesynth.ai/v1/hillclimb/auth/whoami`
- `https://api.usesynth.ai/v1/billing/balance`
- `https://shoal.usesynth.ai/v1/session-budget`
- `https://shoal.usesynth.ai/v1/models`

The Synth turn itself goes to `https://shoal.usesynth.ai/v1/responses`.

A Codex subscription turn goes to `https://chatgpt.com/backend-api/codex/responses`, and subscription status checks read `https://chatgpt.com/backend-api/wham/usage`.

## What turns send

Each turn sends the model name, conversation, active tool definitions and tool results to the provider assigned to that role. Results can include file contents and command output.

The four workspace tools are `read_file`, `count_bytes`, `create_file`, and `replace_file`. The role can also have runtime, plugin and MCP tools. File changes require approval. A confined read-only command can run without prompting. Commands that request network access or workspace writes require approval.

## Downloaded skills and packs

The owner commands `synth-code skill download` and `synth-code plugins download` fetch from
`raw.githubusercontent.com/synth-laboratories/synth-code` over HTTPS. The request contains the
public release commit and extension path. The SHA-256 stays local, where Synth Code compares it with
the downloaded bytes before installing them. Installed extensions can be read offline.

`synth-code` checks a release you install against `pypi.org`. The notebook can fetch the Doppio proof checker from
`raw.githubusercontent.com/leanprover/doppio`. These requests hold no project text.

## Approved scripts

An approved `script_launch` may fetch its declared Python packages from PyPI. The script's network
setting and selected credential names are shown on the approval card. If the launch includes network
access, the script can make its own outbound requests using the credentials approved for that launch.

## MCP servers

Synth Code contacts an MCP server only after you add it with `synth-code mcp add` and turn it on for a workspace. It sends the tool calls the agent makes and your sign-in token for that server. See [MCP servers](MCP.md).

| Host | Used for |
| --- | --- |
| `mcp.linear.app` | Linear MCP server: sign-in and tool calls, after `synth-code mcp add linear` |

## Commands that use your key

`synth-code command-keys add SERVICE` keeps a key for OpenAI, Anthropic, OpenRouter or GitHub in the macOS Keychain. A
command gets it only when its card says so, and only as a stand-in: Synth Code adds the real key outside the sandbox.

- A question to a model needs what an agent's own request needs: the project's rule, no block, and your yes to that model.
- What a command writes to GitHub is refused under No training and Local only.
- `/security stop github` and `/leak block github` stop reads and writes from the next request on. The same holds for the model companies.
  One that is already on its way cannot be called back.
- Questions and writes are on the lists of `/security` and `/leak`. Reads are not.
- Reading from GitHub is allowed under No training, and a request can still carry a little text there: in its path, and in the
  values of the few words for pages and order that it may use. Local only refuses reads too.

This does not cover `git`, `gh`, SSH keys, database passwords, scripts, panels, MCP servers or commands with the whole network.

## Writes to GitHub that you allow one by one

Core can ask to push one branch, open an issue or a pull request, or comment. It uses the GitHub key of
`synth-code command-keys add github`. A card shows the repository, the branch and commits, or the whole text. Only you can
answer it, whatever the mode. Synth Code then makes the write itself; the agent does not get the key.

- Your yes holds for that repository, branch and commit, or that text. When the branch changed here or on GitHub since, it is refused.
- A push never forces. It is refused when GitHub has commits that your branch does not have.
- Text that seems to hold a secret, or lies in an off-limits folder, is refused. For a push that is what the new commits add,
  also when a later one takes it away. The search finds common forms of secrets, not all.
- No training, Local only, `/security stop github` and `/leak block github` refuse these writes, also after your yes.
- Each is sent once. When it is cut off, Synth Code looks on GitHub for it and does not send it again. If GitHub gives no clear
  answer, it stays open, and you can look there yourself. Issues, comments and pull requests end with a mark for this that readers do not see.

An agent can also ask for a command with the whole network. Such a command may push with a sign-in it finds; its card says that it has network.

## Local sign-in callback

Synth OAuth sign-in opens a local callback on `127.0.0.1` on a random port. If no browser can open, Synth Code prints the sign-in URL, and `/login synth device` uses a device code instead.
