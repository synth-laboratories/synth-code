// Pieces that several pages share: a closed part that says what it holds, a list of facts, a menu.
const NotebookParts = (() => {
  "use strict";

  const EDGE = 8, MENU_ROW = 30, MENU_WIDTH = 300;
  let menus = 0;

  // Closed, a part is one line: its name and what it holds now. Whether it is open lives in the
  // panel's state, so a refresh keeps it; `state.reveal` names one part to open and go to.
  function part(ui, key, title, note, ...content) {
    const { h, state, onMount } = ui;
    const open = state.parts || (state.parts = {});
    if (state.reveal === key) open[key] = true;
    const body = h("div", { class: "card" }, ...content);
    const section = h("details", { class: "fold", open: !!open[key], "data-part": key,
      ontoggle: event => { open[key] = event.currentTarget.open; } },
      h("summary", {}, h("span", { class: "fold-title" }, title),
        note ? h("span", { class: "fold-note", title: note }, note) : null), body);
    if (state.reveal === key) onMount(() => {
      delete state.reveal;
      section.scrollIntoView({ block: "start" });
      body.querySelector("input,select,textarea,button")?.focus({ preventScroll: true });
    });
    return section;
  }

  // Who signs: the name used last in this project. Known, it is one closed line.
  async function loadAuthor(ui) {
    if (ui.state.author === undefined) ui.state.author = await ui.loadDraft("author") || "";
  }
  function author(ui, changed) {
    const { h, state, field, input } = ui;
    const known = state.author;
    const name = input(known || "", known ? "Author" : "", value => {
      state.author = value; changed();
      void ui.saveDraft("author", value).catch(() => ui.notice("Author not remembered", "warn"));
    });
    return known ? h("details", {}, h("summary", {}, "Author · " + known), name) : field("Author", name);
  }

  const facts = (h, pairs) => h("dl", { class: "facts" },
    ...pairs.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]));

  // What only a proof needs, a digest, an id or a record, is one closed line that every page names alike.
  const DIGEST = /^(sha256:)?[0-9a-f]{10,}$/;
  const isRecord = (label, value) => label === "Details" || (typeof value === "string" ? DIGEST.test(value)
    : !/\d/.test(label) && !(Array.isArray(value) && value.every(item => typeof item === "string")));
  // The app writes the pasteboard, so that a page of the notebook knows where the words come from.
  let app = null;
  const copiesWith = send => { app = send; };
  const put = (text, from = null) => app ? app(text, from) : navigator.clipboard.writeText(text);
  // The chosen lines with what is below them, as the app reads who wrote them.
  function copiedLines({ blocks, revision }, selectedIds) {
    const lines = NotebookOutline.topLevelSelected(blocks, selectedIds).flatMap(root => {
      const at = blocks.findIndex(block => block.id === root.id);
      return blocks.slice(at, NotebookOutline.subtreeEnd(blocks, at));
    });
    return { kind: "notebook", revision, lines: lines.map(({ id, text }) => ({ id, text })) };
  }
  // Words that are chosen in a panel. `data-from` names the message or the line they stand in.
  function onCopy(event) {
    if (event.defaultPrevented || event.target?.closest?.("textarea,input")) return;
    const chosen = document.getSelection();
    if (!chosen?.rangeCount || chosen.isCollapsed) return;
    const formulas = NotebookMath.copied(chosen), at = chosen.getRangeAt(0).commonAncestorContainer;
    const text = formulas ?? (app ? chosen.toString() : "");
    if (!text) return;
    const from = (at.nodeType === 1 ? at : at.parentElement)?.closest("[data-from]")?.dataset.from;
    event.clipboardData?.setData("text/plain", text);
    event.preventDefault();
    if (app) void app(text, from ? JSON.parse(from) : null);
  }
  if (typeof document !== "undefined" && document.addEventListener) document.addEventListener("copy", onCopy);
  async function copy(text, shown) {
    try { await put(text); }
    catch {
      const range = document.createRange(), selection = window.getSelection();
      range.selectNodeContents(shown);
      selection.removeAllRanges(); selection.addRange(range);
      if (!document.execCommand("copy")) return false;
      selection.removeAllRanges();
    }
    return true;
  }
  const record = (h, button, values) => h("details", { class: "record" }, h("summary", {}, "Details"),
    h("div", { class: "stack" }, ...recordParts(h, button, values)));
  function recordParts(h, button, values) {
    return Object.entries(values).filter(([, value]) => value !== null && value !== undefined && value !== "").map(([name, value]) => {
        const text = typeof value === "string" ? value : JSON.stringify(value, null, 2), shown = h("pre", {}, text);
        const control = button("Copy", async () => { control.textContent = await copy(text, shown) ? "Copied" : "Not copied"; }, "quiet");
        control.setAttribute("aria-label", "Copy " + name);
        return h("div", { class: "record-part" }, h("span", { class: "small" }, name), control, shown);
      });
  }

  // What runs says how long: the same words and seconds until `running` ends or the page is drawn again.
  function elapsed(status, word, since, running, tone = "") {
    const node = status("", tone);
    const say = () => { node.textContent = word + " · " + Math.max(0, Math.floor((Date.now() - since) / 1000)) + " s"; };
    say();
    const timer = setInterval(() => { if (node.isConnected && running()) say(); else clearInterval(timer); }, 1000);
    return node;
  }

  // What a limit left out of a list, one mark for each kind.
  const limited = (status, cuts) => (cuts || []).map(cut => status(cut.shown + " of " + cut.total + " " + cut.part, "warn"));

  // Below the button when there is room, else above it, and on the side that has room.
  function place(panel, opener, rows) {
    const at = opener.getBoundingClientRect(), style = panel.style;
    const below = window.innerHeight - at.bottom > rows * MENU_ROW + EDGE * 2 || at.top < window.innerHeight / 2;
    style.top = below ? at.bottom + 4 + "px" : "auto";
    style.bottom = below ? "auto" : window.innerHeight - at.top + 4 + "px";
    const right = at.right > window.innerWidth / 2;
    style.right = right ? Math.max(EDGE, window.innerWidth - at.right) + "px" : "auto";
    style.left = right ? "auto" : Math.max(EDGE, Math.min(at.left, window.innerWidth - EDGE - MENU_WIDTH)) + "px";
  }

  // A button and what it opens. The top layer keeps the panel whole inside a scrolling box, and the
  // browser gives it Escape and focus on return.
  function popover(ui, label, { text, className = "quiet", role = "dialog", rows = 6 }, ...content) {
    const { h } = ui;
    const id = "menu-" + (++menus);
    const opener = h("button", { type: "button", class: className, popovertarget: id,
      "aria-haspopup": role, "aria-label": label, title: label }, text);
    const panel = h("div", { id, popover: "auto", role, class: "menu", "aria-label": label,
      onbeforetoggle: event => { if (event.newState === "open") place(panel, opener, rows); },
      ontoggle: event => { if (event.newState === "open") panel.querySelector("button,select,input")?.focus(); },
    }, ...content);
    return { host: h("span", { class: "menu-host" }, opener, panel), panel };
  }

  // `items` are { label, run, tone?, note? }; an absent action is null.
  function menu(ui, label, items, { text = "⋯", className = "quiet more" } = {}) {
    const { h, button } = ui;
    const actions = items.filter(Boolean);
    if (!actions.length) return null;
    const rows = actions.map(item => {
      const control = button(item.label, item.run, "item" + (item.tone ? " " + item.tone : ""));
      control.setAttribute("role", "menuitem");
      if (item.note) control.append(h("span", { class: "muted small" }, item.note));
      return control;
    });
    const list = h("div", { onclick: () => panel.hidePopover(), onkeydown: event => {
      const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      rows[(rows.indexOf(document.activeElement) + step + rows.length) % rows.length].focus();
    } }, ...rows);
    const { host, panel } = popover(ui, label, { text, className, role: "menu", rows: rows.length }, list);
    return host;
  }

  // Where a promoted block came from. The record of the block names it: a proof, a pinned figure or a turn.
  const promotion = (() => {
    const PLACES = {
      proof: { word: "From proof", open: (ui, from) => ui.show("theory", { file: from.file, name: from.declaration,
        receiptId: from.receipt_id, declarations: null, preview: null, request: null }) },
      figure: { word: "From figure", open: (ui, from) => ui.show("evidence", { revision: from.evidence_revision }) },
      thread: { word: "From conversation", open: (ui, from) => ui.show("ask", { thread_id: from.thread, focusTurn: from.turn }) },
    };
    const kindOf = source => String(source || "").split(":")[0];
    const named = source => kindOf(source) === "thread" ? null : PLACES[kindOf(source)]?.word || null;
    // A static figure keeps its caption beside its run. A kept file has the caption alone.
    const caption = pin => {
      try { return JSON.parse(pin.outcome).caption || pin.source_path; } catch { return pin.outcome || pin.source_path; }
    };
    function origin(ui, block) {
      const { h, button, row, status } = ui;
      let kept = null;
      try { kept = JSON.parse(block?.metadata || "{}").promotion; } catch { return null; }
      const place = kept && PLACES[kindOf(kept.source)];
      if (!place) return null;
      const [thread, turn] = kept.source.slice("thread:".length).split("#");
      const from = kept.origin || { thread, turn };
      const name = from.declaration || from.figure_path || kept.author;
      return row(status(place.word), button(name, () => place.open(ui, from), "quiet"),
        from.check === "checked" ? status("Checked", "good") : null,
        from.source_state && from.source_state !== "current" ? status("Lean source changed", "warn") : null,
        from.data?.length ? h("span", { class: "muted small" }, from.data.map(([path]) => path).join(", ")) : null);
    }
    return { caption, named, origin };
  })();

  // Words that only the name of their field made secret. The person sees each and decides.
  function removedWords(ui, plan) {
    const { state, call, h, row, button, status, refresh } = ui;
    const kept = plan.keep_words || [];
    const again = async keep_words => {
      const request = { ...state.request, keep_words };
      const next = await call("agent/preview", request);
      if (state.plan !== plan) return;
      Object.assign(state, { plan: next, request });
      return refresh();
    };
    return [
      ...(plan.removed_words || []).map(item => row(status("Removed · " + item.name, "warn"),
        h("span", { class: "grow small mono" }, item.text),
        button("Send as written", () => again([...kept, item.id]), "quiet"))),
      kept.length ? row(status("Sent as written · " + kept.length, "warn"), button("Remove again", () => again([]), "quiet")) : null,
      ...(plan.hidden_words || []).map(item => row(status("Still hidden · " + item.name, "warn"),
        h("span", { class: "grow small" }, "This looks like a key, so no model gets it: "), h("span", { class: "small mono" }, item.text))),
    ];
  }

  // Which companies get the words, and whether the person lets them for this folder. The answer names that question.
  function closedModel(plan) { return (plan.model_access?.access || "open") !== "open"; }
  function modelAccess(ui, plan) {
    const { state, call, h, row, button, status, refresh } = ui;
    const asked = plan.model_access;
    if (!closedModel(plan)) return [];
    if (asked.access === "closed") return [row(status("Model closed", "warn"), h("span", { class: "grow small" }, asked.text))];
    const allow = async () => {
      const answer = await call("agent/allow_model", { provider: plan.provider, model: plan.model_id, shown: asked.shown });
      if (state.plan !== plan) return;
      state.plan = { ...plan, model_access: answer.model_access };
      return refresh();
    };
    return [row(status(asked.title, "warn"), h("span", { class: "grow small" }, asked.text), button("Allow for this project", allow, "quiet"))];
  }

  return { author, closedModel, copiedLines, copiesWith, elapsed, facts, isRecord, limited, loadAuthor, menu, modelAccess, part, popover, promotion, put, record, recordParts, removedWords };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookParts = NotebookParts;

