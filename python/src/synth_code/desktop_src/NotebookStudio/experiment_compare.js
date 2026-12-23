const NotebookExperimentCompare = (() => {
  "use strict";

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
    if (sum.total_trials) {
      lines.push(`Trials: ${sum.losses} losses · ${sum.null_or_failed} missing · ${sum.ties} ties · ${sum.wins} gains` +
        (sum.mean_delta != null ? ` · mean Δ ${fmtNum(sum.mean_delta)}` : "") +
        (sum.median_delta != null ? ` · median Δ ${fmtNum(sum.median_delta)}` : "") +
        (sum.worst_regression ? ` · worst ${sum.worst_regression.trial_id} (${fmtNum(sum.worst_regression.delta)})` : ""));
    }
    for (const r of comp.runs || []) {
      const base = r.action_id === comp.baseline_action_id;
      const parts = [
        r.action_id, r.status + (r.stale ? " (stale)" : ""),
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
    const trials = selectedIDs.length
      ? (comp.filtered_trials || comp.trial_matrix || []).filter(t => selectedIDs.includes(t.trial_id))
      : (comp.filtered_trials || []).slice(0, 12);
    if (selectedIDs.length || (comp.filters_applied && (comp.filters_applied.only_regressions ||
        comp.filters_applied.only_improvements || comp.filters_applied.only_ties || comp.filters_applied.min_abs_delta != null))) {
      for (const t of trials.slice(0, 24)) {
        lines.push(`  * ${t.trial_id}: base=${fmtNum(t.baseline_score)} cand=${fmtNum(t.candidate_score)} Δ=${t.delta == null ? "—" : signed(t.delta)} (${t.direction})`);
      }
    }
    return lines.join("\n");
  }

  const fmtNum = v => typeof v === "number" && Number.isFinite(v)
    ? new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(v) : "—";
  const signed = v => (v > 0 ? "+" : "") + fmtNum(v);
  const plus = (value, text) => value > 0 ? "+" + text : text;
  const DIGEST = /^(sha256:)?[0-9a-f]{64}$/;
  // A run without a name of its own: the end of its id, since runs of one minute start alike.
  // The two sides of a saved comparison are named by their side.
  const runName = id => /(^|[^a-z])baseline$/.test(id) ? "Baseline" : /(^|[^a-z])candidate$/.test(id) ? "Candidate"
    : /^[0-9a-f]{8}-[0-9a-f]{4}-/.test(id) ? "Run " + id.slice(-6) : id.slice(0, 24);
  // A changed setting: its values, or only that it changed when the values are file digests.
  const changeText = ({ key, values }) => Object.values(values).some(value => DIGEST.test(value)) ? key.charAt(0).toUpperCase() + key.slice(1) + " changed"
    : key + ": " + Object.values(values).map(value => JSON.stringify(value)).join(" → ");

  function deltaChart(trials, selectedIDs, outlierIDs, toggleTrial) {
    const ns = "http://www.w3.org/2000/svg";
    const el = (name, attrs, text = null) => {
      const node = document.createElementNS(ns, name);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
      if (text !== null) node.textContent = text;
      return node;
    };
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
    const maxAbs = Math.max(1e-9, ...deltas.map(d => Math.abs(d)));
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
    const filter = state.compareFilter || (state.compareFilter = { mode: "all", minAbs: "" });
    const selectedTrials = Array.isArray(state.compareSelectedTrials) ? state.compareSelectedTrials : (state.compareSelectedTrials = []);
    const comp = state.runComparison;

    const buildQuery = (override = {}) => {
      const mode = override.mode ?? filter.mode;
      const minText = (override.minAbs ?? filter.minAbs ?? "").trim();
      const query = state.compareSourcePath
        ? { source_path: state.compareSourcePath }
        : { action_ids: state.compareIDs, ...(state.compareCandidateID ? { candidate_action_id: state.compareCandidateID } : {}) };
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
      if (!q.source_path && (!q.action_ids || q.action_ids.length < 2)) throw Error("Select at least 2 runs");
      state.runComparison = await call("experiment/compare_runs", q);
      delete state.comparePinReview;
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
      const live = [...(targetComp.runs || [])].reverse().find(r => r.status === "succeeded" && !r.stale && r.row_count > 0 && r.row_count <= 64);
      let context = null;
      if (targetComp.mode === "saved_artifact" && targetComp.source_path) {
        context = {
          revision: project.revision, kind: "trial", target_id: targetComp.source_path, excerpt: summary,
          filters: { source_digest: targetComp.source_digest, pair: selIDs.length === 1 ? selIDs[0] : null },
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
      const visibleTrials = NotebookExperimentAnswer.lossesFirst(comp.filtered_trials || comp.trial_matrix || []);
      const outlierIDs = new Set((sum.outliers || []).map(o => o.trial_id));
      const score = NotebookExperimentOutputs.scoreText(visibleTrials.flatMap(t => [t.baseline_score, t.candidate_score, t.delta]));
      const meanY = NotebookExperimentOutputs.scoreText(comp.runs.flatMap(r => [r.y_mean, r.delta_y_mean]));
      const chartBox = h("div", { class: "stack" });
      const trialTableBox = h("div", { class: "stack" });
      const selCount = h("output", { class: "status", "aria-live": "polite" });

      const syncLinked = () => {
        const sel = new Set(state.compareSelectedTrials);
        selCount.textContent = `${visibleTrials.length} trials · ${sel.size} selected`;
        chartBox.replaceChildren(deltaChart(visibleTrials, state.compareSelectedTrials, outlierIDs, toggleTrial));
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
      const pinRev = state.comparePinReview;
      const pinParams = () => ({
        ...buildQuery(state.compareSelectedTrials.length ? { selected_trial_ids: state.compareSelectedTrials } : {}),
        block_id: selectedBlock(), decision: state.compareDecision || "inconclusive",
        author: state.author || "", rationale: state.compareRationale || "",
      });

      body = h("div", { class: "stack" },
        row(
          comp.mode === "saved_artifact" ? null : status("Baseline " + runName(comp.baseline_action_id)),
          pdiff.seed_mismatch ? status("Seed mismatch", "warn") : null,
        ),
        pdiff.changed_params?.length ? row(
          ...pdiff.changed_params.map(p => h("span", { class: "pill" }, changeText(p))),
          Object.keys(pdiff.common_params || {}).length ? status(Object.keys(pdiff.common_params).length + " shared") : null,
        ) : null,
        comp.runs.length > 2 ? field("Candidate", select(
          comp.runs.slice(1).map(r => [r.action_id, runName(r.action_id)]),
          comp.candidate_action_id || comp.runs.at(-1).action_id,
          v => { state.compareCandidateID = v; return runQuery(); },
        )) : null,
        sum.total_trials ? h("div", { class: "metrics" },
          metric(h, "Losses", String(sum.losses)), metric(h, "Ties", String(sum.ties)),
          metric(h, "Gains", String(sum.wins)), metric(h, "Mean Δ", plus(sum.mean_delta, score(sum.mean_delta))),
          metric(h, "Median Δ", plus(sum.median_delta, score(sum.median_delta))),
        ) : null,
        sum.worst_regression || sum.null_or_failed ? row(
          sum.worst_regression ? status(`Worst · ${sum.worst_regression.trial_id} (${score(sum.worst_regression.delta)})`, "bad") : null,
          sum.null_or_failed ? status(`${sum.null_or_failed} missing`, "warn") : null,
        ) : null,
        comp.trial_matrix?.length ? h("div", { class: "row tabs", role: "group", "aria-label": "Trials" },
          ...chips.map(([key, label]) => button(label, () => { filter.mode = key; return runQuery({ mode: key }); },
            "quiet" + (filter.mode === key ? " selected" : "")))) : null,
        comp.trial_matrix?.length ? h("details", { open: !!filter.minAbs }, h("summary", {}, "Min |Δ|"),
          h("div", { class: "row" }, minInput, button("Filter", () => runQuery({ minAbs: minInput.value }), "quiet"))) : null,
        comp.trial_matrix?.length ? h("div", { class: "stack" },
          row(selCount,
            button("Select visible", () => { state.compareSelectedTrials = visibleTrials.map(t => t.trial_id); delete state.comparePinReview; syncLinked(); }, "quiet"),
            button("Clear selection", () => { state.compareSelectedTrials = []; delete state.comparePinReview; syncLinked(); }, "quiet")),
          chartBox, trialTableBox) : null,
        table(h, ["Run", "State", "Time", "Mean Y", "Δ"],
          comp.runs.map(r => [
            button(runName(r.action_id), () => restoreRun(r.action_id), "quiet"),
            NotebookExperimentOutputs.stateText(r) + (r.stale ? " · Stale" : ""),
            NotebookExperimentOutputs.elapsedText(r.elapsed_seconds),
            meanY(r.y_mean),
            r.action_id === comp.baseline_action_id ? "Baseline" : plus(r.delta_y_mean, meanY(r.delta_y_mean)),
          ])),
        detail("Digests and deltas", comp),
        row(
          button("Ask agent", () => handoffAsk(false), "primary"),
          comp.trial_matrix?.length ? button("Ask about selection", () => handoffAsk(true)) : null,
        ),
        h("details", {}, h("summary", {}, "Pin comparison"),
          h("div", { class: "stack" },
            blockField(),
            field("Decision", select([["inconclusive", "Inconclusive"], ["keep", "Keep"], ["reject", "Reject"]], state.compareDecision || "inconclusive", v => {
              state.compareDecision = v; delete state.comparePinReview; refresh();
            })),
            NotebookParts.author(ui, () => { delete state.comparePinReview; }),
            field("Rationale", input(state.compareRationale || "", "", v => { state.compareRationale = v; delete state.comparePinReview; }, true)),
            row(button("Pin comparison", async () => {
              state.comparePinReview = await call("experiment/compare_pin_preview", pinParams()); refresh();
            }), pinRev ? status("Review ready", "good") : null),
            pinRev ? h("div", { class: "stack" },
              status(pinRev.artifact_path),
              detail("Details", { "File SHA-256": pinRev.artifact_sha256, "Reviewed comparison pin": pinRev.decision }),
              button("Approve and pin comparison", async () => {
                if (state.comparePinReview !== pinRev) throw Error("Comparison pin changed");
                state.pinnedComparison = await call("experiment/compare_pin", { ...pinParams(), approval_digest: pinRev.approval_digest });
                delete state.comparePinReview; await changed();
              }, "primary")) : null,
            state.pinnedComparison ? status("Pinned · " + state.pinnedComparison.artifact_path, "good") : null,
          )),
      );
    }

    return h("div", { class: "stack" },
      rememberedRuns.length ? h("div", { class: "list" }, rememberedRuns.slice(0, 16).map(id =>
        h("label", { class: "item row" }, h("input", {
          type: "checkbox", checked: chosen.includes(id), "aria-label": "Compare " + id,
          onchange: ev => {
            state.compareSourcePath = "";
            state.compareIDs = ev.target.checked
              ? [...new Set([...state.compareIDs, id])] : state.compareIDs.filter(x => x !== id);
            delete state.runComparison; delete state.compareCandidateID; delete state.comparePinReview;
            state.compareSelectedTrials = []; persist(); refresh();
          },
        }), h("span", { title: id }, runName(id)), state.report?.action_id === id ? status("Open") : null))) : null,
      jsonFiles.length ? field("Saved comparison JSON", select([["", "None"], ...jsonFiles], state.compareSourcePath || "", v => {
        state.compareSourcePath = v; delete state.runComparison; delete state.comparePinReview; state.compareSelectedTrials = []; refresh();
      })) : null,
      row(
        button("Compare runs", () => runQuery(), "primary"),
        chosen.length || comp || state.compareSourcePath ? button("Clear", () => {
          state.compareIDs = []; state.compareSourcePath = ""; state.compareSelectedTrials = [];
          delete state.runComparison; delete state.compareCandidateID; delete state.comparePinReview;
          state.compareFilter = { mode: "all", minAbs: "" }; persist(); refresh();
        }, "quiet") : null,
        status(state.compareSourcePath ? state.compareSourcePath : (chosen.length + " selected")),
      ),
      body,
    );
  }

  return { renderCompare, deltaChart, formatSummary, runName };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookExperimentCompare = NotebookExperimentCompare;
