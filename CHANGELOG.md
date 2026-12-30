# Changelog

**Build** `0.0.9`

## 0.0.9 (2026-12-29)

### Mac app

- Keep a measurement with a notebook question and see how a later review changes its interpretation.
- Start a fresh thread with reviewed excerpts. Revoking access hides the excerpts when the thread reopens.
- Exchange a result or passage with Pragmatics. Each copy requires separate approval and stays available after unlinking.
- The app names the same account that your next message uses.

### Accounts

- A conversation stays with the ChatGPT account that started it. After you switch accounts, start a new conversation or switch back.
- When a reply is lost, or two windows send at once, the message is not sent a second time. Check what happened first, then send again.
- After you choose an API key, an older ChatGPT sign-in is no longer used.
- Usage and plan details of the previous account no longer appear after a switch.

### Terminal

- Ctrl+Z leaves your shell with a working mouse, paste and typing, and `fg` brings the session back.

### Safety

- `--offline` starts a session without a network, and stops when the running service does not confirm that it is offline.
- `synth-code serve-mcp --confined` uses the models that you allowed for the project. Since 0.0.8 it refused every review in a project that is not public. A model or company that you stop is stopped there within about a second.
- A side agent session with a spend cap refuses reviews, because a review has no price before it runs. Earlier versions kept the cap but did not apply it.
- An update stops when the launcher and the runtime are not the same version, and your installed version stays.

## 0.0.8 (2026-12-28)

### Security

- An agent's commands, direct file reads and monitor probes could open a notebook's own store, also when the notebook was not shared with the agent. Commands and direct file reads could also open the store of another project, and the folder where Synth Code keeps your notebook threads and access records.
  - Direct file reads, monitor probes and, on macOS, commands no longer can.
  - On Linux a command no longer opens your notebook threads and access records, nor the store of a notebook in the open project or in a folder above it, of one that Synth Code has on record (a project opened in Synth Code, a notebook in the notebook library, one connected to a session or shared with an agent), or of one whose folder the command names. One case remains: a command can still open the store of any other notebook outside the open project, for example when it searches a folder that contains the notebook's folder.
- MCP servers that you add yourself are programs of your own choice. This protection does not cover them: such a server can read your notebooks, also with its sandbox on, which limits what it changes and closes sign-in files.
- Core can write in one more folder outside the project. Only you can add it, with `/folder add PATH` or "Add folder…" in the app, and it ends when you remove it or the session ends. A refused write outside the project offers it.
- You can put a folder off limits with `/off-limits add PATH`, `synth-code off-limits add PATH` or `/off-limits` in the app. From the next read or command on, no agent lists, searches, reads or changes what is in it: Core, side agents, subagents, scripts, monitor probes, swarm workers and MCP servers in the sandbox. This also holds through a link, a search from a folder around it, or a program that a command starts.
  - An agent can ask to read a part of it for one command without network. The request names the folder and the model that gets the text. Only you answer it, each time, also when approvals are switched off.
  - Only you take a folder off the list. While a folder is on it, swarm workers that bring Codex's own sandbox do not start, because that sandbox reads every folder.
  - It does not cover programs you start yourself, tools of a server that runs elsewhere, a copy or a second name (a hard link) of a file outside the folder, or a command that already runs.
- A project's code goes to a model with a lower security rating only after you say yes, once for each project. This includes Synth's own models and Morph. The question names every company that gets the code, and another company behind the same model asks again. Labs with a high rating, such as OpenAI, need no question; assume that they train on what they get.
  - The terminal and the app ask before anything is sent. `/model-access` shows the models of the session, and `/model-access remove` takes a yes back. What was sent stays sent.
  - A turn that starts by itself, such as an automation, sends nothing without the yes and says so.
  - Models that the notebook calls itself follow the same rule and need the same yes. A swarm has its own card, and a stopped or closed company is refused there too.
- `/security` decides in one word who may get a project's text, in the terminal, the app and `synth-code security`: `open-source` (any model), `standard` (as above), `no-training` or `local-only` (only models on this Mac). The last two stop every agent in the project until you switch on the model on this Mac with `/login local`, which needs an engine that you start yourself.
  - `/security stop openai` stops one company in this project, also for swarms, and shows what it already got. `/security use openai` takes it back.
  - A stricter choice applies at once. A looser one first shows what becomes allowed and needs your yes.
  - A rule also holds in the folders around and inside the project, because an agent there can read it. The strictest wins.
  - `/security` alone shows which companies got text of this project, how often and when. The record starts with this version.
  - The choice also sets what commands may reach and whether agents see files outside the project. The card lists each setting. A project where you chose nothing says so, and keeps the network cards of earlier versions.
  - `/security label PATH secret` closes one file or folder to every agent. `do-not-train` does the same today, and `private` keeps a file of an open source project from companies that need your yes.
  - A session that read a private file stays private, also after a summary, a restart, a fork or in a subagent.
  - Notes and notebook pages from a stricter project keep that project's rule when another project reads them.
  - Core can propose one change of these rules. A stricter one applies at once and says so. A looser one waits on a card that only you answer.
  - It does not cover connected tools or what a command with network sends.