// How a quoted selection reads to a person. The agent gets the exact excerpt.
const NotebookQuote = {
  title({kind, target_id, filters}, project) {
    if (kind === "block") {
      const page = project?.pages?.find(item => item.blocks?.some(block => block.id === target_id));
      return page ? `${page.title}, line ${page.blocks.findIndex(block => block.id === target_id) + 1}` : "Notebook block";
    }
    if (kind === "thread") return "Answer";
    if (kind === "view") return "View";
    if (kind === "plot") return "Run " + (/^[0-9a-f]{8}/.test(target_id) ? target_id.slice(-6) : target_id.slice(0, 24));
    if (kind === "theorem" && filters?.declaration) return filters.declaration + " · " + target_id;
    return target_id;
  },
  // A note and an answer are prose and may hold formulas. A file, a theorem and a plot are shown as they are.
  shown(h, context) {
    return ["block", "thread"].includes(context.kind) ? NotebookMath.inline(h, context.excerpt) : this.text(context);
  },
  attachment(h, context) {
    const quote = this.text(context);
    if (context.kind !== "trial" || !quote.startsWith("Saved trial · ")) return h("blockquote", {}, quote);
    const lines = quote.split("\n");
    const body = [lines[1].replace(/^Result candidate · /, ""), ...lines.slice(3)].join("\n");
    return h("div", { class: "stack" }, h("blockquote", {}, body),
      h("details", {}, h("summary", {}, "Trial source"), h("blockquote", {}, [lines[0], lines[2]].join("\n"))));
  },
  text({kind, excerpt, filters}) {
    if (kind === "theorem" && filters?.check) return excerpt + "\n\n" + filters.check.text;
    if (kind === "trial" && filters?.source_digest && excerpt?.startsWith("{")
        && typeof NotebookExperimentAnswer !== "undefined") {
      try {
        const data = JSON.parse(excerpt);
        if (data.run_id === filters.run_id && Array.isArray(data.rows)) {
          return NotebookExperimentAnswer.line({ ...data, source_digest: filters.source_digest }, filters.pair, true);
        }
      } catch { /* A historical quote without a structured comparison stays readable as recorded. */ }
    }
    if (kind !== "plot" || !excerpt.startsWith("{")) return excerpt;
    const {rows, x_min: from, x_max: to} = JSON.parse(excerpt);
    const range = from === null && to === null ? [] : [`X ${from ?? "…"} to ${to ?? "…"}`];
    return [...range, ...rows.map(item => `${item.id} · X ${item.x} · Y ${item.y}`)].join("\n");
  },
};
