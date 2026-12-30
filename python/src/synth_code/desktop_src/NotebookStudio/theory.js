"use strict";

// `said` is a word that already stands above the strip.
function epistemicStrip(h, status, summary, said = "") {
  if (!summary) return null;
  const {compiles, axioms, correspondence, question_scope: scope} = summary;
  const compileBadge = (() => {
    const map = {
      compiled: ["Compiles", "good"],
      stale: [compiles.dependencies_changed?.length ? "Dep stale" : "Source stale", "warn"],
      unchecked: ["Unchecked", ""],
      failed: ["Compile failed", "bad"],
      refused: ["Dialect refused", "bad"],
      limited: ["Limited", "warn"],
      cancelled: ["Cancelled", "warn"],
      in_doubt: ["In doubt", "warn"],
      unconfirmed: ["Unconfirmed", "warn"],
      unavailable: ["Unavailable", "warn"],
    };
    return map[compiles.state] || [String(compiles.state || "Unchecked"), "warn"];
  })();
  const axiomBadge = (() => {
    if (axioms.state === "sorry") return ["Axioms: sorryAx", "bad"];
    if (axioms.state === "unapproved") {
      return ["Axioms: " + (axioms.unexpected?.join(", ") || "unapproved"), "bad"];
    }
    if (axioms.state === "clean") {
      if (axioms.stale) return ["Axioms: stale", "warn"];
      return [axioms.reported?.length ? "Axioms: " + axioms.reported.join(", ") : "Axioms: none", "good"];
    }
    return ["Axioms: unverified", ""];
  })();
  const correspondenceBadge = (() => {
    if (correspondence.state === "agrees") {
      return ["Correspondence: agrees", "good"];
    }
    if (correspondence.state === "disagrees") return ["Correspondence: disagrees", "bad"];
    if (correspondence.state === "stale") return ["Correspondence: stale", "warn"];
    if (correspondence.state === "uncertain") return ["Correspondence: uncertain", "warn"];
    return ["Correspondence: unreviewed", "warn"];
  })();
  const scopeBadge = (() => {
    if (scope.state === "closed") return ["Question: closed", "good"];
    if (scope.state === "open_scoped") return ["Question: open · scoped", "warn"];
    if (scope.state === "unavailable") return ["Question: unavailable", "warn"];
    return ["Question: open", "warn"];
  })();
  return h("div", {class: "row", "aria-label": "Epistemic state"},
    [compileBadge, axiomBadge, correspondenceBadge, scopeBadge].filter(([text]) => text !== said).map(([text, tone]) =>
      status(text, tone === "bad" ? "bad" : "")));
}

// One word for the last check of this very source: that Lean accepted the statement, on axioms the
// project allows. Whether the statement says what the claim says is a person's judgment, told apart.
function proofWord(summary) {
  if (!summary) return ["Unchecked", ""];
  const {compiles, axioms} = summary;
  if (compiles.state === "unchecked") return ["Unchecked", ""];
  if (compiles.state === "failed") return ["Failed", "bad"];
  if (compiles.state !== "compiled") return [NotebookViews.word(compiles.state), "warn"];
  if (axioms.state === "sorry") return ["Uses sorry", "bad"];
  if (axioms.state === "unapproved") return ["Unapproved axioms", "bad"];
  return axioms.state === "clean" && !axioms.stale ? ["Checked", "good"] : ["Axioms unverified", "warn"];
}

// What is left of a check's words once a file it read has changed: nothing is known of the new text.
const uncheckedSummary = summary => ({...summary, compiles: {state: "unchecked"}, axioms: {state: "unverified"}});

// What a check holds that the last approved check of the same declaration did not. `history` is newest first.
function unapprovedCheck(preview, history) {
  const last = history.find(item => item.preview.target.file === preview.target.file &&
    item.preview.target.name === preview.target.name)?.preview;
  if (!last) return [["First check", [preview.target.name]]];
  const same = key => JSON.stringify(last[key] ?? null) === JSON.stringify(preview[key] ?? null);
  const before = last.source_digests || {}, after = preview.source_digests;
  const files = [...new Set([...Object.keys(before), ...Object.keys(after)])].filter(path => before[path] !== after[path]);
  return [
    ["Lean changed", ["tool", "tool_digest", "lean_project"].every(same) ? [] : [preview.tool || "Lean"]],
    ["Second kernel changed", same("second_kernel") ? [] : [preview.second_kernel ? "Nanoda" : "None"]],
    ["Allowed axioms changed", same("allowed_axioms") ? [] : preview.allowed_axioms],
    ["Files changed", files],
    ["Compile order changed", same("dependencies") ? [] : preview.dependencies || []],
  ].filter(([, names]) => names.length);
}

