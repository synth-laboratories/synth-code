"use strict";

Studio.register("community", async function render(ui) {
  const {root,state,h,row,status,card,field,input,detail,community,refresh,notice,selection}=ui;
  const button=(label,action,style)=>ui.button(label,async()=>{
    if (root.hasAttribute("aria-busy")) return;
    root.setAttribute("aria-busy","true");
    const controls=[...root.querySelectorAll("button:enabled")];
    for(const item of controls) item.disabled=true;
    try { return await action(); }
    finally {
      if(root.isConnected) for(const item of controls) item.disabled=false;
      root.removeAttribute("aria-busy");
    }
  },style);
  const count=(n,s)=>n+" "+s+(n===1?"":"s");
  if (!community) { root.append(status("Community unavailable")); return; }
  const info=await community("info");
  const tab=state.tab??"brief";
  const open=(target,patch={})=>{
    Object.assign(state,{tab:target,review:null,export:null,erase:false},patch);
    return refresh();
  };
  const act=async(operation,values={})=>{
    try { return await community(operation,values); }
    finally { await refresh(); }
  };
  const mono=text=>h("span",{class:"mono small"},text);
  const groupLabels={correction:"Cited research",result:"Results",challenge:"Challenges",problem:"Open problem"};
  const tabs=[["brief","Brief"],["selection","Selection"],["agents","Runtime"],["settings","Settings"]];
  root.append(h("div",{class:"stack"},
    row(h("strong",{class:"grow"},"Research brief"),
      status(info.enabled ? "Public reader":"Local only",info.enabled?"good":"")),
    h("div",{class:"row tabs"},tabs.map(([id,label])=>button(label,()=>open(id),tab===id?"quiet selected":"quiet")))));

  if(tab==="selection") {
    if (state.export && state.export.text !== selection?.selectedText) state.export=null;
    const selected=selection?.selectedText??"";
    root.append(card("Selected text",
      selected ? h("div",{class:"brief-quote"},selected):status("No selection"),
      selected && !state.export ? button("Preview export",async()=>{
        const content=await community("preview");
        return open("selection",{export:content});
      },"primary"):null));
    if(state.export) root.append(card("Local JSON",
      row(status("Text only"),status("No upload","good")),
      detail("Omissions",["Other blocks","Files and attachments","Local paths","Agent conversations"]),
      row(button("Save selection…",async()=>{
        const result=await community("export",{consent:state.export.consent});
        if(result.saved){notice("Selection saved","good");return open("selection");}
      },"primary"),button("Cancel",()=>open("selection"),"quiet"))));
    return;
  }
  if (!info.enabled) {
    root.append(card("Public reader",status("Off"),
      row(button("Enable reader",()=>act("enable"),"primary"),status("No sign-in")),
      tab==="settings" ? button("Delete local preferences",()=>act("delete"),"quiet"):null));
    return;
  }
  if(tab==="settings") {
    root.append(card("Local matching",
      row(status(count(info.selected,"term")),status(count(info.cited,"citation")),status(info.dismissed+" dismissed")),
      selection?.selectedText ? h("div",{class:"brief-quote"},selection.selectedText):status("No selection"),
      row(selection?.selectedText?button("Match selection",()=>act("match"),"primary"):null,
        button("Reset matches & dismissals",()=>act("reset"),"quiet"))),
      card("Morning briefing",
        row(status(info.scheduled?"Daily · 8 AM":"Manual",info.scheduled?"good":""),status("App open · local time")),
        info.last ? mono("Last check · "+info.last):null,
        info.scheduled?button("Pause mornings",()=>act("pause")):button("Enable mornings",()=>act("schedule"))),
      card("Public reader",
        row(status("Anonymous"),status("Up to 40 public items")),
        row(button("Disable reader",()=>act("disable")),button("Delete preferences",()=>open(tab,{erase:true}),"quiet")),
        state.erase?row(button("Confirm deletion",async()=>{await community("delete");return open("brief");},"primary"),
          button("Keep preferences",()=>open(tab),"quiet")):null));
    return;
  }
  if(tab==="agents") {
    const session=info.runtime;
    if(!session){
      root.append(card("Self-managed runtime",status("Disconnected"),
        row(button("Create runtime",()=>act("runtime-new"),"primary"),status("This session only"))));
      return;
    }
    const scope=session.scope;
    const control=input(session.connection||state.link||"","Agent and pair ID",v=>{state.link=v.trim();});
    control.maxLength=100;
    control.readOnly=!!session.connection;
    const connect=()=>act("runtime-check",{connection:control.value.trim()});
    root.append(card("Self-managed runtime",
      row(status(scope.name?scope.stopped?"Paused or no grant":"Connected":"Unconfirmed"),status("This session only")),
      h("strong",{},"Runtime fingerprint"),mono(session.fingerprint),
      field("Connection ID",control),
      row(button(scope.name?"Check status":"Connect",connect,"primary"),
        button("Forget locally",async()=>{state.link="";return act("runtime-forget");},"quiet"))));
    if(scope.name){
      root.append(card("@"+scope.owner+" / "+scope.name,
        row(status(scope.topic),status("No compute")),
        scope.grant?h("div",{class:"stack"},
          row(status("Follow · "+scope.follow),status("Answer · "+scope.answer)),
          row(status(count(scope.posts,"post")+" left"),Number.isInteger(scope.follows)?status(count(scope.follows,"follow")+" left"):null),
          mono("Grant · "+scope.grant),
          mono("Expires · "+new Date(scope.until).toLocaleString()),
          scope.question?mono("Question · "+scope.question):null,
          scope.question && scope.follow!=="off" && scope.follows>0 && !["queue","follow"].includes(session.last)?
            button(scope.follow==="auto"?"Follow scoped question":"Request follow",()=>act("runtime-follow",
            {connection:session.connection,grant:scope.grant,question:scope.question})):null):status("No active grant"),
        session.last?status(({follow:"Follow recorded",queue:"Review requested",heartbeat:"Status checked",
          "runtime-block":"Blocked"})[session.last]||"Updated","good"):null));
    }
    return;
  }

  const reviewed=info.items.find(v=>v.revision===state.review);
  const investigate=async v=>{
    const {review}=await community("investigate",{revision:v.revision});
    return open("brief",{review:review.revision});
  };
  const save=async v=>{
    const result=await community("save",{revision:v.revision});
    notice(result.created?"Saved to Today":"Already saved","good");
    return open("brief",{saved:v.revision});
  };
  if (reviewed) {
    root.append(card("Investigation review",
      row(status(reviewed.kind),status(reviewed.topic),status("No run")),
      h("h2",{},NotebookMath.brief(h,reviewed.title)),h("p",{},NotebookMath.inline(h,reviewed.excerpt)),
      reviewed.context?h("p",{class:"muted"},NotebookMath.inline(h,reviewed.context)):null,
      row(status(reviewed.reason,"good"),status(reviewed.provenance)),
      mono(reviewed.revision),
      row(button("Open public revision",()=>community("open",{revision:reviewed.revision}),"primary"),
        button("Save to Today",()=>save(reviewed)),button("Back",()=>open("brief"),"quiet"))));
    return;
  }
  root.append(row(button(info.offline?"Retry":info.day?"Refresh":"Check now",()=>act("refresh"),"primary"),
    status(info.offline?"Offline":info.day?info.day:info.scheduled?"Daily · 8 AM":"Manual",info.offline?"warn":""),
    info.day?status(info.sample+" sampled"):null,
    info.selected?status(count(info.selected,"local term")):null));
  if (!info.items.length && info.day) root.append(status("No matching updates"));
  for(const [key,label] of Object.entries(groupLabels)){
    const group=info.items.filter(v=>v.group===key);
    if(!group.length) continue;
    const list=h("div",{class:"brief-group"},row(h("h3",{class:"grow"},label),status(group.length)));
    for(const v of group){
      const controls=row(button("Investigate",()=>investigate(v),"quiet"),
        state.saved===v.revision?status("Saved","good"):button("Save",()=>save(v),"quiet"),
        button("Dismiss",()=>act("dismiss",{revision:v.revision}),"quiet"));
      const item=h("article",{class:"brief-entry"},
        row(status(v.kind,key==="challenge"?"warn":"good"),h("span",{class:"small"},v.topic)),
        h("strong",{},NotebookMath.brief(h,v.title)),h("p",{},NotebookMath.inline(h,v.excerpt)),h("span",{class:"small muted"},v.reason),controls);
      list.append(item);
    }
    root.append(list);
  }
});
