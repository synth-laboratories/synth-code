// Kept proof attempts: when each ran, what stopped it first, why the owner thinks so, and two of them side by side.
const NotebookAttempts = (() => {
  "use strict";

  const ERRORS_SHOWN = 8, NOT_RECORDED = "Not recorded";
  // Lean's `file:line:column: severity: text`. The screen writes `refused` where Lean writes `error`.
  const PLACED = /^(?:\.\/)?(.+?\.lean):(\d+):(\d+): (error|warning|info|refused)(?:\([\w.]+\))?: ?(.*)$/;
  // These endings are no complaint about the source, so what Lean printed beside them is no error.
  const WITHOUT_ERROR = new Set(["checked", "unapproved_axioms", "cancelled", "in_doubt"]);

  // Each message with the lines under it, up to the next message.
  function messages(diagnostics) {
    const found = [];
    for (const line of diagnostics.split("\n")) {
      const match = PLACED.exec(line);
      if (match) found.push({ file: match[1], line: Number(match[2]), severity: match[4], text: match[5] });
      else if (found.length) found.at(-1).text += "\n" + line;
    }
    return found.map(item => ({ ...item, text: item.text.trim() }));
  }

  // What stopped an attempt, first cause first. An ending without a place in the source keeps its own words.
  function errors(receipt) {
    const diagnostics = receipt.diagnostics || "";
    const placed = messages(diagnostics).filter(item => ["error", "refused"].includes(item.severity));
    if (placed.length) return placed;
    if (receipt.refusal) return [{ text: receipt.refusal.detail.trim() }];
    if (WITHOUT_ERROR.has(receipt.status)) return [];
    const last = diagnostics.split("\n").filter(line => line.trim()).at(-1);
    return last ? [{ text: last.trim() }] : [];
  }

  const place = error => error.file ? error.file + " L" + error.line + " · " : "";
  const firstLine = error => place(error) + error.text.split("\n", 1)[0];
  const started = receipt => receipt.created_at ? new Date(receipt.created_at).toLocaleString() : NOT_RECORDED;
  const took = receipt => Number.isFinite(receipt.elapsed_seconds) ? receipt.elapsed_seconds.toFixed(1) + " s" : null;
  const held = state => state.attempts ||= { picks: [], files: null, editing: null, draft: "" };

  // The owner's reasons by receipt. The checks stay readable when the reasons are not.
  async function load(ui) {
    try { return { reasons: (await ui.call("theory/reasons")).reasons ?? {}, problem: null }; }
    catch (error) { return { reasons: {}, problem: error.message }; }
  }

  // The sources that differ, read from what each check kept. The files on disk may have moved on.
  async function changedFiles(ui, [before, after]) {
    const left = before.preview.source_digests, right = after.preview.source_digests;
    const paths = [...new Set([...Object.keys(left), ...Object.keys(right)])].filter(path => left[path] !== right[path]).sort();
    const source = async (receipt, path) =>
      (await ui.call("theory/reopen", { receipt_id: receipt.receipt_id, file: path })).source;
    return Promise.all(paths.map(async path => {
      if (!(path in left)) return { path, only: "Later attempt only" };
      if (!(path in right)) return { path, only: "Earlier attempt only" };
      try { return { path, before: await source(before, path), after: await source(after, path) }; }
      catch (error) { return { path, problem: error.message }; }
    }));
  }

  // Two attempts, the earlier one first.
  const chosen = (picks, history) => picks.map(id => history.find(item => item.receipt_id === id)).filter(Boolean)
    .sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));

  async function pick(ui, history, id) {
    const own = held(ui.state);
    own.picks = own.picks.includes(id) ? own.picks.filter(item => item !== id) : [...own.picks.slice(-1), id];
    own.files = null;
    await ui.refresh();
    const picks = own.picks, pair = chosen(picks, history);
    if (pair.length < 2) return;
    const files = await changedFiles(ui, pair);
    if (own.picks !== picks) return;
    own.files = files;
    await ui.refresh();
  }

  function comparison(ui, pair, { reasons, outcome, tone }) {
    const { h, status, button, state } = ui, own = held(state);
    const mono = text => h("span", { class: "mono" }, text);
    const names = list => list.length ? mono(list.join(", ")) : "None";
    const axioms = receipt => {
      const read = receipt.epistemic_summary?.axioms;
      return read?.verified ? names(read.reported) : "Not read";
    };
    const said = receipt => {
      const all = errors(receipt);
      if (!all.length) return "None";
      return h("div", { class: "stack" }, all.slice(0, ERRORS_SHOWN).map(error =>
        h("div", { class: "mono attempt-error" }, place(error) + error.text)),
        all.length > ERRORS_SHOWN ? NotebookParts.limited(status, [{ shown: ERRORS_SHOWN, total: all.length, part: "errors" }]) : null);
    };
    const line = (label, tell) => h("tr", {}, h("th", { scope: "row" }, label), pair.map(receipt => h("td", {}, tell(receipt))));
    // Told only when the two attempts differ in it.
    const differing = (label, value, tell) => {
      const [a, b] = pair.map(receipt => JSON.stringify(value(receipt) ?? null));
      return a === b ? null : line(label, tell);
    };
    const project = receipt => receipt.preview.lean_project;
    const claims = pair.map(receipt => receipt.preview.claim_digest);
    const files = own.files;
    return h("section", { class: "stack", "aria-label": "Attempt comparison" },
      h("table", { class: "attempt-pair" },
        h("thead", {}, h("tr", {}, h("td", {}), h("th", { scope: "col" }, "Earlier"), h("th", { scope: "col" }, "Later"))),
        h("tbody", {},
          line("Result", receipt => status(outcome(receipt), tone(receipt.status))),
          line("Started", started),
          line("Took", receipt => took(receipt) ?? NOT_RECORDED),
          line("Reason", receipt => reasons[receipt.receipt_id]?.text ?? "None"),
          line("Errors", said),
          line("Compiler", receipt => receipt.compiler_version ?? NOT_RECORDED),
          differing("Second kernel", receipt => { const { result, version, identity } = receipt.second_kernel ?? {}; return [result, version, identity]; },
            receipt => NotebookSecondKernel.badge(status, receipt) ?? NOT_RECORDED),
          differing("Lean project", project, receipt => project(receipt) ?
            mono([project(receipt).lean_toolchain, project(receipt).manifest_sha256?.slice(0, 12)].filter(Boolean).join(" · ")) : "None"),
          line("Axioms used", axioms),
          differing("Axioms allowed", receipt => receipt.preview.allowed_axioms, receipt => names(receipt.preview.allowed_axioms ?? [])),
          differing("Declaration", receipt => receipt.preview.target.name, receipt => mono(receipt.preview.target.name)),
          differing("Statement", receipt => receipt.preview.target.statement, receipt => mono(receipt.preview.target.statement)),
          differing("Claim", receipt => receipt.preview.claim, receipt => receipt.preview.claim))),
      claims.every(Boolean) && claims[0] !== claims[1] ? status("Claim or its assumptions changed", "warn") : null,
      files === null ? status("Reading sources") : files.length ? files.map(file => {
        const [note, lines] = file.only ? [status(file.only, "warn")]
          : file.problem ? [status("Source unavailable · " + file.problem, "warn")]
            : NotebookPaperSource.sourceDiff(ui, file.before, file.after);
        return h("div", { class: "stack" }, ui.row(mono(file.path), note), lines);
      }) : status("Same source"),
      button("Close comparison", () => { Object.assign(own, { picks: [], files: null }); return ui.refresh(); }, "quiet"));
  }

  function reason(ui, receipt, kept) {
    const { h, row, button, input, state } = ui, own = held(state), id = receipt.receipt_id;
    if (own.editing !== id) return row(kept ? h("span", { class: "small grow" }, kept.text) : null,
      button(kept ? "Edit reason" : "Add reason", () => {
        Object.assign(own, { editing: id, draft: kept?.text ?? "" });
        return ui.refresh();
      }, "quiet"));
    const close = () => { Object.assign(own, { editing: null, draft: "" }); return ui.refresh(); };
    return row(input(own.draft, "Reason", value => { own.draft = value; }), button("Save reason", async () => {
      await ui.call("theory/save_reason", { receipt_id: id, reason: own.draft });
      return close();
    }, "primary"), button("Cancel", close, "quiet"));
  }

  // `shown` holds how the page words a result, how it cancels a check and how it opens one.
  function list(ui, history, kept, shown) {
    const { h, row, status, button, state } = ui, own = held(state);
    const { outcome, tone, cancel, open } = shown;
    const pair = chosen(own.picks, history);
    return [
      kept.problem ? status("Reasons unavailable · " + kept.problem, "warn") : null,
      pair.length === 2 ? comparison(ui, pair, { ...shown, reasons: kept.reasons }) : null,
      history.length ? h("div", { class: "list" }, history.map(receipt => {
        const id = receipt.receipt_id, [first] = errors(receipt), picked = own.picks.includes(id);
        const compare = history.length > 1 ? button("Compare", () => pick(ui, history, id), picked ? "quiet selected" : "quiet") : null;
        compare?.setAttribute("aria-pressed", String(picked));
        return h("div", { class: "item" }, h("div", { class: "stack" },
          row(status(outcome(receipt), tone(receipt.status)),
            receipt.status === "in_doubt" && state.running?.approval_digest !== id ?
              button("Cancel check", () => cancel(id, receipt.preview), "quiet") : null,
            button(receipt.preview.target.name, () => open(id), "quiet"), compare),
          h("span", { class: "small muted" }, [started(receipt), took(receipt)].filter(Boolean).join(" · ")),
          first ? h("span", { class: "small mono attempt-error", title: place(first) + first.text }, firstLine(first)) : null,
          kept.problem ? null : reason(ui, receipt, kept.reasons[id])));
      })) : status("No checks")];
  }

  return { errors, list, load };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookAttempts = NotebookAttempts;