function workspaceStrip(h, status, workspace) {
  if (!workspace || !workspace.status) return null;
  const pills = [];
  pills.push(status(
    workspace.lean_version ? "Lean " + workspace.lean_version : "No lean-toolchain file",
    workspace.lean_version ? "good" : ""
  ));
  const lakeLabel = workspace.lakefile
    ? (workspace.package_name ? workspace.package_name + " · " + workspace.lakefile : workspace.lakefile)
    : "Standalone";
  pills.push(status(lakeLabel, workspace.status === "parse_error" ? "bad" : ""));
  for (const lib of workspace.lean_libs || []) {
    pills.push(h("span", {class: "pill mono"}, lib.name));
  }
  for (const dep of workspace.dependencies || []) {
    const depTone = dep.status === "external_cached" || dep.status === "local_present"
      ? "good"
      : dep.status === "local_missing" ? "bad" : "warn";
    pills.push(h("span", {class: "pill"}, status(dep.name + " · " + String(dep.status || "").replaceAll("_", " "), depTone)));
  }
  if (workspace.parse_error) pills.push(status(workspace.parse_error, "bad"));
  return h("div", {class: "row", "aria-label": "Lean workspace"}, pills);
}

// What the source says about a declaration without a hole of its own. No hole is not a check, so it says nothing.
function proofState(status, item) {
  const through = item.via?.length ? " · " + item.via.join(", ") : "";
  switch (item.proof_state) {
    case "open": case "no_hole": return null;
    case "rests_on_open": return status("Rests on an open step" + through, "warn");
    case "assumed": return status("Axiom", "warn");
    case "rests_on_assumed": return status("Rests on an axiom" + through, "warn");
    case "unknown": return status("Not read to the end", "warn");
    default: throw new Error("Unknown proof state");
  }
}

function dependencyTreeSection(h, status, button, row, show, graph) {
  const decls = graph?.declarations;
  if (!Array.isArray(decls) || !decls.length) return null;
  return h("div", {class: "list", "aria-label": "Lean dependency tree"}, decls.map(item =>
    h("div", {class: "item stack"},
      row(
        h("strong", {class: "mono"}, item.name),
        status([item.kind, item.depends_on?.length ? "uses " + item.depends_on.length : null,
          item.depended_by?.length ? "used by " + item.depended_by.length : null].filter(Boolean).join(" · ")),
        item.has_sorry ? status("sorry · L" + (item.sorry_lines || []).join(","), "bad") : proofState(status, item),
        button(item.file + " · L" + item.line, () => show("source", {path: item.file, line: item.line}), "quiet")
      ),
      item.depends_on?.length
        ? h("span", {class: "small muted mono"}, "→ " + item.depends_on.join(", "))
        : null
    )));
}

function obligationsPart(ui, obligations) {
  const {h, status, button, row, show} = ui;
  if (!obligations || !obligations.counts) return null;
  const counts = obligations.counts;
  const byKind = counts.by_kind || {};
  const items = obligations.items || [];
  if (counts.open) (ui.state.parts ||= {}).obligations ??= true;
  const badges = [
    items.length ? status(counts.open + " open", counts.open ? "warn" : "good") : null,
    counts.resolved ? status(counts.resolved + " resolved", "good") : null,
    byKind.sorry_placeholder ? status(byKind.sorry_placeholder + " sorry", "bad") : null,
    byKind.correspondence_pending ? status(byKind.correspondence_pending + " unreviewed", "warn") : null,
    byKind.stale_receipt ? status(byKind.stale_receipt + " stale", "warn") : null,
  ];
  return NotebookParts.part(ui, "obligations", "Obligations", items.length ? counts.open + " open" : "None",
    h("div", {class: "row", "aria-label": "Obligation counts"}, badges),
    items.length ? h("div", {class: "list"}, items.map(item =>
      h("div", {class: "item row"},
        h("span", {}, (item.status === "resolved" ? "✓ " : "□ ") + item.label),
        h("span", {class: "pill"}, String(item.kind || "").replaceAll("_", " ")),
        item.file && item.line
          ? button(item.file + " · L" + item.line, () => show("source", {path: item.file, line: item.line}), "quiet")
          : null,
        item.status === "open" && item.file && item.declaration
          ? button("Ask", () => NotebookProofAsk.declaration(ui, {file: item.file, name: item.declaration}, null, item.label), "quiet")
          : null
      ))) : status("No open obligations"));
}

