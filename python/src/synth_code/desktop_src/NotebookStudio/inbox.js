"use strict";

const NotebookAttentionUI = (() => {
  const BUCKETS = ["all", "needs_you", "running", "queued", "recent_done"];
  const INPUT_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);

  function headerMetrics(summary) {
    const counts = summary?.counts || {};
    const needs = Number(counts.needs_you || 0);
    const running = Number(counts.running || 0);
    const queued = Number(counts.queued || 0);
    const done = Number(counts.recent_done || 0);
    return [
      { key: "needs_you", label: "Needs you " + needs, count: needs, tone: needs > 0 ? "warn" : "good" },
      { key: "running", label: "Running " + running, count: running, tone: running > 0 ? "good" : "muted" },
      { key: "queued", label: "Queued " + queued, count: queued, tone: "muted" },
      { key: "recent_done", label: "Done " + done, count: done, tone: "muted" },
    ];
  }

  function orderedQuickItems(summary, bucket = "all", limit = 9) {
    const buckets = summary?.buckets || {};
    const active = BUCKETS.includes(bucket) ? bucket : "all";
    const list = active === "all"
      ? [...(buckets.needs_you || []), ...(buckets.running || []), ...(buckets.queued || [])]
      : [...(buckets[active] || [])];
    return list.slice(0, Math.max(0, limit)).map((item, idx) => ({
      ...item,
      quickKey: String(idx + 1),
    }));
  }

  function resolveQuickKey(event, items) {
    if (!event || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return null;
    const tag = String(event.target?.tagName || "").toUpperCase();
    if (INPUT_TAGS.has(tag) || event.target?.isContentEditable) return null;
    const key = String(event.key || "");
    if (!/^[1-9]$/.test(key)) return null;
    const index = Number(key) - 1;
    return Array.isArray(items) && index < items.length ? items[index] : null;
  }

  function resolveJump(item, currentProjectId) {
    if (!item) return null;
    if (item.project_id && currentProjectId && item.project_id !== currentProjectId) {
      if (item.thread_id) {
        return { mode: "recent_thread", projectId: item.project_id, threadId: item.thread_id };
      }
      return { mode: "recent_inbox", projectId: item.project_id };
    }
    return { mode: "show", panel: item.target_panel || "inbox", patch: item.target_patch || {} };
  }

  return { BUCKETS, headerMetrics, orderedQuickItems, resolveQuickKey, resolveJump };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookAttentionUI = NotebookAttentionUI;
}

if (typeof Studio !== "undefined") {
Studio.register('inbox', async function render(ui) {
  const {root,state,selection,project,call,h,button,field,input,row,card,status,detail,show,refresh} = ui;
  if (!project) {
    root.append(status("No project"));
    return;
  }
  const allProjects = state.allProjects !== false;
  const [listing,summary,paused,recent,attention] = await Promise.all([
    call("threads/list", {all_projects:allProjects}),
    call("project/decisions", {all_projects:allProjects}),
    call("threads/paused_groups"),
    ui.recentProjects(),
    call("attention/summary", {all_projects:allProjects}),
  ]);
  const {threads:inbox,delegated:local,edits,elsewhere,pending_count:total}=summary;
  const threads = listing.threads || [];
  const decisions = inbox.decisions || [];
  const delegated = local.reviews.filter(entry => entry.decision === "pending");
  const decideLocal = async (item,decision) => {
    await call("access/review/decide",{event_id:item.event_id, agent_id:item.agent_id, decision});
    await ui.changed();
  };
  const otherThread = (projectID,threadID) => {
    const matches = recent.filter(item => item.id === projectID);
    if (matches.length !== 1) return status("Project unavailable","warn");
    return button("Open in "+matches[0].title,()=>ui.recentThread(projectID,threadID),"quiet");
  };
  const selectedThread = threads.find(thread => thread.id === state.threadID && thread.project_id === project.id);
  const current = selectedThread ? await call("threads/get",{thread_id:selectedThread.id}) : null;
  const label = (text) => String(text || "").replaceAll("_"," ").replace(/^./,first=>first.toUpperCase());
  // A message to a running answer is sent and delivered; a task runs until it has an answer.
  const turnState = turn => {
    if (turn.state==="failed") return turn.error==="cancelled" ? "Cancelled" : turn.error ? "Failed · "+ui.reason(turn.error) : "Failed";
    if (turn.mode==="steer" && turn.state!=="queued") return turn.state==="claimed" ? "Sending" : "Delivered";
    return ({claimed:"Running",delivered:"Running",completed:"Finished"})[turn.state] || label(turn.state);
  };
  const mode = (thread) => thread.paused ? "Paused" :
    (thread.turn_counts?.claimed || thread.turn_counts?.delivered) ? "Running" :
    thread.turn_counts?.queued ? "Queued" : "Idle";
  const tone = (value) => value === "Running" ? "good" :
    value === "Failed" || value === "failed" ? "bad" : ["Idle","Queued","queued","completed"].includes(value) ? "" : "warn";

  async function openThread(threadID) {
    state.threadID = threadID;
    state.editingTurn = null;
    state.fork = null;
    state.toThread = true;
    await refresh();
  }
  async function createThread() {
    const title = (state.newTitle || "").trim();
    if (!title) return ui.notice("No title","warn");
    const result = await call("threads/create", {title, analyst:(state.newAnalyst || "").trim() || null});
    state.newTitle = "";
    state.newAnalyst = "";
    await openThread(result.thread.id);
  }
  const pausePreview = state.pausePreview;
  const activeBucket = state.attentionBucket || "all";
  const attentionMetrics = NotebookAttentionUI.headerMetrics(attention);
  const quickItems = NotebookAttentionUI.orderedQuickItems(attention, activeBucket, 9);
  const jumpAttention = async item => {
    const dest = NotebookAttentionUI.resolveJump(item, project.id);
    if (!dest) return;
    if (dest.mode === "recent_thread") return ui.recentThread(dest.projectId, dest.threadId);
    if (dest.mode === "recent_inbox") return ui.recentInbox(dest.projectId);
    return show(dest.panel, dest.patch);
  };
  const attentionStrip = h("section", {
    class: "card attention-strip",
    tabindex: "0",
    "aria-label": "Attention inbox",
  });
  root.addEventListener("keydown", ev => {
    const picked = NotebookAttentionUI.resolveQuickKey(ev, quickItems);
    if (!picked) return;
    ev.preventDefault();
    void ui.action(() => jumpAttention(picked));
  });
  // A decision is shown once, under "Needs you", with its number there; the rest is listed here.
  const numbered = new Map(quickItems.map(item => [item.id, item.quickKey]));
  const quickKey = id => numbered.has(id) ? h("span", { class: "kbd" }, numbered.get(id)) : null;
  const cards = Array.isArray(attention?.cards) ? attention.cards : [];
  const hasCards = cards.length > 0 && typeof NotebookDecisionCards !== "undefined";
  const cardIds = new Set(hasCards ? cards.map(item => item.id) : []);
  const decided = id => cardIds.has(id)
    || (id.startsWith("proposal:") ? edits.some(item => "proposal:" + item.proposal_id === id)
      : id.startsWith("decision:") ? decisions.some(item => "decision:" + item.id === id)
      : id.startsWith("access:") && delegated.some(item => "access:" + item.event_id === id));
  const others = quickItems.filter(item => !decided(item.id));
  const stateOf = item => item.kind === "errored" && item.status_label.startsWith("Failed · ")
    ? "Failed · " + ui.reason(item.status_label.slice(9).replaceAll(" ", "_")) : item.status_label;
  const metricButtons = attentionMetrics.map(m => {
    const selected = activeBucket === m.key;
    const b = button(m.label, async () => {
      state.attentionBucket = selected ? "all" : m.key;
      await refresh();
    }, "quiet attention-pill " + m.tone + (selected ? " selected" : ""));
    b.setAttribute("data-bucket", m.key);
    b.setAttribute("aria-pressed", String(selected));
    return b;
  });
  const queuePaused = Boolean(attention?.queue_paused);
  attentionStrip.append(...[
    row(
      ...metricButtons,
      h("span", { class: "grow" }),
      queuePaused
        ? button("Resume", async () => {
          await call("attention/resume_queue", { all_projects: allProjects });
          await ui.changed();
        })
        : button("Pause queue", async () => {
          await call("attention/pause_queue", { all_projects: allProjects });
          await ui.changed();
        }, "quiet")
    ),
    attention?.jobs_incomplete ? status("Jobs incomplete", "warn") : null
  ].filter(Boolean));
  const activity = others.length ? card("Activity",
      h("div", { class: "list attention-list" }, ...others.map(item =>
        h("div", { class: "row attention-item", "data-attention-id": item.id, "data-kind": item.kind },
          h("span", { class: "kbd" }, item.quickKey),
          h("span", { class: "pill " + item.tone }, stateOf(item)),
          h("span", { class: "grow attention-title" }, NotebookMath.brief(h, item.title)),
          item.can_cancel && item.turn_id
            ? button("Cancel", async () => {
              await call("attention/cancel_queued", { turn_id: item.turn_id, all_projects: allProjects });
              await ui.changed();
            }, "quiet")
            : null,
          button(item.kind === "pending_proposal" ? "Review" : "Open", () => jumpAttention(item), "quiet")
        )))) : null;
  const first = h("div", { class: "stack waiting" });
  root.append(attentionStrip, first);

  root.append(card("Threads",
    row(status(threads.length + (threads.length===1?" thread":" threads")),status(total + " pending",
      total ? "warn" : "good"),
      button("Refresh", async()=>await refresh(),"quiet")),
    row(button(allProjects ? "All projects ✓" : "Current project ✓", async()=>{
      state.allProjects = !allProjects;
      state.pausePreview = null;
      await refresh();
    }, "quiet"),
    button("Pause all…", async()=>{
      state.pausePreview = await call("threads/pause_preview",{all_projects:allProjects});
      await refresh();
    }),
    ),
    paused.groups.map(group => row(
      status(group.held+" held · "+(group.all_projects?"All projects":"This project")),
      button("Resume paused", async()=>{
        state.resume = await call("threads/resume",{pause_id:group.pause_id});
        await ui.changed();
      }))),
    state.resume && row(status((state.resume.resumed || []).length + " resumed","good"),
      status((state.resume.preserved || []).length + " preserved"))
  ));
  if (pausePreview) {
    root.append(card("Pause preview",
      row(status((pausePreview.targets || []).length + " dispatch queues"),
        status((pausePreview.continuing || []).length + " continuing","warn")),
      pausePreview.incomplete && status("Some jobs unavailable","warn"),
      (pausePreview.continuing || []).map(entry=>{
        const thread=threads.find(t=>t.id===entry.thread_id);
        const id=entry.project_id || thread?.project_id;
        const title=id===project.id ? project.title : recent.find(p=>p.id===id)?.title || "Other project";
        return row(h("strong",{},entry.kind || thread?.title || "Agent turn"),status(title),
          status(turnState({state:entry.state}),"warn"));
      }),
      status("Outside pause · "+(pausePreview.unsupported_controls || []).map(label).join(", ")),
      row(button("Pause", async()=>{
        await call("threads/pause",{preview_id:pausePreview.preview_id});
        state.pausePreview = null;
        state.resume = null;
        await ui.changed();
      },"primary"), button("Cancel",async()=>{state.pausePreview=null;await refresh();},"quiet"))
    ));
  }

  const groups = inbox.groups || [];
  const localEdits=edits.reduce((count,item)=>count+item.pending_count,0);
  const blockTitle=id=>NotebookMath.line(project.pages.flatMap(p=>p.blocks).find(b=>b.id===id)?.text).slice(0,96);
  // What waits for a decision comes first, then what is under way.
  const cardOptions = { quickKey, openThread, recentThread: ui.recentThread, recentInbox: ui.recentInbox };
  const needs = card("Needs you",
    hasCards ? NotebookDecisionCards.render(ui, cards, cardOptions) : null,
    !hasCards ? edits.map(item=>h("div",{class:"item stack"},
      row(quickKey("proposal:"+item.proposal_id),status(item.interrupted ? "Interrupted edit" : "Proposed edit","warn"),
        h("strong",{},item.author),status(project.title)),
      h("div",{},item.kind==="file" ? item.target :
        item.kind==="promote" ? "Notebook promotion" : blockTitle(item.target) || "Notebook block"),
      row(status(item.pending_count+" pending"),
        button("Review changes",()=>show("review",{proposal_id:item.proposal_id,promotion:null}))))) : null,
    summary.edit_count>localEdits ? button("All changes",()=>show("review",{promotion:null})) : null,
    Object.entries(elsewhere).map(([id,count])=>{
      const matches=recent.filter(project=>project.id===id);
      return row(status(count+" pending","warn"),matches.length===1 ?
        button("Open in "+matches[0].title,()=>ui.recentInbox(id),"quiet") : status("Project unavailable","warn"));
    }),
    !hasCards ? delegated.map(item=>h("div",{class:"item stack"},
      row(quickKey("access:"+item.event_id),status(item.kind==="complete" ? "Scratchpad finding" : label(item.kind),"warn"),
        h("strong",{},item.agent_name),status(project.title)),
      h("blockquote",{},item.payload.text),
      item.payload.evidence?.length ? detail("Evidence",item.payload.evidence) : null,
      row(item.kind==="complete"
        ? button("Open scratchpad",()=>show("access",{tab:"scratch",scratchID:item.payload.target}))
        : button("Review details",()=>show("access",{tab:"inbox",offset:0})),
        button("Acknowledge",()=>decideLocal(item,"acknowledged"),"quiet"),
        button("Dismiss",()=>decideLocal(item,"dismissed"),"quiet")))) : null,
    (summary.view_requests || []).map(item=>h("div",{class:"item"},row(status("Run request","warn"),
      h("strong",{},item.agent_name),h("span",{class:"grow"},blockTitle(item.view_id) || "View"),
      button("Review",()=>show("views",{viewID:item.view_id,plan:null}))))),
    local.pending_count > delegated.length ?
      button("All local reviews",()=>show("access",{tab:"inbox",offset:0})) : null,
    hasCards ? null : total === 0 ? status("No pending decisions", "good") :
      h("div",{class:"list"}, ...groups.map(group =>
        h("div",{class:"item"},
          row(h("strong",{class:"grow"},group.thread_title),status(group.pending_count + " pending","warn")),
          h("div",{class:"stack"}, ...decisions.filter(d => group.decision_ids.includes(d.id)).map(decision =>
            h("div",{class:"item"},
              row(quickKey("decision:"+decision.id),h("span",{class:"grow"},decision.description)),
              decision.citations?.length > 0 && detail("Evidence",decision.citations),
              decision.project_id === project.id ? row(
                button("Open thread",async()=>await openThread(decision.thread_id),"quiet"),
                decision.citations?.[0]?.proposal_id ? button("Review edit",()=>show("review",{
                  promotion:null,proposal_id:decision.citations[0].proposal_id})) : null,
                button("Acknowledge",async()=>{await call("threads/decide",{decision_id:decision.id,decision:"accept"});await ui.changed();}),
                button("Dismiss",async()=>{await call("threads/decide",{decision_id:decision.id,decision:"reject"});await ui.changed();},"quiet")
              ) : otherThread(decision.project_id,decision.thread_id)
            )))
        )))
  );
  first.append(needs, ...(activity ? [activity] : []));

  const byProject = new Map();
  threads.forEach(thread=>{
    if(!byProject.has(thread.project_id)) byProject.set(thread.project_id,[]);
    byProject.get(thread.project_id).push(thread);
  });
  for (const [projectID,group] of byProject) {
    const local = projectID === project.id;
    const children = new Map();
    const ids = new Set(group.map(t=>t.id));
    for (const thread of group) {
      const parent = ids.has(thread.parent_id) ? thread.parent_id : null;
      if(!children.has(parent)) children.set(parent,[]);
      children.get(parent).push(thread);
    }
    function threadRows(parent, seen=new Set()) {
      return (children.get(parent) || []).map(thread=>{
        if(seen.has(thread.id)) return null;
        const nested = children.get(thread.id) || [];
        const open = state.expanded?.[thread.id] !== false;
        const fold = nested.length>0 && button(open?"▾":"▸",async()=>{
          state.expanded ??= {};
          state.expanded[thread.id]=!open;
          await refresh();
        },"quiet");
        if (fold) {
          fold.setAttribute("aria-label","Forks of "+thread.title);
          fold.setAttribute("aria-expanded",String(open));
        }
        return h("div",{class:"item" + (thread.id===state.threadID ? " selected" : "")},
          row(fold,
          h("strong",{class:"grow"},NotebookMath.brief(h,thread.title)),
          status(mode(thread),tone(mode(thread)))),
          row(thread.analyst && status(thread.analyst), thread.parent_id && status("Fork"),
            thread.turn_counts?.queued > 0 && status(thread.turn_counts.queued + " queued"),
            local ? button("Open",async()=>await openThread(thread.id),"quiet") : otherThread(projectID,thread.id)),
          nested.length>0 && open && h("div",{class:"list"},...threadRows(thread.id,new Set([...seen,thread.id])))
        );
      });
    }
    root.append(card(local ? project.title : (recent.find(p=>p.id===projectID)?.title || "Other project"),
      h("div",{class:"list"},...threadRows(null))
    ));
  }

  root.append(NotebookParts.part(ui,"thread","New thread","",
    field("Title",input(state.newTitle || "","",value=>{state.newTitle=value;})),
    field("Analyst",input(state.newAnalyst || "","",value=>{state.newAnalyst=value;})),
    button("Create",createThread,"primary")
  ));
  if (!current) return;

  if (state.revealEdit) ui.onMount(()=>{
    delete state.revealEdit;
    const editor=root.querySelector('textarea[aria-label="Queued message"]');
    editor?.focus();
    editor?.scrollIntoView({block:"center"});
  });
  const thread = current.thread;
  const busy = current.turns.some(turn=>turn.mode==="queue" && turn.state==="delivered");
  const opened = card(NotebookMath.line(thread.title),
    row(status(mode(selectedThread),tone(mode(selectedThread))),
      button("Open chat",async()=>show('ask',{thread_id:thread.id}),state.fork || state.editingTurn || pausePreview ? "" : "primary"),
      button("Plan",()=>show("plan",{threadID:thread.id}),"quiet"),
      button(thread.manual_pause?"Clear manual pause":"Pause thread",async()=>{
        await call("threads/set_paused",{thread_id:thread.id,paused:!thread.manual_pause});
        await refresh();
      },"quiet"),thread.pause_id && status("Group pause","warn")),
    row(button("Queue next",()=>show("ask",{thread_id:thread.id,mode:"queue",plan:null,
      pendingTurn:null,focusComposer:true})),
    thread.supports_steer && busy && h("button",{onclick:()=>show("ask",{
      thread_id:thread.id,mode:"steer",plan:null,pendingTurn:null,focusComposer:true})},"Steer now"),
    selection?.blockID && selection.projectID===project.id && button("Fork selection…",async()=>{
      state.fork={selection:{kind:"block",revision:selection.revision,target_id:selection.blockID,
        excerpt:selection.text}};
      state.forkTitle="";await refresh();
    },"quiet")),
    thread.parent_turn_id && status("Forked from a turn"),
    thread.fork_selection && detail("Fork selection",thread.fork_selection)
  );
  root.append(opened);
  // The thread stands below the lists, so opening one goes to it.
  if (state.toThread) ui.onMount(()=>{
    delete state.toThread;
    opened.scrollIntoView({block:"start"});
    opened.querySelector("button")?.focus({preventScroll:true});
  });

  if (state.fork) {
    root.append(card("Fork",
      field("Branch title",input(state.forkTitle || "","",value=>{state.forkTitle=value;})),
      state.fork.selection && detail("Selection",state.fork.selection.excerpt),
      row(button("Create fork",async()=>{
        if (!(state.forkTitle||"").trim()) return ui.notice("No title","warn");
        const result=await call("threads/fork",{thread_id:thread.id,title:state.forkTitle,...state.fork});
        await openThread(result.thread.id);
      },"primary"),button("Cancel",async()=>{state.fork=null;await refresh();},"quiet"))
    ));
  }
  root.append(card("Turns",
    current.turns.length===0 ? status("No turns") : h("div",{class:"list"},...current.turns.map(turn=>
      h("div",{class:"item"},
        row(["claimed","delivered"].includes(turn.state) && turn.started_at ?
          NotebookParts.elapsed(status,"Running",turn.started_at*1000,()=>true,"good") : status(turnState(turn),turn.state==="failed" ? turn.error==="cancelled" ? "" : "bad" : turnState(turn)==="Running" ? "good" : ""),status(turn.mode==="steer"?"Steer":"Task"),
          turn.selection && status("Linked selection")),
        h("div",{class:"turn-request"},NotebookMath.prose(h,turn.instruction,NotebookMath.saidBefore(current.turns,turn))),
        turn.answer && NotebookMath.prose(h,turn.answer,NotebookMath.saidBefore(current.turns,turn,true)),
        turn.selection && detail("Selection",turn.selection),
        turn.citations?.length>0 && detail("Citations",turn.citations),
        turn.state==="queued" && (state.editingTurn===turn.id ?
          h("div",{class:"stack"},
            input(state.editText || "","Queued message",value=>{state.editText=value;},true),
            row(button("Save",async()=>{
              await call("threads/edit",{turn_id:turn.id,instruction:state.editText});
              state.editingTurn=null;await refresh();
            },"primary"),button("Cancel",async()=>{state.editingTurn=null;await refresh();},"quiet")))
          : row(button("Edit",async()=>{state.editingTurn=turn.id;state.editText=turn.instruction;await refresh();},"quiet"),
            button("Cancel queued",async()=>{await call("threads/cancel",{turn_id:turn.id});await refresh();},"danger"))),
        turn.state==="completed" && row(button("Fork…",async()=>{
          state.fork={turn_id:turn.id};state.forkTitle="";await refresh();
        },"quiet"),button("Request review",async()=>{
          await call("threads/review",{turn_id:turn.id,description:"Review completed answer"});
          await refresh();
        },"quiet"))
      )))
  ));
});
}
