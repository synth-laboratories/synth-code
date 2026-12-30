const NotebookExperimentCompare = (() => {
  "use strict";

  const TRIAL_PAGE = 24;

  function formatSummary(comp, selectedIDs = []) {
    const sum = comp.summary || {};
    const pdiff = comp.parameter_diff || {};
    const head = [
      `Compare runs (${comp.runs.length})`,
      `baseline ${comp.baseline_action_id}`,
      comp.candidate_action_id ? `candidate ${comp.candidate_action_id}` : null,
      `digest ${comp.comparison_digest}`,
      comp.selection_digest ? `selection ${comp.selection_digest.slice(0, 12)}` : null,
      pdiff.seed_mismatch ? "SEED MISMATCH" : null,
    ].filter(Boolean).join(" · ");
    const lines = [head];
    if (pdiff.changed_params?.length) {
      lines.push("Changed params: " + pdiff.changed_params.map(p =>
        `${p.key}=${Object.entries(p.values).map(([k, v]) => `${k.slice(0, 8)}:${JSON.stringify(v)}`).join("/")}`).join(", "));
    }
    lines.push(NotebookExperimentResults.lines(comp));
    if (sum.total_trials && !sum.refusal) {
      lines.push(`Trials: ${sum.losses} losses · ${sum.null_or_failed} missing · ${sum.ties} ties · ${sum.wins} gains` +
        (sum.mean_delta != null ? ` · mean Δ ${fmtNum(sum.mean_delta)}` : "") +
        (sum.median_delta != null ? ` · median Δ ${fmtNum(sum.median_delta)}` : "") +
        (sum.worst_regression ? ` · worst ${sum.worst_regression.trial_id} (${fmtNum(sum.worst_regression.delta)})` : ""));
    }
    for (const r of comp.runs || []) {
      const base = r.action_id === comp.baseline_action_id;
      const parts = [
        r.action_id, r.status + (r.current ? "" : " (inputs changed)"),
        r.inputs_digest ? "inputs=" + r.inputs_digest.slice(0, 12) : null,
        r.parameters_digest ? "params=" + r.parameters_digest.slice(0, 12) : null,
        r.output_digest ? "out=" + r.output_digest.slice(0, 12) : null,
        r.execution_digest ? "exec=" + r.execution_digest.slice(0, 12) : null,
        "time=" + NotebookExperimentOutputs.elapsedText(r.elapsed_seconds),
        r.row_count == null ? null : "rows=" + r.row_count,
        r.y_mean == null ? null : "y_mean=" + fmtNum(r.y_mean),
        !base && r.delta_y_mean != null ? "Δy_mean=" + signed(r.delta_y_mean) : null,
        !base && r.matched_mean_y_delta != null ? "matched_Δy=" + signed(r.matched_mean_y_delta) : null,
      ].filter(Boolean);
      lines.push("- " + parts.join(" · "));
    }
    const picked = new Set(selectedIDs);
    const rows = comp.filtered_trials || comp.trial_matrix || [];
    const trials = picked.size ? rows.filter(t => picked.has(t.trial_id)) : rows;
    if (picked.size || trials.length !== sum.total_trials) {
      const examples = trials.slice(0, 24);
      lines.push(`Full comparison statistics above. Rows shown: ${examples.length} of ${trials.length} ${picked.size ? "selected" : "matching"}.`);
      for (const t of examples) {
        lines.push(`  * ${t.trial_id}: base=${fmtNum(t.baseline_score)} cand=${fmtNum(t.candidate_score)} Δ=${t.delta == null ? "—" : signed(t.delta)} (${t.direction})`);
      }
    }
    return lines.join("\n");
  }

  const fmtNum = v => typeof v === "number" && Number.isFinite(v)
    ? new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(v) : "—";
  const signed = v => (v > 0 ? "+" : "") + fmtNum(v);
  const plus = (value, text) => value > 0 ? "+" + text : text;
  // A run without a name of its own: the end of its id, since runs of one minute start alike.
  // The two sides of a saved comparison are named by their side.
  const runName = id => /(^|[^a-z])baseline$/.test(id) ? "Baseline" : /(^|[^a-z])candidate$/.test(id) ? "Candidate"
    : /^[0-9a-f]{8}-[0-9a-f]{4}-/.test(id) ? "Run " + id.slice(-6) : id.endsWith(".json") ? id.split("/").pop() : id.slice(0, 24);

  function plotMark(name, attrs, text = null) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
    if (text !== null) node.textContent = text;
    return node;
  }

  function intervalChart(item, { h, row, status }) {
    const interval = item.interval;
    if (item.refusal || !interval || interval.method !== "paired_t" || interval.confidence !== 0.95) return null;
    const { lower, upper } = interval, mean = item.mean_delta;
    if (![lower, upper, mean].every(Number.isFinite) || lower > mean || mean > upper) return null;
    const low = Math.min(0, lower), high = Math.max(0, upper);
    const at = value => low === high ? 180 : 12 + 336 * (value - low) / (high - low);
    const sign = lower > 0 ? "Above zero" : upper < 0 ? "Below zero" : "Includes zero";
    const ink = lower > 0 ? "var(--ok)" : upper < 0 ? "var(--err)" : "var(--text)";
    const range = `${signed(lower)} to ${signed(upper)}`;
    const label = `Mean Δ ${signed(mean)}, 95% paired t interval ${range}, ${item.pairs} pairs. ${sign}.`;
    const svg = plotMark("svg", {
      viewBox: "0 0 360 42", width: "100%", height: 42, role: "img", "aria-label": label,
      "data-interval": "paired_t",
    });
    const stem = (value, height, color) => plotMark("line", {
      x1: at(value), x2: at(value), y1: 14 - height, y2: 14 + height, stroke: color, "stroke-width": 1.5,
    });
    svg.append(plotMark("title", {}, label),
      plotMark("line", { x1: 4, x2: 356, y1: 14, y2: 14, stroke: "var(--border-strong)" }),
      stem(0, 12, "var(--muted)"),
      plotMark("text", { x: at(0), y: 39, fill: "var(--muted)", "text-anchor": "middle", "font-size": 11 }, "0"),
      plotMark("line", { x1: at(lower), x2: at(upper), y1: 14, y2: 14, stroke: ink, "stroke-width": 3 }),
      stem(lower, 6, ink), stem(upper, 6, ink),
      plotMark("circle", { cx: at(mean), cy: 14, r: 5, fill: ink, stroke: "var(--surface)", "stroke-width": 1.5 }));
    return h("div", { class: "interval-plot" },
      row(h("strong", {}, "95% paired t interval"), status(sign), status(item.pairs + " pairs")),
      row(status(item.metric), status(range)), svg);
  }

  function deltaChart(trials, selectedIDs, outlierIDs, toggleTrial, scaleLimit = null) {
    const el = plotMark;
    const svg = el("svg", {
      viewBox: "0 0 360 190", width: "100%", height: "190", role: "group",
      "aria-label": "Matched trial deltas",
    });
    if (!trials.length) {
      svg.append(el("text", { x: 180, y: 95, "text-anchor": "middle", fill: "var(--muted)" }, "No trials"));
      return svg;
    }
    const left = 52, right = 346, top = 14, bottom = 160;
    const deltas = trials.map(t => t.delta).filter(d => typeof d === "number" && Number.isFinite(d));
    const maxAbs = scaleLimit ?? (Math.max(0, ...deltas.map(d => Math.abs(d))) || 1);
    const zeroY = (top + bottom) / 2;
    const scaleY = d => zeroY - (d / maxAbs) * ((bottom - top) / 2 - 8);
    const scale = NotebookExperimentOutputs.scoreText([maxAbs]);
    const stepX = trials.length === 1 ? 0 : (right - left - 16) / (trials.length - 1);

    svg.append(
      el("line", { x1: left, y1: top, x2: right, y2: top, stroke: "var(--line)" }),
      el("line", { x1: left, y1: bottom, x2: right, y2: bottom, stroke: "var(--line)" }),
      el("line", { x1: left, y1: zeroY, x2: right, y2: zeroY, stroke: "var(--muted)", "stroke-dasharray": "3 3" }),
      el("path", { d: `M${left} ${top} V${bottom}`, stroke: "var(--muted)", fill: "none" }),
      el("text", { x: left - 5, y: top + 5, "text-anchor": "end", fill: "var(--muted)", "font-size": 10 }, "+" + scale(maxAbs)),
      el("text", { x: left - 5, y: zeroY + 3, "text-anchor": "end", fill: "var(--muted)", "font-size": 10 }, "0"),
      el("text", { x: left - 5, y: bottom, "text-anchor": "end", fill: "var(--muted)", "font-size": 10 }, scale(-maxAbs)),
    );

    const selected = new Set(selectedIDs);
    trials.forEach((trial, idx) => {
      const cx = trials.length === 1 ? (left + right) / 2 : left + 8 + idx * stepX;
      const active = selected.has(trial.trial_id);
      const isOutlier = outlierIDs.has(trial.trial_id);
      const incomplete = typeof trial.delta !== "number" || !Number.isFinite(trial.delta);
      const cy = incomplete ? zeroY : scaleY(trial.delta);
      const color = incomplete ? "var(--warn)" : (trial.delta > 0 ? "var(--good)" : trial.delta < 0 ? "var(--bad)" : "var(--muted)");
      if (!incomplete) {
        svg.append(el("line", {
          x1: cx, y1: zeroY, x2: cx, y2: cy, stroke: color,
          "stroke-width": active ? 4 : 2.2, "stroke-opacity": active ? 1 : 0.72,
          "data-trial-bar": trial.trial_id,
        }));
      }
      if (isOutlier) {
        svg.append(el("circle", {
          cx, cy, r: 7, fill: "none", stroke: "var(--bad)", "stroke-width": 1.2, "stroke-dasharray": "2 2",
        }));
      }
      const marker = el("circle", {
        cx, cy, r: active ? 5.2 : 3.8, fill: incomplete ? "var(--surface)" : color,
        "fill-opacity": active ? 1 : 0.85, stroke: active ? "var(--ink)" : color, "stroke-width": active ? 1.8 : 1.2,
        tabindex: "0", role: "checkbox", "aria-checked": String(active), "data-trial-id": trial.trial_id,
        "aria-label": `${trial.trial_id}, Δ ${incomplete ? "incomplete" : signed(trial.delta)}`, cursor: "pointer",
      });
      marker.addEventListener("click", () => toggleTrial(trial.trial_id));
      marker.addEventListener("keydown", ev => {
        if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); toggleTrial(trial.trial_id); }
      });
      svg.append(marker);
    });
    return svg;
  }

  function renderCompare(ui, ctx) {
    const { state, project, call, h, row, field, input, select, button, status, detail, show, refresh, changed } = ui;
    const { rememberedRuns, jsonFiles, restoreRun, persist, blockField, selectedBlock, table, metric } = ctx;
    const valid = new Set(rememberedRuns);
    const chosen = (Array.isArray(state.compareIDs) ? state.compareIDs : []).filter(id => valid.has(id));
    state.compareIDs = chosen;
    const saved = state.compareSourcePaths ??= [];
    const clearComparison = () => {
      delete state.runComparison; delete state.compareCandidateID; delete state.comparePinReview; state.compareSelectedTrials = [];
    };
    const filter = state.compareFilter || (state.compareFilter = { mode: "all", minAbs: "" });
    if (!Array.isArray(state.compareSelectedTrials)) state.compareSelectedTrials = [];
    const comp = state.runComparison;

    const buildQuery = (override = {}) => {
      const mode = override.mode ?? filter.mode;
      const minText = (override.minAbs ?? filter.minAbs ?? "").trim();
      const paths = state.compareSourcePaths;
      const query = paths.length === 1 ? { source_path: paths[0] }
        : { ...(paths.length ? { source_paths: paths } : { action_ids: state.compareIDs }),
          ...(state.compareCandidateID ? { candidate_action_id: state.compareCandidateID } : {}) };
      if (mode === "regressions") query.only_regressions = true;
      else if (mode === "improvements") query.only_improvements = true;
      else if (mode === "ties") query.only_ties = true;
      if (minText) {
        const val = Number(minText);
        if (!Number.isFinite(val) || val < 0) throw Error("Invalid min |Δ|");
        query.min_abs_delta = val;
      }
      if (override.selected_trial_ids) query.selected_trial_ids = override.selected_trial_ids;
      return query;
    };

    const runQuery = async (override = {}) => {
      const q = buildQuery(override);
      if (q.action_ids && q.action_ids.length < 2) throw Error("Select at least 2 runs");
      state.runComparison = await call("experiment/compare_runs", q);
      delete state.comparePinReview;
      state.comparePage = 0;
      const visibleSet = new Set((state.runComparison.filtered_trials || []).map(t => t.trial_id));
      state.compareSelectedTrials = state.compareSelectedTrials.filter(id => visibleSet.has(id));
      refresh();
    };

    const handoffAsk = async (useSelection) => {
      let targetComp = comp;
      const selIDs = useSelection && state.compareSelectedTrials.length ? [...state.compareSelectedTrials] : [];
      if (selIDs.length) {
        targetComp = await call("experiment/compare_runs", buildQuery({ selected_trial_ids: selIDs }));
      }
      const summary = formatSummary(targetComp, selIDs);
      const source = targetComp.mode === "journal_runs" ? null : targetComp.runs.find(r => r.action_id === targetComp.candidate_action_id);
      const live = [...(targetComp.runs || [])].reverse().find(r => r.status === "succeeded" && !r.stale && r.row_count > 0 && r.row_count <= 64);
      let context = null;
      if (source) {
        const filters = { source_digest: source.output_digest };
        const picked = targetComp.filtered_trials || [];
        if (selIDs.length && (picked.length !== selIDs.length || picked.some(t => !Number.isInteger(t.source_row)))) {
          throw Error("Selection missing from the candidate file");
        }
        if (selIDs.length === 1) filters.pair = picked[0].pair_key;
        else if (selIDs.length) filters.row_indices = picked.map(t => t.source_row);
        context = {
          revision: project.revision, kind: "trial", target_id: source.code_path, excerpt: summary, filters,
        };
      } else if (live) {
        const rep = state.report?.action_id === live.action_id ? state.report
          : await call("experiment/cell_status", { action_id: live.action_id });
        if (!rep.stale && rep.rows?.length) {
          const picked = selIDs.length ? rep.rows.filter(p => selIDs.includes(String(p.id))) : rep.rows;
          const rowsForCtx = picked.length ? picked : rep.rows;
          const excerpt = rowsForCtx.map(p => `${p.id} · x=${p.x} · y=${p.y}`).join("\n");
          if (excerpt.length <= 12000) context = {
            revision: project.revision, kind: "plot", target_id: rep.action_id, excerpt,
            filters: { row_ids: rowsForCtx.map(p => p.id), output_digest: rep.output_digest },
          };
        }
      }
      await show("ask", { context, instruction: summary, plan: null, intent: "answer", pendingTurn: null, focusComposer: true });
    };

    const chips = [
      ["all", "All"], ["regressions", "Losses"], ["ties", "Ties"], ["improvements", "Gains"],
    ];
    let body = null;
    if (comp) {
      const pdiff = comp.parameter_diff || {};
      const sum = comp.summary || {};
      const matching = NotebookExperimentAnswer.lossesFirst(comp.filtered_trials || comp.trial_matrix || []);
      const scaleLimit = matching.reduce((max, t) => Math.max(max, Math.abs(t.delta ?? 0)), 0) || 1;
      const lastPage = Math.max(0, Math.ceil(matching.length / TRIAL_PAGE) - 1);
      let page = Math.min(lastPage, state.comparePage || 0);
      let visibleTrials = [];
      const outlierIDs = new Set((sum.outliers || []).map(o => o.trial_id));
      const score = NotebookExperimentOutputs.scoreText(matching.flatMap(t => [t.baseline_score, t.candidate_score, t.delta]));
      const middle = NotebookExperimentOutputs.scoreText([sum.mean_delta, sum.median_delta]);
      const meanY = NotebookExperimentOutputs.scoreText(comp.runs.flatMap(r => [r.y_mean, r.delta_y_mean]));
      const candidate = comp.results.find(r => r.action_id === comp.candidate_action_id);
      const refused = candidate.refusal;
      const outdated = comp.runs.filter(r => !r.current);
      const openRun = r => comp.mode === "journal_runs" ? restoreRun(r.action_id) : show("source", { path: r.code_path });
      const chartBox = h("div", { class: "stack" });
      const trialTableBox = h("div", { class: "stack" });
      const selCount = h("output", { class: "status", "aria-live": "polite" });

      const keepTrial = globalThis.NotebookQuestions?.keep(ui, () => {
        const [trial_id] = state.compareSelectedTrials;
        return { kind: "comparison", query: buildQuery({ selected_trial_ids: [trial_id] }),
          trial_id, comparison_digest: comp.comparison_digest };
      });
      const move = step => {
        page = state.comparePage = Math.min(lastPage, Math.max(0, page + step));
        syncLinked();
      };
      const previous = button("Previous trials", () => move(-1), "quiet");
      const next = button("Next trials", () => move(1), "quiet");
      const syncLinked = () => {
        const first = page * TRIAL_PAGE;
        visibleTrials = matching.slice(first, first + TRIAL_PAGE);
        previous.disabled = page === 0;
        next.disabled = page === lastPage;
        const sel = new Set(state.compareSelectedTrials);
        if (keepTrial) keepTrial.disabled = sel.size !== 1;
        const range = lastPage ? `${first + 1}–${first + visibleTrials.length} of ` : "";
        const subset = matching.length === sum.total_trials ? "" : ` matching · ${sum.total_trials} total`;
        selCount.textContent = `${range}${matching.length} trials${subset} · ${sel.size} selected`;
        chartBox.replaceChildren(deltaChart(visibleTrials, state.compareSelectedTrials, outlierIDs, toggleTrial, scaleLimit));
        trialTableBox.replaceChildren(visibleTrials.length ? table(h,
          ["", "Trial", "Baseline", "Candidate", "Δ"],
          visibleTrials.map(t => [
            h("input", {
              type: "checkbox", checked: sel.has(t.trial_id), "aria-label": "Select trial " + t.trial_id,
              onchange: () => toggleTrial(t.trial_id),
            }),
            h("span", { title: t.trial_id }, t.trial_id),
            score(t.baseline_score), score(t.candidate_score),
            t.direction === "incomplete" ? status("Missing", "warn") : plus(t.delta, score(t.delta)),
          ])) : status("No matching trials"));
      };
      const toggleTrial = tid => {
        state.compareSelectedTrials = state.compareSelectedTrials.includes(tid)
          ? state.compareSelectedTrials.filter(x => x !== tid)
          : [...state.compareSelectedTrials, tid];
        delete state.comparePinReview;
        syncLinked();
      };
      syncLinked();

      const minInput = input(filter.minAbs || "", "0.0", v => { filter.minAbs = v; });
      const pinParams = () => ({
        ...buildQuery(state.compareSelectedTrials.length ? { selected_trial_ids: state.compareSelectedTrials } : {}),
        block_id: selectedBlock(), decision: state.compareDecision || "inconclusive",
        author: state.author || "", rationale: state.compareRationale || "",
      });

      // Keep the reviewed request stable across renders and lost acknowledgements.
      const draftKey = withQuestion => JSON.stringify([
        project.id, project.revision, comp.comparison_digest, comp.selection_digest,
        state.compareSourcePaths, state.compareIDs, state.compareCandidateID, state.compareFilter,
        state.compareSelectedTrials, selectedBlock(), state.compareDecision || "inconclusive",
        state.author || "", state.compareRationale || "", withQuestion ? state.compareOpenCheck || "" : null,
      ]);
      const current = proposal => state.runComparison === comp &&
        state.comparePinProposal === proposal && proposal.key === draftKey(proposal.withQuestion);
      if (state.comparePinProposal && !current(state.comparePinProposal)) {
        delete state.comparePinProposal;
        delete state.comparePinReview;
      }
      const pinRev = state.comparePinReview;
      const selected = (project.pages || []).flatMap(page => page.blocks || []).find(b => b.id === selectedBlock());
      const question = selected && NotebookMath.metadata(selected).question;
      const previewPin = async (withQuestion = false) => {
        const previous = state.comparePinProposal;
        delete state.comparePinReview;
        const retry = previous && current(previous) && previous.withQuestion === withQuestion;
        const operation_id = retry ? previous.operation_id : ui.uid();
        const { block_id, decision, rationale, ...source } = pinParams();
        if (withQuestion && (!question || decision === "keep")) throw Error("Question or verdict changed");
        const params = withQuestion ? {
          ...source, kind: "comparison", question_block_id: block_id, reason: rationale,
          open_check: (state.compareOpenCheck || "").trim(),
          verdict: decision, idempotency_key: operation_id, expected_project_revision: project.revision,
          artifact_path: "question-" + operation_id + ".json",
        } : { ...source, block_id, decision, rationale, operation_id };
        const proposal = { operation_id, withQuestion, key: draftKey(withQuestion), request: JSON.stringify(params) };
        state.comparePinProposal = proposal;
        try {
          const action = withQuestion ? "keep_question/preview_keep" : "experiment/compare_pin_preview";
          const review = await call(action, params);
          if (!current(proposal) || !ui.active()) return;
          const key = withQuestion ? review.plan?.idempotency_key : review.operation_id;
          if (key !== operation_id || !review.approval_digest) throw Error("Comparison review mismatch");
          if (withQuestion && (review.plan.question_block_id !== block_id || review.plan.verdict !== decision ||
              (review.plan.open_check ?? "") !== params.open_check ||
              review.plan.source_path !== params.artifact_path || review.plan.approval_digest !== review.approval_digest)) {
            throw Error("Question review mismatch");
          }
          state.comparePinReview = { ...review, proposal };
        } finally {
          // A failed replacement must also remove the old approval controls.
          if (current(proposal) && ui.active()) await refresh();
        }
      };
      const approvePin = async () => {
        if (state.comparePinReview !== pinRev || !current(pinRev.proposal)) throw Error("Comparison pin changed");
        const { request, operation_id, withQuestion } = pinRev.proposal;
        const action = withQuestion ? "keep_question/commit_keep" : "experiment/compare_pin";
        const result = await call(action, { ...JSON.parse(request), approval_digest: pinRev.approval_digest });
        if (withQuestion) {
          if (result.keep?.idempotency_key !== operation_id || result.keep.approval_digest !== pinRev.approval_digest ||
              (result.keep.open_check ?? "") !== (pinRev.plan.open_check ?? "") ||
              !result.keep.evidence_revision || result.keep.withdrawn) throw Error("Question receipt mismatch");
        } else if (result.operation_id !== operation_id) throw Error("Comparison pin mismatch");
        if (state.comparePinReview === pinRev && current(pinRev.proposal)) {
          if (withQuestion) state.keptQuestionComparison = result.keep;
          else state.pinnedComparison = result;
          delete state.comparePinReview;
          delete state.comparePinProposal;
        }
        await changed();
      };

      const canKeepWithQuestion = question && state.compareDecision !== "keep";
      const ready = pinRev ? status("Review ready", "good") : null;
      const questionReview = pinRev?.proposal.withQuestion ? h("div", { class: "stack" },
        status(pinRev.plan.question_text_at_keep),
        detail("Question and evidence", pinRev.plan),
        button("Approve and keep with question", approvePin, "primary")) : null;
      const editOpenCheck = value => {
        state.compareOpenCheck = value;
        if (!state.comparePinProposal?.withQuestion) return;
        delete state.comparePinProposal;
        delete state.comparePinReview;
        // Remove the stale approval without rerendering the active text field.
        questionReview?.remove();
        ready?.remove();
      };

      body = h("div", { class: "stack" },
        row(
          comp.mode === "saved_artifact" ? null : status("Baseline " + runName(comp.baseline_action_id)),
          pdiff.seed_mismatch ? status("Seed mismatch", "warn") : null,
        ),
        NotebookExperimentResults.view(comp, ui, runName),
        comp.runs.length > 2 ? field("Candidate", select(
          comp.runs.slice(1).map(r => [r.action_id, runName(r.action_id)]),
          comp.candidate_action_id || comp.runs.at(-1).action_id,
          v => { state.compareCandidateID = v; return runQuery(); },
        )) : null,
        refused ? row(status(runName(comp.candidate_action_id)), status(refused.detail, "warn")) : null,
        sum.total_trials && !refused ? h("div", { class: "metrics" },
          metric(h, "Losses", String(sum.losses)), metric(h, "Ties", String(sum.ties)),
          metric(h, "Gains", String(sum.wins)), metric(h, "Mean Δ", plus(sum.mean_delta, middle(sum.mean_delta))),
          metric(h, "Median Δ", plus(sum.median_delta, middle(sum.median_delta))),
        ) : null,
        intervalChart(candidate, ui),
        !refused && (sum.worst_regression || sum.null_or_failed) ? row(
          sum.worst_regression ? status(`Worst · ${sum.worst_regression.trial_id} (${score(sum.worst_regression.delta)})`, "bad") : null,
          sum.null_or_failed ? status(`${sum.null_or_failed} missing`, "warn") : null,
        ) : null,
        comp.trial_matrix?.length ? h("div", { class: "row tabs", role: "group", "aria-label": "Trials" },
          ...chips.map(([key, label]) => button(label, () => { filter.mode = key; return runQuery({ mode: key }); },
            "quiet" + (filter.mode === key ? " selected" : "")))) : null,
        comp.trial_matrix?.length ? h("details", { open: !!filter.minAbs }, h("summary", {}, "Min |Δ|"),
          h("div", { class: "row" }, minInput, button("Filter", () => runQuery({ minAbs: minInput.value }), "quiet"))) : null,
        comp.trial_matrix?.length ? h("div", { class: "stack" },
          row(selCount, keepTrial, lastPage ? previous : null, lastPage ? next : null),
          row(button("Select visible", () => {
            state.compareSelectedTrials = [...new Set([...state.compareSelectedTrials, ...visibleTrials.map(t => t.trial_id)])];
            delete state.comparePinReview;
            syncLinked();
          }, "quiet"),
            button("Clear selection", () => { state.compareSelectedTrials = []; delete state.comparePinReview; syncLinked(); }, "quiet")),
          chartBox, trialTableBox) : null,
        table(h, ["Run", "State", "Time", "Mean Y", "Δ"],
          comp.runs.map(r => [
            button(runName(r.action_id), () => openRun(r), "quiet"),
            NotebookExperimentOutputs.stateText(r) + (r.current ? "" : " · Inputs changed"),
            NotebookExperimentOutputs.elapsedText(r.elapsed_seconds),
            meanY(r.y_mean),
            r.action_id === comp.baseline_action_id ? "Baseline" : plus(r.delta_y_mean, meanY(r.delta_y_mean)),
          ])),
        detail("Digests and deltas", {
          comparison_digest: comp.comparison_digest, selection_digest: comp.selection_digest,
          digests: comp.ask_payload?.digests, results: comp.results, filters: comp.filters_applied,
        }),
        row(
          button("Ask agent", () => handoffAsk(false), "primary"),
          comp.trial_matrix?.length ? button("Ask about selection", () => handoffAsk(true)) : null,
        ),
        h("details", {}, h("summary", {}, "Pin comparison"),
          h("div", { class: "stack" },
            blockField(),
            field("Decision", select(Object.entries(NotebookExperimentOutputs.DECISION_LABELS), state.compareDecision || "inconclusive", v => {
              state.compareDecision = v; delete state.comparePinReview; refresh();
            })),
            NotebookParts.author(ui, () => { delete state.comparePinReview; }),
            field("Rationale", input(state.compareRationale || "", "", v => { state.compareRationale = v; delete state.comparePinReview; }, true)),
            canKeepWithQuestion ? field("Next check", input(state.compareOpenCheck || "", "", editOpenCheck, true)) : null,
            outdated.length ? status("Inputs changed · " + outdated.map(r => runName(r.action_id)).join(", "), "warn")
              : row(button("Pin comparison", () => previewPin()),
                canKeepWithQuestion ? button(NotebookExperimentOutputs.KEEP_WITH_QUESTION_LABEL, () => previewPin(true)) : null,
                ready),
            questionReview || (pinRev ? h("div", { class: "stack" },
              status(pinRev.artifact_path),
              detail("Details", { "File SHA-256": pinRev.artifact_sha256, "Reviewed comparison pin": pinRev.decision }),
              button("Approve and pin comparison", approvePin, "primary")) : null),
            state.keptQuestionComparison?.question_block_id === selectedBlock() ?
              detail("Kept with question · " + state.keptQuestionComparison.source_path, state.keptQuestionComparison) : null,
            state.pinnedComparison ? (state.pinnedComparison.evidence?.reference_bytes != null
              ? status("Reference only · " + state.pinnedComparison.artifact_path, "warn")
              : status("Pinned · " + state.pinnedComparison.artifact_path, "good")) : null,
          )),
      );
    }

    return h("div", { class: "stack" },
      rememberedRuns.length ? h("div", { class: "list" }, rememberedRuns.slice(0, 16).map(id =>
        h("label", { class: "item row" }, h("input", {
          type: "checkbox", checked: chosen.includes(id), "aria-label": "Compare " + id,
          onchange: ev => {
            state.compareSourcePaths = [];
            state.compareIDs = ev.target.checked
              ? [...new Set([...state.compareIDs, id])] : state.compareIDs.filter(x => x !== id);
            clearComparison(); persist(); refresh();
          },
        }), h("span", { title: id }, runName(id)), state.report?.action_id === id ? status("Open") : null))) : null,
      jsonFiles.length ? field("Saved comparison JSON", select(
        [["", saved.length ? "Add" : "None"], ...jsonFiles.filter(path => !saved.includes(path))], "", v => {
          if (!v) return;
          state.compareSourcePaths = [...saved, v]; clearComparison(); refresh();
        })) : null,
      saved.length ? row(...saved.map(path => button(runName(path) + " ×", () => {
        state.compareSourcePaths = saved.filter(item => item !== path); clearComparison(); refresh();
      }, "quiet"))) : null,
      row(
        button("Compare runs", () => runQuery(), "primary"),
        chosen.length || comp || saved.length ? button("Clear", () => {
          state.compareIDs = []; state.compareSourcePaths = []; clearComparison();
          state.compareFilter = { mode: "all", minAbs: "" }; persist(); refresh();
        }, "quiet") : null,
        status((saved.length || chosen.length) + " selected"),
      ),
      body,
    );
  }

  return { renderCompare, deltaChart, formatSummary, runName };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookExperimentCompare = NotebookExperimentCompare;
