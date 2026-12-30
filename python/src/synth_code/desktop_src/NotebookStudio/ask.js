"use strict";

Studio.register("ask", async function render(ui) {
  const {root,state,selection,project,call,h,row,button,input,select,field,card,status,
    detail,ask,show,refresh,changed,uid,notice,position} = ui;
  const {menu,popover,elapsed} = NotebookParts;
  const inAgents = position === "agents";
  const listing = await call("threads/list");
  const threads = listing.threads.slice().reverse();
  if (state.thread_id === undefined) {
    const last = await ui.loadDraft("last-thread");
    state.thread_id = last==="new" ? null : threads.find(t => t.id === last)?.id || threads[0]?.id || null;
  }
  const current = threads.find(t => t.id === state.thread_id);
  const conversation = current ? await call("threads/get",{thread_id:current.id}) : null;
  if (current?.reviewed_question || conversation?.thread.reviewed_question)
    return NotebookQuestions.thread(ui, current, threads);
  const [tools, inbox] = await Promise.all([call("tools/status"), call("threads/inbox")]);
  const draftKey = "composer-" + (current?.id || "new");
  const queued = conversation?.turns.find(item => item.id===state.pendingTurn && item.state==="queued");
  const latest = conversation?.turns.findLast(item => item.state==="completed");
  if (state.pendingTurn && !queued) {
    Object.assign(state,{pendingTurn:null,plan:null,mode:"queue",queuedOptions:null});
  }
  const sending = state.sendingByThread ||= {};
  const active = conversation?.turns.find(item => item.mode==="queue" && item.state==="delivered");
  if (state.key !== draftKey) {
    state.plan = null;
    state.staleQuote = null;
    const saved = await ui.loadDraft(draftKey);
    const attachment = await ui.loadDraft("quote-"+draftKey);
    if (!ui.active()) return;
    state.key = draftKey;
    state.instruction = state.instruction ?? saved ?? "";
    if (!state.context && attachment) {
      try {
        const previous=JSON.parse(attachment);
        const restored=await call("agent/selection",{context:previous,restoring:true});
        if (!ui.active()) return;
        state.context=restored.selection;
        state.staleQuote=null;
      } catch {
        state.staleQuote="Attachment changed or unavailable";
        state.context=null;
      }
    }
  }
  if (state.addition) {
    // Words another page prepared join what the person already wrote.
    state.instruction=[state.instruction?.trim(),state.addition].filter(Boolean).join("\n\n");
    Object.assign(state,{addition:null,focusComposer:true});
    await ui.saveDraft(draftKey,state.instruction);
  }
  if (state.context && !state.pendingTurn && !state.plan) {
    const selected=state.context;
    const isNewContext=state.checkedQuote!==selected;
    if (isNewContext && state.researchAction?.prefilled) state.researchAction=null;
    try {
      const checked=await call("agent/selection",{context:selected,restoring:!isNewContext});
      if (!ui.active() || state.context!==selected) return;
      state.context=checked.selection;
      state.checkedQuote=checked.selection;
      state.staleQuote=null;
      await ui.saveDraft("quote-"+draftKey,JSON.stringify(checked.selection));
    } catch {
      if (ui.active()) {
        state.staleQuote="Attachment changed or unavailable";
        state.researchAction=null;
      }
    }
  }
  const actionMatchesContext = (act, ctx) => !!act && !!ctx &&
    act.target_id===ctx.target_id && act.revision===ctx.revision &&
    (act.start == null || act.start===ctx.start) &&
    (act.end == null || act.end===ctx.end);
  if (state.researchAction && !actionMatchesContext(state.researchAction, state.context)) {
    state.researchAction=null;
  }
  if (state.researchAction && !state.researchAction.prefilled && !state.staleQuote) {
    if (state.researchAction.prompt_template && !state.instruction) {
      state.instruction=state.researchAction.prompt_template;
    }
    state.researchAction={...state.researchAction,prefilled:true};
    await ui.saveDraft(draftKey,state.instruction || "");
    if (!ui.active()) return;
  }
  const mapCommandIntent = (rawIntent, ctx, isRestricted) => {
    if (isRestricted) return "answer";
    if (rawIntent==="propose") {
      return ["source","block","theorem"].includes(ctx?.kind) ? "edit" : "answer";
    }
    return rawIntent || "answer";
  };
  const save = value => ui.saveDraft(draftKey,value);
  const reset = async thread_id => {
    await save(state.instruction || "");
    Object.assign(state,{thread_id, instruction:undefined, context:null, intent:"answer",plan:null,includeHistory:false,
      pendingTurn:null, follow:false, mode:"queue", key:null, researchAction:null,
      contextDrawerOpen:false, contextAssembly:null, contextSelection:null, contextKey:null});
    await ui.saveDraft("last-thread",thread_id || "new");
    return refresh();
  };
  const threadState = t => {
    if (t.paused) return "Paused";
    if (t.turn_counts.delivered || t.turn_counts.claimed) return "Working";
    if (t.turn_counts.queued) return "Queued";
    if (inbox.groups.some(group => group.thread_id===t.id)) return "Review";
    return t.turn_counts.failed ? "Failed":"";
  };
  if (inAgents && ui.active()) {
    await ui.syncTree(threads.slice(0,256).map(t=>({
      id:t.id,parent:t.parent_id || null,title:t.title,state:threadState(t)
    })),current?.id || null);
    if (!ui.active()) return;
  }
  const transcript = h("article",{class:"dialogue","aria-label":"Conversation"});
  root.append(transcript);
  const threadPicker = select([["","New thread"],...threads.map(t=>[t.id,NotebookMath.line(t.title)])],current?.id||"",
    value=>reset(value || null));
  threadPicker.setAttribute("aria-label","Conversation");
  const head = h("div",{class:"row conversation-head"},threadPicker,
    button("＋",()=>reset(null),"quiet icon"));
  head.children[1].setAttribute("aria-label","New thread");
  transcript.append(head);
  if (current?.parent_id) {
    const parent=threads.find(t=>t.id===current.parent_id);
    if (parent) transcript.append(row(button("↳  "+NotebookMath.line(parent.title),async()=>{
      state.focusTurn=current.parent_turn_id;
      await reset(parent.id);
    },"quiet"),status(current.parent_turn_id ? "Turn "+current.parent_turn_id.slice(0,8) : "From selection"),
      button("Branch details",()=>show("plan",{threadID:current.id}),"quiet"),
      current.fork_selection && !state.context && !queued ?
        button("Quote origin",()=>attach(current.fork_selection),"quiet") : null));
  }
  const history=h("div",{class:"turns"});
  transcript.append(history);
  // Anchor the reading position to a turn. A window resize can change every
  // line break between that turn and the beginning of the conversation.
  if (inAgents && conversation?.turns.length) {
    const key="transcript-"+current.id;
    const saved=await ui.loadDraft(key);
    let position;
    try { position=JSON.parse(saved); } catch { position=null; }
    ui.onMount(()=>{
      const anchors=Array.from(history.querySelectorAll("[data-turn]"));
      const top=node=>node.getBoundingClientRect().top-history.getBoundingClientRect().top;
      const anchor=anchors.find(node=>node.dataset.turn===position?.turn);
      if (!state.focusTurn) {
        if (!state.follow && anchor && Number.isFinite(position.offset)) {
          history.scrollTop+=top(anchor)-position.offset;
        } else {
          history.scrollTop=history.scrollHeight;
        }
      }
      let last=saved;
      const remember=()=>{
        if (!ui.active() || !history.isConnected) return;
        const latest=history.scrollHeight-history.clientHeight-history.scrollTop<=3;
        let low=0, high=anchors.length;
        while (!latest && low+1<high) {
          const middle=Math.floor((low+high)/2);
          if (top(anchors[middle])<=1) low=middle;
          else high=middle;
        }
        const first=latest ? null : anchors[low];
        const value=first ? JSON.stringify({turn:first.dataset.turn,offset:top(first)}) : "";
        if (last===value) return;
        last=value;
        void ui.action(()=>ui.saveDraft(key,value));
      };
      history.addEventListener("scroll",remember,{passive:true});
      if (state.follow) remember();
    });
  }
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
  // What was sent leaves the composer. Words typed since then stay, and so does another quote.
  const clearSent = async (key, words, context) => {
    const left = text => {
      const now = (text || "").trimStart(), said = (words || "").trim(), rest = now.slice(said.length);
      return now.startsWith(said) && (!rest || /^\s/.test(rest)) ? rest.trimStart() : text || "";
    };
    if (state.key !== key) return Promise.all([ui.saveDraft(key, left(await ui.loadDraft(key))), ui.saveDraft("quote-"+key, "")]);
    state.instruction = left(state.instruction);
    const box = root.querySelector?.("textarea[data-composer]");
    if (box && !box.readOnly) box.value = state.instruction;
    if (JSON.stringify(state.context || null) !== JSON.stringify(context || null)) return ui.saveDraft(key, state.instruction);
    Object.assign(state, {context:null,intent:"answer",includeHistory:false,researchAction:null,
      contextAssembly:null,contextSelection:null,contextDrawerOpen:false});
    return Promise.all([ui.saveDraft(key, state.instruction), ui.saveDraft("quote-"+key, "")]);
  };
  const sendToLiveAgent = async (selected, instructionText, intentValue, threadIdValue) => {
    if (!liveBridge) {
      notice("Live agent unavailable", "warn");
      return;
    }
    const restrictedSelection = !!selected?.filters?.lookup_grant;
    const resolvedIntent = mapCommandIntent(intentValue, selected, restrictedSelection);
    const payload = {
      context: selected || null,
      intent: resolvedIntent
    };
    if (instructionText && instructionText.trim()) payload.instruction = instructionText;
    if (threadIdValue) payload.thread_id = threadIdValue;
    if (state.contextSelection) payload.context_selection = state.contextSelection;
    const handoff = await call("agent/handoff_context", payload);
    if (!ui.active()) return;
    await liveBridge(handoff);
    if (state.key === draftKey) state.plan = null;
    await clearSent(draftKey, instructionText, selected);
    notice(selected?.kind === "trial" ? "Added to chat draft" : "Sent to live agent", "good");
    return ui.active() ? refresh() : null;
  };
  const who=current?.analyst || state.analyst || "Analyst";
  if (!conversation?.turns.length) {
    history.append(h("div",{class:"intro"},
      row(button("Open notebook",()=>ui.switchMode("notebook")),
        button("Browse files",()=>show("source")),
        button("Scratchpad",()=>show("access",{tab:"scratch"})))));
  }
  const attach = async context => {
    Object.assign(state,{context,plan:null,pendingTurn:null,intent:"answer",staleQuote:null,researchAction:null,
      contextAssembly:null,contextSelection:null,contextKey:null});
    await ui.saveDraft("quote-"+draftKey,"");
    return refresh();
  };
  const jump = context => {
    if (context.kind==="block") {
      const p = project.pages.find(p=>p.blocks.some(b=>b.id===context.target_id));
      if (p) return ui.navigate(p.id,context.target_id);
      return notice("Source unavailable");
    }
    if (["theorem","source"].includes(context.kind)) return show("source",
      {path:context.target_id,...(context.filters?.line ? {line:context.filters.line} : {})});
    if (context.kind==="scratch") return show("access",{tab:"scratch",scratchID:context.target_id});
    if (context.kind==="plot") return show("experiment",{
      restorePlot:{...context.filters,action_id:context.target_id},reveal:"plot"});
    if (context.kind==="trial") return show("experiment",{
      restoreTrial:{...context.filters,path:context.target_id}});
    if (context.kind==="thread") return reset(context.target_id);
    if (context.kind==="view") return show("views",{viewID:context.target_id});
    throw new Error("Unknown quote kind");
  };
  const decision = (item,result) => button(result==="accept"?"Acknowledge":"Dismiss",async()=>{
    await call("threads/decide",{decision_id:item.id,decision:result});
    return changed();
  },"quiet");
  const toolLabels={notebook_search:"Searched",notebook_read_revision:"Read",notebook_backlinks:"Backlinks",
    notebook_scratch_read:"Read scratchpad",notebook_evidence_inspect:"Inspected",notebook_propose_edit:"Proposed edit"};
  const count = (n,word) => n+" "+word+(n===1 ? "" : "s");
  const noteName = id => {
    const block=project.pages.flatMap(p=>p.blocks).find(b=>b.id===id);
    return block ? NotebookMath.line(block.text.split("\n")[0]).slice(0,80) || "Empty note" : id;
  };
  // Every call the turn made, including one that was refused or belongs to a stopped turn.
  const activity = turn => {
    const calls=turn.tool_calls || [];
    if (!calls.length) return null;
    const refused=calls.filter(item=>item.outcome==="refused").length;
    return h("details",{class:"notebook-activity"},
      h("summary",{},"Notebook activity · "+calls.length+(refused ? " · "+refused+" refused" : "")),
      ...calls.map(item=>row(
        item.outcome==="refused" ? status("Refused","warn") : status(toolLabels[item.tool] || item.tool,"good"),
        h("span",{},[item.outcome==="refused" ? toolLabels[item.tool] || item.tool : null,
          item.query ? "“"+item.query+"”" : null, item.targets.map(noteName).join(", ") || null,
          item.code ? item.code.replace(/^notebook_(tool|mcp)_/,"").replaceAll("_"," ") : null,
        ].filter(Boolean).join(" · ")))));
  };
  // What a run used and returned, shown when it is asked for.
  const receipts = (turn,receipt) => {
    const box=h("div",{class:"stack receipts"},
      receipt.context_provenance?.length
        ? detail("Context provenance ("+receipt.context_provenance.length+")",receipt.context_provenance) : null,
      detail("Run receipt",turn.citations));
    box.hidden=!state.receipts?.[turn.id];
    return box;
  };
  const editAgain = turn => button("Edit again",()=>{
    Object.assign(state,{instruction:turn.instruction,plan:null,pendingTurn:null,mode:"queue",focusComposer:true});
    save(turn.instruction);
    return refresh();
  },"quiet");
  const failure = turn => !turn.error || turn.error==="cancelled" ? status("Cancelled")
    : status("Failed · "+(ui.reason ? ui.reason(turn.error) : turn.error.replaceAll("_"," ")),"bad");
  const say = turn => {
    const sel=turn.selection;
    const quote=sel ? h("details",{},h("summary",{},({block:"Notebook block",trial:"Trial",plot:"Plot",theorem:"Lean declaration",source:"File",
      thread:"Conversation",view:"View",scratch:"Scratchpad"})[sel.kind] || sel.kind),
      h("blockquote",{},NotebookQuote.shown(h,sel)),row(button("Open source",()=>jump(sel),"quiet"),
        button("Quote again",()=>attach(sel),"quiet")),sel.filters?detail("Filters",sel.filters):null) : null;
    const mine=h("div",{class:"bubble request"},quote,h("p",{},NotebookMath.inline(h,turn.instruction,NotebookMath.saidBefore(conversation.turns,turn))));
    mine.dataset.turn=turn.id;
    history.append(mine);
    if (state.focusTurn===turn.id) ui.onMount(()=>{
      state.focusTurn=null;
      mine.scrollIntoView({block:"center"});
    });
  };
  // A message to a running answer stands under the question it belongs to. It has no answer of its own.
  const message = turn => {
    say(turn);
    const waiting={queued:"Queued",claimed:"Sending",joined:"Delivered"}[turn.state];
    history.append(h("div",{class:"row message-state"},waiting ? status(waiting) : failure(turn),
      turn.state==="queued" ? button("Cancel",async()=>{
        await call("threads/cancel",{turn_id:turn.id}); await changed();
      },"quiet") : waiting ? null : editAgain(turn)));
  };
  for (const turn of (conversation?.turns || []).filter(item=>item.mode!=="steer")) {
    const sel=turn.selection;
    say(turn);
    conversation.turns.filter(item=>item.active_turn_id===turn.id).forEach(message);
    const response=h("div",{class:"response"});
    if (turn.state==="completed") {
      const receipt=turn.citations?.[0] || {};
      const pending=conversation.decisions.find(d=>d.turn_id===turn.id && d.state==="pending");
      const source="thread:"+current.id+"#"+turn.id;
      const promote=()=>show("review",{promotion:{source,text:turn.answer,author:who,
        citations:[source,...(sel?[sel.kind+":"+sel.target_id+"@"+sel.revision]:[])]}});
      const originLabel = receipt.runtime_target==="live_agent" ? "Live agent"
        : (receipt.destination ? (receipt.model ? receipt.destination+" · "+receipt.model : receipt.destination) : "Local model");
      response.append(...[row(h("strong",{},who),
        status(originLabel),
        pending?h("span",{class:"review-state"},status("Needs review","warn"),
          decision(pending,"accept"),decision(pending,"reject")):null),
        h("p",{class:"answer","data-from":JSON.stringify({kind:"conversation",conversation:current.id,message:turn.id,agent:who})},NotebookMath.inline(h,turn.answer,NotebookMath.saidBefore(conversation.turns,turn,true))),
        activity(turn) || (receipt.tool_offer==="offered" ? status("No notebook reads") : null),
        receipt.limit_reached ? status("Response reached the token limit","warn") : null,
        receipt.effect_refused?status("Edit held · "+receipt.effect_refused.replaceAll("_"," "),"warn"):null,
        receipt.scratch_id||receipt.proposal_id ? row(
          receipt.scratch_id?button("Open scratchpad",()=>show("access",{tab:"scratch",scratchID:receipt.scratch_id})):null,
          receipt.proposal_id?button("Review edit",()=>show("review",
            {promotion:null,proposal_id:receipt.proposal_id}),"primary"):null) : null,
        receipts(turn,receipt),
        h("div",{class:"row answer-actions"},
          sel?.filters?.lookup_grant ? status("Scoped answer") :
          button("Quote",()=>attach({kind:"thread",target_id:current.id,excerpt:turn.answer,
            revision:project.revision,filters:{turn_id:turn.id}}),"quiet"),
          button("Fork",async()=>{
            const branch=await call("threads/fork",{thread_id:current.id,turn_id:turn.id,
              title:("Branch · "+current.title).slice(0,220),analyst:who});
            await reset(branch.thread.id);
          },"quiet"),
          menu(ui,"Answer actions",[{label:"Promote",run:promote},
            {label:"Run receipt",run:()=>{
              const shown=state.receipts||={};
              shown[turn.id]=!shown[turn.id];
              return refresh();
            }}]))].filter(child => child != null));
    } else if (["claimed","delivered","queued"].includes(turn.state)) {
      response.append(row(turn.state!=="queued" && turn.started_at ?
        elapsed(status,"Running",turn.started_at*1000,()=>true,"good") : status(({queued:"Queued",claimed:"Sending",delivered:"Running"})[turn.state],turn.state==="queued" ? "" : "good"),
        turn.state==="queued"?button("Review & run",async()=>{
          state.pendingTurn=turn.id;
          state.mode=turn.mode;
          state.queuedOptions={intent:turn.preferences?.intent ?? "answer",
            includeHistory:turn.preferences?.include_history===true};
          state.plan=null; state.follow=true; return refresh();
        }):null,
        turn.state==="queued"?button("Edit",()=>{
          show("inbox",{threadID:current.id,editingTurn:turn.id,editText:turn.instruction,revealEdit:true});
        },"quiet"):null,
        button("Stop",async()=>{
          await call("agent/stop",{thread_id:current.id,turn_id:turn.id}); await changed();
        },"danger")), activity(turn) || "");
    } else response.append(row(failure(turn),editAgain(turn)),activity(turn) || "");
    history.append(response);
  }
  const composer = h("div",{class:"composer"});
  transcript.append(composer);
  const context = queued ? queued.selection : state.context;
  const restricted=!!context?.filters?.lookup_grant;
  const options=queued ? (state.queuedOptions ||= {}) : state;
  if (restricted) options.includeHistory=false;
  const currentContextKey=JSON.stringify([
    current?.id||"",context?.kind||"",context?.target_id||"",context?.revision||"",
    context?.start??null,context?.end??null,!!options.includeHistory,
    state.attachedExperiment||null,state.attachedLean||null,
  ]);
  if (state.contextKey && state.contextKey!==currentContextKey) {
    state.contextAssembly=null;
    state.contextSelection=null;
  }
  state.contextKey=currentContextKey;
  const loadContextAssembly = async (selectedIds = null) => {
    const req = {
      thread_id: current?.id || null,
      context: context || null,
      include_history: !!options.includeHistory,
    };
    if (Array.isArray(selectedIds)) req.selected_ids = selectedIds;
    if (state.attachedExperiment) req.experiment_context = state.attachedExperiment;
    if (state.attachedLean) req.lean_context = state.attachedLean;
    const report = await call("agent/preview_context_assembly", req);
    if (!ui.active()) return null;
    state.contextAssembly = report;
    state.contextSelection = {
      selected_ids: report.included_ids,
      assembly_digest: report.assembly_digest,
      ...(state.attachedExperiment ? { experiment_context: state.attachedExperiment } : {}),
      ...(state.attachedLean ? { lean_context: state.attachedLean } : {}),
    };
    return report;
  };
  const intents=[["answer","Reply"]];
  if (!restricted && ["source","block","theorem"].includes(context?.kind)) intents.push(["edit","Suggest edit"]);
  if (context?.kind==="scratch") intents.push(["scratch","Append to scratchpad"]);
  options.intent=mapCommandIntent(options.intent,context,restricted);
  if (!intents.some(([id])=>id===options.intent)) options.intent="answer";
  const sender=h("div",{class:"send"});
  sender.hidden=!!state.plan;
  const invalidate = () => {
    state.plan=null;
    sender.hidden=false;
    preview.replaceChildren();
  };
  const preview=h("div",{class:"preview"});
  if (state.staleQuote && !queued) {
    composer.append(row(status(state.staleQuote,"warn"),button("Remove",()=>attach(null),"quiet")));
  } else if (context) {
    const source = restricted ? "Granted search · "+context.filters.query :
      NotebookQuote.title(context,project);
    composer.append(h("div",{class:"attachment"},
      row(!queued && state.researchAction ? status(state.researchAction.title,"good") : null,
        h("span",{class:"grow small",title:context.revision ? "Revision "+context.revision.slice(0,12) : null},source),
        !queued && button("Remove",()=>attach(null),"quiet")),NotebookQuote.attachment(h,context)));
  }
  const instruction=input(queued?.instruction ?? state.instruction ?? "","Message "+who, value=>{
    state.instruction=value;
    invalidate();
    return save(value);
  },true);
  instruction.readOnly=!!queued;
  instruction.dataset.composer=draftKey;
  composer.append(instruction);
  if (!queued) await ui.bindEditor(instruction,draftKey,0,()=>save(instruction.value));
  ui.onMount(()=>{
    if (state.focusComposer && !queued) {
      state.focusComposer=false;
      instruction.focus({preventScroll:true});
    }
    if (inAgents && state.plan) composer.scrollTop=composer.scrollHeight;
  });
  const canAsk=!queued && !state.staleQuote;
  const canRecall=!restricted && !!(conversation?.turns.length || current?.parent_turn_id);
  const recall=()=>{
    options.includeHistory=!options.includeHistory;
    state.contextAssembly=null; state.contextSelection=null; state.plan=null;
    return refresh();
  };
  const contextDrawer=async()=>{
    state.contextDrawerOpen=!state.contextDrawerOpen;
    if (state.contextDrawerOpen) await loadContextAssembly(state.contextSelection?.selected_ids ?? null);
    return refresh();
  };
  // Chosen now, not when this page was drawn.
  const attachSelection=()=>{
    const {selection}=ui;
    if (!selection?.blockID || !selection.text) throw Error("Nothing chosen");
    const excerpt=selection.selectedText || selection.text;
    const context={kind:"block",target_id:selection.blockID,excerpt,revision:selection.revision};
    if (Number.isInteger(selection.start) && selection.selectedText) context.start=selection.start;
    return attach(context);
  };
  let openQuote=null;
  if (!state.pendingTurn) {
    const {picker,open}=notebookQuotePicker(ui,threads,instruction,attach);
    composer.append(picker);
    openQuote=open;
  }
  const held=state.contextAssembly;
  const add=menu(ui,"Add",[
    selection?.blockID && selection.text && !state.pendingTurn ? {label:"Selection",run:attachSelection} : null,
    openQuote ? {label:"Quote",run:openQuote} : null,
    canRecall ? {label:"Recent turns",run:recall,note:options.includeHistory ? "On" : "Off"} : null,
    canAsk ? {label:"Context",run:contextDrawer,
      note:held ? held.included_count+"/"+held.total_items+" · ~"+held.included_tokens+" tok" : ""} : null,
  ],{text:"＋",className:"quiet icon"});
  let allowed=null;
  if (intents.length>1) {
    allowed=select(intents,options.intent,value=>{options.intent=value;invalidate();});
    allowed.setAttribute("aria-label","Allowed operation");
  }
  let role=null;
  if (!current) {
    role=select(["Analyst","Reviewer","Proof assistant","Experiment analyst"],who,value=>{
      state.analyst=value;invalidate();instruction.placeholder="Message "+value;
    });
    role.setAttribute("aria-label","Local role");
  }
  if (state.contextDrawerOpen && state.contextAssembly && !queued && !state.staleQuote) {
    const ca=state.contextAssembly;
    const drawer=h("section",{class:"context-drawer","aria-label":"Context assembly"},
      row(h("strong",{},"Context assembly"),
        status(ca.included_count+"/"+ca.total_items),
        status(ca.included_bytes+" B · ~"+ca.included_tokens+" tok"),
        ...NotebookParts.limited(status, ca.limited),
        h("span",{class:"grow"}),
        button("Close",()=>{state.contextDrawerOpen=false;return refresh();},"quiet")));
    if (!ca.items.length) {
      drawer.append(status("No attached context"));
    } else {
      const grouped=new Map();
      for (const item of ca.items) {
        if (!grouped.has(item.category)) grouped.set(item.category,[]);
        grouped.get(item.category).push(item);
      }
      for (const [category, groupItems] of grouped) {
        const list=h("div",{class:"context-group"},h("div",{class:"context-category"},category));
        for (const item of groupItems) {
          const toggle=h("input",{type:"checkbox",checked:!!item.included,
            "aria-label":item.label,
            onchange:async ev=>{
              const currentIds=new Set(ca.included_ids);
              if (ev.target.checked) currentIds.add(item.id);
              else currentIds.delete(item.id);
              const nextIds=ca.items.filter(x=>currentIds.has(x.id)).map(x=>x.id);
              await loadContextAssembly(nextIds);
              invalidate();
              return refresh();
            }});
          list.append(h("label",{class:"context-item"},
            row(toggle,h("span",{class:"grow"},item.label),
              h("span",{class:"status mono"},item.byte_count+" B · ~"+item.token_estimate+" tok")),
            item.excerpt && item.excerpt!==item.label
              ? h("div",{class:"small muted context-excerpt"},NotebookMath.brief(h,item.excerpt)) : null));
        }
        drawer.append(list);
      }
    }
    composer.append(drawer);
  }
  async function prepare(destination) {
    const text = queued?.instruction ?? state.instruction;
    if (!text?.trim()) {instruction.focus();return;}
    if (!queued && state.staleQuote) return notice(state.staleQuote,"warn");
    let id=current?.id;
    if (!id) {
      const created=await call("threads/create",{title:state.instruction.trim().slice(0,70),
        analyst:state.analyst || "Analyst"});
      id=created.thread.id;
      state.thread_id=id;state.key="composer-"+id;
      await Promise.all([ui.saveDraft("last-thread",id),ui.saveDraft(state.key,state.instruction),
        ui.saveDraft("quote-"+state.key,state.context ? JSON.stringify(state.context):""),
        ui.saveDraft("quote-"+draftKey,""),save("")]);
    }
    const request={thread_id:id,instruction:text,context:context || null,
      idempotency_key:uid(),intent:options.intent,include_history:!!options.includeHistory,
      mode:queued?.mode || state.mode || "queue"};
    if (providerCatalog && activeProvider) {
      request.provider = activeProvider;
      if (activeModel) request.model = activeModel;
    }
    if (!queued && state.contextSelection) request.context_selection=state.contextSelection;
    if (state.pendingTurn) request.turn_id=state.pendingTurn;
    try {
      const plan=await call("agent/preview",request);
      if (ui.active() && state.thread_id===id && (queued?.instruction ?? state.instruction)===request.instruction &&
          options.intent===request.intent && !!options.includeHistory===request.include_history) {
        state.queueOnly=destination==="queue";
        state.plan=plan; state.request=request;
        // The running answer was approved. A message to it starts nothing, so it goes at once.
        if (request.mode==="steer") return perform("queue");
        state.follow=true; return refresh();
      }
    } catch(error) {
      if (!current) await refresh();
      throw error;
    }
  }
  const perform=async action=>{
    const request=state.request, plan=state.plan;
    if (!plan || !request || !ui.active()) return;
    const id=request.thread_id;
    if (action==="dispatch" && sending[id]) return;
    state.plan=null;
    state.follow=true;
    if (action==="dispatch") sending[id]=request.idempotency_key;
    try {
      // Persist first. A lost dispatch reply must never turn one approval into a second job.
      const approved={...request,approval_digest:plan.approval_digest};
      const recorded=request.turn_id ? queued : (await call("agent/queue",approved)).turn;
      if (!recorded) throw Error("Queued message unavailable");
      if (state.thread_id===id) {
        if (!request.turn_id && state.instruction===request.instruction && state.request===request)
          await clearSent("composer-"+id,request.instruction,state.context);
        Object.assign(state,{follow:true,pendingTurn:null,queuedOptions:null,mode:"queue"});
      }
      if (action==="queue" || recorded.state!=="queued") {
        notice(recorded.state!=="queued" ? "Already recorded" : request.mode==="steer" ? "Message sent" : "Message queued");
        return;
      }
      const operation=call("agent/dispatch",{...approved,turn_id:recorded.id});
      // Do not hold a rejected promise while the display is updating.
      const result=await Promise.all([operation,refresh()]).then(([outcome])=>outcome);
      if (state.thread_id===id) {
        notice(({completed:"Answer ready",queued:"Message queued",failed:"Turn failed"})[result.turn.state] || result.turn.state);
      }
    } finally {
      if (action==="dispatch") delete sending[id];
      await changed();
    }
  };
  const providerCatalog = tools.model?.providers || null;
  const providerOrder = Array.isArray(tools.model?.provider_order) && tools.model.provider_order.length
    ? tools.model.provider_order : ["codex", "inkling", "local_loopback"];
  const defaultProviderLabels = {
    codex: "Codex / GPT", inkling: "Inkling (Shoal · Synth)",
    local_loopback: "Local (Ollama / MLX / llama.cpp)"
  };
  const serverProvider = tools.model?.selected_provider || tools.model?.provider || null;
  const activeProvider = providerCatalog
    ? (state.providerChoice && providerCatalog[state.providerChoice] ? state.providerChoice : (serverProvider || providerOrder[0]))
    : null;
  const activeProviderInfo = activeProvider ? providerCatalog[activeProvider] : null;
  const activeModels = Array.isArray(activeProviderInfo?.models) ? activeProviderInfo.models : [];
  const activeModel = activeProvider
    ? (state.modelChoice && (!activeModels.length || activeModels.includes(state.modelChoice))
        ? state.modelChoice
        : (activeProvider === serverProvider ? (tools.model?.selected_model || tools.model?.model || null) : null)
          || activeProviderInfo?.default_model || activeModels[0] || null)
    : null;
  const providerStatusText = activeProviderInfo
    ? (activeProviderInfo.status_label || (activeProviderInfo.available ? "Ready" : "Sign in"))
    : null;
  const providerStatusTone = activeProviderInfo
    ? (activeProviderInfo.available ? "good" : (["offline", "invalid"].includes(activeProviderInfo.readiness) ? "bad" : "warn"))
    : "";
  const configureProvider = async (nextProvider, nextModel) => {
    const info = providerCatalog?.[nextProvider];
    state.providerChoice = nextProvider;
    state.modelChoice = nextModel || info?.default_model || info?.models?.[0] || null;
    invalidate();
    if (nextProvider === "local_loopback" && !info?.base_url) {
      return show("tools");
    }
    const params = { tool: "model_provider", mode: "set", runtime: nextProvider };
    if (state.modelChoice) params.model_name = state.modelChoice;
    if (nextProvider === "local_loopback" && info?.base_url) params.url = info.base_url;
    await call("tools/configure", params);
    return refresh();
  };
  const runtimeKind = tools.model?.active_runtime || tools.model?.runtime || "bundled";
  const runtimeNames = {
    bundled: "Bundled", ollama: "Ollama", mlx: "MLX", llamacpp: "llama.cpp",
    loopback_custom: "Loopback", codex: "Codex / GPT", inkling: "Inkling"
  };
  const runtimeLabel = runtimeNames[runtimeKind] || runtimeKind;
  const localLabel = tools.model.available
    ? runtimeLabel + " · " + String(tools.model.selected_model || tools.model.name || runtimeKind).split("--").pop()
    : "No local model";
  instruction.addEventListener("keydown",ev=>{
    if (ev.metaKey && ev.key==="Enter" && !ev.isComposing) {
      ev.preventDefault();ui.action(send.run);
    }
  });
  const busy=current && (!!active || !!sending[current.id] || current.turn_counts.claimed>0);
  const forkFrom=selection=>selection?.blockID && selection.text && selection.revision===project.revision &&
      (selection.selectedText || !latest)
    ? {selection:{kind:"block",revision:selection.revision,target_id:selection.blockID,
        excerpt:selection.selectedText || selection.text, ...(selection.selectedText ? {
          start:selection.start,end:selection.start+Array.from(selection.selectedText).length} : {})}}
    : latest ? {turn_id:latest.id} : null;
  const forkOrigin=forkFrom(selection);
  const fork = async () => {
    // The button named what it forks: a selection is the one chosen now, and never becomes a turn.
    const origin=forkOrigin.selection ? forkFrom(ui.selection) : forkOrigin;
    if (forkOrigin.selection && !origin?.selection) throw Error("Nothing chosen");
    const branch=await call("threads/fork",{thread_id:current.id,...origin,
      title:("Branch · "+current.title).slice(0,220),analyst:who});
    await reset(branch.thread.id);
  };
  const inMode=(mode,destination)=>()=>{state.mode=mode;return prepare(destination);};
  const live=liveBridge && context && canAsk && !state.plan
    ? {label:context.kind === "trial" ? "Add to chat" : state.researchAction ? "Send to coding agent" : "Send to live agent",
        run:()=>sendToLiveAgent(context,state.instruction || "",options.intent,current?.id || null)} : null;
  // One button says what will happen now; its menu holds what else can.
  const queueNext={label:"Queue",run:inMode("queue","queue")};
  // The thread says whether its running answer takes a message. The chosen model may be another one.
  const steer=active && !queued && current.supports_steer ? {label:"Steer now",run:inMode("steer")} : null;
  const asked=steer && state.mode==="steer" ? steer : busy && !queued ? queueNext : {label:"Send",run:inMode("queue")};
  const send=live && !tools.model.available && state.researchAction ? live : asked;
  const others=[send===asked ? null : asked, send===live ? null : live,
    current && !queued && asked!==queueNext ? queueNext : null, steer===asked ? null : steer];
  const sendButton=button(send.label,send.run,"primary");
  sendButton.title="⌘↩";
  sender.append(...[sendButton,menu(ui,"More ways to send",others,{text:"⌄",className:"primary"})].filter(Boolean));
  const more=menu(ui,"Conversation actions",[
    {label:"Inbox",run:()=>show("inbox")},
    current ? {label:"Plan",run:()=>show("plan",{threadID:current.id})} : null,
    inAgents ? null : {label:"Agents",run:async()=>{
      if (current) await ui.focusThread(current.id);
      await ui.switchMode("split");
    }},
    current && !queued && forkOrigin ? {label:forkOrigin.selection ? "Fork selection":"Fork",run:fork} : null]);
  head.append(more);
  let model=button(localLabel,()=>show("tools"),"quiet model");
  if (providerCatalog && activeProvider) {
    const provPicker = select(
      providerOrder.filter(k => providerCatalog[k]).map(k => [k, providerCatalog[k].label || defaultProviderLabels[k] || k]),
      activeProvider,
      nextProv => configureProvider(nextProv, null)
    );
    provPicker.setAttribute("aria-label", "Model provider");
    const modelPicker = activeModels.length
      ? select(activeModels.map(m => [m, m]), activeModel || activeModels[0], nextMod => configureProvider(activeProvider, nextMod))
      : null;
    if (modelPicker) modelPicker.setAttribute("aria-label", "Model");
    const ready=activeProviderInfo.available;
    model=popover(ui,"Model",{rows:8,className:"quiet model"+(ready ? "" : " warn"),
      text:[activeModel || providerCatalog[activeProvider].label || activeProvider, ready ? null : providerStatusText]
        .filter(Boolean).join(" · ")},
      h("div",{class:"stack"},field("Provider",provPicker),modelPicker ? field("Model",modelPicker) : null,
        role ? field("Role",role) : null,
        row(status(providerStatusText, providerStatusTone),
          steer ? status("Live steer") : null,
          button("Tools", () => show("tools"), "quiet")))).host;
    role=null;
  }
  const chip=(label,close,run)=>{
    const control=button(label+" ×",run,"chip selected");
    control.setAttribute("aria-label",close);
    return control;
  };
  composer.append(h("div",{class:"row composer-bar"},add,model,role,allowed,
    canRecall && options.includeHistory ? chip("Recent turns","Leave out recent turns",recall) : null,
    held && canAsk ? button("Context "+held.included_count+"/"+held.total_items,contextDrawer,
      "chip"+(state.contextDrawerOpen ? " selected":"")) : null,
    liveBridge ? status("Live agent","good") : null,
    h("span",{class:"grow"}),
    queued ? button("Cancel",()=>{
      Object.assign(state,{pendingTurn:null,plan:null,mode:"queue",queuedOptions:null});
      return refresh();
    },"quiet"):null,
    sender));
  if (current && sending[current.id] && !active && !current.turn_counts.claimed)
    composer.append(status("Sending…","good"));
  if (state.plan) {
    const plan=state.plan;
    const planDest = plan.destination || (plan.model?.network ? "Remote" : "Localhost");
    const planModelId = plan.model_id || plan.model?.selected_model || plan.model?.name || null;
    const planOffline = Boolean(plan.offline || plan.model?.offline);
    const planModelTone = plan.model.available ? "good" : (planOffline ? "bad" : "warn");
    const planRunLabel = plan.intent==="scratch"
      ? (plan.model?.network ? "Append" : "Append locally")
      : (plan.model?.network ? "Run" : "Run locally");
    preview.append(card(state.queueOnly ? "Review queued message":(liveBridge ? "Review selection":"Review request"),
      row(status(plan.analyst),
        liveBridge ? status("Live agent","good") : null,
        status(planModelId ? planDest+" · "+planModelId : planDest, planModelTone),
        !plan.model?.network && plan.model.available ? status("Offline","good") : null,
        planOffline && plan.model?.network ? status("Offline","bad") : null,
        plan.context_bytes != null ? status(plan.context_bytes.toLocaleString("en-US")+" B") : null,
        status("Up to "+Number(plan.limit).toLocaleString("en-US")+" tokens")),
      plan.selection?h("div",{class:"small"},NotebookQuote.title(plan.selection,project)):null,
      plan.selection?h("blockquote",{},NotebookQuote.shown(h,plan.selection)):null,
      plan.selection?.filters?detail("Exact filters",plan.selection.filters):null,
      plan.instruction===instruction.value ? null : h("p",{},NotebookMath.inline(h,plan.instruction)),
      detail("Grant",{revision:plan.revision,permissions:plan.permissions,seconds:plan.duration_seconds}),
      plan.tool_scope ? status("Can read · "+count(plan.tool_scope.blocks.length,"note")+" · "+
        count(plan.tool_scope.files.length+plan.tool_scope.scratchpads.length,"file")+
        (plan.tool_scope.limited ? " · limited" : "")) : status(({scoped_lookup:"Scoped lookup only",
          nothing_attached:"No notebook tools · nothing attached"})[plan.tool_offer] || "No notebook tools"),
      plan.tool_scope ? detail("Readable notes and files",
        [...plan.tool_scope.blocks.map(noteName),...plan.tool_scope.files,...plan.tool_scope.scratchpads]) : null,
      plan.context_assembly ? status("Context · "+plan.context_assembly.included_ids.length+" items · "+
        plan.context_assembly.included_bytes+" B · ~"+plan.context_assembly.included_tokens+" tok") : null,
      ...NotebookParts.limited(status, plan.context_assembly?.limited),
      plan.context_assembly ? detail("Context provenance",plan.context_assembly.provenance) : null,
      ...NotebookParts.removedWords(ui,plan),
      ...NotebookParts.modelAccess(ui,plan),
      detail("Exact model input",plan.messages),
      row(button("Back",invalidate,"quiet"),
        !state.pendingTurn?button("Queue",()=>perform("queue"),state.queueOnly ? "primary":""):null,
        !state.queueOnly && liveBridge ? button("Send to live agent",
          ()=>sendToLiveAgent(plan.selection,plan.instruction,plan.intent,plan.thread_id),
          !plan.model.available ? "primary":"") : null,
        state.queueOnly ? null : !plan.model.available ? button("Tools",()=>show("tools"),liveBridge?"quiet":"") :
          busy ? status("Current turn running") : NotebookParts.closedModel(plan) ? null :
            button(planRunLabel,()=>perform("dispatch"),"primary"))));
  }
  composer.append(preview);
});
