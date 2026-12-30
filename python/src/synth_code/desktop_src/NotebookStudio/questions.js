// A redraw drops this dialog and its excerpts. No reviewed material enters a saved panel draft.
globalThis.NotebookQuestions = (() => {
  "use strict";

  function answer(ui, path, digest, pair) {
    return keep(ui, async () => {
      const result = await ui.call("experiment/compare_runs", { source_path: path });
      const matches = result.trial_matrix.filter(row => row.pair_key === pair);
      if (result.source_digest !== digest || matches.length !== 1) throw Error("Trial changed");
      const trial_id = matches[0].trial_id;
      return { kind: "comparison", trial_id, comparison_digest: result.comparison_digest,
        query: { source_path: path, selected_trial_ids: [trial_id] } };
    });
  }

  function keep(ui, source) {
    return ui.button("Keep with question", async event => {
      const origin = event.currentTarget;
      const exact = await source();
      if (ui.active()) await review(ui, origin).capture(exact);
    }, "quiet");
  }

  function browse(ui) {
    return ui.button("Questions", event => review(ui, event.currentTarget).list(), "quiet");
  }

  function review(ui, origin) {
    const { h, row, card, field, button, input, select, status, detail } = ui;
    const dialog = h("dialog", { class: "question-review" });
    const pane = h("div", { class: "stack" });
    const alert = h("div", { role: "alert" });
    const main = document.getElementById("main");
    const scroll = main.scrollTop;
    const close = button("Close", () => dialog.close(), "quiet");
    const heading = h("strong", { class: "grow" });
    const alive = () => dialog.open && ui.active();
    dialog.append(row(heading, close), alert, pane);
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (!ui.active()) return;
      origin.focus({ preventScroll: true });
      main.scrollTop = scroll;
    });
    ui.root.append(dialog);
    dialog.showModal();
    dialog.addEventListener("keydown", event => {
      if (event.key === "Escape" && !event.isComposing) {
        event.preventDefault();
        event.stopPropagation();
        dialog.close();
      }
    });

    async function request(work) {
      if (!alive() || pane.inert) return;
      alert.replaceChildren();
      pane.inert = true;
      try {
        await work();
      } catch (error) {
        if (alive()) alert.replaceChildren(status(error.message, "bad"));
      } finally {
        pane.inert = false;
        if (alive()) (pane.querySelector("input,select,button,textarea,summary") || close).focus();
      }
    }
    const action = (label, run, style = "") => button(label, () => request(run), style);
    const call = (op, params = {}) => ui.call("question/" + op, params);
    function show(title, ...nodes) {
      if (!alive()) return;
      heading.textContent = title;
      dialog.setAttribute("aria-label", title);
      pane.replaceChildren(...nodes.filter(Boolean));
      dialog.scrollTop = 0;
    }
    const back = () => action("All questions", list, "quiet");
    const lines = values => values.map(value => h("p", {}, value));
    function facts(details) {
      const facts = details.filter(value => !/[a-f0-9]{64}/.test(value));
      const receipts = details.filter(value => /[a-f0-9]{64}/.test(value));
      return [...lines(facts), receipts.length ? detail("Input receipts", receipts) : null];
    }
    function score(citation, summary, details, minimum, value) {
      if (citation.kind !== "comparison") return [h("strong", {}, summary), ...facts(details)];
      // Keep the exact row and expression one disclosure away. The host alone
      // decides inclusion, even when a rounded score would land on the boundary.
      const compact = value == null ? null : Number(Number(value).toPrecision(5)).toString();
      const unit = citation.unit === "score delta" ? "Δ" : citation.unit;
      const label = value == null ? summary : citation.attempt_id + " · " + unit + " " +
        (compact === value ? value : "≈ " + compact);
      const extra = details.slice(value == null ? 0 : 1);
      const row = h("details", { class: "question-score" }, h("summary", {}, label),
        value == null ? null : h("p", {}, summary),
        ...facts(extra.filter(line => !line.startsWith("Reason · "))));
      const expression = value == null ? null : minimum ? h("details", {}, h("summary", {}, details[0]),
        status(value + " " + citation.unit), status("Included when " + citation.unit + " ≥ " + minimum)) : status(details[0]);
      return [row, expression, ...extra.filter(line => line.startsWith("Reason · ")).map(line => status(line))];
    }

    function read(citation) {
      const stamp = citation.saved_at ? action(new Date(citation.saved_at).toLocaleString(),
        () => history(citation.citation_id), "quiet") : null;
      stamp?.setAttribute("aria-label", "Citation history");
      return card("As cited", ...score(citation, citation.summary, citation.details, citation.minimum, citation.value),
        status("Reason · " + (citation.reason || "Unrecorded")),
        status("Open check · " + (citation.open_check || "Unrecorded")),
        row(status(citation.author), stamp), detail("Source and revision", citation));
    }

    async function history(citation_id) {
      show("Citation history", back());
      const history = await call("history", { citation_id });
      // Preserve event order. Expand short gaps between reports to minute precision.
      const events = [];
      for (const item of history.events) {
        const previous = events.at(-1);
        if (item.run_id && previous?.run_id && item.at - previous.at <= 7200000 && events.length < 480) {
          for (let at = previous.at + 60000; at < item.at; at += 60000)
            events.push({at, label: "Known by", details: []});
        }
        events.push(item);
      }
      const event = h("div", { class: "stack", "aria-live": "polite" });
      const slider = h("input", { type: "range", min: 0, max: events.length - 1, step: 1,
        value: events.length - 1, "aria-label": "Review time", oninput: draw,
        onkeydown: event => {
          if (event.key !== "Home" && event.key !== "End") return;
          event.preventDefault();
          slider.value = event.key === "Home" ? 0 : events.length - 1;
          draw();
        } });
      function draw() {
        const item = events[slider.valueAsNumber];
        const time = new Date(item.at);
        const title = item.label + " · " + time.toLocaleString();
        slider.setAttribute("aria-valuetext", title);
        const latest = new Map();
        for (const step of events.slice(0, slider.valueAsNumber + 1))
          if (step.run_id) latest.set(step.run_id, step);
        const traces = [...latest.values()].map(step => {
          const clock = new Date(step.at).toLocaleTimeString();
          const values = step.details.slice(1).map(value => {
            const display = value.replace(/Δ (-?[0-9.eE+-]+)$/, (match, score) => {
              const short = String(Number(Number(score).toPrecision(6)));
              return short === score ? match : "Δ ≈ " + short;
            });
            return display === value ? h("p", {}, value) :
              h("details", {}, h("summary", {}, display), h("p", {}, value));
          });
          return h("div", { class: "stack" },
            row(h("strong", {}, step.run_id), status(step.label), status(clock)),
            ...values, step.last_contact_ms == null ? null :
              status("Last contact · " + new Date(step.last_contact_ms).toLocaleTimeString()));
        });
        const details = item.run_id ? [] : facts(item.details);
        event.replaceChildren(card(title, ...details, ...traces));
      }
      if (events.length) draw();
      show("Citation history", events.length > 1 ? slider : null, event,
        action("Back to reference", () => open(citation_id), "quiet"));
    }

    async function capture(source) {
      const { questions } = await call("list");
      const selected = questions.find(item => item.block_id === ui.selection?.blockID);
      const picker = select([["", "New question"], ...questions.map(q => [q.block_id, q.question])],
        selected?.block_id || "", () => { fresh.hidden = !!picker.value; });
      const title = input();
      const fresh = field("New question", title);
      fresh.hidden = !!picker.value;
      const reason = input(), check = input(), minimum = input(), author = input(ui.state.author || "");
      const measure = select([["delta", "Score Δ"], ["per_hour", "Score Δ per run hour"]], "delta");
      const form = h("div", { class: "stack" }, field("Question", picker), fresh,
        field("Author", author), field("Reason", reason), field("Open check", check),
        source.kind === "comparison" ? row(field("Measure", measure), field("Minimum", minimum)) : null,
        action("Preview citation", preview, "primary"), back());
      function edit() { show("Keep with question", form); }
      async function preview() {
        const params = {
          source: measure.value === "per_hour" ? { ...source, metric: "per_hour" } : source,
          author: author.value, reason: reason.value, open_check: check.value,
          ...(minimum.value ? { minimum: minimum.value } : {}),
          ...(picker.value ? { block_id: picker.value } : { new_question: title.value }) };
        const { citation, approval_digest } = await call("preview", params);
        show(picker.value ? "Private citation" : "New notebook question · private citation", h("h3", {}, citation.question), read(citation),
          row(action("Save reference", async () => {
            edit();
            const saved = await call("keep", { ...params, approval_digest });
            await open(saved.citation_id, "Reference saved");
          }, "primary"), action("Edit", edit, "quiet")));
      }
      edit();
    }

    async function list() {
      show("Questions");
      const { citations, copies, project_id } = await call("list");
      const selected = ui.selection?.blockID;
      const entries = [...citations].sort((a, b) =>
        Number(b.block_id === selected) - Number(a.block_id === selected)).map(c => action(
        [c.detached ? "Detached" : "", c.question, c.available ? c.summary : "Restricted"].filter(Boolean).join(" · "),
        () => open(c.citation_id), "item"));
      show("Questions", entries.length ? h("div", { class: "list" }, entries) : status("No references"),
        card("Retained copies", status("Project · " + project_id),
          copies.map(copy => action(copy.pack.item.title, () => inspectCopy(copy, citations), "item")),
          action("Open pack…", importPack)));
    }

    async function open(citation_id, notice = "") {
      show("Reference", back());
      const { citation: c, changes, current_question, current_summary, current_details, current_minimum, current_value } =
        await call("open", { citation_id });
      const detach = action(c.detached ? "Restore" : "Detach", async () => {
        const result = await call(c.detached ? "restore" : "detach", { citation_id });
        if (result.detached === c.detached) throw Error("Placement unchanged");
        await open(citation_id, result.detached ? "Detached" : "Restored");
      }, "quiet");
      if (!c.available) {
        show("Reference", status("Restricted", "warn"), back());
        return;
      }
      show("Reference", notice ? status(notice, "good") : null, h("h3", {}, c.question), read(c),
        card("Current review", current_question !== c.question ? h("p", {}, current_question) : null,
          ...score(c, current_summary, current_details, current_minimum, current_value),
          changes.length ? card("What changed", ...lines(changes)) : null),
        c.detached ? status("Detached") : c.stale ? status("Inputs changed", "warn") : row(
          c.value != null ? action("Edit minimum", () => rule(citation_id, current_minimum)) : null,
          c.kind === "pin" || c.file_target ? action("Fresh thread", () => recipients(c)) : null,
          c.value != null ? action("Prepare copy…", () => prepare(citation_id)) : null),
        row(detach, back()));
    }

    function rule(citation_id, value) {
      const minimum = input(value), reason = input();
      const edit = () => show("Current review", field("Minimum", minimum), field("Reason", reason),
        row(action("Preview change", preview), action("Cancel", () => open(citation_id), "quiet")));
      async function preview() {
        const params = { citation_id, minimum: minimum.value, reason: reason.value };
        const { changes, approval_digest } = await call("rule_preview", params);
        show("What changed", card("", ...lines(changes)), row(action("Save rule", async () => {
          edit();
          await call("rule", { ...params, approval_digest });
          await open(citation_id);
        }, "primary"), action("Edit", edit, "quiet")));
      }
      edit();
    }

    async function recipients(citation) {
      const { citation_id } = citation;
      show("Fresh thread", back());
      const { recipients } = await call("question_handoff_recipients", { citation_id });
      show("Fresh thread", status("Recipient"),
        recipients.length ? h("div", { class: "list" }, recipients.map(recipient => action(
          recipient.agent_id + " · " + recipient.grant_id,
          () => handoff({ citation_id, ...recipient }), "item"))) : status("No eligible grants"),
        recipients.some(r => r.agent_id === "local-researcher") ? null :
          action("Review local access", () => localAccess(citation), "quiet"), back());
    }

    function localAccess(citation) {
      const { block_id, evidence_revision, file_target } = citation;
      const pin = ui.project.evidence.find(p => p.revision === evidence_revision);
      const blocks = new Set([block_id]);
      const files = new Set();
      if (pin) {
        blocks.add(pin.block_id);
        for (const id of pin.affected_blocks) blocks.add(id);
        files.add(pin.source_path);
        for (const [path] of pin.inputs) files.add(path);
      } else if (file_target) files.add(file_target);
      else return show("Local access", status("Source unavailable", "warn"), back());
      const targets = [...new Set([...blocks, ...(pin ? [pin.revision] : []), ...files])];
      const labels = new Map(ui.project.pages.flatMap(page =>
        page.blocks.map(block => [block.id, block.text.slice(0, 100)])));
      show("Local access", status("local-researcher · Read · 15 minutes"),
        card("Notebook blocks", ...lines([...blocks].map(id => (labels.get(id) || "Block") + " · " + id))),
        pin ? card("Evidence revision", status(pin.revision)) : null,
        card("Entire files", ...lines([...files])),
        row(action("Create grant", async () => {
          await ui.call("access/grant/create", { agent_id: "local-researcher", targets,
            permissions: ["read"], duration_seconds: 900 });
          if (alive()) await recipients(citation);
        }, "primary"), action("Cancel", () => recipients(citation), "quiet")));
    }

    // Remove excerpts before the access check, including when the host refuses or times out.
    async function handoff(params) {
      show("Fresh thread", back());
      const deliver = Object.hasOwn(params, "approval_digest");
      const result = await call(deliver ? "question_handoff_deliver" : "question_handoff_preview", params);
      if (!alive()) return;
      if (deliver && result.status === "delivered" && result.thread_id) {
        dialog.close();
        return ui.show("ask", { thread_id: result.thread_id });
      }
      if (deliver || result.status !== "preview" || result.agent_id !== params.agent_id ||
          result.grant_id !== params.grant_id || !result.approval_digest) {
        show("Fresh thread", refusal(ui, result), back());
        return;
      }
      show("Fresh thread", status("Recipient · " + result.agent_id),
        card("Selected excerpts", ...lines(result.excerpts)),
        action("Create thread", () => handoff({ ...params, approval_digest: result.approval_digest }), "primary"),
        back());
      const selected = pane.firstChild;
      ui.expireReview(result.expires, () => {
        if (alive() && selected === pane.firstChild) show("Fresh thread", status("Grant expired", "warn"), back());
      });
    }

    const packet = pack => card(pack.question, status("Project · " + pack.project_id),
      h("p", {}, pack.kind === "passage" ? pack.item.quote : pack.item.value + " " + pack.item.unit),
      status(pack.item.author || "Author unrecorded"), status("Revision · " + pack.item.revision),
      status("Open check · " + (pack.open_check || "Unrecorded")), detail("Exact copy", pack));

    async function prepare(citation_id) {
      const { pack, approval_digest } = await call("export", { citation_id });
      const params = { citation_id, approval_digest, allow_copy: true };
      show("Pragmatics · retained copy", packet(pack),
        row(action("Allow copy and save…", async () => {
          if (await ui.questionFile(params)) show("Copy saved", back());
        }, "primary"), action("Allow text copy", async () => {
          const { text } = await call("export", params);
          const exact = h("textarea", { readOnly: true, value: text, "aria-label": "Pack text" });
          show("Approved copy", exact, action("Copy text", () => NotebookParts.put(text)), back());
        })), back());
    }

    function importPack() {
      const text = input("", "", () => {}, true);
      async function preview(value) {
        const { pack, approval_digest } = await call("import", { text: value });
        show("Retain passage", packet(pack), action("Allow retained copy", async () => {
          await call("import", { text: value, approval_digest, allow_copy: true });
          await list();
        }, "primary"), back());
      }
      show("Passage from Pragmatics", action("Choose JSON…", async () => {
        const file = await ui.questionFile({});
        if (file !== null && alive()) await preview(file);
      }), field("Pack text", text), action("Preview text", () => preview(text.value)), back());
    }

    function inspectCopy(copy, citations) {
      const eligible = citations.filter(c =>
        c.available && !c.stale && !c.detached && c.question === copy.pack.question);
      const picker = select(eligible.map(c => [c.citation_id, c.question + " · " + c.summary]), copy.citation_id);
      const link = async citation_id => {
        await call("link", { id: copy.id, citation_id });
        await list();
      };
      show("Retained passage", packet(copy.pack),
        copy.citation_id ? row(action("Open reference", () => open(copy.citation_id)),
          action("Unlink", () => link(null), "quiet")) : eligible.length ? row(field("Reference", picker),
          action("Link", () => link(picker.value))) : status("No current reference"), back());
    }

    return { capture: source => request(() => capture(source)), list: () => request(list) };
  }

  function refusal(ui, result) {
    const labels = new Map([["changed", "Inputs changed"], ["unavailable", "Local model unavailable"],
      ["busy", "Answer in progress"], ["failed", "Answer failed"],
      ["unverified", "Model conclusion unverified"]]);
    return ui.status(labels.get(result.status) || "Restricted", "warn");
  }

  // A reviewed thread never enters the composer. Only the thread ID survives redraw.
  async function thread(ui, current, threads) {
    const { root, state, h, row, button, select, status, card, show } = ui;
    if (!ui.reviewActive()) return;
    Object.assign(state, { instruction: undefined, addition: null, context: null, checkedQuote: null,
      plan: null, key: null, pendingTurn: null, queuedOptions: null, researchAction: null,
      contextSelection: null, contextAssembly: null, contextKey: null, contextDrawerOpen: false,
      includeHistory: false, mode: "queue", intent: "answer", press: null });
    if (ui.position === "agents") {
      await ui.syncTree(threads.slice(0, 256).map(t => ({
        id: t.id, parent: t.parent_id || null, title: t.title, state: t.paused ? "Paused" : ""
      })), current.id);
      if (!ui.reviewActive()) return;
    }
    const choose = id => show("ask", { thread_id: id || null });
    const picker = select([["", "New thread"], ...threads.map(t => [t.id, t.title])], current.id, choose);
    picker.setAttribute("aria-label", "Conversation");
    const panel = h("section", { "data-question-review": "", class: "turns" });
    let expired = false;
    root.append(h("article", { class: "dialogue", "aria-label": "Conversation" },
      h("div", { class: "row conversation-head" }, picker, button("New thread", () => choose(null), "quiet")), panel));
    const call = (action, params = {}) =>
      ui.call("question/question_handoff_" + action, { thread_id: current.id, ...params });
    const retry = () => panel.replaceChildren(status("Review unavailable", "warn"),
      button("Check access", () => read(), "quiet"));

    async function read(failure = null) {
      panel.replaceChildren();
      try {
        const result = await call("read");
        if (ui.reviewActive()) display(result, failure);
      } catch {
        if (ui.reviewActive()) retry();
      }
    }

    function display(result, failure) {
      if (result.status !== "opened") {
        panel.replaceChildren(refusal(ui, result), button("Check access", () => read(), "quiet"));
        return;
      }
      const { reply } = result;
      ui.expireReview(result.expires, () => {
        expired = true;
        panel.replaceChildren(status("Grant expired", "warn"));
      });
      panel.replaceChildren(row(status("Recipient · " + result.agent_id),
        status(current.paused ? "Paused" : reply ? "Answered" : "Idle")),
        card("Reviewed excerpts", ...result.excerpts.map(line => h("p", {}, line))));
      if (failure) panel.append(refusal(ui, failure));
      if (reply) {
        const quotes = result.outcomes || [];
        const prefix = quotes.join("\n") + "\n\n";
        const verified = quotes.length > 0 && reply.answer.startsWith(prefix);
        panel.append(card("Question", h("p", {}, reply.instruction)));
        if (verified) panel.append(card("Source excerpts", ...quotes.map(line => h("p", {}, line))));
        panel.append(card(reply.model + " · Interpretation",
          h("p", {}, verified ? reply.answer.slice(prefix.length) : reply.answer)));
      } else if (result.can_answer === true && !current.paused) {
        const input = ui.input("", "Question", () => {}, true);
        const review = button("Review answer", () => answer({ instruction: input.value }), "primary");
        input.addEventListener("input", () => { review.disabled = !input.value.trim(); });
        review.disabled = true;
        const controls = [review];
        if (result.outcomes?.length) {
          controls.unshift(button("Check replication", () => answer({
            instruction: input.value.trim() ? input.value : "Is independent replication established?",
            check: "replication"
          }), "primary"));
        }
        panel.append(ui.field("Question", input), row(...controls));
      }
    }

    async function answer(params) {
      if (!ui.reviewActive()) return;
      const run = Object.hasOwn(params, "approval_digest");
      panel.replaceChildren(status(run ? "Answering locally" : "Checking access"));
      try {
        const result = await call(run ? "answer" : "answer_preview", params);
        if (!ui.reviewActive() || expired) return;
        if (run && result.status === "opened") return display(result);
        if (run || result.status !== "preview" || !result.approval_digest) return read(result);
        panel.replaceChildren(card(result.replication ? "Replication check" : "Local answer · Unverified",
          status(result.model + " · " + result.limit + " tokens"),
          ...(result.quotes ? [card("Source excerpts", ...result.quotes.map(line => h("p", {}, line)))] : []),
          ...result.messages.map(message => h("div", {}, status(message.role), h("pre", {}, message.content)))),
          row(button("Run locally", () => answer({ ...params, approval_digest: result.approval_digest }), "primary"),
            button("Cancel", () => read(), "quiet")));
      } catch {
        if (ui.reviewActive()) return read({ status: "failed" });
      }
    }
    await read();
  }

  return { answer, browse, keep, thread };
})();