- A command can have listed sites instead of the whole network. The list starts with the usual package registries and GitHub. `/sites` shows and changes it: removing a site applies at once, adding one needs your yes. A refused site is named in the output.
- `/leak`, for when something got out: it shows what each company got from every project, stops a company everywhere from its next request on, and removes the keys that Synth Code holds for it.
- `/box start` runs a new session in a Docker box, on a copy of the folder, without network and without keys. Commands there run without asking. `/box copy` shows every change, and your folder changes only after your yes.
- The card of a command names the box it runs in and what that box reaches. You can give each kind of box your own rating with `/box rate`; it changes only what cards say.
- A command can use your key for a model company or GitHub without getting it. `synth-code command-keys add` keeps the key in the macOS Keychain, and the card names each use. Not on Linux yet.
- Core can ask to push a branch, open an issue or a pull request, or comment on GitHub. The card shows exactly what is sent, only you answer it, and it is sent once.
- When an agent installs with pip, uv or npm, a package name that does not exist is refused. A package that is new in the project, or a version younger than three days, waits for your yes. Install scripts run only when the card says so. Installs inside scripts and with other package managers are not recognised.
- What has the shape of a key or a sign-in is taken out of model requests before they leave, and `/security` shows how many. An agent cannot write the mark for it over the real value. Secrets without a known shape are not found.
- Whatever you publish, pin, share or send as feedback passes one check first: the project's rule, off-limits folders and a search for keys. You then see what is sent and who can see it, and say yes to that.
- Agents read a `SECURITY.md` with your preferences, from Synth Code's settings folder and from `.synth-code` in the project. Lines marked "This Mac only" are taken out of what is sent to a model. The file guides agents; it enforces nothing. `/context` shows who read it.
- In a turn that you did not start, an agent that read both private text and text from elsewhere waits for you before it acts outside this computer. Auto-approve does not answer that.
- On Linux a command can no longer reach a program that opens its socket after the command started.
- A program connected over MCP to your session can no longer change your settings, models or folders, or send text as if you had typed it.
- A read from an MCP server elsewhere now asks you first when it would send text that looks like a key, or more than 1,024 bytes of text. A short search still runs without a question.
- Reading a file that holds credentials now waits for you also when everything else is approved without asking.
- A write to a Git folder, a virtual environment or the settings of an editor or another agent waits for you each time, also when the file tool or command is approved for the session.
- Files that hold credentials stay closed to agents. Core can ask to read one such file, once. The request names the file and the model that gets its text. Approvals switched off, side agents and subagents do not open it.
- A copy of a notebook starts without agent access and without the requests of the original.
- A turn that a Manager message starts reaches only the project. Its read-only commands still start without a card, but cannot read the parent folder, your extra folder, other projects or the rest of your home folder. Earlier "auto-approve" choices do not apply in it, and subagents and MCP tools wait until you send a message. A message from an agent connected over MCP does not count as yours.
- A file edit that a later one replaced can no longer be proposed again in the same turn.
- A side grant lets side agents work while nobody is signed in. Core, Manager and automations still need an account. When the grant ends, side work pauses and no other account pays for it.

### Mac app

- The message box shows its own focus, without a square frame inside it.
- `Code` in a reply stands on an even box on every line, also when a command wraps, and *emphasis* is slanted without its stars.
- A script that an agent runs is called a script in the list of steps, here and in the terminal, not by a piece of its source.
- The message box shows the name of every model, not the id of some.
- Refresh reads the usage also before the first session.
- Unsent text is kept by the account's own id. Two accounts with one name no longer share it.
- "Try again" for a plugin is answered at once. The row says "installing" and then how it ended.
- In Agents view the sidebar is the list of threads. The notebook's commands are in the menu bar and in the other views.
- The sidebar lists the threads of the open project, also those started in the terminal, and opens them beside a turn that is still running.
- Conversations without a project are listed when no project is open, and "Search threads" finds them from any project. A long list ends with "Older threads", which shows the next ones.
- Words typed while a session connects stay in place when the session turns out to be attached to Codex.
- The sidebar shows which other threads work, need you or have a new answer. A silent notification comes when a thread needs you or ends its turn. You can switch it off.
- A running turn always shows one moving sign with its elapsed time, from the message to the end: also between steps, after an approval and while the reply is written. While a request waits for you, the request is the sign.
- The line of steps and the reply show the measured speed of the model.
- A short message such as "hello" gets its own answer. Your newest message now stands last in what the model reads, after the earlier conversation.
- Clicking the open thread leaves the Manager. So does Agents, and an empty Manager is no longer a blank page.
- A command in a conversation shows how it ended and opens what it printed.
- Command-Return approves and Command-D denies in a review.
- "Auto-approve for 1 hour" for one tool, also in the terminal. It covers the agent that asked and the agents above it, never those below, and names them. Writes outside the project always ask.
- Views, Agent tools and Version history open from the menu bar and from Jump to. Version history has its own page.
- The conversation has a row for each table or chart an agent makes, and the row opens it.
- Threads > Panels lists the open and hidden panels and your last search result.
- The Mac app keeps your place in the conversation when the window changes size.
- The text you read stays in place when a pill comes or goes.
- Sign-in shows what it waits for and why it failed, and can be cancelled.
- A request fits a low window and names the sensitive file it asks for. It no longer covers the title or the pills.
- A session that is offline says so. Its steps no longer look as if they run.
- A click in a PDF finds a source file whose name has accents.
- After you answer a request with the keyboard, or a pill or the last watcher goes away, typing goes to the message box.
- An offline session keeps saying "Session offline" when you click its thread.
- A failed sign-in message no longer overlaps "Jump to latest".
- Long threads open at their end at once, and a group of steps folds without a pause.
- Resizing the window stays smooth in long threads, and what you read keeps its place.
- Long threads of side agents open, fold and resize as fast as the main conversation.
- After the window changes width, a long thread scrolls to the right answer.
- The thread says why Core woke: its time was up, or you pressed "Wake now".
- Messages that wait for an agent stand above the message box, and a long list scrolls to its last message. "Steer" gives one to the working agent. If the turn ends first, the message waits again in its place.
- A thread's menu has Rename, Pin, Mark as unread, Archive and Copy. Copy gives a link that opens the thread in this app, or the whole conversation as Markdown.
- An agent that waits for a time shows it, and "Wake now" ends the wait. The thread says when Core woke, and why.
- Thread names in the header are no longer cut when there is room.

### Connected tools

- Results of connected tools appear in the conversation as tables, fields or text. In the terminal, `/results` lists them.
- Steps of connected tools read as words.

### Live work

