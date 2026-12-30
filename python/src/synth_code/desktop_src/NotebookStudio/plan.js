"use strict";

// The steps of one conversation's plan. A tick or a new step is written against the revision it was read at, one
// after another; a refused one puts the box or the text back and the page reads the plan again.
function notebookPlanSteps(ui,plan,threadID) {
  const {h,row,status,button,input,call,refresh,notice} = ui;
  const words={in_progress:["In progress",""],failed:["Failed","bad"]};
  const count=h("span",{class:"status"}), rows=new Map();
  const old=status("Stale","warn");
  old.hidden=!plan.stale;
  let {steps,revision}=plan, writing=Promise.resolve();
  const head=row(count,old);
  const draw=()=>{
    head.hidden=!steps.length && old.hidden;
    const done=steps.filter(step=>step.status==="done").length;
    count.hidden=!steps.length;
    count.textContent=done+"/"+steps.length;
    count.className="status"+(done===steps.length ? " good":"");
    for (const step of steps) {
      const line=rows.get(step.id);
      line.box.checked=step.status==="done";
      const [word,tone]=words[step.status] || ["",""];
      line.state.textContent=word;
      line.state.className="status "+tone;
      line.state.hidden=!word;
    }
  };
  const write=async (change,undo)=>{
    try {
      const saved=await call("threads/plan_update",{thread_id:threadID,steps:change(steps),expected_revision:revision});
      ({steps,revision}=saved);
    } catch (error) {
      undo();
      await refresh();
      throw error;
    }
    old.hidden=true;
    for (const step of steps) if (!rows.has(step.id)) list.append(lineOf(step));
    // A box that was ticked meanwhile waits for its own write and keeps what the person chose.
    const waiting=[...rows.values()].filter(line=>line.pending).map(line=>[line.box,line.box.checked]);
    draw();
    for (const [other,value] of waiting) other.checked=value;
  };
  const lineOf=step=>{
    const line={box:null,state:status(""),pending:0};
    line.box=h("input",{type:"checkbox",onchange:event=>{
      const checked=event.target.checked;
      line.pending+=1;
      const turn=writing.then(()=>{line.pending-=1; return write(
        now=>now.map(item=>item.id===step.id ? {...item,status:checked ? "done":"pending"} : item),
        ()=>{line.box.checked=!checked;});});
      writing=turn.catch(()=>{});
      return turn;
    }});
    rows.set(step.id,line);
    return h("label",{class:"row plan-step"},line.box,h("span",{class:"grow"},step.title),line.state);
  };
  const list=h("div",{class:"stack"},...steps.map(lineOf));
  // The text stays in the field until its step is saved, and in the page's state until then.
  const drafts=ui.state.newSteps ||= {};
  const title=input(drafts[threadID] || "","New step",value=>{drafts[threadID]=value;});
  const add=button("Add",()=>{
    const text=title.value.trim();
    if (!text) { notice("No step title","warn"); return; }
    const turn=writing.then(()=>write(now=>[...now,{title:text,status:"pending"}],()=>{})).then(()=>{
      if (title.value.trim()===text) title.value=drafts[threadID]="";
    });
    writing=turn.catch(()=>{});
    return turn;
  },"quiet");
  title.addEventListener("keydown",event=>{
    if (event.key==="Enter" && !event.isComposing) { event.preventDefault(); add.click(); }
  });
  draw();
  return h("div",{class:"stack",role:"group","aria-label":"Plan steps"},
    head,list,row(title,add));
}

