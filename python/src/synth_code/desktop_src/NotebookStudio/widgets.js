// The page of a tool an agent wrote. New code is read here first: what it reads, what it may do, every line,
// and what changed since the last code this person ran. Run approves exactly the code on the page; the engine
// refuses any other. The page's own memory of what was run only decides whether to call the code new.
const NotebookTools = (() => {
  "use strict";

  const Script = NotebookToolScript;
  const { facts, menu, part } = NotebookParts;
  const MEMORY = "tools-run-v1", CODES_MAX = 8, TOOLS_MAX = 64, ERRORS_SHOWN = 3;
  // After one of these the page shows something that is no longer so.
  const OUTDATED = new Set(["widget_code_changed", "widget_changed", "widget_not_running", "widget_missing", "block_stale", "stale_project_revision"]);
  const callID = () => [...crypto.getRandomValues(new Uint8Array(8))].map(byte => byte.toString(16).padStart(2, "0")).join("");
  const plural = (count, word) => `${count.toLocaleString("en-US")} ${word}${count === 1 ? "" : "s"}`;

  function ago(stamp) {
    const then = new Date(stamp), minutes = Math.floor((Date.now() - then) / 60000);
    if (minutes < 1) return "Just now";
    if (minutes < 60) return `${minutes} min ago`;
    if (minutes < 24 * 60) return `${Math.floor(minutes / 60)} h ago`;
    return then.toLocaleDateString(undefined, { month: "short", day: "numeric", ...(then.getFullYear() === new Date().getFullYear() ? {} : { year: "numeric" }) });
  }

  // Which code this person ran, newest first, for each tool.
  async function readMemory(ui) {
    if (ui.state.ran) return;
    let saved = null;
    try { saved = JSON.parse(await ui.loadDraft(MEMORY) || "{}"); } catch (error) { if (!(error instanceof SyntaxError)) throw error; }
    const codes = value => Array.isArray(value) && value.every(item => typeof item === "string");
    ui.state.ran = Object.fromEntries(Object.entries(saved && typeof saved === "object" ? saved : {}).filter(([, value]) => codes(value)));
  }
  function remember(ui, id, code) {
    const { [id]: codes = [], ...others } = ui.state.ran;
    ui.state.ran = { [id]: [code, ...codes.filter(item => item !== code)].slice(0, CODES_MAX), ...Object.fromEntries(Object.entries(others).slice(0, TOOLS_MAX - 1)) };
    void ui.saveDraft(MEMORY, JSON.stringify(ui.state.ran)).catch(() => ui.notice("Review not remembered", "warn"));
  }

  const STAGES = {
    review: ["Needs review", "pill wanted"], renewed: ["New version · Needs review", "pill wanted"], running: ["Running", "status live"],
    stopped: ["Stopped", "status"], failed: ["Failed", "status bad"], no_interpreter: ["Unavailable", "status"],
  };
  function stageOf({ state, code_revision: code }, ran = []) {
    if (state !== "stopped") return state;
    return ran.includes(code) ? "stopped" : ran.length ? "renewed" : "review";
  }
  const stageMark = (h, stage) => h("span", { class: STAGES[stage][1], "data-stage": stage }, STAGES[stage][0]);

  function list(ui, tools) {
    const { h, root, state, status } = ui;
    root.append(tools.length ? h("div", { class: "list", role: "group", "aria-label": "Agent tools" }, tools.map(tool =>
      NotebookBlockKinds.entry(ui, "widget", { id: tool.widget_id, title: tool.title, where: tool.page,
        state: tool.error ? status(ui.reason(tool.error), "bad") : stageMark(h, stageOf(tool, state.ran[tool.widget_id])) })))
      : status("No agent tools"));
  }

  // The versions of one tool, newest first. A saved project keeps every one of them.
  async function versionsOf(ui, id, revision) {
    const { state, call } = ui;
    if (state.versions?.id !== id || state.versions.revision !== revision) {
      const { versions, truncated } = await call("widgets/versions", { widget_id: id });
      state.versions = { id, revision, truncated, rows: versions.reverse() };
    }
    return state.versions;
  }
  async function scriptOf(ui, id, revision) {
    const scripts = ui.state.scripts ??= new Map(), key = `${revision}/${id}`;
    if (!scripts.has(key)) {
      const { pages } = await ui.call("project/revision", { revision });
      scripts.set(key, NotebookMath.metadata(pages.flatMap(page => page.blocks).find(block => block.id === id)).widget.script);
    }
    return scripts.get(key);
  }

  function abilities(ui, { widget, limits }) {
    const { h } = ui;
    const reads = widget.sources.map(source => {
      const columns = widget.panels.filter(panel => panel.source === source.id)
        .flatMap(panel => [panel.label, panel.value, ...(panel.where || []).map(rule => rule.column), ...(panel.sort ? [panel.sort.column] : [])]);
      return h("div", {}, `${source.path || "Run " + source.action_id} · ${[...new Set(columns)].map(NotebookViews.column).join(", ")}`);
    });
    return facts(h, [["Reads", reads], ["Can", "Filter, sort and select these rows, propose a message"],
      ["Cannot", "Open files, use the network, change notes, send"], ["Stops after", Script.limitWords(limits)]]);
  }

  // One line for each fault: where in the script, what, and the way on.
  function problems(ui, result) {
    const { h, row, status, button, state, refresh } = ui;
    const seen = new Map(result.errors.map(error => [`${error.line} ${error.code} ${error.detail}`, error])), all = [...seen.values()];
    return all.slice(0, ERRORS_SHOWN).map((error, index) => {
      const words = Script.errorWords(error, result.limits), place = error.line === null ? null : `Line ${error.line}`;
      const node = h("div", { class: "row tool-error", role: "alert" },
        place ? button(place, () => { (state.parts ??= {}).script = true; state.goTo = error.line; return refresh(); }, "quiet") : null,
        h("span", { class: "bad grow", title: words }, words),
        all.length > ERRORS_SHOWN && index === ERRORS_SHOWN - 1 ? status(`${all.length - ERRORS_SHOWN} more`) : null,
        index || result.state === "no_interpreter" ? null : button("Ask", () => compose(ui, result, `${place ? place + " of the" : "The"} tool “${result.widget.title}” fails: ${words}`), "quiet"));
      return node;
    });
  }

  // The composer keeps what was already written there and adds these words.
  function compose(ui, result, words, context = { kind: "block", target_id: result.widget_id, revision: result.project_revision }) {
    return ui.show("ask", { context: { ...context, excerpt: result.widget.title }, addition: words, plan: null, intent: "answer", pendingTurn: null });
  }

  function sources(ui, result, guarded, named) {
    const { status, button, state, call, changed, refresh, h } = ui;
    const old = result.sources.filter(source => source.state !== "current"), stale = old.some(source => source.state === "stale");
    if (!old.length) return named ? status(result.sources.map(source => source.from).join(" · ")) : null;
    return [...old.map(source => h("span", { class: "pill warn", title: source.from }, `${source.from} · ${NotebookViews.stateText(source.state)}`)),
      button("Refresh", async () => {
        if (!stale) return refresh();
        state.fresh = await guarded(() => call("widgets/refresh", { widget_id: result.widget_id, expected_revision: result.widget_revision }));
        await changed();
      }, "quiet")];
  }

  function keyRow(ui, result, press) {
    const { h, row, button, root } = ui;
    if (!result.keys.length || result.state !== "running") return null;
    const controls = new Map(result.keys.map(({ keys, title }) => {
      const control = button("", () => press(keys), "quiet tool-key");
      control.append(h("span", { class: "kbd" }, Script.keyName(keys)), title);
      control.dataset.focus = keys;
      control.setAttribute("aria-label", title || Script.keyName(keys));
      return [keys, control];
    }));
    const listen = event => {
      if (!root.isConnected || !ui.active()) return window.removeEventListener("keydown", listen);
      if (!event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || event.repeat || event.isComposing || event.target.closest?.("input,select,textarea")) return;
      // Option changes the letter that arrives, so the key itself is read.
      const control = controls.get("alt+" + (/^(?:Key|Digit)([A-Z0-9])$/.exec(event.code)?.[1] || "").toLowerCase());
      if (control) { event.preventDefault(); control.click(); }
    };
    window.addEventListener("keydown", listen);
    return row([...controls.values()]);
  }

  async function versions(ui, result, guarded) {
    const { h, row, status, button, state, call, project, changed, refresh, active } = ui, id = result.widget_id;
    const open = !!state.parts?.versions, held = open ? await versionsOf(ui, id, result.project_revision) : null;
    if (!active()) return null;
    const chosen = held?.rows.find(item => item.widget_revision === state.version && item.widget_revision !== result.widget_revision);
    const earlier = chosen ? await scriptOf(ui, id, chosen.restore_from) : null;
    if (!active()) return null;
    const section = part(ui, "versions", "Versions", null, held ? h("div", { class: "list" }, held.rows.map((item, index) => {
      const current = item.widget_revision === result.widget_revision, when = ago(item.saved_at);
      // The first version is numbered one only when the list goes back that far.
      const name = h("span", { class: "grow" }, held.truncated ? when : `Version ${held.rows.length - index}`), note = held.truncated ? [] : [when];
      const line = current ? h("div", { class: "item row" }, name, status(["Current", ...note].join(" · "))) : button("", () => {
        state.version = item === chosen ? null : item.widget_revision; return refresh();
      }, "item row" + (item === chosen ? " selected" : ""));
      if (!current) { line.append(name, status([...(item.code_revision === result.code_revision ? ["Same script"] : []), ...note].join(" · "))); line.dataset.focus = item.widget_revision; }
      line.title = [item.title, new Date(item.saved_at).toLocaleString()].join(" · ");
      if (item !== chosen) return line;
      return [line, h("div", { class: "stack version" }, earlier === result.widget.script ? null : Script.view(h, earlier, { before: result.widget.script, label: "Earlier script" }),
        row(button("Restore", async () => {
          state.fresh = await guarded(() => call("widgets/restore", { widget_id: id, restore_from: item.restore_from, project_revision: project.revision }));
          state.version = null;
          await changed();
        }), status(earlier === result.widget.script ? "Same script" : Script.count(Script.changes(result.widget.script, earlier)))))];
    })) : null, held?.truncated ? status("Older versions not listed", "warn") : null);
    section.addEventListener("toggle", () => { if (section.open && !held) void refresh(); });
    return section;
  }

  function head(ui, tools, id, ...actions) {
    const { h, select, state, refresh } = ui;
    const picker = select(tools.map(tool => [tool.widget_id, tool.title]), id, value => { choose(state, value); return refresh(); });
    picker.setAttribute("aria-label", "Agent tool");
    picker.title = tools.find(tool => tool.widget_id === id)?.title || "";
    return h("div", { class: "row page-head" }, picker, actions);
  }
  function choose(state, id) {
    Object.assign(state, { toolID: id, shownID: id, fresh: null, looks: {}, version: null, goTo: null, parts: {} });
  }

  async function tool(ui, tools, result) {
    const { root, state, h, row, status, button, call, refresh, changed, navigate, ask } = ui, id = result.widget_id;
    const ran = state.ran[id] || [], stage = stageOf(result, ran), unread = stage === "review" || stage === "renewed";
    // When the page fell behind, it reads the tool again, and the reason still shows.
    const guarded = async work => {
      try { return await work(); }
      catch (error) { if (OUTDATED.has(error.code)) { await changed(); } throw error; }
    };
    const take = async work => { state.fresh = await guarded(work); await refresh(); };
    const run = () => take(async () => {
      const started = await call("widgets/run", { widget_id: id, code_revision: result.code_revision });
      remember(ui, id, result.code_revision);
      (state.parts ??= {}).script = started.state === "failed" && started.errors.some(error => error.line !== null);
      return started;
    });
    const go = stage === "running" ? button("Stop", () => take(() => call("widgets/stop", { widget_id: id }))) : button("Run", run, "primary");
    go.dataset.focus = "run";
    root.append(h("section", { class: "stack tool-top" },
      head(ui, tools, id, go, menu(ui, "Tool actions", [
        { label: "Ask", run: () => ask({ kind: "block", target_id: id, excerpt: result.widget.title }) },
        { label: "Open page", run: () => navigate(result.page_id, id) },
        { label: "All tools", run: () => { choose(state, null); return refresh(); } }])),
      row(stageMark(h, stage), sources(ui, result, guarded, !unread)),
      problems(ui, result), keyRow(ui, result, keys => take(() => call("widgets/press", { widget_id: id, keys })))));

    const looks = state.looks ??= {}, live = !["stopped", "review", "renewed"].includes(stage);
    const definitions = new Map(result.widget.panels.map(panel => [panel.id, panel]));
    const panels = result.panels.map(panel => {
      const act = (method, args) => take(() => call("widgets/call", { widget_id: id, panel: panel.id,
        call: { schema: "synth.block-call.v1", call_id: callID(), data_revision: panel.data_revision, method, args } }));
      const send = async () => {
        const { payload, context } = await guarded(() => call("widgets/send", { widget_id: id, panel: panel.id }));
        await act("drop_draft", {});
        return compose(ui, result, payload, context);
      };
      return NotebookToolPanels.draw(ui, panel, definitions.get(panel.id), { act: live ? act : null, send, open: looks[panel.id] ??= {} });
    });

    const drawn = h("div", { class: "tool-panels", tabindex: -1 }, panels);
    // The palette goes to a part by its name. One that stands open already only takes the focus.
    const arrive = (key, node) => {
      if (state.reveal !== key) return;
      delete state.reveal;
      ui.onMount(() => { node.scrollIntoView({ block: "start" }); node.focus(); });
    };
    if (!unread && panels.length) { root.append(drawn); arrive("preview", drawn); }
    const count = plural(Script.lines(result.widget.script).length, "line");
    if (unread) {
      let before = null;
      if (stage === "renewed") {
        const { rows } = await versionsOf(ui, id, result.project_revision), last = ran.map(code => rows.find(item => item.code_revision === code)).find(Boolean);
        if (last) before = await scriptOf(ui, id, last.restore_from);
        if (!ui.active()) return;
      }
      const same = before === result.widget.script, script = Script.view(h, result.widget.script, { before: same ? null : before });
      arrive("script", script);
      root.append(abilities(ui, result), h("section", { class: "card" },
        row(h("h3", {}, "Script"), status(before === null ? count : same ? "Same script, other rows" : Script.count(Script.changes(before, result.widget.script)) + " since your last run")),
        script));
      if (panels.length) root.append(part(ui, "preview", "Rows", result.panels.map(panel => panel.title).join(" · "), drawn));
    } else {
      const script = Script.view(h, result.widget.script, { failed: result.errors.find(error => error.line !== null)?.line ?? null });
      root.append(part(ui, "script", "Script", count, abilities(ui, result), script));
      if (state.goTo) {
        const line = script.querySelector(`[data-line="${state.goTo}"]`);
        state.goTo = null;
        ui.onMount(() => line?.scrollIntoView({ block: "center" }));
      }
    }
    const kept = await versions(ui, result, guarded);
    if (kept) root.append(kept);
  }

  // A tool that cannot be read still has its name, its reason and a way out.
  function unreadable(ui, tools, id, error) {
    const { root, h, row, status, button, call, state, refresh } = ui;
    root.append(h("section", { class: "stack" }, head(ui, tools, id, button("All tools", () => { choose(state, null); return refresh(); }, "quiet")),
      row(status(ui.reason(error.code || error.message), "bad"), error.code === "widget_storage_unavailable"
        ? button("Stop", async () => { state.fresh = await call("widgets/stop", { widget_id: id }); return refresh(); }) : button("Retry", refresh, "quiet"))));
  }

  Studio.register("widgets", async function render(ui) {
    const { state, call, active } = ui;
    const { widgets: tools } = await call("widgets/list");
    if (!active()) return;
    await readMemory(ui);
    if (!active()) return;
    if (state.toolID !== state.shownID) choose(state, state.toolID);
    const id = tools.some(tool => tool.widget_id === state.toolID) ? state.toolID : null;
    if (!id) return list(ui, tools);
    let result = state.fresh?.widget_id === id ? state.fresh : null;
    state.fresh = null;
    if (!result) {
      try { result = await call("widgets/get", { widget_id: id }); }
      catch (error) { if (active()) unreadable(ui, tools, id, error); return; }
      if (!active()) return;
    }
    return tool(ui, tools, result);
  });
  return { abilities };
})();