- An agent can put a live chart, progress bar, number or table into the conversation. It reads the output of a job or script, moves while the work runs, and stays as it ended. `/views` lists them in the terminal.
- Automations and watchers that an agent starts have a card in the conversation, with their state.
- Jobs, watchers and automations that are active stand directly above the message box, in the app and the terminal. Each watcher says what it is for and when it last looked. "Check" is now called "Watcher".
- Panels, charts, automations, comparisons, questions and search results can be kept as a small pill, in the window or over other apps. A script sets the pill of its panel in Lua.
- Panel scripts also hear the first rows of a panel.

### Linux

- Synth Code runs on Linux with glibc 2.34 or later, such as Ubuntu 22.04, Debian 12 and AlmaLinux 9.

### Notebook

- A line can be dragged by the mark before it.
- `/template` typed in one go, alone in its line, opens the list.
- Capture writes a note once, also when the answer to the first attempt was lost.
- The inspector in Split is open again after a restart if it was open before.
- Disconnect says when the notebook of another session cannot be read, and keeps the connection for that session.
- An agent works from the notebook lines that were sent to it and does not look for them in the folder.
- Delete a page from More, and restore it from there. Agents lose access to a deleted page, and restoring it does not give the access back.
- An agent can no longer read a line that you deleted, also not in the version that you shared.
- Drag selected text from an answer onto a page to add it as a line where you drop it.
- A counterexample pinned from the Proof page is stored as evidence against the claim. Earlier versions stored it as supporting evidence. "Update pin" on its check corrects an earlier pin.
- After a change of a claim's words, assumptions, scope, quantifiers or definitions, an earlier review shows "Correspondence: stale" instead of "agrees". A change elsewhere in the notebook no longer asks for a new check.
- A review made after a result was pinned can reach the pin and the paper: its check then shows "Update pin". The paper check names lines that still have the earlier review.
- "Insert evidence" writes the claim's assumptions, scope, open obligations and review into the paper, as "From findings" does, and says when evidence is against the claim. A claim without assumptions uses those of the question above it, and the paper check says when they change. A claim without any shows "Scope not recorded".
- "Add to chat" takes exactly the chosen lines. Lines below a chosen line go along only when they are chosen too.
- Each claim shows what its proof checks and evidence say, with their limits. Today opens the list of claims that are open, failed or changed.
- Ask an agent about a Lean declaration and it gets the proof too. Its edit can change only that declaration, and the review marks an edit that changes the claim.
- A proved theorem says when its assumptions were not shown to hold together. Link a declaration as its witness, and Lean compares it with what the theorem assumes.
- A proof that Lean accepts is also checked by Nanoda, an independent kernel, where your Lean has it.
- A connected coding run can try up to 32 steps at one `sorry` of a shared Lean file, or search the usual closing tactics. You approve each call, and a trial never counts as a check.
- The economics reviewer tries to break a statement before judging it.
- A failed check shows the goal under each error, with "Ask about this error".
- An unrelated note no longer asks for a new proof check.
- Check history shows when each proof attempt ran and its first error. Add a short reason to an attempt, and compare two attempts side by side.
- "Compare runs" shows all results beside the baseline, with standard error, 95% interval, pairs and split. A result that cannot be compared shows the reason instead of a number, and a comparison can be pinned only while its code and data are unchanged.
- Formulas are typeset across the notebook: lines, search results, references, questions, evidence and reviews. A formula that cannot be drawn says why on hover, and VoiceOver reads formulas in words.
- The macros of your manuscript work in notes and answers.
- Macros defined on a notebook page hold for the lines after them. Inserting a line in a paper names any macro that the paper does not define.
- Notebook pages show code blocks, tables and images from the project. Code keeps its exact text when pasted, imported from Roam, exported or put in a paper.
- The notebook shows which text an agent wrote: a quiet mark beside the line, Show authors in the View menu, and Authors in the line's details. Words from before this version are "Not recorded".
- Copied, cut and moved words keep their writer, also with the Mac's cut keys.
- Undo and Redo in the Edit menu work on the line that you are writing.
- The paper check lists agent text that you accepted and did not edit as notices, apart from issues.
- Synth Code 0.0.7 opens such a notebook, but refuses to join a line that has a writer's record into another ("Outline conflict").
- Lock the statement of a Lean theorem. The notebook says when the statement or a definition that it uses changes, runs checks that try to break it, and shows its weakest dependency. A changed instance, notation or `variable` is not noticed yet.
- The Plan page shows a project's workflow: its stages, what each one needs, and what is left. A review holds only for the file that it was made for, and only you sign a release.
- Open a ZIP from Overleaf or Prism as a project, and jump between a place in the PDF and its source. An import replaces no file of yours.
- "Needs you" shows a decision with its facts and buttons.
- This Mac: search files that you choose without a network. You see what would be sent before anything leaves.
- Add a model provider with your own API key to the notebook's Ask. A key goes only to the address that you entered, and a send needs a signed-in account and your own click. These providers have no tools and no streaming.
- You sign releases and confirm provider keys in the app, not from a command or a terminal.
- More forms of passwords and keys are taken out before a custom provider gets your text. Ask shows the words that were taken out for their field name, and you can send them as written. Formulas go out unchanged.
- "Lock again" confirms a statement after a harmless edit around it. It locks only what you were shown, and shows what else changed.
- Paths with spaces, server shares, and paths in shell, R or Perl code no longer leave the notebook in part.
- A damaged link in the graph file no longer stops the graph; it is named instead.
- In the Mac app, a request shows its command or file change on the card, with one click for Allow and Deny. If an answer is refused, the card returns with the reason.
- Tool steps in the Mac app have icons for web and delegated work, and short previews of changed lines and output.
- Commands from Morph models are no longer refused because an empty field was written as "null". A refused command tells the agent which field to correct.
- A step waits for the network after the Mac wakes, and for a Morph rate limit, instead of failing.
- Cached input is shown for Morph when Morph reports it.
- While a turn runs, the model button in the Mac app shows the model that answers and the one chosen next.
- New models that Morph lists can be chosen without an update. A mistyped model name shows the close ones, and the model menu shows the right model after a switch of provider.
- When a long turn summarises its own context, the summary no longer appears as an answer. A quiet "Context summarised" step stands in its place, and its text opens on request. Earlier sessions show it the same way.
- Text an agent writes before using a tool no longer counts as its final answer.
- A command that ends with an error reads "Failed" with its exit code in the terminal, and keeps it when a session is reopened.
- Words that found no line are kept when that line is deleted.
- Clicking another line while a notebook page is being read is no longer lost.
- The notebook's status line no longer shows an old reason, and "Compare draft" comes back.
- `synth-code graph` reads and changes the graph of claims and evidence as JSON. An agent sees only what you shared with it.
- Text you dictate, paste or enter with an input method is no longer lost while an agent writes in the notebook, and a note you capture then is saved.
- Capture, search and open your notebook from the Rex palette. Answer a question or decide a comparison in its Rex panel.

