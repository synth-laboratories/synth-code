# Stay in control of a project

This page is for people who use Synth Code. It says what you can decide, what a card asks, and what is not covered.
The commands here work in the terminal and in the app's message box. `/context` is in the terminal only, and a command that starts with
`synth-code` is for your shell.

## Choose who gets the project's text

`/security` shows the rule of the open project and which companies got text from it. `/security WORD` changes it.

| Word | Models | What commands may reach | Files outside the project |
| --- | --- | --- | --- |
| `open-source` | Any model, also from companies that train on what they get | Listed sites | Readable |
| `standard` | Labs with a high security rating. Assume that they train on it. Others need your yes | Listed sites | Readable |
| `no-training` | Only models on this Mac | Nothing without your own yes, each time | Closed |
| `local-only` | Only models on this Mac | Nothing, also with your yes | Closed |

- One model can run on this Mac: Inkling 2 Mini. It is off until you switch it on with `/login local`, and it needs an engine that you start yourself and that answers on `127.0.0.1:8123`. Synth Code neither installs nor downloads one. Without it, `no-training` and `local-only` stop every agent in the project.
- With `open-source` and `standard`, a command that wants the whole network needs your own yes each time.
- "Closed" leaves out installed programs and the system, which commands need. "Readable" leaves out credential files, notebooks and folders that you put off limits.
- While you chose nothing, `/security` says "No preset is chosen". Models are treated as in `standard`, but a command may ask for any site, and
  auto-approve can answer that card. `/security standard` limits commands to listed sites. After any choice, no word brings back the state without one.
- A stricter choice applies at once. A looser one shows a card and waits for your yes.
- Rules of folders around and inside the project count too. The strictest wins.
- Agents of a looser project cannot read or change this one, also when it lies inside their folder. No approval opens it.
- `/security stop COMPANY` stops one company in this project, whichever word you chose. `/security use COMPANY` takes it back.
- `/model-access` shows which models of the session may get the project's text. There you can allow one, or take back a yes that you gave.
- Core can propose one such change. You see a card for a looser one, and nobody else can answer it.

## Label one file or folder

`/security label PATH LABEL` is for a file that is stricter than its project.

| Label | What it does |
| --- | --- |
| `secret`, `do-not-train` | No agent reads, searches or changes it, and no card opens it |
| `private` | Agents may read it. From then on the session sends nothing to a model that needs your yes for private files |
| `public` | No label of its own. The project's rule holds |

A session keeps this after a summary, after a restart, in a subagent and in a fork. A label does not reach what was read before, copies in other
places, or the history of git. `/off-limits add PATH` closes a folder in every project.

## What a card asks

A card names what will happen before it happens. Your yes holds for what the card shows.

- **A command** shows the command, the folders it may write in, its network, and the box it runs in.
- **A model** shows the companies that get the text. Another company behind the same model asks again.
- **A security change** shows each setting that becomes looser or stricter. If the rules changed meanwhile, the yes does nothing.
- **An install** shows which package is new in the project, how old the version is and why it waits.
- **A write to GitHub** shows the repository and the commits, or the whole text. Core's own reason stands apart.

Auto-approve does not answer cards for security changes, writes to GitHub or installs that wait.
In a turn that you did not start, an agent that read both private text and text from elsewhere also waits for you before it acts outside this computer.

## Sites that commands reach

`/sites` lists the sites that a command with "listed sites" may reach in this project. The list starts with common package
registries and GitHub. `/sites remove SITE` applies at once. `/sites add SITE` needs your yes. When a command is refused a
site, its output names it.

## When something got out

1. `/leak` shows what each company got, from every project.
2. `/leak block COMPANY` stops it in every project, from its next request on. `/leak unblock COMPANY` needs your yes.
3. `/leak remove-key COMPANY` removes the key that Synth Code holds, after your yes. It shows the key's name, not the key.
4. Then make a new key at the company. What was sent cannot be called back.

## Work in a closed box

`/box start` runs a new session in a Docker container, on a copy of the folder. You need Docker. The first time, it asks before it
downloads an image of about 136 MB.

- The start card shows how many files go in and which stay out. Credential files, `.git` and folders that are off limits stay out.
- In the box there is no network and no key. Commands run there without asking you.
- Web, connected tools, notebook, jobs, views, subagents and side agents are off.
- What Core reads in the box still goes to its model.
- `/box changes` shows what is different. `/box copy` shows a card with a code. Your folder changes only after `/box copy yes CODE`.
- `/box kinds` shows what each kind of box reaches. `/box rate KIND weak|fair|strong` keeps your own rating. It changes what cards say and allows nothing.

## Tell agents what you prefer

Write a `SECURITY.md` in Synth Code's settings folder, `~/.synth-code`, for every project. Write one in the project's `.synth-code`
folder for that project. Agents read both and cannot change them.

- The file guides an agent. It enforces nothing: use `/security`, labels and `/off-limits` for that.
- A line, item or heading marked "This Mac only" is taken out of what is sent to a model. Everything below a marked heading goes with it.
- It is not found when it is reworded, translated, encoded or in a picture.
- `/context` shows which files were read, by whom, and which could not be read.

## Installs

When an agent installs with pip, uv or npm, Synth Code first asks the registry about the packages. A name that does not exist is
refused. A package that is new in the project, a version younger than three days, or a registry that does not answer waits
for you. Install scripts run only when the card says so. This does not say that a package is good.

## Keys and writes to GitHub

`synth-code command-keys add SERVICE` keeps a key in the macOS Keychain. A command whose card names the key can use it and gets
a stand-in in its place. This holds only for keys that you add there.

With a GitHub key added, Core can ask to push a branch, open an issue or a pull request, or comment. You answer each card, and
Synth Code makes the write itself, once. A push never forces.

## What is not covered

- **`git` and `gh`** that a command runs with its own sign-in, and **SSH keys**.
- **Database passwords.** The key store does not take them.
- **Connected tools (MCP servers).** They ask in their own way, and `/security` and `/leak` do not stop them.
- **The hosted Index**, if your build has it. `/security` and `/leak` do not check your search words.
- **Commands with the whole network.** They can send what they can read to any address.
- **Listed sites.** GitHub and other listed sites can carry text out, because people publish there.
- **Reworded text.** Keys are found by their shape. A password in plain words, a key in a picture or a reworded line is not found.
- **Installs** inside a script or with another package manager, such as cargo or brew.
- **Other companies' programs** that work as side agents. They reach their company themselves.
- **Linux without a key store.** Keys for commands and writes to GitHub need the macOS Keychain, so they do not work on Linux yet.
- **What was sent before.** A new rule holds from the next request on.

[Data and network](NETWORK.md) lists every address and which check covers it. [Security](../SECURITY.md) says what the command
sandbox leaves open.