Studio.register("plan", async function render(ui) {
  const {root,state,project,call,h,button,card,field,input,row,select,status,detail,show,refresh,notice} = ui;
  const liveBridge = (() => {
    if (typeof ui.sendToCodingAgent === "function") {
      return handoff => ui.sendToCodingAgent(handoff);
    }
    const handler = typeof window !== "undefined" ? window.webkit?.messageHandlers?.sendToCodingAgent : null;
    if (handler && typeof handler.postMessage === "function") {
      return async handoff => {
        const response = await handler.postMessage({
          type: "sendToCodingAgent", projectID: project.id, handoff
        });
        if (response?.error) {
          const error = new Error(response.detail || String(response.error).replaceAll("_", " "));
          error.code = response.error;
          throw error;
        }
        return response?.data;
      };
    }
    return null;
  })();
  const notify = (text, tone = "") => { if (typeof notice === "function") notice(text, tone); };
  const [{threads},last,wfList] = await Promise.all([
    call("threads/list"),
    ui.loadDraft("last-thread"),
    call("workflow/list").catch(() => null),
  ]);
  if (!ui.active()) return;
  const workflows = wfList?.workflows || [];
  const activeWf = state.workflowID ? workflows.find(w => w.workflow_id === state.workflowID) : workflows[0];
  const selected = activeWf ? await call("workflow/get", { workflow_id: activeWf.workflow_id }).catch(() => null) : null;
  if (!ui.active()) return;
  const loaded = !!activeWf && selected?.workflow?.workflow_id === activeWf.workflow_id &&
    selected?.remaining?.workflow_id === activeWf.workflow_id && selected.workflow.project_id === ui.project.id;
  if (loaded) state.workflowID = activeWf.workflow_id;
  const unavailable = !wfList || (!loaded && (activeWf || state.workflowID));
  const workflowPart = typeof NotebookWorkflowDag !== "undefined"
    ? (() => {
        const view = NotebookWorkflowDag.content(ui, {workflows, ...selected, unavailable}, refresh);
        return NotebookParts.part(ui, "workflow", "Workflow DAG", view.note, ...view.nodes);
      })()
    : null;
  const thread = threads.find(t=>t.id===state.threadID) || threads.find(t=>t.id===last) || threads.at(-1);
  if (!thread) {
    root.append(card("Plan",status("No conversations"),
      button("New thread",()=>show("ask",{thread_id:null}))));
    if (workflowPart) root.append(workflowPart);
    return;
  }
  state.threadID=thread.id;
  const key="thread-plan-"+thread.id;
  const [branch,saved,plan]=await Promise.all([
    call("threads/branch",{thread_id:thread.id}),ui.loadDraft(key),
    call("threads/plan_get",{thread_id:thread.id}).catch(error=>({refused:error.code}))
  ]);
  if (!ui.active()) return;
  const sendHandoff = async (selected, instructionText = "") => {
    if (!liveBridge) { notify("Live agent unavailable","warn"); return; }
    const payload = {
      context: selected || null,
      intent: "answer",
      thread_id: thread.id
    };
    if (instructionText && instructionText.trim()) payload.instruction = instructionText;
    const handoff = await call("agent/handoff_context", payload);
    if (!ui.active()) return;
    await liveBridge(handoff);
    notify("Sent to live agent","good");
  };
  const openTurn=(thread_id,focusTurn)=>show("ask",{thread_id,focusTurn,follow:!focusTurn});
  const choose=async id=>{
    state.threadID=id;
    return refresh();
  };
  const edit=input(saved || "","Thread plan",value=>ui.action(()=>ui.saveDraft(key,value)),true);
  edit.setAttribute("rows","5");
  await ui.bindEditor(edit,key,0,()=>ui.saveDraft(key,edit.value));
  root.append(card("Plan",
    field("Conversation",select(threads.map(t=>[t.id,NotebookMath.line(t.title)]),thread.id,choose)),
    plan.refused ? status("Steps unavailable · "+ui.reason(plan.refused),"bad") :
      notebookPlanSteps(ui,plan,thread.id),
    edit,row(status(liveBridge ? "Private · Live agent" : "Private · Local model"),
      liveBridge ? button("Send to live agent",async()=>{
        const text=edit.value.trim();
        if (!text && !thread.fork_selection) { notify("No selection or plan","warn"); return; }
        await sendHandoff(thread.fork_selection || null, text);
      },"quiet") : null,
      button("Open chat",()=>openTurn(thread.id,null),"quiet"))));
  if (workflowPart) root.append(workflowPart);

  const parent=threads.find(t=>t.id===thread.parent_id);
  const current=branch.base_revision===project.revision;
  const lineage=card(parent ? "Branch origin":"Starting point",
    row(current ? status("Current notebook") : status("Notebook changed since","warn"),
      current ? null : detail("Revisions",{started:branch.base_revision,now:project.revision})));
  if (parent) {
    const common=branch.parent_turn_id;
    lineage.append(row(button(NotebookMath.line(parent.title),()=>openTurn(parent.id,common),"quiet"),
      status(common ? "From a turn" : "From selection")));
    if (thread.fork_selection) {
      lineage.append(h("blockquote",{},NotebookQuote.shown(h,thread.fork_selection)));
      if (liveBridge) {
        lineage.append(row(button("Send to live agent",()=>sendHandoff(thread.fork_selection),"quiet")));
      }
    }
    const siblings=threads.filter(other=>other.id!==thread.id && other.parent_id===parent.id &&
      other.parent_turn_id===common && (common ||
        JSON.stringify(other.fork_selection)===JSON.stringify(thread.fork_selection)));
    if (siblings.length) lineage.append(h("div",{class:"list"},
      ...siblings.map(other=>button(other.title,()=>choose(other.id),"item"))));
  }
  if (branch.limited) lineage.append(status("Recent items only","warn"));
  root.append(lineage);

  const files=(title,items)=>{
    if (!items.length) return;
    root.append(card(title,...items.map(item=>{
      const check=status("");
      return h("div",{class:"item stack"},
        h("strong",{},item.path),row(check,
          button("Compare on disk",async()=>{
            try {
              const now=await call("files/check",{path:item.path});
              check.textContent=now.digest===item.sha256 ? "Same revision" : "Changed on disk";
            } catch {check.textContent="File unavailable";}
          },"quiet"),
          liveBridge ? button("Send to live agent",async()=>{
            const source=await call("files/read",{path:item.path});
            if (source.digest!==item.sha256) {
              check.textContent="Changed on disk";
              notify("File changed on disk","warn");
              return;
            }
            const excerpt=source.text.slice(0,16000);
            if (!excerpt.trim()) { notify("File empty","warn"); return; }
            await sendHandoff({
              kind:"source",target_id:item.path,revision:project.revision,
              excerpt,start:0,filters:{sha256:item.sha256}
            });
          },"quiet") : null),
        detail("Source receipt",item));
    })));
  };
  files("Shared file revisions",branch.shared_files);
  files("Files used here",branch.local_files);

  const changes=card("Changes in this thread");
  root.append(changes);
  if (!branch.proposals.length) {
    changes.append(status("No proposed edits"));
    return;
  }
  const proposals=(await call("review/list")).proposals;
  for (const reference of branch.proposals) {
    const proposal=proposals.find(item=>item.id===reference.proposal_id);
    const groups=proposal?.groups.filter(group=>group.citations.includes("turn:"+reference.turn_id)) || [];
    if (!groups.length) {
      changes.append(status("Proposal unavailable","warn"));
      continue;
    }
    changes.append(h("div",{class:"item stack"},...groups.map(group=>
      row(status(group.state[0].toUpperCase()+group.state.slice(1).replaceAll("_"," "),group.state==="accepted"?"good":""),
        ...group.edits.map(edit=>h("strong",{},edit.kind==="file" ? edit.target : "Notebook block")))),
      row(button("Open turn",()=>openTurn(thread.id,reference.turn_id),"quiet"),
        button("Review edit",()=>show("review",{proposal_id:proposal.id,promotion:null})))));
  }
});