### Terminal

- Typing a message never answers a request. An answer key counts only when it stands alone, and Esc takes it back.
- `t` and `!` say what they would allow and need Enter.
- Pages say how to leave them, and Page Up and Page Down move them.
- A waiting message is shown once and in order.
- A wait for the provider says how to stop it.
- Text after a joined emoji is no longer covered.
- Formulas in the terminal are typeset: fractions, limits, cases, matrices, payoff tables and aligned steps. Copying a display formula gives its LaTeX.
- Agents can define LaTeX macros with `\newcommand` while they work. Their later formulas are typeset with them, also in the app. The terminal uses the macros of the open project's manuscript.
- Type `[[` and a new name to make the page and its link in one step.
- The `/` menu in a notebook has TODO, Heading, Date, Code block, Table and Image. A line that begins with `# ` is drawn as a heading.
- Fold, unfold and zoom into a line with Command-Option-arrows or the View menu.
- Earlier days stand below today. They load as you scroll, and you can edit them there.
- In the message box, `/` offers commands, `@` offers files and notebook pages, and Up brings back earlier messages.
- After an at sign, files that hold credentials are no longer offered.
- Without a signed-in account there is no message box: the accounts stand in its place, each with Sign in. No thread starts and no agent takes a message. After a sign-in the box returns with your draft.
- Each step of a turn says what it does: "Read main.tex", "List files", "Run python3 analysis.py". While a turn runs one line shows what happens now and for how long. Afterwards its work is one line that opens to a list.
- The opened list shows the speed of the model that drives the turn: tokens per second, and the time to the first token.
- Steps start sooner, and several files are read in one step.
- A message sends less than half as much as before, and its connection is ready before you write. This helps most on a slow network.
- Tools for automations, checks, scripts, experiments, Glyph and playbooks are opened when the agent needs them.
- A greeting or a general question gets its answer at once. The agent no longer reads the project first.
- A thread opens again after a crash or a restart in the middle of a reply.
- Long threads open faster.
- Stop keeps the part of a ChatGPT answer that had already arrived.
- Without a signed-in account, automations and side agents wait and say "Sign in required". They start by themselves after you sign in.
- A thread whose runtime has exited opens by itself, in the list and at the start of the app. "Resume session" is gone.
- After an update, threads open at once. The version before it gives way when it has no work, or the thread says what holds it.
- The model menu opens at once and updates in place.
- Each signed-out account appears once, with Sign in.
- The notebook access label no longer covers its icon in a narrow message box.
- The message box and approval requests no longer cover the thread title in low windows. The model name stays readable in narrow ones, and the greeting of a new thread wraps.
- Version history restores a page as it was. Undo and the history bring the present page back. It shows when each version was made and what changed.
- A restore shares nothing new: a line whose old words an agent could not read is no longer shared with it.
- "Older threads" shows when it is loading and when the threads could not be read, and can be chosen again.
- "Search threads" also finds a thread by the title you gave it.
- Renaming one thread no longer deletes the titles of threads outside the current list.
- "Edit last message" returns all of a long message. It cut the text at 8,000 characters.
- Tables and charts in the terminal and in Rex page, filter and sort by hand, and charts draw bars.
- The footer names the account that pays, also before its limits were read.
- A Synth sign-in is no longer lost when two programs renew it at the same time, or when a turn is stopped during the renewal.
- When Synth cannot be reached, Synth Code says so and that you are still signed in.
- A running turn stops before its next paid call when another account signs in.
- A side agent goes on when its session at Synth ends early.
- "Cancel sign-in" is there from the first moment of a sign-in.
- An outage of Synth, however long, no longer signs you out: the same sign-in goes on afterwards.
- A running turn waits up to 160 seconds for Synth to return, and can be stopped meanwhile.
- Signing in again as the same person keeps your running turn and its paid session.
- Linux: commands, scripts and MCP servers in the sandbox follow the same socket rule as on the Mac. Process pools of Python 3.14 need the start method `fork` or `spawn` there, and `multiprocessing.Manager` does not work.
- Linux: an approved command starts once more when another program closed a socket at that moment; when the sandbox cannot start, the result says so and why.
- Linux: an approved panel program finds its panel on standard input (`SYNTH_PANEL_MUX_SOCK` is `fd:0`). On a Mac the variable is a path, as before.
- Live views use less of the computer, also in long runs. A new panel also shows while the runtime is not running.
- `synth-code --resume <thread>` opens that thread, also when nothing is running yet. When this folder has no such thread it says so. It no longer opens the main conversation instead.
- `/fork` goes on from the conversation with the agent in a new thread. The new thread has the questions and answers so far, and the original stays as it is.
- An answer that was cut off says that its usage was not reported. Status, context and the Mac app no longer show the count of the answer before it as its own.
- An answer that was lost on the way is asked for again, at most three times in all, also after a restart. The step says so, and usage names the lost answers. A tool that may already have run is not run again.
- Advisor can read files in the opened folder when it knows their path, but not files that hold credentials.
- Ask works without an account when you have added a local model by its address.
- On a busy computer the first start of a project gets a minute, not five seconds.
- A turn is paid by the account that was signed in when it began.
- Stopping a turn that waits for Synth ends it cleanly.
- After a provider pause, Core has a long message that you gave it in full.
- When Steer puts a message before an older one, Core has it and its answer when it takes the older one.
- The Markdown export goes on when a stored part cannot be read, and says so in its place.
- The Markdown export hides the secrets that the app hides and shows your home folder as ~.
- Notebook sharing recognises more ways of writing secrets and folder paths.
- A notebook kept in a folder of its own is protected like the usual one.
- "Use for agents" in the notebook holds for the app and the terminal, and an account connected with `/login` shows in the notebook.
- Saving or switching a provider key changes one folder. Only "Delete key" deletes a key, and it names each place first.
- Turning a key off for agents ends it in every folder, names the places, and holds when a folder comes back.
- A stored key is sent only to the address it was given for. If that is unknown, it is not used.
- A failed save keeps the old key, and "Delete key" also removes what an interrupted save left.
- A key saved with `/login` before the app was installed goes on working in the app, with its permission.
- A key in another folder is shown with its place and connected by one click.
- Removing a provider keeps its key and says where.

