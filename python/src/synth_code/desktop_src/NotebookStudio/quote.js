"use strict";

// This browser is for the project owner. Only the final, exact range is ever
// attached to a request. Browsing another thread never includes its history.
function notebookQuotePicker(ui, threads, instruction, attach) {
  const {h,row,button,status,input,select,project,call,notice,action}=ui;
  const picker=h("section",{class:"quote-picker",hidden:true,"aria-label":"Quote a passage"});
  const list=h("div",{class:"list",role:"listbox","aria-label":"Quote results"});
  const sample=h("div",{class:"stack"});
  const choices=[["blocks","Notes"],["threads","Threads"],["files","Files"]];
  const type=select(choices,"blocks",()=>search());
  type.setAttribute("aria-label","Quote from");
  const query=input("","Find a passage",()=>search());
  query.setAttribute("aria-label","Find a passage");
  query.maxLength=512;
  let token=0, results=[], active=0;
  function close() {
    ++token;
    picker.hidden=true;
    list.replaceChildren();
    sample.replaceChildren();
    instruction.focus();
  }
  const open=async()=>{
    if (!picker.hidden) return close();
    picker.hidden=false;
    query.value="";
    query.focus();
    await search();
  };
  function passage(title,context,text) {
    if (!text.trim()) return notice("Empty passage","warn");
    const range=input(text,"",undefined,true);
    range.readOnly=true;
    range.rows=5;
    range.setAttribute("aria-label","Passage from "+title);
    const limit=16000;
    const snippet=()=>{
      const {selectionStart:a, selectionEnd:b}=range;
      const part=b>a ? range.value.slice(a,b) : range.value;
      const prefix=b>a ? range.value.slice(0,a):"";
      // HTML textareas normalize CRLF. Calculate offsets against original bytes.
      const rawIndex=n=>{
        let raw=0;
        for(let i=0;i<n;i++,raw++) if(text[raw]==="\r" && text[raw+1]==="\n") raw++;
        return raw;
      };
      const from=rawIndex(prefix.length), to=rawIndex(prefix.length+part.length);
      return {...context,excerpt:text.slice(from,to),start:Array.from(text.slice(0,from)).length};
    };
    const hint=status("");
    const use=button("Attach quote",async()=>{
      const next=snippet();
      const generation=token;
      const checked=await call("agent/selection",{context:next});
      if (!ui.active() || picker.hidden || token!==generation || !use.isConnected) return;
      close();
      await attach(checked.selection);
    },"primary");
    const recount=()=>{
      const excerpt=snippet().excerpt;
      const count=Array.from(excerpt).length;
      use.disabled=!excerpt.trim() || count>limit;
      hint.textContent=count.toLocaleString()+" characters"+(count>limit?" · limit 16,000":"");
    };
    for (const event of ["select","keyup","mouseup"]) range.addEventListener(event,recount);
    recount();
    list.hidden=true;
    sample.replaceChildren(row(h("strong",{class:"grow"},title)),range,
      row(hint,button("Back",search,"quiet"),use));
    range.focus();
  }
  const entry=(title,body,run)=>({title,body,run});
  const display=()=>{
    list.hidden=false;
    list.replaceChildren();
    for (const [i,item] of results.entries()) {
      const choose=button("",item.run,i===active?"item selected":"item");
      choose.setAttribute("role","option");
      choose.setAttribute("aria-selected",String(i===active));
      choose.append(h("div",{class:"stack"},h("strong",{},NotebookMath.brief(h,item.title,80)),
        h("span",{class:"muted small"},NotebookMath.brief(h,item.body,150))));
      list.append(choose);
    }
    if (!results.length) list.append(status("No local matches"));
  };
  async function search() {
    const version=++token;
    active=0;
    results=[];
    sample.replaceChildren();
    list.hidden=false;
    list.replaceChildren(status("Searching…"));
    if (type.value==="blocks" && document.activeElement!==query) query.focus();
    const term=query.value.trim().toLowerCase();
    const matches=value=>value.toLowerCase().includes(term);
    const revision=project.revision;
    if (type.value==="blocks") {
      const report=await call("navigation/search",{project_id:project.id,query:term,limit:50});
      if (version!==token || !ui.active()) return;
      const used=new Set();
      for (const hit of report.results) {
        if (hit.revision!==revision) { list.replaceChildren(status("Notebook changed","warn")); return; }
        const page=project.pages.find(p=>p.id===hit.anchor?.page_id);
        if (!page) continue;
        for (const block of page.blocks) {
          if (hit.kind==="blocks" && block.id!==hit.target_id) continue;
          if (used.has(block.id) || !block.text.trim()) continue;
          used.add(block.id);
          results.push(entry(page.title,hit.kind==="blocks"?hit.excerpt:block.text,()=>
            passage(page.title,{kind:"block",target_id:block.id,revision},block.text)));
          if (results.length>=30) break;
        }
        if (results.length>=30) break;
      }
    } else if (type.value==="threads") {
      results=threads.filter(t=>matches(t.title+" "+t.analyst)&&t.turn_counts.completed)
        .slice(0,30).map(t=>entry(t.title,t.analyst,async()=>{
          const version=++token;
          const data=await call("threads/get",{thread_id:t.id});
          if (version!==token || !ui.active()) return;
          active=0;
          results=data.turns.filter(turn=>turn.state==="completed"&&turn.answer&&!turn.selection?.filters?.lookup_grant)
            .slice(-30).reverse().map(turn=>entry(turn.instruction,turn.answer,
              ()=>passage(t.title,{kind:"thread",target_id:t.id,revision,
                filters:{turn_id:turn.id}},turn.answer)));
          display();query.focus();
        }));
    } else {
      results=project.files.filter(path=>matches(path)&&!/\.(pdf|png|jpe?g|zip|eps)$/i.test(path))
        .slice(0,30).map(path=>entry(path,"Source",async()=>{
          const version=++token;
          const source=await call("files/read",{path});
          if (version!==token || !ui.active()) return;
          passage(path,{kind:"source",target_id:path,revision,filters:{sha256:source.digest}},source.text);
        }));
    }
    display();
  }
  picker.append(row(type,query,button("Cancel",close,"quiet")),list,sample);
  picker.addEventListener("keydown",event=>{
    if (event.isComposing) return;
    if (event.key==="Escape") {event.preventDefault();event.stopPropagation();close();return;}
    if(event.target!==query || list.hidden) return;
    if(event.key==="Enter" && results[active]) {
      event.preventDefault();action(results[active].run);
    } else if (event.key==="ArrowDown" || event.key==="ArrowUp") {
      event.preventDefault();
      active=Math.max(0,Math.min(results.length-1,active+(event.key==="ArrowDown"?1:-1)));
      display();
      list.querySelector(".selected")?.scrollIntoView({block:"nearest"});
    }
  });
  instruction.addEventListener("keydown",event=>{
    if (!event.isComposing && event.metaKey && event.key==="@") {
      event.preventDefault();
      action(open);
    }
  });
  return {picker,open};
}
