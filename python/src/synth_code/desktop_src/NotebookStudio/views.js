// A saved view arrives as typed rows. Nothing in it is code, and drawing it starts nothing.
const NotebookViews = (() => {
  "use strict";

  const columns = {
    trial:"Trial", world:"World", seed:"Seed", baseline:"Baseline", candidate:"Candidate", delta:"Δ",
    outcome:"Outcome", row:"Row", x:"x", y:"y", parameter:"Parameter", type:"Type", value:"Value",
    declaration:"Declaration", kind:"Kind", line:"Line", statement:"Statement", check:"Check", review:"Review",
    obligation:"Obligation", status:"Status"
  };
  const absent = {failed:"Failed", missing:"Missing", incomplete:"Incomplete", unreported:"Not reported"};
  const words = {
    improvement:"Gain", regression:"Loss", tie:"Tie", incomplete:"Missing",
    no_change:"No change", inconclusive:"Inconclusive", reported_summary:"Reported summary",
    unchecked:"Unchecked", checked:"Checked", stale:"Stale", uses_sorry:"Uses sorry",
    unapproved_axioms:"Unapproved axioms", failed:"Failed", refused:"Refused", limited:"Limit reached",
    cancelled:"Cancelled", in_doubt:"In doubt", unconfirmed:"Unconfirmed", unavailable:"Unavailable",
    unreviewed:"Unreviewed", agrees:"Agrees", disagrees:"Disagrees", uncertain:"Uncertain",
    current:"Current", no_values:"No values", source_unavailable:"No kept result", succeeded:"Finished"
  };
  const sourceStates = {
    current:["Current",""], stale:["Stale","warn"], missing:["Source missing","bad"],
    inputs_changed:["Inputs changed","warn"], unfinished:["Unfinished","warn"]
  };
  const tones = {
    checked:"good", agrees:"good", improvement:"good", regression:"bad", failed:"bad", disagrees:"bad",
    uses_sorry:"bad", unapproved_axioms:"bad", stale:"warn", incomplete:"warn", inconclusive:"warn",
    unavailable:"warn", in_doubt:"warn", unconfirmed:"warn", refused:"warn", limited:"warn"
  };
  const stateText = state => sourceStates[state][0];
  const kinds = [["comparison","Comparison"],["cell_output","Cell output"],["parameters","Parameters"],
    ["lean","Lean declarations"],["lean_obligations","Lean obligations"]];
  const stateColumns = new Set(["outcome","check","review"]);
  const minus = text => text.replace("-","−");
  const decimal = new Intl.NumberFormat(undefined,{maximumSignificantDigits:4});
  const number = value => minus(Number.isInteger(value) ? String(value)
    : decimal.format(value));
  // Scores and their change share one number of decimals, so a column lines up.
  // A value too small for it is written out, never shown as zero.
  const paired = ["baseline","candidate","delta"];
  function decimals(rows,columns) {
    const values=rows.flatMap(row=>columns.map(name=>row.cells[name]?.value)).filter(value=>typeof value==="number" && value!==0);
    if (values.every(Number.isInteger)) return 0;
    const digits=3-Math.floor(Math.log10(Math.max(...values.map(Math.abs))));
    return Math.max(0,Math.min(6,digits));
  }
  function fixed(value,places) {
    const text=value.toFixed(places);
    return value!==0 && Number(text)===0 ? number(value) : minus(text);
  }
  const word = value => words[value] || String(value).replaceAll("_"," ");
  const cellText = (column,cell,places=null) => "absent" in cell ? absent[cell.absent]
    : typeof cell.value==="number" ? (column==="delta" && cell.value>0 ? "+" : "")+
      (places===null ? number(cell.value) : fixed(cell.value,places))
      : stateColumns.has(column) ? word(cell.value) : String(cell.value);
  const has = (pairs,source,key) => pairs.some(pair=>pair[0]===source && pair[1]===key);

  function counts(block,sources) {
    const kind = sources.find(source=>source.id===block.source).kind;
    const parts = [block.shown+" of "+block.total];
    if (block.matched>block.shown) parts.push(block.matched+" matched");
    if (["comparison","cell_output"].includes(kind)) parts.push(block.split ?? "Split not reported");
    if (block.undecided) parts.push(block.undecided+" without a value");
    return parts.join(" · ");
  }

  function plot(block,look) {
    const ns = "http://www.w3.org/2000/svg";
    const el = (name,attrs,text=null) => {
      const node = document.createElementNS(ns,name);
      for (const [key,value] of Object.entries(attrs)) node.setAttribute(key,String(value));
      if (text!==null) node.textContent=text;
      return node;
    };
    // One unit is one pixel, so the words in the picture stay the size of the words around it.
    const wide = Math.round(Math.max(208,Math.min(640,(document.getElementById("main")?.clientWidth || 392)-32)));
    const svg = el("svg",{viewBox:`0 0 ${wide} 176`,width:"100%",role:"group",
      "aria-label":columns[block.y]+" by "+columns[block.x]});
    svg.style.maxWidth=wide+"px";
    const rows = block.rows.filter(row=>!("absent" in row.cells[block.x]) && !("absent" in row.cells[block.y]));
    const label = (x,y,text,anchor="end") => el("text",{x,y,"text-anchor":anchor,fill:"var(--muted)","font-size":11},text);
    if (!rows.length) { svg.append(label(wide/2,88,"No values","middle")); return svg; }
    const left=58,right=wide-2,top=24,bottom=150,bar=block.mark==="bar";
    const ys=rows.map(row=>row.cells[block.y].value);
    let low=Math.min(...ys),high=Math.max(...ys);
    if (bar) { low=Math.min(0,low); high=Math.max(0,high); }
    if (low===high) { low-=1; high+=1; }
    const toY = value => bottom-(value-low)/(high-low)*(bottom-top);
    const xs=rows.map(row=>row.cells[block.x].value);
    const numeric=!bar && xs.every(value=>typeof value==="number");
    const first=numeric ? Math.min(...xs):0,last=numeric ? Math.max(...xs):rows.length-1;
    const slot=(right-left-8)/rows.length;
    const toX=(value,index)=>numeric
      ? left+10+(last===first ? .5 : (value-first)/(last-first))*(right-left-20)
      : left+4+slot*(index+.5);
    svg.append(
      el("line",{x1:left,y1:top,x2:left,y2:bottom,stroke:"var(--line)"}),
      el("line",{x1:left,y1:bottom,x2:right,y2:bottom,stroke:"var(--line)"}),
      label(left-5,top+4,number(high)),label(left-5,bottom+3,number(low)));
    if (low<0 && high>0) {
      const zero=toY(0);
      svg.append(el("line",{x1:left,y1:zero,x2:right,y2:zero,stroke:"var(--muted)","stroke-width":1}));
      // A small loss beside a large gain can leave only two pixels between zero and the minimum.
      // Keep the baseline and both extremes. Only add a third label when it has a line to itself.
      if (Math.min(zero-top,bottom-zero)>=15) svg.append(label(left-5,zero+3,"0"));
    }
    const ends=numeric ? [number(first),number(last)] : [String(xs[0]),String(xs.at(-1))];
    const title=columns[block.x],half=(right-left)/2;
    // The axis name also labels the chart. Reserve the endpoint names first in a narrow inspector.
    const space=Math.max(...ends.map(end=>end.length))*7+6;
    if (space<=half) {
      svg.append(label(left,166,ends[0],"start"));
      if (rows.length>1) svg.append(label(right,166,ends[1]));
    }
    if (space>half || space+title.length*4<=half) svg.append(label((left+right)/2,166,title,"middle"));
    rows.forEach((row,index)=>{
      const value=row.cells[block.y].value,x=toX(xs[index],index),y=toY(value);
      const color=block.y!=="delta" ? "var(--accent)"
        : value>0 ? "var(--good)" : value<0 ? "var(--bad)" : "var(--muted)";
      const chosen=has(look.selected,block.source,row.key);
      const marked=look.markers.filter(marker=>marker.source===block.source && marker.key===row.key);
      // A picture nobody can choose in, such as a preview or a frozen view, names its rows by what they show.
      const name=look.toggle ? row.key : cellText(block.x,row.cells[block.x]);
      const group=el("g",{...(look.toggle ? {tabindex:0,role:"checkbox","aria-checked":chosen,cursor:"pointer"} : {role:"img"}),
        "data-row":row.key,"aria-label":name+" · "+cellText(block.y,row.cells[block.y])});
      group.append(el("title",{},name+" · "+columns[block.y]+" "+cellText(block.y,row.cells[block.y])+
        marked.map(marker=>" · "+marker.agent_name).join("")));
      if (bar) {
        const base=toY(Math.max(low,Math.min(high,0))),width=Math.max(1.5,Math.min(14,slot-2));
        group.append(el("rect",{x:x-slot/2,y:top,width:slot,height:bottom-top,fill:"transparent"}),
          el("rect",{x:x-width/2,y:Math.min(y,base)-(y===base ? 1 : 0),width,height:Math.max(2,Math.abs(y-base)),
            rx:Math.min(2,width/2),fill:color,stroke:chosen ? "var(--ink)":"none","stroke-width":1.5}));
      } else group.append(el("circle",{cx:x,cy:y,r:11,fill:"transparent"}),
        el("circle",{cx:x,cy:y,r:4,fill:color,stroke:chosen ? "var(--ink)":"var(--surface)","stroke-width":2}));
      if (marked.length) group.append(el("path",{d:`M${x} ${y-11}l4 4-4 4-4-4z`,
        fill:"var(--ink)","data-marker":marked[0].agent_name}));
      svg.append(group);
      if (!look.toggle) return;
      const toggle=()=>look.toggle?.(block.source,row.key); // A preview is only to look at.
      group.addEventListener("click",toggle);
      group.addEventListener("keydown",event=>{
        if (event.key===" " || event.key==="Enter") { event.preventDefault(); toggle(); }
      });
    });
    return svg;
  }

  function table(ui,block,look) {
    const {h,button,status}=ui;
    const head=h("tr",{},look.toggle ? h("th",{},"") : null,block.columns.map(name=>h("th",{},columns[name])));
    const scores=block.columns.filter(name=>paired.includes(name)),places=decimals(block.rows,scores);
    const body=block.rows.map(row=>{
      const chosen=has(look.selected,block.source,row.key);
      const marks=look.markers.filter(marker=>marker.source===block.source && marker.key===row.key);
      const cells=block.columns.map((name,index)=>{
        const cell=row.cells[name],text=cellText(name,cell,scores.includes(name) ? places : null);
        const shown="absent" in cell ? status(text,"warn")
          : stateColumns.has(name) ? status(text,tones[cell.value] || "")
            : index===0 && row.opens ? button(text,()=>ui.show("source",{path:row.opens.file,line:row.opens.line}),"quiet")
              : text;
        return h("td",{title:typeof cell.value==="number" ? String(cell.value) : null},shown,index===0 ? marks.map(marker=>
          h("span",{class:"pill"+(marker.current ? "":" warn")},"◆ "+marker.agent_name)) : null);
      });
      const pick=look.toggle ? h("td",{},h("input",{type:"checkbox",checked:chosen,"aria-label":row.key,
        onchange:()=>look.toggle(block.source,row.key)})) : null;
      return h("tr",{"data-row":row.key,class:chosen ? "selected":""},pick,cells);
    });
    return h("div",{class:"score-table"+(look.toggle ? " pickable":"")},h("table",{},h("thead",{},head),h("tbody",{},body)));
  }

  // The names a saved view gives the four directions, in the order they are told.
  const directions = [["regression","loss"],["incomplete","missing"],["tie","tie"],["improvement","gain"]];
  function comparison(ui,block) {
    const {h,row,status}=ui,{claim}=block;
    const range=NotebookExperimentAnswer.intervalOf({...claim,denominator:claim.pairs,
      complete_pairs:claim.complete,comparison_status:claim.paired_interval ? "paired":null});
    const interval=range?.computed || range?.reported ? range : null;
    const crosses=interval && interval.lower<=0 && interval.upper>=0 && interval.lower<interval.upper;
    const verdict=!interval && claim.mean_delta!==null ? status("No interval") :
      crosses ? status("Includes zero","warn") : status(word(claim.state),tones[claim.state] || "");
    return h("div",{class:"stack"},
      claim.mean_delta!==null ? NotebookExperimentAnswer.headline(h,claim,verdict) : row(status("No supported mean change"),verdict),
      interval ? status((interval.reported ? "Reported " : "") + interval.name + " " +
        number(interval.lower)+" to "+number(interval.upper)) : null,
      status(claim.complete+" of "+claim.pairs+" pairs · "+(block.split ?? "Split not reported")),
      row(directions.filter(([name])=>block.outcomes[name]>0)
        .map(([name,direction])=>status(NotebookExperimentAnswer.said(direction,block.outcomes[name]),tones[name] || ""))));
  }

  function metric(ui,block,sources) {
    const {h,row,status}=ui;
    return h("div",{class:"stack"},
      row(h("strong",{class:"metric lead"},block.value===null ? "—":number(block.value)),status(block.label),
        block.reason ? status(word(block.reason),"warn"):null),
      status(counts(block,sources)));
  }

  const rowCount = (block,sources) => block.source && "shown" in block ? counts(block,sources) : null;

  function draw(ui,result,look) {
    const {h,row,status}=ui;
    return result.blocks.map((block,index)=>{
      const said=rowCount(block,result.sources),after=result.blocks[index+1];
      // The table under a plot has the same rows; its count speaks for both.
      const repeated=after && !after.unavailable && ["plot","table"].includes(after.kind) && rowCount(after,result.sources)===said;
      if (block.kind==="text") return h("p",{},block.text);
      if (block.unavailable) return status(word(block.unavailable),"warn");
      if (block.kind==="comparison") return comparison(ui,block);
      if (block.kind==="metric") return metric(ui,block,result.sources);
      if (block.kind==="plot") return h("div",{class:"stack"},plot(block,look),
        row(repeated ? null : status(said),
          block.absent ? status(block.absent+" without a value","warn"):null));
      return h("div",{class:"stack"},table(ui,block,look),status(counts(block,result.sources)));
    });
  }

  function badges(ui,result) {
    return result.sources.map(source=>{
      const [text,tone]=sourceStates[source.state];
      return ui.h("span",{class:tone ? "pill "+tone : "status",title:source.digest},source.from+" · "+text);
    });
  }

  function controls(ui,result,choose) {
    const {h,field,select}=ui;
    const fields=[];
    let writing=false;
    return result.view.controls.map(control=>{
      const value=result.values[control.id];
      const progress=h("span",{role:"status",class:"status"});
      const name=h("span",{},control.label,progress);
      // The reader owns the filter and the rows together. Keep the current value beside the
      // current rows until its replacement arrives, including when a write fails or times out.
      const update=async(next,restore)=>{
        restore();
        if (writing || next===value) return;
        writing=true;
        progress.textContent=" · Updating…";
        // Keep keyboard focus on the control for Studio's focus restoration during redraw.
        for (const field of fields) field.setAttribute("aria-disabled","true");
        try { await choose(control.id,next); }
        finally {
          for (const field of fields) field.removeAttribute("aria-disabled");
          progress.textContent="";
          writing=false;
        }
      };
      if (control.kind==="toggle") {
        const node=h("input",{type:"checkbox",checked:value,"aria-label":control.label,
          onchange:()=>update(node.checked,()=>{node.checked=value;})});
        fields.push(node);
        return h("label",{class:"row"},node,name);
      }
      if (control.kind==="range") {
        const shown=h("span",{class:"metric"},number(value));
        const node=h("input",{type:"range",min:control.min,max:control.max,
          step:control.step,value,"aria-label":control.label,
          oninput:()=>{if (writing) node.value=value;shown.textContent=number(Number(node.value));},
          onchange:()=>update(Number(node.value),()=>{node.value=value;shown.textContent=number(value);})});
        fields.push(node);
        return field(name,h("div",{class:"row"},node,shown));
      }
      const options=control.options.map((option,index)=>[String(index),typeof option==="string" ? word(option):String(option)]);
      if (control.default===null) options.unshift(["all","All"]);
      const picked=value===null ? "all" : String(control.options.findIndex(option=>option===value));
      const node=select(options,picked,index=>update(index==="all" ? null:control.options[Number(index)],
        ()=>{node.value=picked;}));
      fields.push(node);
      node.setAttribute("aria-label",control.label);
      return field(name,node);
    });
  }

  const blank = {selected:[],markers:[],toggle:null};

  function session(ui,result,done) {
    const write=async patch=>{
      const {values,selected,runs,revision}=result.state;
      await done(await ui.call("views/state_set",{view_id:result.view_id,expected_state_revision:revision,
        values,selected,runs,...patch}));
    };
    const toggle=(source,key)=>ui.action(()=>{
      const {selected}=result.state;
      return write({selected:has(selected,source,key)
        ? selected.filter(pair=>!(pair[0]===source && pair[1]===key)) : [...selected,[source,key]]});
    });
    return {write,look:{selected:result.state.selected,markers:result.markers,toggle},
      choose:(id,value)=>write({values:{...result.state.values,[id]:value}})};
  }

  // The same view inside its page, with working controls and no actions.
  async function embed(ui,viewID) {
    const {h,row,status,button}=ui;
    const slot=h("div",{class:"stack","data-view":viewID});
    let result;
    try { result=await ui.call("views/get",{view_id:viewID}); }
    catch (error) {
      slot.append(h("span",{class:"status bad",title:error.code},error.code==="view_invalid" ? "Invalid view":"View unavailable"));
      return slot;
    }
    const live=session(ui,result,()=>ui.refresh());
    slot.append(row(badges(ui,result)),h("div",{class:"stack"},controls(ui,result,live.choose)),...draw(ui,result,live.look),
      row(button("Open view",()=>ui.show("views",{viewID,draft:null}),"quiet")));
    return slot;
  }

  // A view in the outline: what it shows, without the table under its plot. The last picture stays while a
  // newer one is read, and a choice in it draws only this view again, so an open editor keeps its words.
  const pictures=new Set(["text","metric","comparison","plot"]);
  function inPlace(ui,viewID) {
    const {h,row,status,state}=ui,held=state.inPlace ??= {ui:null,read:null,nodes:new Map(),last:Promise.resolve()};
    if (held.ui!==ui) Object.assign(held,{ui,read:new Set()});
    if (!held.nodes.has(viewID)) held.nodes.set(viewID,h("div",{class:"outline-view","data-view":viewID}));
    const node=held.nodes.get(viewID);
    if (held.read.has(viewID)) return node;
    held.read.add(viewID);
    const show=result=>{
      const shown=result.blocks.filter(block=>pictures.has(block.kind) || block.unavailable);
      const old=badges(ui,result).filter(badge=>badge.classList.contains("pill"));
      node.replaceChildren(...(old.length ? [row(old)]:[]),
        ...draw(ui,{...result,blocks:shown.length ? shown:result.blocks},session(ui,result,show).look));
    };
    // One after the other, so what a person does meanwhile is answered in between.
    held.last=held.last.then(async()=>{
      if (!ui.active()) return;
      try { show(await ui.call("views/get",{view_id:viewID})); }
      catch (error) { node.replaceChildren(status(ui.reason(error.code || error.message),"bad")); }
    });
    return node;
  }

  const column = name => columns[name];
  return {badges,blank,column,controls,draw,embed,inPlace,kinds,number,session,stateText,word};
})();