## 0.0.7 (2026-12-22)

This release includes security fixes. We recommend that everyone on an earlier version updates.

### Before you update

- Run `synth-code update`, or run the install command again. If the update stops with `install_io_failed`, or 0.0.6 does not start on your computer, use the install command. Your sessions stay.
- The installer now checks that the release was published by our repository, and that every dependency matches a fixed checksum. It downloads Python 3.14 if your computer has no suitable Python.
- Plugin packages that you installed with 0.0.6 are off until you approve each of them once more.
- `synth-code mcp add` needs `--write FOLDER` for a local server that may change files in that folder.
- If you set `SYNTH_CODE_HOME`, packages from earlier versions stay in `~/.synth-code`. Install them again to use them in the new folder.
- Automations saved by 0.0.6 are not carried over. Ask the agent to set them up again.
- If you built the Mac app with 0.0.6, run `synth-code desktop update` after the update.

### Mac app

- There is no app to download in this release. On a Mac with Apple silicon, macOS 15 or later and Apple's Command Line Tools, `synth-code desktop install` builds the app on your computer. `synth-code desktop open` starts it.
- Agents, notebook and a split view are in one window, with one list for everything that waits for you.
- The model picker lists the GPT models of your ChatGPT subscription beside Synth's own, with a sign-in button when you are not connected. Signing in needs the Codex CLI on the Mac.
- If you have a ChatGPT sign-in and no Synth account, new threads start on your ChatGPT subscription, side agents included, and use its allowance. This holds in the terminal too.
- Usage and your account stand in the window in every view.
- The app opens in the project, view and page where you left it. A message that you had not sent is still there; it is kept on this Mac only, and not at all with history switched off.
- The floating pill shows the Manager's answer and tells you when the agent needs you. It tells the Manager which panel you used last.

### Research notebook

The notebook is part of the Mac app.

- Write linked pages with `[[links]]`, block references, backlinks, a daily page, formulas and search. Your notes save as you type.
- Add to chat, or Command-L, puts the chosen words or lines of a page into the open agent session. You can also drag them onto the message box.
- A list pasted from a browser, Word or Google Docs keeps its levels.
- Run Python cells and compare the runs. Keep a result as evidence for a claim.
- Check a proof with your own Lean installation. A proof counts as checked only after Lean has compiled it and its axioms are verified. A proof with `sorry` never does.
- Write a LaTeX paper with the PDF beside the source, and jump both ways. A failed build names the file and the line. You need TeX Live or MacTeX.
- See the [notebook guide](docs/notebook.md).

### Agents

- The main agent and the Advisor see each other's answers. You can send one agent's answer to another.
- Work that failed or was stopped stays visible. An answer that arrives too late is marked as stale.
- If an answer was lost or cut off, press Enter in the terminal, or Send again in the app, to ask again. The agent is told what the failed attempt had done.
- Approving a plugin pack installs it, or says why it cannot start.
- `/resume` starts paused work again, and a message sent during a pause is answered afterwards.
- A second edit of the same file in one turn works.
- Building a paper asks for far fewer approvals.
- An approval card for a command or an automation offers approval only after everything it will run was on the screen.

### Automations

- Ask the agent for a check, a schedule, a reaction to an event, or a list of steps. You approve a card that shows when it acts and every command it may run.
- Automations run with the app and the terminal closed, while the computer is awake. After you restart or sign out of the computer, open Synth Code in that project once; until then its automations do not run. For each schedule you choose what happens to a missed time: run once, or skip.

### Panels

- Tables, bars and numbers come from the agent, a Lua script or a plugin. They show the same content in the terminal, in Rex and in the Mac app. Filters, sorting and your selection survive a restart.

### Models

- `/model` says whether the list was just fetched, kept from earlier or built in. Each model shows its price, or why you cannot use it and which command changes that.

### Linux

- Synth Code runs on x86-64 with glibc 2.39 or later. We tested Ubuntu 24.04 and Fedora 45. The installer refuses older systems, such as Ubuntu 22.04 and Debian 12, before it downloads Python or Synth Code.
- Commands run inside Bubblewrap, which you install yourself. `synth-code readiness` shows whether it works.
- The Mac app and its notebook, with cells, proofs and papers, are for macOS only.

### Known faults

- The Advisor sees the conversation, not the files of your project. Paste what it should check.
- If a provider pauses because an allowance ran out, notices about finished jobs that arrive during the pause are not repeated afterwards. Ask the agent for the state of the job.
- `/context details` shows some internal names.
- A notebook page cannot be deleted yet.
- Linux: with Homebrew's Python, plugins that run in their own process may not start. Use another Python.

### Scripts