function stalenessPart(ui, preview, runPreview) {
  const {h, status, button, row, show} = ui;
  const s = preview?.summary;
  return NotebookParts.part(ui, "staleness", "Staleness preview", s ? s.checked_receipts_turning_stale + " checks" : "",
    row(
      button("Preview staleness", runPreview),
      s ? h("span", {class: "pill"}, status(s.total_declarations + " decls", s.total_declarations ? "warn" : "good")) : null,
      s ? h("span", {class: "pill"}, status(s.checked_receipts_turning_stale + " stale checks", s.checked_receipts_turning_stale ? "bad" : "good")) : null,
      s ? h("span", {class: "pill"}, status(s.affected_manuscript_lines + " TeX lines", s.affected_manuscript_lines || s.manuscripts_complete === false ? "warn" : "good")) : null,
      s?.manuscripts_complete === false ? status("Some TeX files not read", "warn") : null
    ),
    preview?.affected_declarations?.length ? h("div", {class: "list"}, preview.affected_declarations.map(d =>
      h("div", {class: "item row"},
        h("span", {class: "mono"}, d.name),
        status(d.impact, d.impact === "direct" ? "warn" : ""),
        button(d.file + " · L" + d.line, () => show("source", {path: d.file, line: d.line}), "quiet")))) : null,
    preview?.affected_receipts?.length ? h("div", {class: "list"}, preview.affected_receipts.map(r =>
      h("div", {class: "item row"},
        h("span", {class: "mono"}, r.declaration),
        status(r.current_status + " → stale", r.will_turn_stale ? "bad" : "warn")))) : null,
    preview?.affected_manuscript_lines?.length ? h("div", {class: "list"}, preview.affected_manuscript_lines.map(m =>
      h("div", {class: "item row"},
        h("span", {class: "mono"}, m.match),
        button(m.file + " · L" + m.line, () => show("paper", {file: m.file, line: m.line}), "quiet")))) : null);
}

