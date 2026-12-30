(() => {
  "use strict";

  // Restore only view state. Approvals, output bytes and execution IDs for new runs stay ephemeral.
  const panelFields = [
    "comparisonPath", "comparisonRevision", "decision", "author", "rationale",
    "codePath", "parametersPath", "files", "timeout", "outputLimit", "lastGoodID",
    "question", "caption", "figurePath", "blockID", "lastPage", "lastSelection", "compareIDs", "ipynbPath",
  ];
  const Answer = NotebookExperimentAnswer;
  const { author, loadAuthor, menu, part, elapsed } = NotebookParts;
  const DECISIONS = Object.entries(NotebookExperimentOutputs.DECISION_LABELS);
  const DECIDED = { inconclusive: "Inconclusive", keep: "Gain accepted", reject: "Rejected" };
  const clearKeys = (obj, ...keys) => { for (const k of keys) delete obj[k]; };
  const trialFilters = state => ({ source_digest: state.comparison.source_digest, pair: state.pair ?? null });
  const plotFilters = state => ({
    row_ids: [...state.rowIDs], output_digest: state.report.output_digest,
    x_min: state.bounds?.min ? Number(state.bounds.min) : null,
    x_max: state.bounds?.max ? Number(state.bounds.max) : null,
  });
  const saveView = ui => {
    const state = ui.state;
    const saved = Object.fromEntries(panelFields.map(key => [key, state[key]]));
    if (state.comparison) saved.trial = trialFilters(state);
    if (state.report) saved.plot = { action_id: state.report.action_id, ...plotFilters(state) };
    const text = JSON.stringify(saved);
    if (state.lastSaved === text) return;
    state.lastSaved = text;
    void ui.saveDraft("experiment-v1", text).catch(() => {
      state.lastSaved = null; ui.notice("Experiment view unsaved", "warn");
    });
  };
  // The service picks the limit for the selected environment when the owner names none.
  function chosenLimit(state) {
    if (!state.timeout) return null;
    if (!/^[1-9]\d*$/.test(state.timeout.trim())) throw Error("Invalid timeout");
    return Number(state.timeout);
  }
  const resetReview = state => clearKeys(state, "figureReview", "questionReview");
  const resetParams = state => clearKeys(state, "paramInfo", "paramDraft", "paramReview", "paramError", "paramErrorPath");
  const initDraft = fields => Object.fromEntries(fields.map(f => [f.key, f.type === "bool" ? Boolean(f.value) : String(f.value)]));
  function useReport(state, report, filters = {}) {
    const prev = state.report;
    if (prev?.status === "succeeded" && prev.action_id !== report.action_id) state.lastGoodID = prev.action_id;
    state.report = report; state.rowIDs = []; state.bounds = { min: "", max: "" };
    resetReview(state); delete state.reportNotice;
    if (filters.output_digest && filters.output_digest !== report.output_digest) {
      state.reportNotice = "Saved output differs · selection unavailable"; return;
    }
    const rows = new Set((report.rows || []).map(item => item.id));
    if (Array.isArray(filters.row_ids) && filters.row_ids.every(id => rows.has(id))) {
      state.rowIDs = [...new Set(filters.row_ids)];
      state.bounds = { min: String(filters.x_min ?? ""), max: String(filters.x_max ?? "") };
    }
  }
  function useInputs(state, request) {
    state.codePath = request.code_path; state.parametersPath = request.parameters_path || "";
    state.files = Object.fromEntries(request.inputs.map(i => i.relative_path)
      .filter(p => p !== state.codePath && p !== state.parametersPath).map(p => [p, true]));
    state.timeout = String(request.timeout_seconds); state.outputLimit = String(request.output_bytes_max);
    delete state.cellReview; resetParams(state);
  }
  async function openReport(ui, id, filters = {}) {
    const { state } = ui;
    const token = {};
    state.openingReport = token;
    let report;
    try {
      report = await ui.call("experiment/cell_status", { action_id: id });
      if (!ui.active() || state.openingReport !== token) return;
      if (report.action_id !== id) throw Error("Run identity changed");
    } finally { if (state.openingReport === token) delete state.openingReport; }
    delete state.recoveredCancel;
    useReport(state, report, filters);
    if (!state.codePath) useInputs(state, report.request);
    if (!state.history.includes(id)) state.history.unshift(id);
    if (!state.restorePlot) saveView(ui);
  }
  const verdictLabel = pin => pin.relation === "needs_review" ? "Needs review" : DECIDED[pin.decision] || "Pinned";
  const savedPins = project => (project.evidence || []).filter(pin =>
    pin.kind === "experiment" && pin.method === "saved Craftax paired comparison");
  async function restoreView(ui) {
    const { state, call, selection, project } = ui;
    if (!state.loaded) {
      const raw = await ui.loadDraft("experiment-v1");
      if (!ui.active()) return;
      const saved = raw ? JSON.parse(raw) : {};
      for (const k of panelFields) if (!Object.hasOwn(state, k) && Object.hasOwn(saved, k)) state[k] = saved[k];
      if (!state.restorePlot && saved.plot) state.restorePlot = saved.plot;
      if (!state.restoreTrial && saved.trial && state.comparisonPath === saved.comparisonPath)
        state.restoreTrial = { path: saved.comparisonPath, ...saved.trial };
      await loadAuthor(ui);
      if (!ui.active()) return;
      state.loaded = true;
    }
    const claim = NotebookClaim.resolve(project, selection, state, state.blockID);
    if (claim !== state.blockID) { state.blockID = claim; clearKeys(state, "decisionReview", "figureReview"); }
    if (!state.comparisonPath && !state.report && !state.restorePlot && !state.codePath)
      state.comparisonPath = savedPins(project).findLast(pin => project.files.includes(pin.source_path))?.source_path;
    if (state.comparisonPath && !state.comparison && !state.trialNotice)
      state.restoreTrial ??= { path: state.comparisonPath };
    if (ui.entering && !state.restorePlot && state.report && !state.runningID)
      state.restorePlot = { action_id: state.report.action_id, ...plotFilters(state) };
    if (ui.entering && !state.restoreTrial && state.comparison)
      state.restoreTrial = { path: state.comparisonPath, ...trialFilters(state) };
    if (state.restorePlot) {
      const link = state.restorePlot;
      try { await openReport(ui, link.action_id, link); }
      catch { if (!ui.active()) return; delete state.report; state.reportNotice = "Local output unavailable"; }
      if (!ui.active()) return;
      delete state.restorePlot;
    }
    if (state.restoreTrial) {
      const link = state.restoreTrial;
      state.comparisonPath = link.path; state.pair = null;
      clearKeys(state, "comparison", "decisionReview", "trialNotice");
      try {
        const current = await call("experiment/compare", { source_path: link.path });
        if (!ui.active()) return;
        if (link.source_digest && current.source_digest !== link.source_digest) {
          state.trialNotice = "Saved trial changed · previous selection unavailable";
        } else {
          state.comparison = current;
          if (current.rows?.some(item => String(item.seed) === link.pair)) state.pair = link.pair;
        }
      } catch (error) { if (!ui.active()) return; state.trialNotice = "Unavailable · " + error.message; }
      delete state.restoreTrial;
    }
    if (state.comparisonRevision && !state.comparison &&
        (project.evidence || []).some(pin => pin.revision === state.comparisonRevision)) {
      state.savedComparison = await call("experiment/comparison_status", { revision: state.comparisonRevision });
    }
  }

  // Only the visible run owns a poll. Never feed live bytes to the finished-result path.
  function liveRun(ui, id, digest, recovered = false) {
    const { h, status, state } = ui;
    const message = status("Waiting for local worker");
    message.setAttribute("role", "status");
    const tail = h("pre", { "aria-label": "Recent output", tabindex: "0" });
    const logs = h("details", {}, h("summary", {}, "Live logs"), tail);
    const box = h("div", { class: "stack" }, message, logs);
    const selected = () => recovered ?
      !state.runningID && state.report?.action_id === id && state.report?.reviewed_digest === digest :
      state.runningID === id && state.runningDigest === digest;
    const visible = () => ui.active() && selected() && box.isConnected;
    let misses = 0, stamp = 0;
    async function observe() {
      if (!visible()) return;
      if (globalThis.document?.hidden) {
        setTimeout(observe, 2200);
        return;
      }
      try {
        const seen = await ui.call("experiment/cell_progress", { action_id: id, approval_digest: digest });
        if (!visible()) return;
        if (seen.action_id !== id || seen.reviewed_digest !== digest) {
          message.textContent = "Run identity changed";
          return;
        }
        if (seen.status !== "in_doubt") {
          message.textContent = "Result available";
          if (recovered) {
            await openReport(ui, id);
            if (visible()) await ui.refresh();
          }
          return;
        }
        const label = seen.cancel_requested ? "Cancellation requested" :
          seen.recent ? "Local worker" : seen.observed ? "Worker unconfirmed" : "Waiting for local worker";
        const facts = [label];
        if (Number.isFinite(seen.elapsed_seconds)) facts.push(NotebookExperimentOutputs.elapsedText(seen.elapsed_seconds));
        if (Number.isSafeInteger(seen.bytes_seen)) facts.push(seen.bytes_seen + " B");
        const line = facts.join(" · ");
        if (message.textContent !== line) message.textContent = line;
        if (seen.observed > stamp && typeof seen.tail === "string") {
          stamp = seen.observed;
          const follow = tail.scrollHeight - tail.clientHeight - tail.scrollTop < 8;
          if (tail.textContent !== seen.tail) tail.textContent = seen.tail;
          if (follow) tail.scrollTop = tail.scrollHeight;
        }
        if (!seen.recent && (seen.observed || ++misses >= 4)) {
          message.textContent = "Worker unconfirmed";
          return;
        }
        if (seen.recent) misses = 0;
      } catch {
        if (!visible()) return;
        if (++misses >= 4) { message.textContent = "Live status unavailable"; return; }
      }
      if (visible()) setTimeout(observe, 2200);
    }
    ui.onMount(() => { if (visible()) void observe(); });
    return box;
  }

  Studio.register("experiment", async function render(ui) {
    const {
      root, state, selection, project, call, h, button, field, input, select,
      row, card, status, detail, ask, show, refresh, changed, uid,
    } = ui;
    if (!project) return;
    state.history ??= [];
    await restoreView(ui);
    if (!ui.active()) return;
    state.files ??= {}; state.rowIDs ??= [];
    const persist = () => saveView(ui);
    const restoreRun = async id => { await openReport(ui, id); await refresh(); };
    const saveOnEdit = ev => { if (ev.target.matches("input,textarea,select")) persist(); };
    root.addEventListener("input", saveOnEdit); root.addEventListener("change", saveOnEdit);
    persist();
    const files = project.files || [];
    const jsonFiles = files.filter(p => p.endsWith(".json"));
    const pythonFiles = files.filter(p => p.endsWith(".py"));
    const ipynbFiles = files.filter(p => p.endsWith(".ipynb"));
    const blocks = (project.pages || []).flatMap(p => (p.blocks || []).map(b => [b.id, NotebookMath.line(b.text).slice(0, 90) || "(Empty block)"]));
    const selectedBlock = () => state.blockID || "";
    const evidencePins = (project.evidence || []).filter(pin => pin.kind === "experiment");
    const savedComparisons = savedPins(project);
    if (!state.historyLoaded) {
      const history = await call("experiment/cell_history");
      if (!ui.active()) return;
      state.history = [...new Set([...history.action_ids, ...state.history])];
      state.historyLoaded = true;
    }
    for (const pin of evidencePins) {
      if (typeof pin.locator === "string" && pin.locator.startsWith("cell:")) {
        const id = pin.locator.slice(5);
        if (!state.history.includes(id)) state.history.push(id);
      }
    }
    if (ui.entering && state.paramInfo && !state.paramReview &&
        JSON.stringify(state.paramDraft) === JSON.stringify(initDraft(state.paramInfo.widgets || state.paramInfo.fields))) {
      resetParams(state);
    }
    if (state.parametersPath && jsonFiles.includes(state.parametersPath) &&
        state.paramInfo?.parameters_path !== state.parametersPath && state.paramErrorPath !== state.parametersPath) {
      try {
        const loaded = await call("experiment/parameters_preview", { parameters_path: state.parametersPath });
        if (!ui.active()) return;
        state.paramInfo = loaded; state.paramDraft = initDraft(loaded.widgets || loaded.fields);
        clearKeys(state, "paramReview", "paramError", "paramErrorPath");
      } catch (err) {
        if (!ui.active()) return;
        clearKeys(state, "paramInfo", "paramDraft", "paramReview");
        state.paramError = err?.message || "Parameters unavailable"; state.paramErrorPath = state.parametersPath;
      }
    } else if (!state.parametersPath || !jsonFiles.includes(state.parametersPath)) resetParams(state);
    const blockField = () => field("Claim", select([["", "No block selected"], ...blocks], selectedBlock(), v => {
      state.blockID = v; persist(); clearKeys(state, "decisionReview", "figureReview"); refresh();
    }));
    const edit = (path, label = "Edit source") => button(label, async () => show("source", { path }), "quiet");
    const sourceChooser = (label, values, key, invalidates) => field(label,
      select([["", "No file selected"], ...values], state[key] || "", v => { state[key] = v; invalidates(); refresh(); }));
    const comparisonParams = () => ({
      source_path: state.comparisonPath, ...trialFilters(state), block_id: selectedBlock(),
      decision: state.decision || "inconclusive", rationale: state.rationale || "", author: state.author || "",
    });

    const block = (project.pages || []).flatMap(p => p.blocks).find(b => b.id === selectedBlock());
    const linked = NotebookMath.metadata(block).plot_selection;
    if (linked?.action_id && Array.isArray(linked.row_ids)) {
      root.append(card("Question · linked plot", h("strong", {}, block.text),
        row(status(linked.row_ids.length + (linked.row_ids.length === 1 ? " row" : " rows")),
          button("Open linked selection", async () => {
            await openReport(ui, linked.action_id, linked); state.reveal = "plot"; await refresh();
          })), detail("Filter and rows", linked)));
    }
    if (["plot", "question", "figure"].includes(state.reveal)) (state.parts ??= {}).runs = true;
    const inspect = () => {
      state.restoreTrial = { path: state.comparisonPath };
      clearKeys(state, "comparisonRevision", "decisionReview"); return refresh();
    };
    const comparisonPicker = select([["", "No comparison"], ...jsonFiles], state.comparisonPath || "", v => {
      state.comparisonPath = v;
      clearKeys(state, "comparison", "trialNotice", "pair", "comparisonRevision", "decisionReview", "reading");
      return v ? inspect() : refresh();
    });
    comparisonPicker.setAttribute("aria-label", "Comparison");
    // Read the current row on click, then let the service resolve it against the saved digest.
    const choice = () => ({ kind: "trial", target_id: state.comparisonPath, revision: project.revision, filters: trialFilters(state) });
    const askHere = () => ask({ ...choice(), excerpt: Answer.line(state.comparison, state.pair) });
    const addToChat = async () => {
      const context = choice();
      const handoff = await call("agent/handoff_context", { context, intent: "answer" });
      if (!ui.active() || !state.comparison || JSON.stringify(context) !== JSON.stringify(choice())) return;
      if (handoff.selection?.kind !== "trial" || handoff.selection.target_id !== context.target_id
          || handoff.sha256 !== context.filters.source_digest
          || (handoff.selection.filters?.pair ?? null) !== context.filters.pair) throw Error("Saved trial changed");
      await ui.sendToCodingAgent(handoff);
    };
    const chat = !!ui.sendToCodingAgent && !!state.comparison;
    const askAgent = state.comparison ? button(chat ? "Add to chat" : "Ask", chat ? addToChat : askHere, "quiet") : null;
    askAgent?.setAttribute("aria-label", chat ? "Add to chat" : "Ask agent");
    const decided = savedComparisons.findLast(pin => pin.source_path === state.comparisonPath);
    // The decision beside the number it was made on. It opens the part that records it.
    const verdictOf = () => {
      const open = button(decided ? verdictLabel(decided) : "Decide",
        () => { state.reveal = "decision"; return refresh(); }, "quiet verdict");
      if (!decided) return open;
      return h("span", { class: "row" }, open, decided.status === "current" ? null : status(sentence(decided.status), "warn"));
    };
    if (jsonFiles.length || state.comparison || state.trialNotice) root.append(h("section", { class: "stack" },
      h("div", { class: "row page-head" }, comparisonPicker,
        askAgent,
        state.comparisonPath ? menu(ui, "Comparison actions", [
          chat ? { label: "Ask in notebook", run: askHere } : null,
          { label: "Refresh", run: inspect }, { label: "Edit source", run: () => show("source", { path: state.comparisonPath }) },
        ]) : null),
      state.trialNotice ? row(status(state.trialNotice, "warn"), button("Refresh", inspect, "quiet")) : null,
      state.comparison ? Answer.view(state.comparison, ui, { reading: state.reading ??= {}, pair: state.pair, path: state.comparisonPath,
        verdict: verdictOf(), onPair: key => { state.pair = key; delete state.decisionReview; persist(); } }) : null));
    if (state.comparison || state.savedComparison || savedComparisons.length) {
      const preview = state.decisionReview, saved = state.savedComparison;
      if (saved) (state.parts ??= {}).decision = true;
      root.append(part(ui, "decision", "Decision",
        preview ? "Review ready" : decided ? (verdictLabel(decided)) + (decided.status === "current" ? "" : " · " + sentence(decided.status)) : "None",
        savedComparisons.length ? h("div", { class: "list" }, savedComparisons.map(pin =>
          button(`${verdictLabel(pin)} · ${pin.source_path}`, async () => {
            state.savedComparison = await call("experiment/comparison_status", { revision: pin.revision }); refresh();
          }, "item" + (saved?.evidence.revision === pin.revision ? " selected" : "")))) : null,
        saved ? h("div", { class: "stack" },
          row(status(sentence(saved.status), saved.status === "current" ? "good" : "warn"),
            button("Close pinned comparison", async () => { delete state.savedComparison; delete state.parts.decision; refresh(); }, "quiet")),
          saved.comparison ? Answer.view(saved.comparison, ui, { reading: state.savedReading ??= {}, path: saved.evidence.source_path,
            pair: saved.evidence.locator?.startsWith("pair:") ? saved.evidence.locator.slice(5) : null }) : null,
          detail("Evidence revision", saved.evidence.revision)) : null,
        state.comparison ? h("div", { class: "stack" }, blockField(),
          field("Decision", select(DECISIONS, state.decision || "inconclusive", v => {
            state.decision = v; delete state.decisionReview; refresh();
          })),
          field("Rationale", input(state.rationale || "", "", v => { state.rationale = v; delete state.decisionReview; }, true)),
          author(ui, () => { delete state.decisionReview; }),
          row(button("Review decision", async () => {
            state.decisionReview = await call("experiment/decision_preview", comparisonParams()); refresh();
          }, preview ? "" : "primary"), preview ? status("Review ready", "good") : null),
          preview ? h("div", { class: "stack" }, detail("Reviewed decision", preview.decision),
            button("Approve and pin decision", async () => {
              if (state.decisionReview !== preview) throw Error("Decision changed");
              const result = await call("experiment/decide", { ...comparisonParams(), approval_digest: preview.approval_digest });
              state.comparisonRevision = result.evidence.revision; delete state.decisionReview; await changed();
            }, "primary")) : null,
          state.comparisonRevision ? status("Decision pinned", "good") : null) : null));
    }

    const pinned = evidencePins.filter(pin =>
      pin.method === "reviewed static cell figure" || NotebookExperimentOutputs.isKept(pin));
    if (pinned.length) root.append(part(ui, "pinned", "Pinned figures and files", String(pinned.length), pinned.map(pin => {
      const claim = blocks.find(([id]) => id === pin.block_id);
      const page = (project.pages || []).find(p => p.blocks.some(b => b.id === pin.block_id));
      return h("div", { class: "stack" },
        row(status(sentence(pin.status), pin.status === "current" ? "good" : "warn"),
          button(pin.source_path, () => show("evidence", { revision: pin.revision })),
          pin.status === "withdrawn" ? null : button("Promote", () => show("review", { promotion: {
            source: "figure:" + pin.revision, text: NotebookParts.promotion.caption(pin), author: pin.author } }), "quiet")),
        claim && page ? button(claim[1], () => ui.navigate(page.id, pin.block_id), "quiet") : status("Historical claim", "warn"));
    })));
    const rememberedRuns = state.history;
    const runPicker = (...args) => { const picker = select(...args); picker.setAttribute("aria-label", "Run"); return picker; };
    const invalidateCell = () => { delete state.cellReview; delete state.reviewingID; };
    const runParams = () => ({
      action_id: state.actionID || (state.actionID = uid()), code_path: state.codePath,
      inputs: Object.keys(state.files).filter(p => state.files[p] && files.includes(p)),
      parameters_path: state.parametersPath || null,
      timeout_seconds: chosenLimit(state), output_bytes_max: Number(state.outputLimit || 65536),
    });
    const review = state.cellReview, report = state.report;
    const chosenInputs = Object.keys(state.files).filter(p => state.files[p] && files.includes(p)).length;
    if (!jsonFiles.length && !pythonFiles.length && !ipynbFiles.length && !state.comparison && !state.codePath)
      root.append(row(status("No experiment"), button("Browse files", () => show("source"))));
    if (pythonFiles.length || state.codePath) root.append(part(ui, "cell", "Python cell",
      state.runningID ? "Running" : review ? "Review ready" : [state.codePath, state.parametersPath].filter(Boolean).join(" · ") || "None",
      sourceChooser("Cell source", pythonFiles, "codePath", invalidateCell),
      sourceChooser("Parameters (JSON)", jsonFiles, "parametersPath", () => { invalidateCell(); resetParams(state); }),
      row(state.codePath ? edit(state.codePath) : null, state.parametersPath ? edit(state.parametersPath, "Edit parameters") : null),
      paramControls(ui, openReport, pythonFiles, files),
      h("details", {}, h("summary", {}, ["Inputs and limits", chosenInputs ? chosenInputs + " pinned" : null,
          state.timeout ? state.timeout + " s" : null].filter(Boolean).join(" · ")),
        h("div", { class: "list" }, files.filter(p => p !== state.codePath && p !== state.parametersPath).map(p =>
          h("label", { class: "item" }, h("input", {
            type: "checkbox", checked: !!state.files[p], onchange: ev => { state.files[p] = ev.target.checked; invalidateCell(); },
          }), h("span", { class: "mono" }, p)))),
        row(field("Timeout (seconds)", input(state.timeout || "", "Automatic", v => { state.timeout = v; invalidateCell(); })),
          field("Output bytes", input(state.outputLimit || "65536", "65536", v => { state.outputLimit = v; invalidateCell(); })))),
      row(status("Local Python"),button("Environment",()=>show("tools"),"quiet")),
      state.runningID ? null : row(button("Review new run", async () => {
        const id = uid();
        state.reviewingID = state.actionID = id;
        const candidate = await call("experiment/cell_preview", runParams());
        if (!ui.active() || state.reviewingID !== id || state.runningID) return;
        state.cellReview = candidate;
        await refresh();
      }, review ? "" : "primary"), review ? status("Review ready", "good") : null),
      review ? h("div", { class: "stack" }, NotebookExperimentOutputs.reviewStatus(review, ui),
        row(review.request.inputs ? status(review.request.inputs.length + " pinned inputs") : null,
          review.request.output_bytes_max ? status(review.request.output_bytes_max + " output bytes") : null,
          status("Local compute · no provider reservation")),
        detail("Reviewed code and input revisions", review.request),
        button("Approve and run", async () => {
          // The action ID remains available for a separate cancellation call while dispatch is awaiting.
          if (state.cellReview !== review || state.runningID || !ui.active()) throw Error("Cell inputs changed");
          const params = { ...runParams(), timeout_seconds: review.request.timeout_seconds, approval_digest: review.approval_digest };
          Object.assign(state, { runningID: params.action_id, runningSince: Date.now(), runningDigest: review.approval_digest });
          if (!rememberedRuns.includes(params.action_id)) rememberedRuns.unshift(params.action_id);
          delete state.cellReview; refresh();
          const previous = state.report;
          try {
            const result = await call("experiment/cell_run", params);
            // Refreshing the running controls supersedes this renderer, but not the request.
            if (state.runningID !== params.action_id || state.runningDigest !== review.approval_digest) return;
            if (result.action_id !== params.action_id || result.reviewed_digest !== review.approval_digest)
              throw Error("Run identity changed");
            if (state.report === previous && !state.openingReport) {
              useReport(state, result); (state.parts ??= {}).runs = true; persist();
            }
          }
          finally {
            if (state.runningID === params.action_id && state.runningDigest === review.approval_digest) {
              clearKeys(state, "runningID", "runningSince", "runningDigest", "cancelReview", "cancelPending");
              refresh();
            }
          }
        }, "primary")) : null,
      state.runningID ? liveRun(ui, state.runningID, state.runningDigest) : null,
      state.runningID ? row(elapsed(status, "Elapsed", state.runningSince, () => state.runningID),
        state.cancelPending ? status("Cancellation requested","warn") :
        state.cancelReview === state.runningID ? row(status("Stop this run?","warn"),
          button("Confirm stop", async () => {
            const id = state.cancelReview;
            if (!id || id !== state.runningID || state.cancelPending || !ui.active()) return;
            state.cancelPending = id;
            try { await call("experiment/cell_cancel", { action_id: id, approval_digest: state.runningDigest }); }
            catch (error) { if (state.cancelPending === id) delete state.cancelPending; throw error; }
            await refresh();
          }, "danger"),
          button("Keep running",()=>{ delete state.cancelReview; return refresh(); }, "quiet")) :
        button("Cancel run",()=>{ state.cancelReview=state.runningID; return refresh(); }, "danger")) : null
    ));
    const plot = report?.status === "succeeded" && report.rows?.length ? plotSections(ui, report, { persist, blockField, selectedBlock }) : null;
    if (rememberedRuns.length || report || state.reportNotice) {
      if (report && !state.comparison) (state.parts ??= {}).runs ??= true;
      root.append(part(ui, "runs", "Runs",
        report ? [NotebookExperimentCompare.runName(report.action_id), NotebookExperimentOutputs.stateText(report), NotebookExperimentOutputs.elapsedText(report.elapsed_seconds)].join(" · ")
          : rememberedRuns.length + (rememberedRuns.length === 1 ? " run" : " runs"),
        h("div", { class: "row" }, runPicker([
          ["", "No run selected"], ...rememberedRuns.map(id => [id, NotebookExperimentCompare.runName(id)]),
        ], report?.action_id || "", async id => { if (id) await restoreRun(id); }),
          report ? button("Use run inputs", async () => { useInputs(state, report.request); (state.parts ??= {}).cell = true; persist(); await refresh(); }, "quiet") : null,
          report && report.status !== "succeeded" && state.lastGoodID
            ? button("Last successful output", () => restoreRun(state.lastGoodID)) : null),
        state.reportNotice ? status(state.reportNotice, "warn") : null,
        report ? NotebookExperimentOutputs.renderRun(report, ui) : null,
        report?.status === "in_doubt" && !state.runningID && report.reviewed_digest ?
          liveRun(ui, report.action_id, report.reviewed_digest, true) : null,
        report?.status === "in_doubt" && !state.runningID ? row(
          button("Check status", () => restoreRun(report.action_id), "quiet"),
          report.cancel_requested ? status("Cancellation requested", "warn") :
          state.recoveredCancel === report ? row(
            button("Confirm stop", async () => {
              if (state.report !== report || state.recoveredCancel !== report || !ui.active()) return;
              delete state.recoveredCancel;
              const result = await call("experiment/cell_cancel", { action_id: report.action_id, approval_digest: report.reviewed_digest });
              if (!ui.active() || state.report !== report) return;
              if (result.action_id !== report.action_id || result.reviewed_digest !== report.reviewed_digest)
                throw Error("Run identity changed");
              useReport(state, result);
              await refresh();
            }, "danger"),
            button("Keep running", () => { delete state.recoveredCancel; return refresh(); }, "quiet")
          ) : button("Cancel run", () => { state.recoveredCancel = report; return refresh(); }, "danger")
        ) : null,
        report ? NotebookExperimentOutputs.renderOutputs(ui, report, { blockField, selectedBlock }) : null,
        plot,
        h("details", {}, h("summary", {}, "Open by ID"),
          h("div", { class: "row" }, input(state.restoreID || "", "Action ID", v => { state.restoreID = v; }),
            button("Open saved output", () => restoreRun(state.restoreID), "quiet")))));
    }
    if (rememberedRuns.length >= 2 || jsonFiles.length) root.append(part(ui, "compare", "Compare runs",
      state.runComparison ? state.runComparison.runs.length + " runs compared" : rememberedRuns.length + (rememberedRuns.length === 1 ? " run" : " runs"),
      NotebookExperimentCompare.renderCompare(ui, { rememberedRuns, jsonFiles, restoreRun, persist, blockField, selectedBlock, table, metric })));
    if (pythonFiles.length) root.append(part(ui, "graph", "Cell graph",
      state.dagError || state.reactiveError ? "Unavailable" : state.dag ? (state.dag.stale_count ? state.dag.stale_count + " stale" : "Current")
        : state.reactivePlan ? (state.reactivePlan.affected_count ? state.reactivePlan.affected_count + " stale" : "All current")
          : pythonFiles.length + (pythonFiles.length === 1 ? " cell" : " cells"),
      dagSection(ui, pythonFiles, files, rememberedRuns)));
    root.append(part(ui, "jupyter", "Jupyter", state.ipynbPath || (ipynbFiles.length ? ipynbFiles.length + " .ipynb" : "None"),
      ipynbSection(ui, ipynbFiles, pythonFiles, sourceChooser)));
  });

  // The output of one run as a drawing whose rows can be chosen, asked about and pinned.
  function plotSections(ui, report, { persist, blockField, selectedBlock }) {
    const { root, state, call, h, row, card, status, detail, button, field, input, ask, refresh, changed } = ui;
    const allRows = report.rows;
    const bounds = state.bounds || (state.bounds = { min: "", max: "" });
    const filterParams = () => { if (!state.rowIDs.length) throw Error("No rows selected"); return plotFilters(state); };
    const questionParams = () => ({ action_id: report.action_id, ...filterParams(), question: state.question || "" });
    const figureParams = () => ({
      action_id: report.action_id, ...filterParams(), block_id: selectedBlock(),
      caption: state.caption || "", figure_path: state.figurePath || "", author: state.author || "",
    });
    const count = h("output", { class: "status", "aria-live": "polite" });
    const graph = h("div", { class: "stack" }), tableBox = h("div", { class: "stack" });
    let visible;
    const revokeReviews = () => { resetReview(state); root.querySelectorAll(".plot-approval").forEach(n => n.remove()); };
    const drawSelection = () => {
      const selected = new Set(state.rowIDs);
      count.textContent = visible.length + " points · " + selected.size + " selected";
      graph.querySelectorAll("circle").forEach((c, i) => {
        const active = selected.has(visible[i].id);
        c.setAttribute("aria-checked", String(active)); c.setAttribute("r", active ? 5 : 3.5);
        c.setAttribute("stroke", active ? "var(--ink)" : "none"); c.setAttribute("fill-opacity", active ? 1 : 0.65);
      });
      tableBox.querySelectorAll("input").forEach((ctrl, i) => { ctrl.checked = selected.has(visible[i].id); });
      persist();
    };
    const chooseRows = ids => { state.rowIDs = [...new Set(ids)]; revokeReviews(); drawSelection(); };
    const toggle = id => chooseRows(state.rowIDs.includes(id) ? state.rowIDs.filter(v => v !== id) : [...state.rowIDs, id]);
    const height = NotebookExperimentOutputs.scoreText(allRows.map(p => p.y));
    const redraw = () => {
      visible = allRows.filter(p => (bounds.min === "" || p.x >= Number(bounds.min)) && (bounds.max === "" || p.x <= Number(bounds.max)));
      const ids = new Set(visible.map(p => p.id));
      state.rowIDs = state.rowIDs.filter(id => ids.has(id));
      graph.replaceChildren(scatter(visible, state.rowIDs, chooseRows, toggle));
      tableBox.replaceChildren(table(h, ["", "Row", "X", "Y"], visible.map(p => [
        h("input", { type: "checkbox", checked: state.rowIDs.includes(p.id), "aria-label": "Select " + p.id, onchange: () => toggle(p.id) }),
        p.id, number(p.x), height(p.y),
      ])));
      drawSelection();
    };
    const minimum = input(bounds.min, "", revokeReviews);
    const maximum = input(bounds.max, "", revokeReviews);
    const values = [...new Set(allRows.map(item => item.x))].sort((a, b) => a - b);
    const slider = h("input", {
      type: "range", min: 0, max: values.length - 1, step: 1, "aria-label": "Filter through X",
      oninput: ev => { maximum.value = String(values[Number(ev.target.value)]); apply(); },
    });
    const syncSlider = () => {
      const idx = bounds.max === "" ? values.length - 1 : values.findLastIndex(x => x <= Number(bounds.max));
      slider.value = String(Math.max(0, idx)); slider.setAttribute("aria-valuetext", bounds.max || String(values.at(-1)));
    };
    const apply = () => {
      const min = minimum.value.trim(), max = maximum.value.trim();
      if (![min, max].every(v => v === "" || Number.isFinite(Number(v))) || (min && max && Number(min) > Number(max))) {
        syncSlider(); throw Error("Invalid X range");
      }
      bounds.min = min; bounds.max = max; revokeReviews(); syncSlider(); redraw();
    };
    syncSlider(); redraw();
    const plot = h("section", { class: "stack" },
      graph, values.length > 1 ? field("X up to", slider) : null,
      h("details", { open: !!(bounds.min || bounds.max) }, h("summary", {}, "Range"),
        row(field("Minimum X", minimum), field("Maximum X", maximum)),
        row(button("Apply filter", apply),
          button("Clear filter", () => { minimum.value = ""; maximum.value = ""; apply(); }, "quiet"))),
      row(count, button("Select visible", () => chooseRows(visible.map(p => p.id)), "quiet"),
        button("Clear selection", () => chooseRows([]), "quiet")),
      tableBox,
      row(button("Ask agent about selection", async () => {
        const filters = filterParams();
        const selected = await call("experiment/plot_select", { action_id: report.action_id, ...filters });
        if (selected.stale) throw Error("Plot inputs changed");
        await ask({
          kind: "plot", target_id: report.action_id, filters,
          excerpt: selected.rows.map(p => p.id + " · x=" + p.x + " · y=" + p.y).join("\n"),
        });
      }, "primary"), report.stale ? status("Inputs changed", "warn") : null)
    );
    if (state.reveal === "plot") ui.onMount(() => { plot.scrollIntoView({ block: "start" }); delete state.reveal; });
    const reviewed = state.questionReview;
    const asked = part(ui, "question", "Question from selection", state.newQuestion ? "Added" : reviewed ? "Review ready" : null,
      field("Question", input(state.question || "", "", v => { state.question = v; delete state.questionReview; }, true)),
      button("Review question", async () => { state.questionReview = await call("experiment/plot_question_preview", questionParams()); await refresh(); }),
      reviewed ? h("div", { class: "stack plot-approval" },
        status(reviewed.page + " · " + reviewed.plot_selection.row_ids.length + (reviewed.plot_selection.row_ids.length === 1 ? " row" : " rows")),
        h("strong", {}, reviewed.question), detail("Linked selection", reviewed.plot_selection),
        button("Add to Today", async () => {
          if (state.questionReview !== reviewed) throw Error("Question changed");
          const result = await call("experiment/plot_question", { ...questionParams(), approval_digest: reviewed.approval_digest });
          state.question = ""; state.blockID = result.block_id; state.newQuestion = result;
          resetReview(state); persist(); await changed();
        }, "primary")) : null,
      state.newQuestion ? row(status("Question added", "good"),
        button("Open question", () => ui.navigate(state.newQuestion.page_id, state.newQuestion.block_id))) : null
    );

    const figure = state.figureReview;
    const figureForm = part(ui, "figure", "Static figure", state.pinnedFigure ? "Pinned" : figure ? "Review ready" : null, blockField(),
      field("Caption", input(state.caption || "", "", v => { state.caption = v; delete state.figureReview; }, true)),
      field("PDF filename", input(state.figurePath || "", "", v => { state.figurePath = v; delete state.figureReview; })),
      author(ui, () => { delete state.figureReview; }),
      button("Review static figure", async () => { state.figureReview = await call("experiment/figure_preview", figureParams()); refresh(); }),
      figure ? h("div", { class: "stack plot-approval" }, status("Ready for approval", "good"),
        detail("Details", { "Figure SHA-256": figure.figure_digest, Selection: figure.selection }),
        button("Approve and pin PDF", async () => {
          if (state.figureReview !== figure) throw Error("Figure selection changed");
          state.pinnedFigure = await call("experiment/figure_pin", { ...figureParams(), approval_digest: figure.approval_digest });
          delete state.figureReview; await changed();
        }, "primary")) : null,
      state.pinnedFigure ? h("div", { class: "stack" }, status("Figure pinned", "good"),
        h("span", { class: "mono" }, state.pinnedFigure.figure_path), detail("Evidence revision", state.pinnedFigure.evidence.revision)) : null
    );
    return h("div", { class: "stack" }, plot, asked, figureForm);
  }

  function parseParamOverrides(info, draft) {
    const overrides = {};
    for (const f of info.widgets || info.fields || []) {
      const raw = Object.hasOwn(draft, f.key) ? draft[f.key] : f.value;
      if (f.kind === "enum") {
        const match = (f.options || []).find(opt => String(opt) === String(raw));
        if (match === undefined) throw Error("Invalid option for " + f.key);
        if (match !== f.value || typeof match !== typeof f.value) overrides[f.key] = match;
      } else if (f.type === "bool") {
        if (Boolean(raw) !== f.value) overrides[f.key] = Boolean(raw);
      } else if (f.type === "str") {
        if (String(raw) !== f.value) overrides[f.key] = String(raw);
      } else {
        const text = String(raw).trim();
        if (text === String(f.value)) continue;
        const num = Number(text);
        if (!text || !Number.isFinite(num)) throw Error("Invalid number for " + f.key);
        if (f.kind === "seed" && (!Number.isInteger(num) || num < (f.min ?? 0) || num > (f.max ?? 2147483647)))
          throw Error("Invalid seed for " + f.key);
        if (f.kind === "slider" && (num < f.min || num > f.max)) throw Error("Out of range for " + f.key);
        overrides[f.key] = num;
      }
    }
    return overrides;
  }

  function paramControls(ui, openReportFn, pythonFiles, files) {
    const { root, state, call, h, row, card, field, input, select, button, status, detail, refresh, changed } = ui;
    if (!state.parametersPath) return null;
    if (state.paramError) return row(status(state.paramError, "warn"), button("Reload", () => { resetParams(state); refresh(); }, "quiet"));
    const info = state.paramInfo;
    if (!info) return null;
    const widgets = info.widgets || info.fields || [];
    const draft = state.paramDraft || (state.paramDraft = initDraft(widgets));
    const revoke = () => { clearKeys(state, "paramReview", "reactivePreview"); root.querySelectorAll(".param-approval").forEach(n => n.remove()); };
    const controls = widgets.map(w => {
      const lbl = w.label || w.key;
      if (w.kind === "slider") {
        const range = h("input", { type: "range", min: w.min, max: w.max, step: w.step, value: draft[w.key] ?? "", "aria-label": w.key + " slider" });
        const box = h("input", { type: "number", min: w.min, max: w.max, step: w.step, value: draft[w.key] ?? "", "aria-label": w.key });
        const sync = v => { draft[w.key] = v; range.value = v; box.value = v; revoke(); };
        range.addEventListener("input", ev => sync(ev.target.value));
        box.addEventListener("input", ev => sync(ev.target.value));
        return field(`${lbl} (${w.min}–${w.max})`, row(range, box));
      }
      if (w.kind === "seed") {
        const box = h("input", { type: "number", step: "1", min: w.min ?? 0, max: w.max ?? 2147483647, value: draft[w.key] ?? "",
          "aria-label": w.key, oninput: ev => { draft[w.key] = ev.target.value; revoke(); } });
        return field(lbl, row(box, button("New seed", () => {
          const buf = new Uint32Array(1); crypto.getRandomValues(buf);
          const lo = w.min ?? 0, hi = w.max ?? 2147483647;
          draft[w.key] = String(lo + (buf[0] % (hi - lo + 1))); revoke(); refresh();
        }, "quiet")));
      }
      if (w.kind === "enum") {
        return field(lbl, select((w.options || []).map(o => [String(o), String(o)]), String(draft[w.key] ?? w.value), v => { draft[w.key] = v; revoke(); }));
      }
      if (w.type === "bool") {
        return h("label", { class: "row" }, h("input", { type: "checkbox", checked: Boolean(draft[w.key]), "aria-label": w.key,
          onchange: ev => { draft[w.key] = ev.target.checked; revoke(); } }), h("span", { class: "mono" }, lbl));
      }
      if (w.type === "int" || w.type === "float") {
        return field(lbl, h("input", { type: "number", step: w.type === "int" ? "1" : "any", value: draft[w.key] ?? "",
          "aria-label": w.key, oninput: ev => { draft[w.key] = ev.target.value; revoke(); } }));
      }
      return field(lbl, input(draft[w.key] ?? "", w.key, v => { draft[w.key] = v; revoke(); }));
    });
    const review = state.paramReview;
    return card("Parameters",
      controls.length ? h("div", { class: "stack" }, controls) : status("Empty object"),
      row(button("Review parameter change", async () => {
          const overrides = parseParamOverrides(info, draft);
          const preview = await call("experiment/parameters_preview", { parameters_path: info.parameters_path, expected_sha256: info.sha256, overrides });
          state.paramReview = { preview, overrides }; refresh();
        }),
        button("Reset", () => { resetParams(state); refresh(); }, "quiet"),
        review ? status(review.preview.changed ? "Review ready" : "No changes", review.preview.changed ? "good" : "") : null),
      review?.preview.changed ? h("div", { class: "stack param-approval" },
        status(info.parameters_path + " · " + review.preview.changes.length + (review.preview.changes.length === 1 ? " change" : " changes")),
        table(h, ["Key", "Before", "After"], review.preview.changes.map(c => [h("span", { class: "mono" }, c.key), JSON.stringify(c.before), JSON.stringify(c.after)])),
        detail("Unified diff", review.preview.diff.join("\n")),
        detail("Details", { "SHA-256 now": review.preview.sha256, "SHA-256 after": review.preview.proposed_sha256 }),
        row(button("Apply parameters", async () => {
            if (state.paramReview !== review) throw Error("Parameters changed");
            const applied = await call("experiment/parameters_apply", {
              parameters_path: info.parameters_path, expected_sha256: review.preview.sha256,
              overrides: review.overrides, approval_digest: review.preview.approval_digest,
            });
            state.paramInfo = applied; state.paramDraft = initDraft(applied.widgets || applied.fields);
            state.changedParams = (applied.changes || []).map(c => c.key);
            clearKeys(state, "paramReview", "cellReview", "runComparison", "dagRunReview", "reactivePreview");
            const activeInputs = Object.keys(state.files).filter(p => state.files[p] && files.includes(p));
            if (state.dag && pythonFiles.length) {
              try {
                state.dag = await call("experiment/dag_inspect", {
                  code_paths: pythonFiles, parameters_path: state.parametersPath || null,
                  inputs: activeInputs, changed_parameters: state.changedParams,
                });
              } catch (err) { delete state.dag; state.dagError = err?.message || "Cell graph unavailable"; }
            }
            if (state.reactivePlan && pythonFiles.length) {
              try {
                state.reactivePlan = await call("experiment/reactive_plan", {
                  code_paths: pythonFiles, parameters_path: state.parametersPath || null,
                  inputs: activeInputs, parameter_names: state.changedParams,
                });
                delete state.reactiveError;
              } catch (err) { delete state.reactivePlan; state.reactiveError = err?.message || "Impact plan unavailable"; }
            }
            if (state.report?.action_id) await openReportFn(ui, state.report.action_id, plotFilters(state));
            await changed();
          }, "primary"),
          button("Discard", () => { delete state.paramReview; refresh(); }, "quiet"))) : null
    );
  }

  const rxReasons = {
    parameter_changed: "Param", upstream_cell_changed: "Upstream",
    environment_changed: "Environment", never_run: "Never run",
  };

  function dagSection(ui, pythonFiles, files, rememberedRuns) {
    const { state, call, h, row, button, status, detail, refresh } = ui;
    const activeInputs = () => Object.keys(state.files).filter(p => state.files[p] && files.includes(p));
    const dagParams = () => ({
      code_paths: pythonFiles, parameters_path: state.parametersPath || null,
      inputs: activeInputs(), changed_parameters: state.changedParams || [],
      timeout_seconds: chosenLimit(state), output_bytes_max: Number(state.outputLimit || 65536),
    });
    const rxParams = (override = {}) => ({
      code_paths: pythonFiles, parameters_path: state.parametersPath || null,
      inputs: activeInputs(), parameter_names: state.changedParams || [],
      changed_cell_ids: state.changedCells || [],
      timeout_seconds: chosenLimit(state), output_bytes_max: Number(state.outputLimit || 65536),
      ...override,
    });
    const dag = state.dag, plan = state.dagRunReview, rx = state.reactivePlan, rxPrev = state.reactivePreview;
    const affectedCount = rx ? rx.affected_count : (dag?.stale_count || 0);
    const stepButton = s => {
      const btn = button("Approve & run", async () => {
        if (state.reactivePreview !== rxPrev) throw Error("Reactive plan changed");
        const report = await call("experiment/cell_run", {
          action_id: s.action_id, code_path: s.code_path, inputs: s.inputs, parameters_path: s.parameters_path,
          timeout_seconds: s.timeout_seconds, output_bytes_max: s.output_bytes_max, approval_digest: s.cell_approval_digest,
        });
        if (report?.action_id && !rememberedRuns.includes(report.action_id)) rememberedRuns.unshift(report.action_id);
        if (report) useReport(state, report);
        clearKeys(state, "reactivePreview", "reactiveError");
        try {
          state.reactivePlan = await call("experiment/reactive_plan", rxParams({ parameter_names: [], changed_cell_ids: [] }));
          if (!state.reactivePlan.affected_count) clearKeys(state, "changedParams", "changedCells");
        } catch (err) { delete state.reactivePlan; state.reactiveError = err?.message || "Impact plan unavailable"; }
        refresh();
      }, "primary");
      btn.setAttribute("aria-label", "Approve & run " + s.cell_id);
      btn.setAttribute("data-step-cell", s.cell_id);
      return btn;
    };
    return h("div", { class: "stack" },
      row(button("Inspect graph", async () => {
          clearKeys(state, "dagRunReview", "dagError");
          try { state.dag = await call("experiment/dag_inspect", dagParams()); }
          catch (err) { delete state.dag; state.dagError = err?.message || "Cell graph unavailable"; }
          refresh();
        }),
        button("Impact plan", async () => {
          clearKeys(state, "reactivePreview", "reactiveError");
          try { state.reactivePlan = await call("experiment/reactive_plan", rxParams()); }
          catch (err) { delete state.reactivePlan; state.reactiveError = err?.message || "Impact plan unavailable"; }
          refresh();
        }),
        dag?.stale_count ? button(`Run stale (${dag.stale_count})`, async () => {
          state.dagRunReview = await call("experiment/dag_run_preview", dagParams()); refresh();
        }, plan ? "" : "primary") : null,
        affectedCount ? button(`Re-run affected (${affectedCount})`, async () => {
          clearKeys(state, "reactiveError");
          try {
            state.reactivePreview = await call("experiment/reactive_run_preview", rxParams(
              state.reactivePreview?.plan_digest ? { previous_plan_digest: state.reactivePreview.plan_digest } : {}
            ));
          } catch (err) { delete state.reactivePreview; state.reactiveError = err?.message || "Preview unavailable"; }
          refresh();
        }, rxPrev ? "" : "primary") : null,
        dag ? status(dag.stale_count ? `${dag.stale_count} stale` : "Current", dag.stale_count ? "warn" : "good") : null),
      state.dagError ? status(state.dagError, "bad") : null,
      state.reactiveError ? status(state.reactiveError, "bad") : null,
      rx ? h("div", { class: "stack" },
        row(status(rx.affected_count ? `${rx.affected_count} stale` : "All current", rx.affected_count ? "warn" : "good"),
          status(`${rx.clean_count} clean`, "good")),
        table(h, ["Cell", "Depth", "State", "Reason"], [
          ...rx.ordered_cells.map(c => [h("span", { class: "mono" }, c.cell_id), "d" + c.depth, status("Stale", "warn"), rxReasons[c.stale_reason]]),
          ...rx.clean_cells.map(c => [h("span", { class: "mono" }, c.cell_id), "d" + c.depth, status("Current", "good"), "—"]),
        ])) : null,
      rxPrev ? h("div", { class: "stack" },
        row(status(`Approval required · ${rxPrev.step_count} steps`, "warn"),
          rxPrev.plan_stale ? status("Plan stale", "warn") : null,
          button("Discard plan", () => { delete state.reactivePreview; refresh(); }, "quiet")),
        table(h, ["#", "Cell", "Depth", "Reason", "Action"], rxPrev.ordered_steps.map(s => [
          String(s.order), h("span", { class: "mono" }, s.cell_id), "d" + s.depth,
          row(status("Stale", "warn"), status(rxReasons[s.stale_reason])),
          s.executable ? stepButton(s) : status("Unexecutable", "warn"),
        ])),
        detail("Ordered re-run preview", { plan_digest: rxPrev.plan_digest, approval_digest: rxPrev.approval_digest, steps: rxPrev.ordered_steps })) : null,
      dag ? h("div", { class: "stack" },
        table(h, ["Cell", "State", "Defines", "Uses"], dag.topological_order.map(cid => {
          const n = dag.nodes.find(x => x.cell_id === cid);
          return [h("span", { class: "mono" }, n.cell_id),
            status(n.stale ? "Stale" : n.state === "current" ? "Current" : "Unrun", n.stale ? "warn" : n.state === "current" ? "good" : ""),
            n.defined_vars.slice(0, 6).join(", ") || "—",
            [...n.referenced_vars, ...n.referenced_params.map(p => "$" + p)].slice(0, 6).join(", ") || "—"];
        })),
        plan ? h("div", { class: "stack" }, status(`Ready · ${plan.plan.length} stale`, "good"),
          detail("Topological execution plan", plan.plan),
          row(button(`Approve and run stale (${plan.plan.length})`, async () => {
              if (state.dagRunReview !== plan) throw Error("Cell graph changed");
              const res = await call("experiment/dag_run_stale", {
                ...dagParams(), timeout_seconds: plan.plan[0].request.timeout_seconds,
                action_ids: plan.action_ids, approval_digest: plan.approval_digest,
              });
              state.dag = res.dag; clearKeys(state, "dagRunReview", "changedParams");
              for (const item of res.executed || []) {
                const aid = item.report?.action_id;
                if (aid && !rememberedRuns.includes(aid)) rememberedRuns.unshift(aid);
                if (item.report) useReport(state, item.report);
              }
              refresh();
            }, "primary"), button("Discard", () => { delete state.dagRunReview; refresh(); }, "quiet"))) : null,
        detail("Edges and digest", { digest: dag.dag_digest, edges: dag.edges, stale_cells: dag.stale_cells })) : null
    );
  }

  function ipynbSection(ui, ipynbFiles, pythonFiles, sourceChooser) {
    const { state, call, h, row, field, input, button, status, detail, refresh, changed } = ui;
    const rev = state.ipynbReview, exp = state.ipynbExport;
    return h("div", { class: "stack" },
      sourceChooser("Notebook (.ipynb)", ipynbFiles, "ipynbPath", () => clearKeys(state, "ipynbReview", "ipynbImported")),
      row(state.ipynbPath ? button("Preview import", async () => {
          state.ipynbReview = await call("experiment/ipynb_import_preview", { source_path: state.ipynbPath }); refresh();
        }) : null, rev ? status(`${rev.parsed.counts.markdown} md · ${rev.parsed.counts.code} code (unapproved)`, "good") : null),
      rev ? h("div", { class: "stack" }, detail("Passive import preview", rev.parsed.cells),
        row(button("Import notebook", async () => {
            if (state.ipynbReview !== rev) throw Error("Import changed");
            state.ipynbImported = await call("experiment/ipynb_import_apply", {
              source_path: state.ipynbPath, page_title: rev.page_title,
              expected_project_revision: rev.expected_project_revision, approval_digest: rev.approval_digest,
            });
            delete state.ipynbReview; await changed();
          }, "primary"), button("Discard", () => { delete state.ipynbReview; refresh(); }, "quiet"))) : null,
      state.ipynbImported ? row(status("Imported · " + state.ipynbImported.page_title, "good"),
        button("Open page", () => ui.navigate(state.ipynbImported.page_id), "quiet")) : null,
      row(field("Export (.ipynb)", input(state.ipynbExportPath || "", "", v => { state.ipynbExportPath = v; })),
        button("Export .ipynb", async () => {
          const out = (state.ipynbExportPath || "").trim() || null;
          state.ipynbExport = await call("experiment/ipynb_export", { parameters_path: state.parametersPath || null, code_paths: pythonFiles, output_path: out });
          if (out) await changed(); else refresh();
        })),
      exp ? h("div", { class: "stack" }, row(status(`nbformat 4.5 · ${exp.cell_count} cells`, "good"),
        exp.output_path ? status(exp.output_path) : null),
        detail("Exported .ipynb JSON", exp.content)) : null
    );
  }

  const sentence = value => { const text = String(value).replaceAll("_", " "); return text.charAt(0).toUpperCase() + text.slice(1); };
  const metric = (h, label, value) => h("div", { class: "stack grow" },
    h("span", { class: "muted small" }, label), h("strong", {}, value));

  // A table whose first column has no heading is a list of boxes to tick.
  const table = (h, labels, rows) => h("div", { class: "score-table" + (labels[0] ? "" : " pickable") + (labels.at(-1) === "Δ" ? " kept" : "") }, h("table", {},
    h("thead", {}, h("tr", {}, labels.map(label => h("th", { scope: "col" }, label)))),
    h("tbody", {}, rows.map(cells => h("tr", {}, cells.map(value => h("td", {}, value)))))));

  const number = v => typeof v === "number" && Number.isFinite(v)
    ? new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(v) : "—";

  function scatter(points, selected, setSelection, toggle) {
    const ns = "http://www.w3.org/2000/svg";
    const el = (name, attrs, text = null) => {
      const node = document.createElementNS(ns, name);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
      if (text !== null) node.textContent = text;
      return node;
    };
    const svg = el("svg", { viewBox: "0 0 360 210", width: "100%", height: "210", role: "group", "aria-label": "Filtered cell output · selectable scatter plot" });
    if (!points.length) { svg.append(el("text", { x: 180, y: 105, "text-anchor": "middle", fill: "var(--muted)" }, "No points")); return svg; }
    const left = 56, right = 345, top = 15, bottom = 178;
    const minX = Math.min(...points.map(p => p.x)), maxX = Math.max(...points.map(p => p.x));
    const minY = Math.min(...points.map(p => p.y)), maxY = Math.max(...points.map(p => p.y));
    const height = NotebookExperimentOutputs.scoreText([minY, maxY]);
    const scale = (v, lo, hi, a, b) => lo === hi ? (a + b) / 2 : a + (v - lo) / (hi - lo) * (b - a);
    const coords = points.map(p => ({ id: p.id, cx: scale(p.x, minX, maxX, left + 7, right - 7), cy: scale(p.y, minY, maxY, bottom - 7, top + 7), point: p }));
    for (let tick = 0; tick <= 4; tick++) svg.append(el("line", { x1: left, y1: top + (bottom - top) * tick / 4, x2: right, y2: top + (bottom - top) * tick / 4, stroke: "var(--line)" }));
    svg.append(el("path", { d: `M${left} ${top} V${bottom} H${right}`, stroke: "var(--muted)", fill: "none" }));
    for (const [x, y, label, anchor] of [[left - 5, top + 5, height(maxY), "end"], [left - 5, bottom, height(minY), "end"],
      [left, bottom + 18, number(minX), "start"], [right, bottom + 18, number(maxX), "end"]])
      svg.append(el("text", { x, y, "text-anchor": anchor, fill: "var(--muted)", "font-size": 10 }, label));
    const overlay = el("rect", { x: left, y: top, width: right - left, height: bottom - top, fill: "transparent", cursor: "crosshair" });
    const brush = el("rect", { fill: "var(--accent)", "fill-opacity": 0.15, stroke: "var(--accent)", visibility: "hidden", "pointer-events": "none" });
    svg.append(overlay, brush);
    const local = ev => new DOMPoint(ev.clientX, ev.clientY).matrixTransform(svg.getScreenCTM().inverse());
    const setRect = (x, y, w, hVal) => { brush.setAttribute("x", x); brush.setAttribute("y", y); brush.setAttribute("width", w); brush.setAttribute("height", hVal); };
    let start = null;
    overlay.addEventListener("pointerdown", ev => { start = local(ev); overlay.setPointerCapture(ev.pointerId); brush.setAttribute("visibility", "visible"); setRect(start.x, start.y, 0, 0); });
    overlay.addEventListener("pointermove", ev => { if (!start) return; const e = local(ev); setRect(Math.min(start.x, e.x), Math.min(start.y, e.y), Math.abs(start.x - e.x), Math.abs(start.y - e.y)); });
    overlay.addEventListener("pointerup", ev => {
      if (!start) return;
      const e = local(ev), x0 = Math.min(start.x, e.x), x1 = Math.max(start.x, e.x), y0 = Math.min(start.y, e.y), y1 = Math.max(start.y, e.y);
      start = null; brush.setAttribute("visibility", "hidden");
      setSelection(coords.filter(p => p.cx >= x0 && p.cx <= x1 && p.cy >= y0 && p.cy <= y1).map(p => p.id));
    });
    overlay.addEventListener("pointercancel", () => { start = null; brush.setAttribute("visibility", "hidden"); });
    for (const p of coords) {
      const active = selected.includes(p.id);
      const circle = el("circle", { cx: p.cx, cy: p.cy, r: active ? 5 : 3.5, fill: "var(--accent)", "fill-opacity": active ? 1 : 0.65,
        stroke: active ? "var(--ink)" : "none", tabindex: "0", role: "checkbox", "aria-checked": String(active),
        "aria-label": `${p.id}, X ${p.point.x}, Y ${p.point.y}`, cursor: "pointer" });
      circle.addEventListener("click", () => toggle(p.id));
      circle.addEventListener("keydown", ev => { if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); toggle(p.id); } });
      svg.append(circle);
    }
    return svg;
  }
})();
