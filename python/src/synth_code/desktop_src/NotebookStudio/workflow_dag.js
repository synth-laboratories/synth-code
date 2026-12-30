"use strict";

// Visual Research Workflow State Machine / DAG view rendered inside the Plan panel.
const NotebookWorkflowDag = (() => {
  const TEMPLATES = [
    ["theory_proof", "Theory proof"],
    ["econ_theory", "Econ theory"],
    ["experimental_study", "Experimental study"],
    ["hybrid_research", "Hybrid research"],
  ];
  const STATES = [
    ["in_progress", "In progress"],
    ["passed", "Passed"],
    ["failed", "Failed"],
    ["blocked", "Blocked"],
    ["stale", "Stale"],
    ["skipped", "Skipped"],
  ];
  const LEARNERS = [
    ["", "Unspecified"],
    ["model_learner", "Model learner"],
    ["human_learner", "Human learner"],
  ];
  const STATE_BADGE = {
    passed: ["Passed", "good"],
    skipped: ["Skipped", ""],
    in_progress: ["In progress", ""],
    pending: ["Pending", ""],
    stale: ["Stale", "warn"],
    failed: ["Failed", "bad"],
    blocked: ["Blocked", "bad"],
  };
  const PROOF_KINDS = new Set([
    "statement_lock",
    "lean_formalize",
    "offline_verify",
    "correspondence_audit",
  ]);
  const PAPER_KINDS = new Set([
    "manuscript_writeup",
    "final_prior_art",
    "privacy_redaction",
  ]);
  const EXP_KINDS = new Set([
    "experiment_design",
    "destructive_control",
    "experiment_run",
    "numerical_audit",
  ]);
  const HEX64 = /\b[0-9a-f]{64}\b/g;

  const cleanText = value => String(value || "").replace(HEX64, match => match.slice(0, 8));

  function worker(state, stage) {
    if (stage?.kind === "human_release_signoff") return "Owner";
    return state.wfActor || state.author || "Owner";
  }

  function pickFlow(state, id, stage = null) {
    Object.assign(state, {workflowID:id, wfSelectionFor:id, wfSelectedStage:stage, wfCreating:false});
  }

  function pickStage(state, flow, stage, refresh) {
    pickFlow(state, flow, stage);
    state.wfFocus = stage;
    return refresh();
  }

  function badge(stage) {
    return stage.actionable && stage.state === "pending" ? ["Ready", ""] : stateBadge(stage.state);
  }

  function stateBadge(state) {
    return STATE_BADGE[state] || [String(state || "pending"), ""];
  }

  function visualTone(state) {
    if (state === "in_progress") return "running";
    return stateBadge(state)[1];
  }

  function isolationDetails(stage) {
    const binding = stage.binding || null;
    const sandbox = stage.sandbox || binding?.sandbox || binding?.container || stage.container || null;
    const runtime = binding?.runtime || stage.runtime || (typeof sandbox === "object" ? sandbox?.runtime : null) || null;
    const image = binding?.image || stage.image || (typeof sandbox === "object" ? sandbox?.image : null) || null;
    const isolation = stage.isolation || binding?.isolation || (typeof sandbox === "object" ? sandbox?.isolation : null) || null;
    const isProofBinding = binding?.kind === "theory" || (PROOF_KINDS.has(stage.kind) && Boolean(binding?.file || binding?.target));
    const isContainerized = Boolean(sandbox || runtime || image || isolation || binding?.kind === "sandbox" || binding?.kind === "container");
    if (!isProofBinding && !isContainerized) return null;

    const kindLabel = isContainerized
      ? (image || binding?.container || stage.container ? "Container" : "Sandbox")
      : (stage.kind === "offline_verify" ? "Offline proof" : "Lean proof");
    const target = cleanText(
      binding?.file
        ? binding.file + (binding.name ? "#" + binding.name : "")
        : (binding?.target || image || (typeof sandbox === "string" ? sandbox : ""))
    );
    const meta = [
      runtime ? cleanText(runtime) : null,
      image && target !== cleanText(image) ? cleanText(image) : null,
      isolation ? cleanText(isolation) : null,
    ].filter(Boolean);
    return { kindLabel, target, meta, isContainerized };
  }

  function renderIsolationRow(stage, ui) {
    const { h } = ui;
    const info = isolationDetails(stage);
    if (!info) return null;
    const tone = visualTone(stage.state);
    const [badgeText] = stateBadge(stage.state);
    return h("div", { class: "wf-isolation-row", "data-isolation": info.isContainerized ? "sandbox" : "proof" },
      h("span", { class: "wf-isolation-badge" + (tone ? " " + tone : "") },
        h("span", { class: "wf-dot", "aria-hidden": "true" }),
        info.kindLabel),
      info.target ? h("span", { class: "wf-isolation-target" }, info.target) : null,
      ...info.meta.map(item => h("span", { class: "wf-isolation-meta" }, item)),
      h("span", { class: "wf-isolation-meta" }, badgeText));
  }

  function renderPipelineStrip(remaining, allStages, ui) {
    const { h } = ui;
    const completed = Number(remaining.completed_count || 0);
    const total = Number(remaining.total_count || allStages.length);
    const passed = remaining.passed_count ?? allStages.filter(s => s.state === "passed").length;
    const skipped = remaining.skipped_count ?? allStages.filter(s => s.state === "skipped").length;
    const summary = passed + " passed" + (skipped ? " · " + skipped + " skipped" : "")
      + " · " + remaining.remaining_count + " left";
    const pct = total ? Math.round(100 * completed / total) : 0;
    const tone = remaining.failed_count || remaining.blocked_count ? " bad" : remaining.stale_count ? " warn" : "";
    // The shared DOM builder rejects inline styles. A native progress control
    // keeps the visible fill and the accessible value on the same scale.
    return h("div", { class:"wf-pipeline", "aria-label":"Stage progress" },
      h("div", { class:"wf-pipeline-head" },
        h("span", { class:"wf-pipeline-count" }, summary),
        h("span", { class:"wf-pipeline-pct" }, pct + "%")),
      h("progress", { class:"wf-progress-track" + tone, max:Math.max(1,total), value:completed,
        "aria-label":"Workflow progress", "aria-valuetext":summary }));
  }

  function stageChip(stage, wfID, selectedID, ui, refresh) {
    const { h, button, state } = ui;
    const [word] = badge(stage);
    const tone = stage.state === "pending" && stage.actionable ? "running" : visualTone(stage.state);
    const selected = stage.stage_id === selectedID;
    const cls = "wf-stage-chip" + (tone ? " " + tone : "") + (selected ? " selected" : "");
    const chip = button("", () => pickStage(state, wfID, stage.stage_id, refresh), cls);
    const symbol = {passed:"✓", skipped:"–", failed:"!", blocked:"!", stale:"↻", in_progress:"◉"}[stage.state]
      || (stage.actionable ? "→" : "○");
    chip.append(h("span", {"aria-hidden":"true"}, symbol), h("span", {class:"wf-chip-label"}, stage.label));
    chip.setAttribute("aria-pressed", String(selected));
    chip.setAttribute("aria-label", stage.label + " · " + word);
    chip.setAttribute("title", stage.label + " · " + word);
    return chip;
  }

  function nextAdvanceState(stage) {
    if (stage.state === "in_progress") return "passed";
    if (stage.state === "pending" || stage.state === "stale") return "in_progress";
    return "in_progress";
  }

  function jumpButtons(stage, ui) {
    const { button, show } = ui;
    const binding = stage.binding || null;
    const buttons = [];
    if (PROOF_KINDS.has(stage.kind) || binding?.kind === "theory") {
      buttons.push(button("Open Proof", () => show("theory",
        binding?.file ? { file: binding.file, name: binding.name || null } : {}), "quiet"));
    }
    if (PAPER_KINDS.has(stage.kind) || (binding?.file && String(binding.file).endsWith(".tex"))) {
      buttons.push(button("Open Paper", () => show("paper",
        binding?.file ? { path: binding.file } : {}), "quiet"));
    }
    if (EXP_KINDS.has(stage.kind) || binding?.kind === "experiment") {
      buttons.push(button("Open Experiment", () => show("experiment",
        binding?.file ? { comparisonPath: binding.file } : {}), "quiet"));
    }
    return buttons;
  }

  function createForm(ui, onChanged) {
    const { state, call, h, button, field, input, select, row, notice } = ui;
    const titleInput = input(state.wfNewTitle || "", "Workflow title", v => { state.wfNewTitle = v; });
    const templateSelect = select(TEMPLATES, state.wfNewTemplate || "theory_proof", v => {
      state.wfNewTemplate = v;
    });
    const submit = button("Create", async () => {
      const title = (state.wfNewTitle || titleInput.value || "").trim();
      if (!title) { notice("Missing title", "warn"); return; }
      const created = await call("workflow/create", {
        title,
        template: state.wfNewTemplate || "theory_proof",
      });
      pickFlow(state, created.workflow.workflow_id);
      state.wfNewTitle = "";
      state.wfCreating = false;
      notice("Workflow created", "good");
      await onChanged();
    }, "primary");
    return h("div", { class: "stack", "aria-label": "New workflow" },
      row(field("Title", titleInput), field("Template", templateSelect)),
      row(submit));
  }

  function attemptList(attempts, ui) {
    const { h, row, status } = ui;
    if (!attempts.length) return null;
    const records = [...attempts].reverse().map(attempt => {
      const [label, tone] = stateBadge(attempt.state);
      const evidence = attempt.evidence_ref;
      const sha = attempt.artifact_sha256;
      const timestamp = Date.parse(attempt.recorded_at);
      const time = Number.isFinite(timestamp) ? new Date(timestamp).toISOString().slice(0,16).replace("T", " ") : "";
      const parents = Object.entries(attempt.parent_digests || {}).filter(([,digest]) => !!digest);
      return h("div", { class:"wf-record" },
        row(status(label,tone), h("strong", {}, attempt.actor),
          time ? h("time", { datetime:attempt.recorded_at, title:attempt.recorded_at, class:"small muted" }, time + " UTC") : null),
        attempt.verdict_note ? h("div", { class:"wf-note" }, attempt.verdict_note) : null,
        attempt.objection && attempt.objection !== attempt.verdict_note ? status(attempt.objection, "warn") : null,
        evidence ? h("div", { class:"small" }, evidence) : null,
        sha ? h("code", { title:sha }, sha) : null,
        parents.length ? h("details", {}, h("summary", {}, "Inputs · " + parents.length),
          ...parents.map(([label,digest]) => h("div", { class:"wf-record" },
            h("span", { class:"small" }, label.replaceAll("_"," ")), h("code", {}, digest)))) : null);
    });
    return h("details", { class:"wf-history" },
      h("summary", {}, "History · " + attempts.length), ...records);
  }

  function selectedStage(ui, flow, remaining, all, selected, refresh) {
    const { h, row, input, select, status, field, state, button, notice } = ui;
    const id = flow.workflow_id;
    const sid = selected.stage_id;
    const detail = flow.stages[sid];
    const labelByID = new Map(all.map(stage => [stage.stage_id, stage]));
    const links = selected.depends_on || [];
    const waiting = links.filter(dep => !["passed","skipped"].includes(labelByID.get(dep)?.state));
    const needs = waiting.length ? waiting : links;
    const record = remaining.remaining_stages?.find(s => s.stage_id === sid);
    const [word, tone] = badge(selected);
    const stageInfo = row(status(word, tone),
      selected.independent === false ? status("Non-independent", "warn") : null,
      selected.learner_kind ? status(selected.learner_kind === "human_learner" ? "Human learner" : "Model learner") : null);
    const deps = needs.length ? h("div", { class:"wf-stage-chips" },
      h("span", { class:"small muted" }, waiting.length ? "Waiting on" : "Follows"),
      ...needs.map(dep => {
        const stage = labelByID.get(dep);
        return stage ? stageChip(stage, id, sid, ui, refresh) : status("Unknown prerequisite", "bad");
      })) : null;
    const reason = selected.last_objection || selected.stale_reason;
    const alerts = reason ? status(reason, "warn") : null;
    const missing = !waiting.length && record?.missing_evidence?.length ?
      h("div", { class:"small muted" }, record.missing_evidence.join(" · ")) : null;
    const history = attemptList(detail.attempts || [], ui);
    const release = selected.kind === "human_release_signoff";
    // A draft is local to one project, workflow and stage. Its version survives
    // refreshes, so new evidence cannot be combined silently with an old verdict.
    const key = JSON.stringify([flow.project_id, id, sid]);
    const drafts = state.wfDrafts ||= {};
    const draft = drafts[key] || { updated:flow.updated_at, target:nextAdvanceState(selected), note:"", learner:"" };
    function edit(change) {
      drafts[key] = Object.assign(draft, change);
      if (quick) quick.hidden = true;
    }
    let quick = null;
    const stale = draft.updated !== flow.updated_at;
    async function submit(target) {
      if (!ui.active() || state.workflowID !== id || state.wfSelectedStage !== sid || stale) {
        notice("Stage changed", "warn");
        return;
      }
      const payload = { workflow_id:id, stage_id:sid, state:target, actor:worker(state, selected),
        verdict_note:draft.note, expected_updated_at:flow.updated_at };
      if (draft.learner) payload.learner_kind = draft.learner;
      if (release && target === "passed") {
        const sha = flow.stages.package_archive?.artifact_sha256;
        if (sha) payload.expected_package_sha256 = sha;
      }
      const before = JSON.stringify(draft);
      try {
        await ui.call("workflow/advance", payload);
      } catch (error) {
        if (ui.active() && (error?.code === "workflow_changed" || /Workflow changed/.test(error?.message))) {
          await refresh();
        }
        throw error;
      }
      if (JSON.stringify(draft) === before) delete drafts[key];
      if (!ui.active()) return;
      notice(selected.label + " · " + stateBadge(target)[0], "good");
      await refresh();
    }
    const submitLabel = release && draft.target === "passed" ? "Sign off" : "Record transition";
    const submitButton = button(submitLabel, () => submit(draft.target), "primary");
    const states = release ? STATES.filter(([value]) => value !== "skipped") : STATES;
    const transition = h("details", { open:!!drafts[key], class:"wf-review" },
      h("summary", {}, "Stage transition"),
      h("div", { class:"stack" },
        row(field("State", select(states, draft.target, target => {
          edit({target});
          submitButton.textContent = release && target === "passed" ? "Sign off" : "Record transition";
        })),
        field("Actor", release ? status("Owner") :
          input(worker(state, selected), "Actor", v => { state.wfActor = v; }))),
        selected.kind === "teaching_transfer" || draft.learner
          ? field("Learner", select(LEARNERS, draft.learner, learner => edit({learner}))) : null,
        field("Note", input(draft.note, "Note or objection", note => edit({note}), true)),
        stale ? row(status("Changed since draft", "warn"),
          button("Keep draft for this version", () => {
            edit({updated:flow.updated_at});
            return refresh();
          }, "quiet")) : row(submitButton)));
    const actions = jumpButtons(selected, ui);
    if (!release && !drafts[key] && !waiting.length &&
        (selected.actionable || ["blocked","failed"].includes(selected.state))) {
      const target = nextAdvanceState(selected);
      quick = button(target === "passed" ? "Record pass" : "Start", () => submit(target), "primary");
      actions.unshift(quick);
    }
    const picker = select(all.map(s => [s.stage_id, s.label]), sid, v => pickStage(state, id, v, refresh));
    const stageCard = h("section", { class:"stack wf-selection", "data-stage":sid, "aria-label":selected.label },
      field("Stage", picker), stageInfo, deps, alerts, missing, renderIsolationRow(selected, ui),
      actions.length ? row(...actions) : null, history, transition);
    if (state.wfFocus === sid) ui.onMount(() => {
      delete state.wfFocus;
      stageCard.scrollIntoView({ block:"nearest" });
      picker.focus({preventScroll:true});
    });
    return stageCard;
  }

  function content(ui, data, refresh) {
    const { state, call, h, button, row, status, notice, select } = ui;
    const { workflows, workflow:flow, remaining } = data;
    if (data.unavailable) {
      return { note:"Unavailable", nodes:[row(status("Workflow unavailable", "warn"),
        button("Reload", () => refresh(), "quiet"),
        workflows.length ? button("All workflows", () => { pickFlow(state, null); return refresh(); }, "quiet") : null)] };
    }
    if (!workflows.length) return { note:"None", nodes:[createForm(ui, refresh)] };
    const id = remaining.workflow_id;
    const all = remaining.layers.flatMap(layer => layer.stages);
    const requested = state.wfSelectionFor === id ? state.wfSelectedStage : null;
    const target = requested || remaining.next_unmet_gate?.stage_id || all[0]?.stage_id;
    const stage = all.find(s => s.stage_id === target);
    if (!stage || !flow.stages?.[target] || flow.workflow_id !== id || !flow.updated_at) {
      return { note:"Unavailable", nodes:[row(status("Stage unavailable", "warn"),
        button("Next stage", () => { pickFlow(state,id); return refresh(); }, "quiet"))] };
    }
    state.wfSelectedStage = stage.stage_id;
    state.wfSelectionFor = id;
    const note = remaining.completed_count + "/" + remaining.total_count + " stages"
      + (remaining.stale_count ? " · " + remaining.stale_count + " stale" : "")
      + (remaining.failed_count ? " · " + remaining.failed_count + " failed" : "")
      + (remaining.blocked_count ? " · " + remaining.blocked_count + " blocked" : "");
    const header = row(
      workflows.length > 1 ? select(workflows.map(w => [w.workflow_id, w.title]), id,
        v => { pickFlow(state, v); return refresh(); }) : h("strong", {}, remaining.title),
      status(String(remaining.template || "").replaceAll("_", " ")),
      button("Sync", async () => {
        const synced = await call("workflow/sync", {workflow_id:id});
        if (!ui.active()) return;
        const count = (synced.changes || []).length;
        notice(count ? count + " updated" : "In sync", count ? "warn" : "good");
        await refresh();
      }, "quiet"),
      button(state.wfCreating ? "Close" : "New", () => {
        state.wfCreating = !state.wfCreating;
        return refresh();
      }, "quiet"));
    const chip = item => stageChip(item, id, target, ui, refresh);
    const frontier = all.filter(item => item.actionable || ["failed","blocked"].includes(item.state));
    const next = h("div", { class:"wf-stage-chips", "aria-label":"Remaining work" },
      h("strong", {class:"small"}, "Remaining work"), ...frontier.map(chip),
      !frontier.length ? status(remaining.complete ? "Complete" : "Blocked", remaining.complete ? "" : "warn") : null);
    const map = h("details", { class:"wf-map", open:!!state.wfMapOpen,
      ontoggle:event => { if (ui.active()) state.wfMapOpen = event.currentTarget.open; } },
      h("summary", {}, "All stages · " + all.length),
      ...remaining.layers.map(layer =>
        h("div", { class:"wf-layer", "data-layer":String(layer.layer) },
          h("span", { class:"small muted" }, "Layer " + (layer.layer + 1)),
          h("div", { class:"wf-stage-chips" }, ...layer.stages.map(chip)))));
    return { note, nodes:[header, ...(state.wfCreating ? [createForm(ui, refresh)] : []),
      renderPipelineStrip(remaining, all, ui), next,
      selectedStage(ui, flow, remaining, all, stage, refresh), map] };
  }

  return { content, stateBadge };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookWorkflowDag = NotebookWorkflowDag;