async function notebookProofPlan(ui, claim, declaration, invalidate) {
  const {root,state,call,h,button,field,input,select,row,card,status,detail,show,refresh} = ui;
  const record = await call("theory/notes",{block_id:claim.id});
  const key = "proof-plan-"+claim.id;
  const saved = await ui.loadDraft(key);
  if (!ui.active()) return;
  const draft = saved ? JSON.parse(saved) : {revision:record.revision,notes:{...record.notes}};
  const stale = draft.revision !== record.revision;
  const remember = () => ui.saveDraft(key,JSON.stringify(draft));
  const fields = [
    ["scope","Additional hypotheses"],["quantifiers","Quantifiers"],["definitions","Definitions"],
    ["sketch","Proof sketch"],["obligations","Open obligations"],
  ];
  const roles = [
    ["target","Target"],["restriction","Restricted case"],["lemma","Lemma"],
    ["definition","Definition"],["witness","Witness"],["counterexample","Counterexample"],
    ["alternative","Alternate assumptions"],
  ];
  const save = async patch => {
    if (draft.revision !== record.revision) throw Error("Earlier proof plan");
    const notes = {...draft.notes};
    const result = await call("theory/save_notes",{
      block_id:claim.id,expected_revision:draft.revision,notes,...patch,
    });
    if (JSON.stringify(notes) === JSON.stringify(draft.notes)) await ui.saveDraft(key,"");
    else {
      draft.revision=result.revision;
      await remember();
    }
    invalidate();
    await ui.changed();
  };
  const link = async () => {
    await save({link:{
      role:state.role || "target",file:declaration.file,name:declaration.name,
      statement:declaration.statement,source_digest:declaration.source_digest,
      ...(state.role==="witness" ? NotebookWitness.link(state,record.links) : {}),
    }});
  };
  const relink = async target => {
    const live = await call("theory/resolve",{file:target.file,name:target.name});
    if (target.current_statement && live.statement !== target.current_statement) throw Error("Source changed again");
    await save({replaces:target.id,link:{role:target.role,file:live.file,name:live.name,
      statement:live.statement,source_digest:live.source_digest,
      ...(target.witness_of ? {witness_of:target.witness_of} : {})}});
  };
  const editor = h("details",{open:!!saved || !!state.planOpen,
      ontoggle:event=>{state.planOpen=event.target.open;}},
    h("summary",{},"Proof plan"+(saved?" · draft":"")),
    h("div",{class:"stack"},
      stale ? h("div",{class:"stack"},status("Earlier draft","warn"),
        detail("Current notes",record.notes),
        row(button("Keep draft",async () => {draft.revision=record.revision;await remember();await refresh();}),
          button("Use saved notes",async () => {await ui.saveDraft(key,"");await refresh();},"quiet"))) : null,
      fields.map(([id,title])=>{
        const preview=h("div",{class:"small"});
        const update=()=>preview.replaceChildren(
          ...(/\$|\\[([]/.test(draft.notes[id])?[NotebookMath.prose(h,draft.notes[id])]:[]));
        update();
        return h("div",{class:"stack"},field(title,input(draft.notes[id],title,value=>{
          draft.notes[id]=value;update();return remember();
        },true)),preview);
      }),
      button("Save proof plan",()=>save({}),"primary")));
  root.append(card(null,editor));
  const links = record.links.map(target => {
    const word = status(target.state,target.state==="current"?"good":"warn");
    let strip = epistemicStrip(h,status,target.epistemic_summary);
    return {target,word,strip,words:{file:target.file,receipt:target.receipt_id,takeBack(own) {
      if (own && target.state==="current") word.replaceWith(status("source changed","warn"));
      const next = epistemicStrip(h,status,uncheckedSummary(target.epistemic_summary));
      strip?.replaceWith(next);
      strip = next;
    }}};
  });
  // A link whose source moved on needs its person, so the part opens itself.
  if (record.links.some(target=>target.state!=="current")) (state.parts ||= {}).linked = true;
  if (record.links.length) root.append(NotebookParts.part(ui,"linked","Linked declarations",String(record.links.length),links.map(({target,word,strip})=>
    h("div",{class:"stack item"},
      row(status(roles.find(([key])=>key===target.role)?.[1] || target.role),word),
      strip,
      row(h("strong",{},target.name),h("span",{class:"small mono"},target.file+" · L"+target.line)),
      target.witness_of ? h("span",{class:"small muted"},"Witness of "+target.witness_of.name) : null,
      h("pre",{class:"code"},target.statement),
      target.current_statement ? h("div",{class:"stack"},h("span",{class:"small muted"},"Now in the file"),
        h("pre",{class:"code"},target.current_statement)) : null,
      detail("Original declaration",target),
      row(["source changed","statement changed"].includes(target.state) ?
        button(target.current_statement ? "Link the new statement" : "Link the new source",()=>relink(target)) : null,
      target.state==="current" ? button("Select",()=>{
        invalidate();
        state.file=target.file;state.name=target.name;state.declarations=null;
        state.receiptId=target.receipt_id||null;state.receipt=null;state.historical=null;
        return refresh();
      }):null,
      target.state==="current" ? button("Open Lean source",()=>show("source",{path:target.file,line:target.line}),"quiet"):null,
      target.state==="current" ? button("Ask agent about obligation",()=>
        NotebookProofAsk.declaration(ui,target,target.epistemic_summary,draft.notes.obligations),"quiet"):null,
      button("Unlink",()=>save({unlink:target.id}),"quiet"))))));
  return {
    controls: declaration ? row(field("Role",select(roles,state.role || "target",value=>{state.role=value;void refresh();})),
      state.role==="witness" ? NotebookWitness.picker(ui,state,record.links) : null,
      button("Link to claim",link)) : null,
    notes: draft.notes,
    links: record.links,
    words: links.map(link => link.words),
  };
}

Studio.register('theory', async function render(ui) {
  const {root, state, selection, project, call, h, button, field, input, select, row, card, status,
    detail, show, refresh, navigate, uid, notice} = ui;
  const {menu, part} = NotebookParts;
  const savedKeys=["claim","lastPage","lastSelection","file","name","dependencies","receiptId","role",
    "timeLimit"];
  const timeLimits=[["30","30 s"],["120","2 min"],["600","10 min"],["1800","30 min"]];
  if (!state.loaded) {
    const saved=JSON.parse(await ui.loadDraft("theory-v1") || "{}");
    if (!ui.active()) return;
    for (const key of savedKeys) if (!(key in state) && key in saved) state[key]=saved[key];
    state.loaded=true;
  }
  function remember() {
    const values=Object.fromEntries(savedKeys.map(key=>[key,state[key]]));
    return ui.saveDraft("theory-v1",JSON.stringify(values));
  }
  const files = project.files.filter(path => path.endsWith('.lean'));
  const claims = project.pages.flatMap(page => (page.blocks || []).map(block => ({
    id: block.id, page: page.id, label: page.title + ' · ' + NotebookMath.line(block.text).slice(0, 70),
    text: block.text
  })));
  const nextClaim=NotebookClaim.resolve(project,selection,state,state.claim);
  if (state.claim !== nextClaim) {
    state.claim=nextClaim;
    invalidate();
  }
  if (!state.file) state.file = files[0] || '';
  if (!files.includes(state.file)) {
    state.declarations=[];
    state.declarationFile="";
    state.preview=null;
    state.request=null;
  }
  function invalidate() {
    state.preview = null;
    state.request = null;
    state.cascadePreview = null;
  }
  const reread = () => {
    invalidate();
    return ui.reload();
  };
  async function loadFile(path) {
    state.file = path;
    state.name = '';
    invalidate();
    state.declarations = null;
    refresh();
  }
  if (files.includes(state.file) && (ui.entering || !state.declarations || state.declarationFile !== state.file ||
      state.declarationProject !== project)) {
    try {
      const result = await call('theory/declarations', {file: state.file});
      if (!ui.active()) return;
      state.declarations = result.declarations;
      state.declarationFile = state.file;
      state.declarationProject = project;
      state.sourceIssue = null;
    } catch (error) {
      if (!ui.active()) return;
      state.declarations=[];
      state.declarationFile="";
      state.sourceIssue=error.message;
    }
  }
  const declarations = state.declarations || [];
  const checkable = item => ['theorem','lemma'].includes(item.kind);
  const targets = declarations.filter(checkable);
  if (!state.name) state.name = targets[0]?.name || declarations[0]?.name || '';
  const sameName=declarations.filter(item => item.name === state.name);
  const target=sameName.length === 1 ? sameName[0] : null;
  if (state.preview && (state.preview.project_revision!==project.revision ||
      state.preview.target.name!==target?.name || state.preview.target.source_digest!==target?.source_digest))
    invalidate();
  const claim = claims.find(item => item.id === state.claim);
  const dependencies = (state.dependencies || []).filter(path => files.includes(path) && path !== state.file);
  const options = files.filter(path => path !== state.file);
  const tone = value => value === 'checked' || value === 'current' ? 'good' :
    ['failed', 'refused', 'unapproved_axioms'].includes(value) ? 'bad' : 'warn';
  const label = value => String(value || '').replaceAll('_', ' ');
  const outcome = receipt => NotebookViews.word(receipt.axioms?.includes('sorryAx') ? 'uses_sorry' : receipt.status);
  const readiness = preview => preview.readiness === 'available' ? 'Lean available' :
    preview.readiness === 'toolchain_mismatch' ?
      `Lean ${preview.toolchain.required} required · ${preview.toolchain.selected} selected` :
      'Lean unavailable';
  const cancelCheck=async (receiptID, approved)=>{
    const result=await call("theory/cancel",{receipt_id:receiptID,preview:approved});
    notice(result.status==="cancelled"?"Check cancelled":"Check already finished");
    await refresh();
  };
  function locations(receipt) {
    const found=[];
    const paths=new Set(Object.keys(receipt.preview.source_digests));
    for (const line of (receipt.diagnostics||"").split("\n")) {
      const match=/^(?:\.\/)?(.+?\.lean):([0-9]+):([0-9]+):\s*(.*)$/.exec(line);
      if (match && paths.has(match[1])) {
        found.push(button(match[1]+" #"+match[2]+" · "+match[4].slice(0,110),
          ()=>show("source",{path:match[1],line:Number(match[2])}),"item"));
      }
      if (found.length>=8) break;
    }
    return found;
  }
  function request() {
    return {
      file: state.file, name: state.name, block_id: state.claim,
      expected_statement: target.statement, expected_source_digest: target.source_digest,
      ...(dependencies.length ? {dependencies: [...dependencies]} : {}),
      timeout_seconds: Number(state.timeLimit || "30"), action_id: uid()
    };
  }
  const claimSelect = select([["","No claim selected"],...claims.map(item => [item.id, item.label])], state.claim, id => {
    state.claim = id; invalidate(); refresh();
  });
  // Everything on the page that says how a check went: the file it is about, its receipt, and how to unsay it.
  const words = [];
  // Lean files change in other programs. Coming back to the window asks whether the page still tells the truth.
  const elsewhere = h('div', {class: 'row lean-changed', role: 'status', hidden: true, onreturn: async () => {
    const now = await call('theory/freshness', {digests: nav.graph.digests});
    if (!ui.active() || now.state !== 'stale') return;
    elsewhere.hidden = false;
    elsewhere.replaceChildren(status('Lean files changed', 'warn'),
      button('Refresh', reread));
    const moved = new Set([...now.changed, ...now.removed]);
    for (const {file, receipt, takeBack} of words) {
      const read = history.find(item => item.receipt_id === receipt)?.preview.source_digests ?? {};
      if ([file, ...Object.keys(read)].some(path => moved.has(path))) takeBack(moved.has(file));
    }
  }});
  root.append(elsewhere);
  const conjecture = card('Conjecture',
    claims.length ? field('Linked claim', claimSelect) : status('No saved claim', 'warn'),
    claim ? NotebookMath.prose(h,claim.text) : null,
    claim ? (() => {
      const block=project.pages.flatMap(page=>page.blocks).find(row=>row.id===claim.id);
      const question=NotebookMath.metadata(block).question;
      const assumptions=question?.assumptions ?? [];
      return assumptions.length ? h('div',{class:'list'},h('strong',{},'Assumptions'),
        assumptions.map(item=>NotebookMath.prose(h,item))) : null;
    })() : null,
    claim ? button('Open claim', () => navigate(claim.page, claim.id), 'quiet') : null);
  const planning=h('div',{class:'stack'});
  const proofPlan=claim ? await notebookProofPlan({...ui,root:planning},claim,target,invalidate) : null;
  if (!ui.active()) return;
  const history = (await call('theory/list')).receipts
    .sort((a,b)=>String(b.created_at).localeCompare(String(a.created_at)));
  if (!ui.active()) return;
  const attempts = await NotebookAttempts.load(ui);
  if (!ui.active()) return;
  const nav = (await call('theory/nav', claim ? {block_id: claim.id} : {})) || {};
  words.push(...proofPlan?.words ?? []);
  elsewhere.setAttribute('data-return', '');
  if (!ui.active()) return;
  let targetSummary = null, targetReceipt = null, targetChautauqua = null;
  if (target) {
    const linked = (proofPlan?.links || []).find(item => item.file === target.file && item.name === target.name);
    const matchedReceipt = history.find(item =>
      item.preview.target.file === target.file && item.preview.target.name === target.name &&
      (!claim || item.preview.block_id === claim.id));
    targetReceipt = linked?.receipt_id ?? matchedReceipt?.receipt_id;
    if (linked?.epistemic_summary) {
      targetSummary = linked.epistemic_summary;
    } else if (matchedReceipt?.epistemic_summary) {
      targetSummary = matchedReceipt.epistemic_summary;
    } else {
      const resolved = await call('theory/resolve', {
        file: target.file, name: target.name, ...(claim ? {block_id: claim.id} : {}),
      });
      if (!ui.active()) return;
      targetSummary = resolved.epistemic_summary || null;
      targetChautauqua = resolved.chautauqua || null;
    }
    if (!targetChautauqua && typeof NotebookChautauqua !== 'undefined') {
      const ch = await call('theory/chautauqua_summary', {
        file: target.file, name: target.name, ...(claim ? {block_id: claim.id} : {}),
      });
      if (!ui.active()) return;
      targetChautauqua = ch || null;
    }
  }
  const runCheck = async (requested, preview) => {
    state.running=preview;
    invalidate();
    try {
      const work=call('theory/check',{...requested, approval_digest: preview.approval_digest});
      void refresh();
      state.receipt = await work;
      state.receiptId = state.receipt.receipt_id;
      state.historical = null;
    } finally {
      state.running=null;
      await refresh();
    }
  };
  const startCheck = async () => {
    const requested = request();
    state.request = requested;
    const preview = await call('theory/preview', requested);
    if (state.request!==requested) return;
    if (preview.readiness === 'available' && !unapprovedCheck(preview, history).length) return runCheck(requested, preview);
    state.preview = preview;
    return refresh();
  };
  const provable = target && checkable(target);
  const [word, wordTone] = proofWord(targetSummary);
  const proved = h('strong', {class: 'proof-word ' + wordTone}, state.running ? 'Checking' : word);
  const check = button('Check', startCheck, word === 'Checked' ? '' : 'primary');
  let strip = target ? epistemicStrip(h, status, targetSummary, word) : null;
  const sourceItem = target && nav.graph?.declarations?.find(item => item.file === target.file && item.name === target.name);
  root.append(card(null,
    files.length ? row(field('File', select(files.includes(state.file)?files:[["","No file selected"],...files],
      state.file,loadFile)), field('Declaration', select([
      ...(!sameName.length && state.name ? [[state.name,state.name+" · unavailable"]] : []),
      ...declarations.map(item => [item.name, item.name+" · "+item.kind])],
      state.name, name => { state.name = name; invalidate(); refresh(); }))) : status('No Lean files in this project'),
    state.file && !files.includes(state.file) ? status("File unavailable · "+state.file,"warn") : null,
    state.sourceIssue ? status(state.sourceIssue,"warn") : null,
    state.file && !target ? status(sameName.length>1?'Ambiguous declaration':'No declaration found', 'warn') : null,
    target ? h('pre', {class: 'code statement', 'aria-label': 'Selected theorem statement'}, target.statement) : null,
    target ? row(
      provable ? proved : null,
      !provable ? null : state.running ?
        button('Cancel check', () => cancelCheck(state.running.approval_digest, state.running), 'quiet') :
        !claim ? status('No claim selected', 'warn') : state.preview ? null : check,
      h('span', {class: 'edits'}, button('Open Lean source · L' + target.line, () => show('source', {path: target.file, line: target.line}), 'quiet'),
      menu(ui, 'Proof actions', [
        {label: 'Ask agent about obligation', run: () => NotebookProofAsk.declaration(ui, target, targetSummary, proofPlan?.notes?.obligations)},
        {label: 'Refresh', run: reread}]))) : button('Refresh', reread, 'quiet'),
    strip,
    typeof NotebookChautauqua !== 'undefined' ? NotebookChautauqua.statusStrip(h, status, button, show, targetChautauqua) : null,
    sourceItem?.has_sorry ? status('sorry · L' + (sourceItem.sorry_lines || []).join(','), 'bad') :
      sourceItem ? proofState(status, sourceItem) : null));
  if (targetSummary) words.push({file: target.file, receipt: targetReceipt, takeBack() {
    if (state.running) return;
    const [unknown, tone] = proofWord(null);
    proved.textContent = unknown;
    proved.className = 'proof-word ' + tone;
    check.className = 'primary';
    const next = epistemicStrip(h, status, uncheckedSummary(targetSummary), unknown);
    strip.replaceWith(next);
    strip = next;
    strip.before(elsewhere);
  }});
  if (state.preview && provable && claim) {
    const preview = state.preview, requested = state.request, ready = preview.readiness === 'available';
    root.append(card('Approve check',
      status(readiness(preview), ready ? 'good' : 'warn'),
      ...unapprovedCheck(preview, history).map(([name, names]) => row(status(name, name === 'First check' ? '' : 'warn'),
        h('span', {class: 'small mono grow'}, names.join(', ')))),
      row(ready && requested ? button('Approve and check', () => runCheck(requested, preview), 'primary') : null,
        ready ? null : button('Local tools', () => show('tools')),
        button('Cancel', () => { invalidate(); return refresh(); }, 'quiet')),
      preview.dependencies?.length ? h('details', {}, h('summary', {}, 'Compile order · ' + (preview.dependencies.length + 1)),
        h('ol', {'aria-label': 'Compile order'}, [...preview.dependencies, preview.target.file].map(path =>
          h('li', {class: 'mono'}, path)))) : null,
      detail('Pinned inputs', {
        statement: preview.target.statement, files: preview.source_digests,
        tool: preview.tool, toolDigest: preview.tool_digest, secondKernel: preview.second_kernel,
        dependencies: preview.dependencies, leanProject: preview.lean_project,
        axioms: preview.allowed_axioms, revision: preview.project_revision
      })));
  }
  if (state.receiptId && !history.some(item=>item.receipt_id===state.receiptId)) {
    state.receiptId=null;state.receipt=null;state.historical=null;
  }
  if (state.receiptId) {
    const receipt=await call('theory/get',{receipt_id:state.receiptId});
    if (!ui.active()) return;
    state.receipt=receipt;
  }
  await remember();
  if (state.receipt) {
    const receipt = state.receipt;
    const original=claims.find(item=>item.id===receipt.preview.block_id);
    const matches=receipt.preview.target.source_digest===target?.source_digest &&
      receipt.preview.target.name===target?.name && receipt.preview.target.file===target?.file &&
      receipt.preview.block_id===claim?.id && !receipt.claim_changed && receipt.source_state==="current";
    const exactPin=(project.evidence || []).findLast(pin=>pin.kind==="formal" && pin.run_id===receipt.receipt_id);
    // A pin follows the declaration's role and a later review. A withdrawn pin stays withdrawn.
    const pinned=exactPin && (exactPin.withdrawn || exactPin.relation===receipt.evidence_relation &&
      (!receipt.evidence_review || exactPin.review===receipt.evidence_review));
    const askTarget = receipt.source_state === 'current'
      ? receipt.preview.target
      : (target && target.file === receipt.preview.target.file && target.name === receipt.preview.target.name ? target : null);
    root.append(card(matches?'Check result':'Historical check',
      matches ? null : epistemicStrip(h, status, receipt.epistemic_summary),
      matches ? null : row(status(outcome(receipt), 'warn'),
        receipt.source_state ? status(NotebookViews.word(receipt.source_state), tone(receipt.source_state)) : null),
      matches ? null : h('span', {class: 'small muted'}, receipt.preview.target.file+' · '+receipt.preview.target.name),
      matches ? null : NotebookMath.prose(h,receipt.preview.claim),
      matches ? null : row(
        receipt.source_state !== 'unavailable' ? button('Open Lean source · L' + receipt.preview.target.line,
          () => show('source', {path: receipt.preview.target.file, line: receipt.preview.target.line}), 'quiet') : null,
        askTarget ? button('Ask agent about obligation',
          () => NotebookProofAsk.declaration(ui, askTarget, receipt.epistemic_summary, proofPlan?.notes?.obligations), 'quiet') : null,
        original ? button("Open linked claim",()=>navigate(original.page,original.id),"quiet") : status("Claim unavailable","warn")),
      row(receipt.compiler_version ? h('span', {class: 'small', title: receipt.compiler_version},
          /^Lean \(version ([^,)]+)/.exec(receipt.compiler_version)?.[1].replace(/^/, 'Lean ') ?? receipt.compiler_version) : null,
        NotebookSecondKernel.badge(status, receipt),
        Number.isFinite(receipt.elapsed_seconds) ? status(receipt.elapsed_seconds.toFixed(1)+" s") : null,
        exactPin ? button("Pinned evidence",()=>show("evidence",{revision:exactPin.revision}),"quiet") : null),
      receipt.verified_statement ? matches ? detail('Statement in Lean', receipt.verified_statement) :
        h('pre', {class: 'code'}, receipt.verified_statement) : null,
      receipt.assumptions ? NotebookWitness.shown(ui, receipt) : null,
      receipt.axioms && !matches ? field('Axioms', h('div', {class: 'row'},
        receipt.axioms.length ? receipt.axioms.map(axiom => h('span', {class: 'pill'}, axiom)) :
          h('span', {class: 'muted'}, 'None reported'))) : null,
      ...(receipt.errors?.length ? NotebookProofAsk.errors(ui, receipt) : locations(receipt)),
      detail('Diagnostics', receipt.diagnostics || ''),
      receipt.second_kernel ? detail('Second kernel', receipt.second_kernel) : null,
      detail('Original selection', receipt.preview),
      receipt.status === 'checked' ? button('Promote', () => show('review', {promotion: {
        source: 'proof:' + receipt.receipt_id, text: receipt.verified_statement || receipt.preview.target.statement,
        author: state.author || ''}}), 'quiet') : null,
      receipt.status === 'checked' && matches && !pinned ?
        field('Evidence author', input(state.author || '', 'Name', value => state.author = value)) : null,
      receipt.status === 'checked' && matches && !pinned ?
        button(exactPin ? 'Update pin' : 'Pin formal evidence', async () => {
          const author = state.author || '';
          await call('theory/pin', {receipt_id: receipt.receipt_id, author});
          notice('Formal evidence pinned');
          await ui.changed();
        }, 'primary') : null,
      matches ? null : button('Historical source', async () => {
        state.historical = await call('theory/reopen', {
          receipt_id: receipt.receipt_id, file: receipt.preview.target.file
        });
        refresh();
      }, 'quiet'),
      state.historical ? h('pre', {class: 'code'}, state.historical.source) : null));
    if (receipt.status==='checked') root.append(part(ui, 'correspondence', 'Correspondence review',
      receipt.review ? NotebookViews.word(receipt.review.correspondence) : 'Unreviewed',
      receipt.review ? detail('Recorded review', receipt.review) : status("No correspondence review"),
      receipt.review_history?.length > 1 ? detail("Review history",receipt.review_history) : null,
      field('Reviewer', input(state.author || '', 'Name', value => state.author = value)),
      field('Judgment', select([['uncertain', 'Uncertain'], ['agrees', 'Agrees'], ['disagrees', 'Disagrees']],
        state.correspondence || 'uncertain', value => state.correspondence = value)),
      field('Rationale', input(state.rationale || '', 'Scope and assumptions', value => state.rationale = value, true)),
      button('Record review', async () => {
        await call('theory/review', {
          receipt_id: receipt.receipt_id, author: state.author || '',
          correspondence: state.correspondence || 'uncertain', rationale: state.rationale || ''
        });
        notice('Correspondence review saved');
        refresh();
      }, 'primary')));
  }
  const controls = options.map(path => h('label', {class: 'row'},
    h('input', {type: 'checkbox', checked: dependencies.includes(path),
      onchange: event => {
        state.dependencies = event.target.checked ? [...dependencies, path] :
          dependencies.filter(item => item !== path);
        invalidate(); refresh();
      }}),
    h('span', {class: 'mono'}, path)));
  if (proofPlan?.controls) conjecture.append(proofPlan.controls);
  root.append(conjecture, planning);
  const chautauquaBody = typeof NotebookChautauqua !== 'undefined'
    ? NotebookChautauqua.chautauquaContent(ui, target, claim, targetChautauqua, reread) : null;
  root.append(...[
    chautauquaBody ? part(ui, 'chautauqua', 'Chautauqua Lite', chautauquaBody.summaryLabel, ...chautauquaBody.sections) : null,
    obligationsPart(ui, nav.obligations),
    part(ui, 'dependencies', 'Dependencies', dependencies.length ? dependencies.length + ' chosen' : 'From imports',
      workspaceStrip(h, status, nav.workspace),
      nav.graph?.complete === false ? status('Some Lean files were not read', 'warn') : null,
      target ? detail('Imports · ' + target.dependencies.length, target.dependencies) : null,
      dependencyTreeSection(h, status, button, row, show, nav.graph),
      controls.length ? h('div', {class: 'stack'}, controls) : status('No other Lean files'),
      dependencies.length ? h('ol', {}, dependencies.map((path, index) =>
        h('li', {}, row(h('span', {class: 'mono'}, path),
          index ? button('↑', () => {
            const order = [...dependencies];
            [order[index - 1], order[index]] = [order[index], order[index - 1]];
            state.dependencies = order; invalidate(); refresh();
          }, 'quiet') : null)))) : null),
    part(ui, 'options', 'Check options', timeLimits.find(([value]) => value === (state.timeLimit || '30'))?.[1],
      field('Time limit', select(timeLimits, state.timeLimit || "30", value => {
        state.timeLimit = value; invalidate(); refresh();
      }))),
    target || claim ? stalenessPart(ui, state.cascadePreview, async () => {
      state.cascadePreview = await call('theory/cascade_preview', {
        ...(claim ? {block_id: claim.id} : {}),
        ...(target ? {file: target.file, declaration: target.name} : {}),
      });
      await refresh();
    }) : null].filter(Boolean));
  root.append(part(ui, 'history', 'Check history', String(history.length),
    ...NotebookAttempts.list(ui, history, attempts, {outcome, tone, cancel: cancelCheck, open: receiptId => {
      Object.assign(state, {receiptId, historical: null, author: "", rationale: "", correspondence: "uncertain"});
      return refresh();
    }})));
});