- `synth-code ask`, `edit`, `create` and `turn` end with exit status 2 when the turn was refused, failed or was stopped, and print the error on standard error. Before, they ended with 0. The result is still on standard output. A completed turn still ends with 0.
- `synth-code ask`, `edit` and `create` no longer wait 15 minutes when the runtime ends under them and none starts again. After 30 seconds they say so and end with 2.

## 0.0.6 (2026-12-18)

### Unified macOS Desktop, Pill, and TUI sessions

- Attach the macOS Desktop app, floating Pill, and terminal TUI to the same local Synth Code session over `push.v1` event streaming with independent navigation across clients.
- Reliable Stop and Steer controls across long sessions, native cross-client approval cards, and session-scoped Manager routing with isolated drafts and replies.
- Send Manager a typed message or an edited local dictation transcript, follow Advisor and Visualizer in Sessions, and hide the window while work continues. The macOS Desktop companion and its local speech model remain separate from the Python wheel.
- Added interactive **Portals** (`/portals`, `synth-portal`, and `synth-trajectory`) for versioned run documents and ATIF v2 trajectory replay across terminal, macOS Swift, and local web mounts, with agent-authorable drafts under owner policy control.

### First-class Temper automations

- Added the `automations` drawer alongside subagents and side agents across Desktop and TUI.
- Live stream panels update on their own. State machines, schedules, event triggers and DAGs can be saved and shown, but do not run on their own in 0.0.6.

### Unified plugin architecture and packs

- Consolidated plugins behind a single manifest and registry with scoped permissions, replaceable harness services, and reproducible research environments.
- Added conversational plugin authoring with isolated offline testing, community marketplace inspection, and bundled packs including the optional `econ` pack for local reading and review tools. Plugin permissions and route availability are visible before use.

### Dynamic model catalog and capability-aware controls

- Live model discovery and revocation without client rebuilds, paired with a unified capability-aware model picker and subscription usage/reset display.
- Per-model reasoning effort with cache-safe immediate or deferred-to-compaction switching, fast and ultrafast speed tiers, persistent and interleaved reasoning, async tools, and Code Mode.

### ACP editor adapter

- Added the optional `synth-code acp` stdio adapter (ACP v1) so external editors and clients such as Zed and Pool can attach to Synth Code sessions with approval bridging.

### Upgraded sign-in, account recovery, and reviews

- Implemented the `synth.auth-session.v1` sign-in contract with macOS Desktop browser PKCE sign-in, visible device-code fallback, unified ChatGPT sign-in across profiles, independent provider recovery, and clearer account and eligibility diagnostics.
- Offline startup recognizes a stored sign-in for the configured service; account eligibility and available usage still require a server check. A conflicting Mac shortcut leaves the previous shortcut available.
- Bound Advisor reviews in external hosts enforce scoped permissions, evidence roots, and a spending limit, show pending questions and delivered answers on reconnect, and remove access on revocation.
- Compare paired results, inspect individual cases, and keep or undo project decisions across sessions; local preferences and recall can be disabled.
- Rex adds saved layouts, typed Lua actions, bounded event hooks, and local evidence panels that preserve hidden views and flag source changes.

## 0.0.5 (2026-12-11)

- Sign in with `synth-code login`. Synth checks eligibility and enforces included usage on the server. `synth-code account` shows your plan and reported usage.
- Agents can run approved workspace commands and read the results. Failed probes report the failure, and agents can request approval to restore their own edits.
- The Manager focuses its messages on actionable problems. The Advisor can wake when a measurement finishes and read the result.
- Synth records successful Synth Code account sign-ins. Package download counts come from aggregate PyPI statistics.

## 0.0.4 (2026-12-10)

Known issue in 0.0.4: the hosted Inkling side-agent session can fail with HTTP 404. Use `synth-code side-agents off` to continue with Core.

### Default-on side agents and provider routing

- Side agents (**Manager**, **Advisor**, and **Visualizer**) are now enabled by default and run on **Inkling** through your Synth plan (`/login synth`), with **GPT** through your ChatGPT sign-in (`/login codex`) also supported for core, side, or both roles (`/providers set synth|codex core|side|both`, `/model`). Manage the preference from the CLI with `synth-code side-agents status|on|off`.
- Added standalone side-agent MCP and draft verification. Use an explicit review run, such as `synth-code --run review-draft serve-mcp` or `synth-code --run verify-draft-example verify-draft REQUEST.json`.

### Bundled plugin packs and TracePress diagnosis

- Added **`tracepress`**, **`dspy`**, and **`gepa-ai`** (with pure-Python `synth_code.gepa_ai_state` and `synth_code.gepa_ai_trace` producer helpers) to the public export alongside `containers`, `core`, `glyph`, `harbor`, `hillclimb`, `jobs`, `pressure`, `subagents`, and `tanha`.
- TracePress raw-journal normalization now inspects nested `source.fact` verification rows (including `heldout-verification` and `row_identity`-indexed measurements) to catch omitted `candidate_reward` entries, explicit row errors, and paired reward regressions with exact `open-step` references and exemptions for complete or in-progress rows.
- Removed the unused beta-only build lane permission from Hillclimb's exported `plugin.toml`.

### Memory, research records, walkthroughs, and hosted artifacts

- Shipped local scoped memory (`synth-code memory`, `pressure`, and `tanha` packs), workspace research records, and structured finished-result walkthroughs.
- Shipped hosted artifacts (`publish`, `pin`, `artifact`, `share`, `unshare`, `archive-artifact`, `restore-artifact`).
- Shipped saved Temper review workflows (`synth-code review-workflow`, `synth-code review-selection`) and kept local resource review (pause and dispute) available on the public edition.

### Glyph views, Rex Lua, MCP and runtime hygiene