Studio.register("views",async function render(ui) {
  const {root,state,project,h,row,button,status,card,field,input,select,detail,call,show,refresh,changed,uid}=ui;
  const {word}=NotebookViews;
  const pageOf=id=>project.pages.find(page=>page.id===id)?.title || "";

  async function list() {
    const {views}=await call("views/list");
    if (!ui.active()) return;
    if (!state.creating) {
      root.append(h("section",{class:"stack"},
        h("div",{class:"row"},status(views.length ? views.length+(views.length===1 ? " view":" views"):"No views"),h("span",{class:"grow"}),
          button("New view",()=>{state.creating=true;return refresh();},views.length ? "":"primary")),
        state.undo ? row(status("Deleted"),button("Undo",async()=>{
          const restored=await call("views/restore",{...state.undo,project_revision:project.revision});
          state.undo=null;state.viewID=restored.view_id;await changed();
        },"quiet")):null,
        views.length ? h("div",{class:"list"},views.map(view=>NotebookBlockKinds.entry(ui,"view",{id:view.view_id,title:view.title,
          where:view.page,state:view.error ? status("Invalid view","bad"):null}))):null));
      return;
    }
    const form=state.form ||= {kind:"comparison",from:"",title:"",page:ui.selection?.pageID || project.pages[0]?.id};
    const suffix={comparison:".json",parameters:".json",lean:".lean",lean_obligations:".lean"}[form.kind];
    const choices=suffix ? project.files.filter(path=>path.endsWith(suffix))
      : (await call("experiment/cell_history")).action_ids;
    if (!ui.active()) return;
    if (!choices.includes(form.from)) form.from=choices[0] || "";
    root.append(card("New view",
      field("Kind",select(NotebookViews.kinds,form.kind,value=>{form.kind=value;form.from="";return refresh();})),
      choices.length ? field("Source",select(choices,form.from,value=>{form.from=value;})) : status("No sources"),
      field("Title",input(form.title,"Title",value=>{form.title=value;})),
      field("Page",select(project.pages.map(page=>[page.id,page.title]),form.page,value=>{form.page=value;})),
      row(choices.length && project.pages.length ? button("Preview",async()=>{
        state.draft=await call("views/starter",{kind:form.kind,from:form.from,title:form.title.trim() || form.from});
        await refresh();
      },state.draft ? "":"primary"):null,
        state.draft ? null:button("Cancel",()=>{Object.assign(state,{creating:false,form:null});return refresh();},"quiet"))));
    if (state.draft) root.append(card(state.draft.view.title,row(status("Preview"),NotebookViews.badges(ui,state.draft)),
      ...NotebookViews.draw(ui,state.draft,NotebookViews.blank),
      row(button("Save",async()=>{
        const saved=await call("views/create",{page_id:form.page,view:state.draft.view,project_revision:project.revision});
        Object.assign(state,{draft:null,form:null,creating:false,viewID:saved.view_id});
        await changed();
      },"primary"),button("Cancel",()=>{state.draft=null;return refresh();},"quiet"))));
  }

  const shown=state.fresh?.view_id===state.viewID ? state.fresh:null;
  state.fresh=null;
  if (!state.viewID) return list();
  const result=shown || await call("views/get",{view_id:state.viewID});
  if (!ui.active()) return;
  const viewID=result.view_id,expected_revision=result.view_revision;
  const live=NotebookViews.session(ui,result,next=>{state.fresh=next;state.sending=null;return refresh();});
  const outdated=result.sources.some(source=>["stale","missing"].includes(source.state));

  const key=viewID+"/"+expected_revision;
  if (state.review?.key!==key) state.review=null;
  const review=state.review;
  const cancel=()=>{state.review=null;return refresh();};
  const begin=async(kind,extra={})=>{
    if (state.viewID!==viewID || !ui.active()) return;
    state.review={key,kind,...extra};
    await refresh();
  };
  const save=async(action,params)=>{
    if (state.review!==review || review.busy || !ui.active()) return;
    review.busy=true;
    try {
      const saved=await call("views/"+action,{view_id:viewID,...params});
      state.review=null;
      state.sending=null;
      state.plan=null;
      if (action==="delete") {
        state.viewID=null;
        state.undo={view_id:viewID,restore_from:saved.restore_from};
      } else state.fresh=saved;
      await changed();
    } finally { review.busy=false; }
  };
  const back=()=>button("Cancel",cancel,"quiet");
  if (review?.kind==="delete") {
    root.append(card("Remove view?",h("strong",{},result.view.title),
      row(button("Remove",()=>save("delete",{expected_revision}),"danger"),back())));
    return;
  }
  if (review?.kind==="edit") {
    const draft=review.view;
    const plots=draft.blocks.filter(block=>block.kind==="plot");
    const axes=(block,index)=>{
      const fields=result.sources.find(source=>source.id===block.source)?.fields;
      const choices=fields ? Object.keys(fields):[...new Set([block.x,block.y])];
      const metrics=fields ? choices.filter(name=>fields[name]==="number"):[block.y];
      const labels=names=>names.map(name=>[name,NotebookViews.column(name) || name]);
      const option=(label,items,value,change)=>{
        const menu=select(items,value,change);
        menu.setAttribute("aria-label",plots.length===1 ? label : label+" "+(index+1));
        return field(label,menu);
      };
      return h("section",{class:"stack"},
        plots.length>1 ? h("strong",{},"Plot "+(index+1)):null,
        option("Mark",[["point","Points"],["bar","Bars"]],block.mark,value=>{block.mark=value;}),
        option("Metric",labels(metrics),block.y,value=>{block.y=value;}),
        option("Group by",labels(choices),block.x,value=>{
          if (block.x===value) return;
          block.x=value;
          // Keep every row and its evidence key. Grouping changes order, never the sample.
          block.sort={column:value,direction:"asc"};
        }));
    };
    root.append(card("Edit view",field("Title",input(draft.title,"Title",value=>{draft.title=value;})),
      ...plots.map(axes),
      row(button("Preview",async()=>{
        if (state.review!==review || !ui.active() || review.busy) return;
        const snapshot=JSON.stringify(draft);
        review.busy=true;
        try {
          const preview=await call("views/preview",{view:JSON.parse(snapshot),view_id:viewID,
            expected_revision,expected_state_revision:review.atState});
          if (!ui.active() || state.review!==review || JSON.stringify(draft)!==snapshot) return;
          await begin("update",{preview,atState:review.atState});
        } finally { review.busy=false; }
      },"primary"),back())));
    return;
  }
  if (review?.kind==="history") {
    root.append(card("View history",status("Page snapshots"),
      ...review.versions.map(version=>button((version.made_at ? new Date(version.made_at).toLocaleString()+" · ":"")+
        version.revision.slice(0,10),async()=>{
          const preview=await call("views/version",{view_id:viewID,restore_from:version.revision});
          await begin("restore",{preview,from:version.revision,project:review.project});
        },"quiet")),back()));
    return;
  }
  if (review?.preview) {
    const preview=review.preview;
    const actions={
      refresh:["Apply refresh",{expected_revision,reviewed_revision:preview.view_revision}],
      update:["Save changes",{expected_revision,expected_state_revision:review.atState,view:preview.view}],
      restore:["Restore version",{restore_from:review.from,project_revision:review.project}]
    };
    const [label,params]=actions[review.kind];
    root.append(card("Preview · "+preview.view.title,
      ...preview.sources.map(source=>row(status(source.from),
        status((result.sources.find(s=>s.id===source.id)?.digest || "").slice(7,17)+" → "+source.digest.slice(7,17)))),
      ...NotebookViews.draw(ui,preview,NotebookViews.blank),
      row(button(label,()=>save(review.kind,params),"primary"),back())));
    return;
  }
  root.append(card(null,
    row(h("h2",{class:"grow"},result.view.title),button("All views",()=>{state.viewID=null;state.plan=null;state.sending=null;return refresh();},"quiet")),
    row(button("Edit",()=>begin("edit",{view:JSON.parse(JSON.stringify(result.view)),atState:result.state.revision}),"quiet"),
      button("History",async()=>{
        const history=await call("roam/history_list",{limit:50,page_id:result.page_id});
        await begin("history",{versions:history.revisions,project:result.project_revision});
      },"quiet")),
    row(NotebookViews.badges(ui,result),outdated ? button("Refresh",async()=>{
      const preview=await call("views/refresh_preview",{view_id:viewID,expected_revision});
      await begin("refresh",{preview});
    },"primary"):null),
    result.state.reset.length ? status("Filters reset","warn"):null,
    NotebookViews.controls(ui,result,live.choose),
    ...runPickers(),...NotebookViews.draw(ui,result,live.look)));

  function runPickers() {
    return result.view.sources.filter(source=>source.kind==="cell_output").map(source=>{
      const runs=[source.action_id,...result.runs.filter(run=>run.source===source.id).map(run=>run.run)];
      if (runs.length<2) return null;
      const node=select(runs.map((run,index)=>[run,index ? "Run "+(index+1):"Saved run"]),
        result.state.runs[source.id] || source.action_id,
        run=>live.write({runs:{...result.state.runs,[source.id]:run}}));
      node.setAttribute("aria-label","Result");
      return field("Result",node);
    });
  }

  // A picture is drawn for one width; another width needs another picture.
  const host=document.getElementById?.("main");
  let drawn=host?.clientWidth;
  const redraw=()=>{
    if (!root.isConnected) return window.removeEventListener("resize",redraw);
    if (Math.abs(host.clientWidth-drawn)<16) return;
    drawn=host.clientWidth;
    void refresh();
  };
  if (drawn && typeof window!=="undefined") window.addEventListener?.("resize",redraw);
  const picked=result.state.selected.length;
  if (picked || result.markers.length || state.sending) root.append(card("Selection",row(status(picked+" selected"),
    picked ? button("Send",async()=>{state.sending=await call("views/send",{view_id:viewID});await refresh();},"primary"):null,
    picked ? button("Clear",()=>live.write({selected:[]}),"quiet"):null,
    result.markers.map(marker=>row(status("◆ "+marker.agent_name+" · "+marker.key+
      (marker.present ? marker.current ? "":" · Outdated" : " · Row missing"),marker.current && marker.present ? "":"warn"),
      button("Clear marker",async()=>{state.fresh=await call("views/marker_clear",{view_id:viewID,agent:marker.agent});await refresh();},"quiet")))),
    state.sending ? h("div",{class:"stack"},
      state.sending.payload.selection.map(group=>h("div",{class:"stack"},
        row(h("strong",{},group.from),status(group.rows.length+" of "+group.total),
          group.split ? status(group.split):null,status(NotebookViews.stateText(group.state))),
        h("div",{class:"list"},group.rows.map(item=>h("div",{"data-send":item.key},item.key))))),
      detail("Exact text",state.sending.context.excerpt),
      detail("Details",{"Source SHA-256":Object.fromEntries(state.sending.payload.selection.map(group=>[group.from,group.digest]))}),
      row(button("Open message",()=>{const {context}=state.sending;state.sending=null;return ui.ask(context);},"primary"),
        button("Cancel",()=>{state.sending=null;return refresh();},"quiet"))):null));

  const actions=result.view.actions || [];
  const prepare=async(action,request)=>{
    if (action.kind==="ask") { state.sending=await call("views/send",{view_id:viewID}); return refresh(); }
    const params={view_id:viewID,action_id:action.id,run:uid(),...(request ? {request_id:request.id}:{})};
    state.plan={params,shown:await call("views/action_preview",params)};
    await refresh();
  };
  const dismiss=async request=>{
    await call("views/request_dismiss",{request_id:request.id});
    state.plan=null;await changed();
  };
  if (actions.length) root.append(card("Actions",
    row(actions.map(action=>button(action.label,()=>prepare(action,null)))),
    result.requests.map(request=>{
      const action=actions.find(item=>item.id===request.action_id);
      return row(status(request.agent_name+" · "+(action?.label || request.action_id),"warn"),
        action && request.view_revision===result.view_revision ? button("Review",()=>prepare(action,request)):status("Outdated","warn"),
        button("Dismiss",()=>dismiss(request),"quiet"));
    }),
    state.plan ? plan(state.plan):null));

  function plan({params,shown}) {
    return h("div",{class:"item stack"},
      row(h("strong",{class:"grow"},shown.label),shown.requested_by ? status(shown.requested_by):null),
      shown.kind==="run_cell" ? h("div",{class:"stack"},status(shown.code_path),
        (shown.changes || []).map(change=>status(change.key+" "+JSON.stringify(change.before)+" → "+JSON.stringify(change.after),"warn")))
        : h("div",{class:"stack"},status(shown.file+" · "+shown.declaration),h("div",{class:"code"},shown.statement),
          h("blockquote",{},shown.claim),shown.readiness==="available" ? null:status("Lean unavailable","bad")),
      detail("Exact inputs",shown.inputs),
      row(button("Approve and run",async()=>{
        const {approval_digest}=shown;
        state.plan=null;
        try { state.fresh=await call("views/action_start",{...params,approval_digest}); }
        catch (error) { await refresh(); throw error; }
        ui.notice(word(state.fresh.status),state.fresh.status==="failed" ? "bad":"");
        await changed();
      },"primary"),button("Decline",()=>params.request_id
        ? dismiss({id:params.request_id}) : (state.plan=null,refresh()),"quiet")));
  }

  root.append(row(button("Page",()=>ui.navigate(result.page_id,viewID),"quiet"),status(pageOf(result.page_id)),
    button("Delete",()=>begin("delete"),"danger")));
});
