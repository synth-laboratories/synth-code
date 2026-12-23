"use strict";

// A textarea presents LF even for a CRLF file. Both editors, their drafts
// and the model's Unicode offsets must agree with the original source.
function sourceEncoding(original) {
  const crlf=original.includes("\r\n") && !/(^|[^\r])\n/.test(original);
  return value=>crlf ? value.replaceAll("\n","\r\n") : value;
}

// The unsaved text of a file, dropped on both editors: the last one is kept with the drafts and comes back in one press.
function discardedDraft({loadDraft,saveDraft,refresh,button},path) {
  const draft="source-"+path, kept="discarded-"+path;
  const drop=async()=>{
    const text=await loadDraft(draft);
    if (text) await saveDraft(kept,text);
    await saveDraft(draft,"");
    await refresh();
  };
  const offer=async current=>{
    const text=await loadDraft(kept);
    return text && JSON.parse(text).text!==current ? button("Recovered draft",async()=>{
      await saveDraft(draft,text);
      await saveDraft(kept,"");
      await refresh();
    },"quiet") : null;
  };
  return {drop,offer};
}

const NotebookLocalRuntimeUI = (() => {
  const RUNTIME_OPTIONS = [
    ["bundled", "Bundled"],
    ["ollama", "Ollama"],
    ["mlx", "MLX"],
    ["llamacpp", "llama.cpp"],
    ["loopback_custom", "Loopback URL"],
  ];
  const DEFAULT_PRESETS = {
    ollama: "http://127.0.0.1:11434/v1",
    mlx: "http://127.0.0.1:8080/v1",
    llamacpp: "http://127.0.0.1:8080/v1",
  };
  const REFUSAL_LABELS = {
    local_runtime_non_loopback_refused: "Non-loopback refused",
    local_runtime_invalid_config: "Invalid runtime config",
    local_runtime_unavailable: "Runtime unavailable",
    local_runtime_timeout: "Runtime timed out",
    local_runtime_protocol_error: "Protocol error",
    local_runtime_cancelled: "Cancelled",
    local_runtime_limit_exceeded: "Limit exceeded",
  };

  function refusalLabel(code) {
    return REFUSAL_LABELS[code] || (code ? String(code).replaceAll("_", " ") : "Refused");
  }

  function initialDraft(tools) {
    const rt = tools?.toolchains?.local_runtime || {};
    const presets = { ...DEFAULT_PRESETS, ...(rt.presets || {}) };
    const kind = RUNTIME_OPTIONS.some(([k]) => k === rt.kind) ? rt.kind : "bundled";
    const url = kind === "bundled" ? "" : (rt.base_url || presets[kind] || "");
    const modelName = rt.model_name || "";
    return { kind, url, modelName, presets, pinnedByEnv: Boolean(rt.pinned_by_env) };
  }

  function selectKind(draft, nextKind) {
    if (!RUNTIME_OPTIONS.some(([k]) => k === nextKind)) return draft;
    const presets = draft.presets || DEFAULT_PRESETS;
    const presetValues = new Set(Object.values(presets));
    let url = draft.url || "";
    if (nextKind === "bundled") {
      url = "";
    } else if (presets[nextKind]) {
      if (!url || presetValues.has(url)) url = presets[nextKind];
    } else if (nextKind === "loopback_custom" && presetValues.has(url)) {
      url = "";
    }
    return { ...draft, kind: nextKind, url };
  }

  function buildConfigureParams(draft) {
    const kind = draft?.kind || "bundled";
    if (kind === "bundled") {
      return { tool: "local_runtime", mode: "clear" };
    }
    const params = { tool: "local_runtime", mode: "set", runtime: kind };
    const url = String(draft.url || "").trim();
    const modelName = String(draft.modelName || "").trim();
    if (url) params.url = url;
    if (modelName) params.model_name = modelName;
    return params;
  }

  // What the fields say is not what is saved.
  function unapplied(tools, draft) {
    return JSON.stringify(buildConfigureParams(draft)) !== JSON.stringify(buildConfigureParams(initialDraft(tools)));
  }

  function capabilityPills(tools, draft) {
    const model = tools?.model || {};
    const rt = tools?.toolchains?.local_runtime || {};
    const activeKind = draft?.kind || rt.kind || model.runtime || "bundled";
    const streaming = activeKind === (rt.kind || "bundled")
      ? Boolean(model.supports_streaming ?? rt.supports_streaming ?? true)
      : true;
    const liveSteer = activeKind === (rt.kind || "bundled")
      ? Boolean(model.supports_live_steering ?? rt.supports_live_steering)
      : activeKind !== "bundled";
    const loopbackOnly = model.loopback_only !== false && rt.loopback_only !== false;
    return [
      { key: "streaming", label: "Streaming", active: streaming },
      { key: "live_steer", label: "Live steer", active: liveSteer },
      { key: "loopback_only", label: "Loopback only", active: loopbackOnly },
    ];
  }

  function probeSummary(tools) {
    const model = tools?.model || {};
    const rt = tools?.toolchains?.local_runtime || {};
    const models = Array.isArray(model.models) ? model.models : [];
    if (model.fallback_used) {
      return {
        label: "Fallback · Bundled",
        tone: "warn",
        code: model.fallback_reason || "local_runtime_unavailable",
        detail: refusalLabel(model.fallback_reason || "local_runtime_unavailable"),
        models: [],
      };
    }
    if (model.probed) {
      if (model.available) {
        return {
          label: "Connected",
          tone: "good",
          code: null,
          detail: model.selected_model || model.name || model.active_runtime || rt.kind || "bundled",
          models,
        };
      }
      const code = model.error || "local_runtime_unavailable";
      return { label: refusalLabel(code), tone: "bad", code, detail: "", models: [] };
    }
    if (rt.kind && rt.kind !== "bundled") {
      return {
        label: "Configured",
        tone: "good",
        code: null,
        detail: rt.model_name || rt.base_url || rt.kind,
        models,
      };
    }
    const available = Boolean(model.available);
    return {
      label: available ? "Available" : "Not configured",
      tone: available ? "good" : "warn",
      code: null,
      detail: model.name || "",
      models: [],
    };
  }

  function formatRefusalError(error) {
    const code = error?.code || "local_runtime_invalid_config";
    return { code, label: refusalLabel(code), tone: "bad" };
  }

  return {
    RUNTIME_OPTIONS,
    DEFAULT_PRESETS,
    refusalLabel,
    initialDraft,
    selectKind,
    buildConfigureParams,
    unapplied,
    capabilityPills,
    probeSummary,
    formatRefusalError,
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookLocalRuntimeUI = NotebookLocalRuntimeUI;
}

const NotebookPlanChangesUI = (() => {
  const PLAN_BADGES = {
    done: { symbol: "✓", label: "Done", tone: "good" },
    in_progress: { symbol: "◉", label: "In progress", tone: "warn" },
    pending: { symbol: "○", label: "Pending", tone: "" },
    failed: { symbol: "✕", label: "Failed", tone: "bad" },
  };
  const CHANGE_BADGES = {
    added: { symbol: "+", tone: "good" },
    untracked: { symbol: "+", tone: "good" },
    copied: { symbol: "+", tone: "good" },
    modified: { symbol: "±", tone: "warn" },
    renamed: { symbol: "±", tone: "warn" },
    conflict: { symbol: "±", tone: "warn" },
    deleted: { symbol: "-", tone: "bad" },
  };
  const NEXT_STATUS = {
    pending: "in_progress",
    in_progress: "done",
    done: "pending",
    failed: "pending",
  };

  function planBadge(statusKey) {
    return PLAN_BADGES[statusKey] || PLAN_BADGES.pending;
  }

  function changeBadge(entry) {
    const sym = entry?.symbol;
    if (sym === "+") return { symbol: "+", tone: "good" };
    if (sym === "-") return { symbol: "-", tone: "bad" };
    if (sym === "±") return { symbol: "±", tone: "warn" };
    return CHANGE_BADGES[entry?.status] || { symbol: "±", tone: "warn" };
  }

  function nextStatus(current) {
    return NEXT_STATUS[current] || "pending";
  }

  function diffLineClass(line) {
    if (line.startsWith("@@")) return "hunk";
    if (line.startsWith("+") && !line.startsWith("+++ ")) return "plus";
    if (line.startsWith("-") && !line.startsWith("--- ")) return "minus";
    return "";
  }

  function renderDiffPreview(ui, diffData, onClose) {
    const { h, row, status, button } = ui;
    const lines = Array.isArray(diffData?.lines) ? diffData.lines : [];
    const pre = h("pre", {
      class: "code git-diff",
      tabindex: "0",
      "aria-label": "Diff " + (diffData?.path || ""),
      "data-diff-path": diffData?.path || "",
    });
    for (const line of lines) {
      pre.append(h("span", { class: diffLineClass(line) }, line + "\n"));
    }
    return h(
      "div",
      { class: "stack diff-preview", "data-diff-preview": diffData?.path || "" },
      row(
        status("+" + (diffData?.additions || 0), "good"),
        status("-" + (diffData?.deletions || 0), "bad"),
        diffData?.binary ? status("Binary") : null,
        diffData?.truncated ? status("Truncated", "warn") : null,
        button("Close", onClose, "quiet")
      ),
      lines.length ? pre : status("No diff")
    );
  }

  function renderPlanCard(ui, planData, handlers = {}) {
    const { h, card, row, status, button, input } = ui;
    const steps = Array.isArray(planData?.steps) ? planData.steps : [];
    const doneCount = steps.filter(s => s.status === "done").length;
    const items = [];
    for (const step of steps) {
      const badge = planBadge(step.status);
      const toggle = button(
        badge.symbol,
        () => handlers.onToggle?.(step),
        "quiet plan-badge" + (badge.tone ? " " + badge.tone : "")
      );
      toggle.setAttribute("aria-label", badge.label + " " + step.title);
      toggle.setAttribute("data-plan-status", step.status);
      items.push(
        h(
          "div",
          { class: "row plan-step", "data-plan-step": step.id || "" },
          toggle,
          h("span", { class: "grow" }, step.title)
        )
      );
    }
    const stepInput = input(handlers.draftTitle || "", "Step", value => {
      handlers.onDraftChange?.(value);
    });
    stepInput.setAttribute("aria-label", "New plan step");
    return card(
      "Plan",
      row(
        status(steps.length ? doneCount + "/" + steps.length : "No steps", doneCount === steps.length && steps.length ? "good" : ""),
        planData?.stale ? status("Stale", "warn") : null
      ),
      ...items,
      row(stepInput, button("Add", () => handlers.onAdd?.(), "quiet"))
    );
  }

  function renderChangesCard(ui, gitStatus, selectedDiff, handlers = {}) {
    const { h, card, row, status, button } = ui;
    if (!gitStatus?.is_git_repo) {
      return card("Changes", row(status("No git repo"), button("Refresh", () => handlers.onRefresh?.(), "quiet")));
    }
    const changedFiles = Array.isArray(gitStatus.files) ? gitStatus.files : [];
    const children = [
      row(
        gitStatus.branch ? status(gitStatus.branch) : null,
        status(changedFiles.length ? changedFiles.length + " changed" : "Clean", changedFiles.length ? "warn" : "good"),
        gitStatus.truncated ? status("Truncated", "warn") : null,
        button("Refresh", () => handlers.onRefresh?.(), "quiet")
      ),
    ];
    for (const entry of changedFiles) {
      const badge = changeBadge(entry);
      const isSelected = Boolean(selectedDiff && selectedDiff.path === entry.path);
      const pathBtn = button(
        entry.path,
        () => handlers.onSelectPath?.(entry.path),
        isSelected ? "quiet selected" : "quiet"
      );
      pathBtn.setAttribute("data-change-path", entry.path);
      const badgeEl = h(
        "span",
        { class: "status " + badge.tone, "data-change-symbol": badge.symbol },
        badge.symbol
      );
      const canOpen = Boolean(handlers.canOpen?.(entry.path) && entry.status !== "deleted");
      children.push(
        row(badgeEl, pathBtn, canOpen ? button("Open", () => handlers.onOpenPath?.(entry.path), "quiet") : null)
      );
      if (isSelected) {
        children.push(renderDiffPreview(ui, selectedDiff, () => handlers.onCloseDiff?.()));
      }
    }
    return card("Changes", ...children);
  }

  return {
    PLAN_BADGES,
    CHANGE_BADGES,
    planBadge,
    changeBadge,
    nextStatus,
    diffLineClass,
    renderDiffPreview,
    renderPlanCard,
    renderChangesCard,
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookPlanChangesUI = NotebookPlanChangesUI;
}

if (typeof Studio !== "undefined") {
Studio.register("source", async function render(ui) {
  const {root,project,state,button,row,card,input,field,select,call,detail,status,
    changed,refresh,h,ask,show,notice} = ui;
  const supported=path=>/\.(tex|bib|lean|py|json|toml|md|txt|csv|swift|m|h|c|cpp|hpp|rs|go|java|kt|ts|tsx|js|jsx|mjs|css|html|rb|lua|jl|ya?ml|sh|sql|r|zig|sty|cls)$/i.test(path);
  const files=project.files.filter(supported);
  let path=state.path;
  if (path===undefined) {
    const last=await ui.loadDraft("last-source");
    const pendingNew=!last && await ui.loadDraft("source-");
    path=files.includes(last) || pendingNew ? last || "" : files[0] || "";
  }
  state.path=path;
  let key="source-"+path;
  const open=async next=>{
    await ui.saveDraft("last-source",next);
    state.rememberedFile=next;
    state.path=next;
    state.line=undefined;
    state.fresh=null;
    state.conflict=null;
    return refresh();
  };
  const names=path && !files.includes(path) ? [path,...files] : files;
  const picker=select([["","New file"],...names.map(f=>[f,f])],path,open);
  picker.setAttribute("aria-label","File");
  const header=card(project.code_folder?"Code folder":"Project files",row(
    picker,
    button("New file",()=>open("")),button("Terminal",()=>ui.projectCommand("terminal"),"quiet")));
  root.append(header);
  if (project.inventory_limited) header.append(status("Inventory limit reached","warn"));
  if (path && !supported(path)) {
    header.append(status("Read-only format"),button("Browse handoff",()=>show("handoff")));return;
  }
  const none={path,text:"",digest:null};
  // A file deleted or renamed elsewhere leaves its unsaved text here; saving it makes the file again.
  let gone=false;
  const file=!path ? none : await call("files/read",{path}).catch(error=>{
    if (files.includes(path)) throw error;
    gone=true;
    return none;
  });
  if (path && state.rememberedFile!==path && ui.active()) {
    await ui.saveDraft("last-source",path);
    state.rememberedFile=path;
  }
  const saved=await ui.loadDraft(key), discarded=discardedDraft(ui,path);
  const recovered=saved ? null : await discarded.offer(gone ? null : file.text);
  if (gone) {
    header.append(status("File unavailable · "+path,"warn"));
    if (!saved) { if (recovered) header.append(recovered); return; }
  }
  const draft=saved ? JSON.parse(saved) : {text:file.text,base:file.digest,path};
  if (gone) draft.base=null;
  if ((path && draft.path!==path) || typeof draft.text!=="string") throw Error("Invalid source draft");
  if (path && draft.text===file.text) draft.base=file.digest;
  const sourceText=sourceEncoding(draft.text || file.text);
  const label=status("");
  const name=input(draft.path,"draft.tex",v=>{draft.path=v;return persist();});
  if (!path) header.append(field("New filename",name));
  const dirty=()=>draft.text!==file.text || draft.path!==file.path;
  const drop=button("Discard draft",discarded.drop,"quiet");
  const mark=()=>{
    label.textContent=dirty() ? "Unsaved source" : file.path ? "Saved" : "New file";
    drop.hidden=!dirty();
    if (recovered) recovered.hidden=dirty();
  };
  const persist=()=>{
    mark();
    return ui.saveDraft(key,dirty()?JSON.stringify(draft):"");
  };
  mark();
  header.append(label);
  const text=input(draft.text,"Source",value=>{draft.text=sourceText(value);return persist();},true);
  text.className="code";
  text.autocapitalize="off"; text.autocorrect="off"; text.wrap="off";
  text.setAttribute("aria-label",path||"New source");
  text.addEventListener("keydown",event=>{
    if (event.key!=="Tab" || event.shiftKey || event.metaKey) return;
    event.preventDefault();
    text.setRangeText("  ",text.selectionStart,text.selectionEnd,"end");
    draft.text=sourceText(text.value); ui.action(persist);
  });
  const actions = row();
  let saving=false;
  const save=async()=>{
    if (saving || !ui.active()) return;
    saving=true;
    name.readOnly=true;
    const submitted={path:draft.path,text:draft.text,base_digest:draft.base};
    try {
      const result=await call("files/save",submitted);
      if (!ui.active() || state.path!==path) return;
      // Only the submitted bytes were saved. Rebase keystrokes received
      // during the write before a refresh can replace the current editor.
      Object.assign(file,result,{text:submitted.text});
      draft.base=result.digest;
      const previous=key;
      key="source-"+result.path;
      state.path=result.path;
      await persist();
      if (previous!==key) await ui.saveDraft(previous,"");
      notice(dirty() ? "Saved · newer draft retained" : "Saved "+result.path);
      await changed();
    } catch(error) {
      if(error.code==="native_file_changed"){await refresh();return;}
      throw error;
    } finally { saving=false;name.readOnly=false; }
  };
  await ui.bindEditor(text,path,state.line,()=>{
    if (draft.base===file.digest) return save();
    notice("Saved source changed · draft retained","warn");
  });
  delete state.line;
  if (draft.base!==file.digest) {
    header.append(status("Saved source changed · draft retained","warn"),detail("On disk",file.text),
      row(button("Use disk copy",discarded.drop),
        button("Keep draft against current",async()=>{draft.base=file.digest;await persist();await refresh();})));
  } else actions.append(button("Save",save,"primary"));
  actions.append(...[recovered,drop].filter(Boolean));
  if (path) {
    actions.append(button("Compare with HEAD",async()=>{
      const result=await call("files/compare",{path});
      if (result.digest!==file.digest) return notice("Source changed on disk","warn");
      const diff=h("pre",{class:"code git-diff",tabindex:"0","aria-label":"Changes in "+path});
      for (const line of result.lines) {
        const style=line.startsWith("+")?"plus":line.startsWith("-")?"minus":line.startsWith("@@")?"hunk":"";
        diff.append(h("span",{class:style},line+"\n"));
      }
      const panel=card(result.status+" · since HEAD",detail("Details",{Commit:result.commit}),
        draft.text!==file.text?status("Saved source · draft omitted","warn"):null,
        result.lines.length?diff:null,button("Close changes",()=>panel.remove(),"quiet"));
      root.querySelector(".changes")?.remove();
      panel.classList.add("changes");
      header.after(panel);
      panel.scrollIntoView({block:"nearest"});
    }));
    actions.append(button("Ask about selection",()=>{
      if (dirty()) return notice("Unsaved source","warn");
      const start=text.selectionStart, end=text.selectionEnd;
      const excerpt=start===end?file.text:sourceText(text.value.slice(start,end));
      return ask({kind:"source",target_id:path,excerpt,
        start:start===end?0:Array.from(sourceText(text.value.slice(0,start))).length});
    }));
    if (/\.(tex|bib)$/i.test(path)) actions.append(button("Paper",()=>show("paper",{path})));
    if (/\.lean$/i.test(path)) actions.append(button("Proof",()=>show("theory",{file:path})));
    if (/\.py$/i.test(path)) actions.append(button("Cell",()=>show("experiment",{codePath:path})));
  }
  root.append(text,actions);
  if (file.digest) root.append(detail("Saved SHA-256",file.digest));
  const assets=project.files.filter(p=>!supported(p));
  if (assets.length) root.append(detail("Other assets",assets));

  if (project && project.id) {
    let threadId = state.threadID || state.thread_id || "";
    if (!threadId && typeof ui.loadDraft === "function") {
      const lastThread = await ui.loadDraft("last-thread");
      if (lastThread && lastThread !== "new") threadId = lastThread;
    }
    const reuseGit = Boolean(state._reuseGit && state.gitStatus);
    state._reuseGit = false;
    const [planData, gitStatus] = await Promise.all([
      threadId ? call("threads/plan_get", { thread_id: threadId }).catch(() => null) : Promise.resolve(null),
      reuseGit ? Promise.resolve(state.gitStatus) : call("threads/git_status", {}).catch(error => ({ refused: error.message })),
    ]);
    if (!ui.active()) return;
    state.gitStatus = gitStatus.refused ? null : gitStatus;
    // A refused write reads the plan again: the next one is made against what is there now.
    const writePlan = async steps => {
      try {
        await call("threads/plan_update", { thread_id: threadId, steps, expected_revision: planData.revision });
      } catch (error) {
        state._reuseGit = true;
        await refresh();
        throw error;
      }
    };
    if (threadId && planData) {
      root.append(
        NotebookPlanChangesUI.renderPlanCard(ui, planData, {
          draftTitle: state.newPlanStep || "",
          onDraftChange: value => { state.newPlanStep = value; },
          onToggle: async step => {
            const nextSteps = planData.steps.map(item =>
              item.id === step.id ? { ...item, status: NotebookPlanChangesUI.nextStatus(item.status) } : item
            );
            await writePlan(nextSteps);
            state._reuseGit = true;
            await refresh();
          },
          onAdd: async () => {
            const title = String(state.newPlanStep || "").trim();
            if (!title) return notice("No step title", "warn");
            const nextSteps = [...planData.steps, { title, status: "pending" }];
            await writePlan(nextSteps);
            state.newPlanStep = "";
            state._reuseGit = true;
            await refresh();
          },
        })
      );
    }
    if (gitStatus.refused) {
      root.append(card("Changes", row(status("Unavailable · " + gitStatus.refused, "warn"), button("Refresh", ui.reload, "quiet"))));
    } else {
      root.append(
        NotebookPlanChangesUI.renderChangesCard(ui, gitStatus, state.selectedDiff || null, {
          canOpen: supported,
          onOpenPath: nextPath => open(nextPath),
          onRefresh: async () => {
            state.gitStatus = null;
            state.selectedDiff = null;
            await ui.reload();
          },
          onCloseDiff: async () => {
            state.selectedDiff = null;
            state._reuseGit = true;
            await refresh();
          },
          onSelectPath: async relPath => {
            if (state.selectedDiff?.path === relPath) {
              state.selectedDiff = null;
            } else {
              state.selectedDiff = await call("threads/git_diff", { path: relPath });
            }
            state._reuseGit = true;
            await refresh();
          },
        })
      );
    }
  }
});

Studio.register("tools", async function render(ui) {
  const {root,project,state,button,row,card,call,detail,status,field,input,select,h,refresh,changed,show,choose,notice} = ui;
  const tools=state.runtime || await call("tools/status");
  if (!state.localRuntimeDraft) {
    state.localRuntimeDraft = NotebookLocalRuntimeUI.initialDraft(tools);
  }
  const toneFor=label=>label==="Available"?"good":label==="Invalid path"?"bad":"";
  const sourceLabel=source=>({
    env:"Environment",owner_config:"Configured",detected:"Detected",bundled:"Bundled",homebrew:"Homebrew",disabled:"Disabled"
  })[source] || "";
  const configureRow=(key,label,pickerKind,suggested,entry,{detects=true,extra=[]}={})=>{
    const stateLabel=entry.status || "Not configured";
    const origin=sourceLabel(entry.source);
    const hasSaved=Boolean(entry.configured_path || entry.configured_bin || entry.configured_root);
    const controls=[
      button("Choose",async()=>{
        const selected=await choose(pickerKind,suggested);
        if (!selected) return;
        state.runtime=await call("tools/configure",{tool:key,mode:"set",path:selected});
        notice(label+" · "+(state.runtime.toolchains?.[key]?.status || "Available"));
        await refresh();
      })
    ];
    if (detects) controls.push(button("Auto-detect",async()=>{
        const updated=await call("tools/configure",{tool:key,mode:"detect"});
        state.runtime=updated;
        notice(updated.configured?.detected?label+" · Available":label+" · Not configured",
          updated.configured?.detected?"":"warn");
        await refresh();
      },"quiet"));
    if (hasSaved) controls.push(button("Clear",async()=>{
      state.runtime=await call("tools/configure",{tool:key,mode:"clear"});
      notice(label+" · "+(sourceLabel(state.runtime.toolchains?.[key]?.source) || "Not configured"));
      await refresh();
    },"quiet"));
    // Five rows have the same buttons: each says which tool it is for.
    for (const control of controls) control.setAttribute("aria-label",control.textContent+" · "+label);
    return h("div",{class:"toolchain","data-tool":key},
      row(h("strong",{},label),status(stateLabel,toneFor(stateLabel)),origin?status(origin):null),
      entry.path ? status(entry.path) : null,
      entry.lean_toolchain ? status(entry.lean_toolchain) : null,
      row(...controls),...extra);
  };
  // Compiling and first loads of a scientific environment have taken a minute on a busy Mac.
  const PREPARE_SECONDS=600;
  const preparationRow=preparation=>{
    if (!preparation) return [];
    const [text,tone]=({
      not_prepared:["Not prepared","warn"],
      prepared:["Prepared "+(preparation.prepared_at || "").slice(0,10),"good"],
      packages_changed:["Packages changed since preparation","warn"],
      invalid:["Preparation unreadable","bad"],
    })[preparation.state];
    if (state.preparingPython) return [row(status("Preparing"))];
    return [row(status(text,tone),button(preparation.state==="prepared"?"Prepare again":"Prepare",async()=>{
      state.preparingPython=true;
      refresh();
      try {
        state.runtime=await call("tools/prepare",{tool:"python_env",timeout_seconds:PREPARE_SECONDS});
        notice("Cell Python · Prepared");
      } finally { delete state.preparingPython; refresh(); }
    }))];
  };
  root.append(card("Local workspace",h("strong",{},project.title),status(project.path),
    row(button("New",()=>ui.projectCommand("create")),button("Open",()=>ui.projectCommand("open")),
      button("Research examples",()=>ui.projectCommand("example"))),
    row(button("Add notebook to folder",()=>ui.projectCommand("initialize")),
      button("Terminal",()=>ui.projectCommand("terminal"),"quiet")),
    detail("Project identity",{id:project.id,revision:project.revision,schema:project.schema}),
    !project.schema.endsWith(".v2")?button("Migrate project",async()=>{
      await call("project/migrate",{revision:project.revision});await changed();
    }):null));
  const runtimes=card("Local runtimes",status("Network off · no account","good"));
  // A tool answers with a whole line; its number is what a person compares.
  const release=line=>(/TeX Live (\d+)/.exec(line)?.[1] ?? /\d+(?:\.\d+)+/.exec(line)?.[0]);
  for (const tool of tools.runtimes) {
    const origin=sourceLabel(tool.source), number=release(tool.version||"");
    runtimes.append(h("details",{},
      h("summary",{},tool.tool+(number?" "+number:"")+" · "+(({available:"Available",missing:"Not found"})[tool.state] || tool.state)+(origin?" · "+origin:"")),
      h("p",{},tool.version||"Version unverified"),
      status(tool.path||"Not configured")));
  }
  runtimes.append(row(button("Check versions",async()=>{state.runtime=await call("tools/probe");await refresh();})));
  if (tools.toolchains) {
    runtimes.append(
      configureRow("lean","Lean","open-file","lean",tools.toolchains.lean),
      configureRow("lean_project","Lean project","open-folder","",tools.toolchains.lean_project,
        {detects:false}),
      configureRow("tex","TeX Live","open-folder","texbin",tools.toolchains.tex),
      configureRow("python_env","Cell Python","open-folder","venv",tools.toolchains.python_env,
        {detects:false,extra:preparationRow(tools.toolchains.python_env.preparation)}));
  }

  const draft = state.localRuntimeDraft;
  const probeInfo = NotebookLocalRuntimeUI.probeSummary(tools);
  const pills = NotebookLocalRuntimeUI.capabilityPills(tools, draft);
  const runtimePicker = select(
    NotebookLocalRuntimeUI.RUNTIME_OPTIONS,
    draft.kind,
    nextKind => {
      state.localRuntimeDraft = NotebookLocalRuntimeUI.selectKind(state.localRuntimeDraft, nextKind);
      state.localRuntimeError = null;
      return refresh();
    }
  );
  runtimePicker.setAttribute("aria-label", "Local runtime");
  runtimePicker.disabled = draft.pinnedByEnv;
  const urlInput = input(draft.url, draft.presets?.[draft.kind] || "http://127.0.0.1:8080/v1",
    value => { state.localRuntimeDraft.url = value; });
  urlInput.setAttribute("aria-label", "Loopback URL");
  urlInput.disabled = draft.pinnedByEnv;
  const modelInput = input(draft.modelName, "Model name", value => { state.localRuntimeDraft.modelName = value; });
  modelInput.setAttribute("aria-label", "Model name");
  modelInput.disabled = draft.pinnedByEnv;

  const applyRuntime = async () => {
    state.localRuntimeError = null;
    try {
      const updated = await call("tools/configure", NotebookLocalRuntimeUI.buildConfigureParams(state.localRuntimeDraft));
      state.runtime = updated;
      state.localRuntimeDraft = NotebookLocalRuntimeUI.initialDraft(updated);
      notice("Local runtime · " + (updated.toolchains?.local_runtime?.kind || "bundled"));
    } catch (error) {
      state.localRuntimeError = NotebookLocalRuntimeUI.formatRefusalError(error);
    }
    await refresh();
  };
  const testRuntime = async () => {
    const changedDraft = NotebookLocalRuntimeUI.unapplied(tools, state.localRuntimeDraft);
    state.localRuntimeError = null;
    try {
      const probed = await call("tools/probe");
      state.runtime = probed;
      // The saved runtime was tested. Fields that were changed and not applied keep what was typed.
      if (!changedDraft) state.localRuntimeDraft = NotebookLocalRuntimeUI.initialDraft(probed);
    } catch (error) {
      state.localRuntimeError = NotebookLocalRuntimeUI.formatRefusalError(error);
    }
    await refresh();
  };

  const pillRow = h("div", { class: "row runtime-pills" }, ...pills.map(p => h("span", { class: "pill" + (p.active ? "" : " off"), "data-cap": p.key }, p.label)));
  const applyBtn = button("Apply", applyRuntime, "primary");
  applyBtn.disabled = draft.pinnedByEnv;
  const runtimeSection = h(
    "div",
    { class: "stack runtime-picker", "data-tool": "local_runtime" },
    row(
      field("Local runtime", runtimePicker),
      draft.pinnedByEnv ? status("Environment") : null
    ),
    draft.kind !== "bundled"
      ? row(field("Loopback URL", urlInput), field("Model", modelInput))
      : null,
    pillRow,
    row(
      applyBtn,
      button("Test", testRuntime),
      draft.kind !== "bundled" && !draft.pinnedByEnv
        ? button("Clear", async () => {
          state.localRuntimeError = null;
          const cleared = await call("tools/configure", { tool: "local_runtime", mode: "clear" });
          state.runtime = cleared;
          state.localRuntimeDraft = NotebookLocalRuntimeUI.initialDraft(cleared);
          await refresh();
        }, "quiet")
        : null
    ),
    state.localRuntimeError
      ? row(
        h("span", { class: "status bad", "data-refusal": state.localRuntimeError.code }, state.localRuntimeError.label)
      )
      : row(
        status(probeInfo.label, probeInfo.tone),
        probeInfo.detail ? status(probeInfo.detail) : null,
        NotebookLocalRuntimeUI.unapplied(tools, draft) ? status("Changes not applied", "warn") : null
      ),
    probeInfo.models.length
      ? row(
        ...probeInfo.models.slice(0, 8).map(name =>
          button(name, () => {
            state.localRuntimeDraft.modelName = name;
            return refresh();
          }, name === draft.modelName ? "quiet selected" : "quiet")
        )
      )
      : null
  );

  const modelCard=card("Local model",
    runtimeSection,
    tools.model.available?detail("Runtime and identity",tools.model):null,
    tools.toolchains && draft.kind==="bundled"
      ? configureRow("model","Bundled weights","open-folder","model",tools.toolchains.model)
      : null,
    row(button("Agent access",()=>show("access")),button("Review changes",()=>show("review"))));
  root.append(runtimes,modelCard);
  if (project.drafts.length) {
    const drafts=card("Recoverable edits");
    for(const [at,id] of project.drafts.entries()) drafts.append(row(status("Edit "+(at+1)),button("Compare",async()=>{
      state.draft=await call("project/draft",{draft_id:id});await refresh();
    })));
    if (state.draft) {
      drafts.append(detail("Details",{"Saved draft":state.draft,"Current pages":project.pages}));
      if (state.draft.base_revision===project.revision) drafts.append(button("Recover",async()=>{
        await call("project/recover",{draft_id:state.draft.id});state.draft=null;await changed();
      },"primary"));
      else drafts.append(status("Base changed · manual comparison required","warn"));
    }
    root.append(drafts);
  }
  root.append(card("Local exchange",row(button("Roam import",()=>show("roam")),button("Packages",()=>show("handoff")))));
});
}