- MCP owner connections can discover and inspect Glyph Studio panels from the same workspace, run and state directory. An explicit socket selection is available via `--glyph-panel`.
- Enabled Glyph autoresearch views (`ar-single`, `ar-swarm`) alongside evaluation, optimizer, and evidence inspection views (targeting `synth-glyph` 0.0.5).
- Documented workspace customization in [Customize](docs/CUSTOMIZE.md), covering profiles, `AGENTS.md`, provider routing, MCP, playbooks, compiled limits, and Rex Lua setup for macOS desktop status and resume.
- Added automatic idle exit for detached workspace runtimes. Inspect them with `synth-code runtimes`, or stop a single workspace with `synth-code runtimes stop --workspace "$PWD"`. Stop idle runtimes with `synth-code runtimes stop --idle`, or all runtimes with no work in flight using `synth-code runtimes stop --all`. Add `--force` to include active work.

- Added the DSPy and gepa-ai agent skills, their operator guides, and the TracePress guide. Core can request owner approval to run a confined Python script and read its results.

### Not in public 0.0.4

- **Synth Index**, hosted cloud swarm commands (`swarm-start`, `swarm-file`, `swarm-result`), and MCP approval grants remain outside the public 0.0.4 build (deferred to later releases / beta-only).

## 0.0.3 (2026-12-08)

### Side agents: Manager, Advisor and Visualizer (optional, off by default)

- Three optional side agents can run next to the core agent. They come in the bundled `subagents` pack, which is **off by default**: a new install is still a single agent. Turn it on with `"subagents": "on"` in your profile, and choose which agents run with the profile's `agents` entries.
- **Manager** reviews the run when something may be off, such as a refused action, drift from the goal or a wait on you. Its digest groups refused actions by tool and error with a repeat count, so when the core agent keeps retrying an evaluation that is refused, the Manager sends it one short steer to change course. On a healthy run it stays silent, and a review where nothing changed is skipped without a model call.
- **Advisor** reads results from jobs, Hillclimb runs and metric thresholds. It says what the evidence supports and suggests one next step, or none. It never suggests promoting a candidate without held-out support. It notifies you only for a listed reason, so it stays quiet on a healthy run.
- **Visualizer** keeps the side panels current. It lays out panels from view specs when a new job or data stream appears or a panel goes stale. It writes no widget code, and it stays quiet on a healthy run.
- Side agents work under your approvals. They can't change a file, run a write tool or run an evaluation without your approval. They reach the core agent only through their own queue and never write into its turn. Pending approvals and each agent's history survive a detach and reattach.
- Prompts, tools, wake schedules and playbooks are profile data that you can read and change.
- Quieter and clearer: the Manager no longer posts status chatter on a healthy run, the Advisor no longer proposes status probes you didn't ask for, a Visualizer panel names its source, and side-agent wakes and monitor checks no longer show up in the core agent's transcript. A threshold or count monitor checked on every commit no longer fires again while what it watches is unchanged.
- Approval cards for a file replace lead with the lines that changed, code before docstrings and comments, and a long changed line is cut to its first difference so the change is visible. The core agent's instructions now tell it to ask for approval by proposing the change, not in chat.

### Messages reach the core agent mid-turn

- A message queued for the core agent or a delegated subagent while its turn is running (a side-agent steer, or a delegate's result) is delivered at the turn's next step, instead of waiting for the turn to end. It is delivered once, survives a restart, and is marked as data from the named sender, not from you. A delegate result that was delivered this way no longer opens an extra empty turn afterwards.

### Glyph and Hillclimb GEPA views

- Views adapt to the terminal width. At 48 columns you see run state, the key metrics and one status line. At 80 columns you also get the score curve, rollouts, trials in flight, failures, spend, the subscription window and recent lineage. From 96 columns there is a three-column layout with the Craftax rollout map.
- An evidence inspector for a candidate or trial: the frontier decision and its reason, the policy diff from its parent, paired held-out trials with the confidence interval, failed attempts, and the matching rollout frame. A frame that falls back to the latest map is labeled as such.
- The viewer keeps its place. Move with Up and Down, scroll with PageUp and PageDown, press Enter to inspect a trial and Esc to go back to following. The header reads `LIVE · following` or `INSPECTING · <id> (Esc to follow)`. Selection, scroll and inspection survive live updates and reattaching.
- Spend is never shown as `$0` when it isn't known. Panels show a measured amount, `Spend unavailable`, `Spend unknown (N unpriced ops)` or `Spend in doubt`, and unknown counts show as `?`.
- You can ask the agent to start a Hillclimb GEPA run. It mounts the view and proposes the launch, and the launch waits for your approval.
- When a campaign the agent launched finishes, the agent is woken and reads the result with the new `hillclimb_results` tool (no approval needed). It reports the held-out mean change, the 95% confidence interval and n, the selected policy against the seed, and the spend, and recommends a next step grounded in those numbers. While the campaign is still running, the tool says so and reports no numbers. A finished source no longer shows a stale badge.
- The selected row in the viewer carries a `›` marker, so the selection is visible without color. The Craftax map renders in the Views pane, and view state is kept per run.
- Bundled Hillclimb is pinned to `synth-hillclimb` 0.2.2. 0.2.1 refused every Craftax launch (`invalid gateway wall policy`).
- Runs of the upstream `gepa-ai` optimizer show in the same views. A callback adapter (`synth_code.gepa_ai_glyph`) records gepa-ai's events into a Glyph run. You get the lineage, the candidate frontier, per-example score changes with evaluator feedback, rejected and invalid proposals, and the held-out pass. gepa-ai doesn't report spend, so spend reads `Spend unavailable`. The install includes a walkthrough that replays a recorded Banking77 run. Scores are shown to 4 significant figures, the accept reason says how many cases were correct when scores are 0 or 1 (`6/7 correct over 7 cases`), the view shows an `↑↓ select · Enter inspect` hint, and an 80-column terminal shows three lineage rows.

### MCP servers (Linear first)

- The agent can use tools from MCP servers. Linear is the first curated server.
- Connect with `synth-code mcp add linear` and `synth-code mcp login linear`. In the app, `/mcp` lists your servers with their sign-in state, tool count and whether this workspace has them on, and offers login, tools, enable, disable and logout. You can also sign in with `/login mcp linear`.
- A server is on only in workspaces you enable and trust (`/mcp enable`, or `synth-code mcp enable`). Synth Code never loads MCP servers from a project's own config.
- Reads run without asking. Every write (create, update, delete) shows an approval card with the exact arguments. A tool Synth Code can't classify is treated as a write.
- Read-only code mode (`mcp_run`): the agent can write a short Python script that chains several reads, such as `linear.list_issues(team="SYN", limit=50)`, in one step. The script runs in an offline sandbox with no network, no files and no credentials (`sandbox-exec` on macOS, `bwrap` on Linux), with wall-time, CPU and call limits. Synth Code makes each call itself and checks your grants and trust every time. Only what the script prints goes back to the model. A write inside a script is refused, so every write still needs an approval card.
- Sign-in is OAuth with PKCE in your browser. Synth Code identifies itself with a published client metadata document (CIMD) and falls back to dynamic client registration (DCR) when a server doesn't accept it. Tokens are stored in `~/.synth-code/mcp/credentials/`, readable only by you, and never enter the journal or a model request. `logout` deletes them.
- A run with no one at the terminal never opens a sign-in. A call that needs one is refused with `mcp_auth_required`.
- The side-agent panel moved from `/mcp side` to `/side`.
- See [MCP servers](docs/MCP.md).

### Subscriptions

- Synth and ChatGPT / Codex subscriptions are both first-class model routes, with subscription-window and budget reporting. Sign in with `/login synth` or `/login codex`. See [Data and network](docs/NETWORK.md).

### Concurrency and stability

- One sign-in can run several model calls at once (up to 4), so side agents and delegated subagents no longer wait behind the core agent.
- The core agent is no longer starved by a side agent's call when the upstream admits only one call at a time per sign-in. Synth Code learns that limit, and the core agent's call waits its turn and is then sent, instead of failing with `rate_limit_exceeded`.
- Delegated subagents run on their own credential lane with their own spend guard. If that lane can't be set up, they use the core agent's sign-in, and the receipt says so.
- When a call is refused because other calls in flight on the same sign-in hold the budget, it waits for one of them to settle and sends again, for up to 120 seconds. A call that already streamed output is never sent again.

### Coming in 0.0.4

- Memory (`synth-code memory` and the `pressure` and `tanha` packs) and hosted artifacts (`publish`, `pin`, `artifact`, `share`, `unshare`). In 0.0.3 these commands are not in help and are refused with `edition_unavailable`.
- Standalone `gepa-ai` panels, and the Hillclimb AR-single and AR-swarm views.
- Advisor monitors on any source through approved probes.
- Index (planned for a later release).

## 0.0.2 (2026-12-05)

- Live terminal status, job follow and notices, a task checklist, and a job tray.
- Glyph views and skills, with optional bundled Harbor and Hillclimb views.
- Rex panel integration on macOS, including source navigation from the transcript.
- Known macOS Rex limitation (builds 2275, 2304 and 2308). Command-click on a tool link opens the macOS URL handler. Use an in-pane click, or select the tool with Ctrl+N and press Enter, `f` or `F`.

### Fixes

- `synth-code approvals` with no runtime running now prints a typed `runtime_not_running` error and exits 2. In 0.0.1 it printed a Python traceback.
- Creating a file that already exists is refused with a typed `target_already_exists` error, and failed changes report their real cause.
- `synth-code skills` on a missing or invalid directory exits 2 with `skills_dir_not_found` or `skills_dir_invalid`. It used to report `internal_error`.
- The Rex interaction source is included in the public install.
- When the Rex listener cannot find its block, it now keeps Rex's own error and reports `rex_unavailable` or `block_unavailable`.
- The `synth-code job` commands (`stop`, `status`, `follow`, `modal-attach`) are in the public install, so Rex views can be stopped and read. `job record` and `job snapshot` are not included.
- `rex listen` stops promptly on Ctrl+C or SIGTERM and always clears its binding.
- Pack source feeds exit cleanly on SIGTERM or SIGINT.
- The viewer shows runtime errors as they are. It used to relabel them `viewer_file_unreadable`.

## 0.0.1

### Included

- One agent, Inkling, working in your workspace in the terminal.
- Synth sign-in in the base install: `synth-code login --device --with-inkling --ceiling-micros N` (or `/login synth` inside the app). It is the only sign-in. The `synth` extra is kept as an empty alias for this release.
- Workspace tools: `read_file`, `count_bytes`, `create_file` and `replace_file`. No shell.
- Every file change held for your approval; approved changes are journaled, and reattaching shows the committed history without resending the turn.
- A turn runs as a series of steps: Inkling reads, proposes changes and continues after each of your decisions, up to 32 steps per turn. Cancelling between steps sends nothing further and denies any change still waiting.
- Approvals: each proposed change shows as a card with a diff preview. Press `a` to approve, `d` to deny, `v` to view the full diff, or use `/approve`, `/deny` and `/approvals`. Outside the app, `synth-code approvals [--json]` lists pending changes and recent decisions. If the change differs from what you were shown, approval is refused and the new card is shown.
- A message sent while a turn is running is not mixed into that turn: it is refused as steering (`active_turn_not_steerable`) and runs as the next turn.
- Runs made with an earlier, retired agent stay readable; continuing one is refused with `provider_retired`.
- A usage receipt per turn: model, Synth receipt id per step, and accounting fields as reported or unreported. Spend stops at the sign-in's ceiling.
- Saving a v0.01 run as a read-only HTML transcript (`synth-code convert-v0.01-history`).
- Wheels for macOS 15 or later on Apple Silicon and for Linux x86_64 with glibc 2.39 or later.
- No telemetry and no crash reporting. See [Data and network](docs/NETWORK.md) and [Security](SECURITY.md).

### Coming later

Multi-agent work is not in 0.0.1. Hosted artifacts and Index are also not in 0.0.1; their commands are refused with `edition_unavailable`.

- 0.0.4: hosted artifacts — publishing, sharing and unsharing.
- Later release: Index.
