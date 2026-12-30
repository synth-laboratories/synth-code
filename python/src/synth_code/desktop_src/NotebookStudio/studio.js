"use strict";

// All notebook data crosses the host boundary as structured values. Project
// text is never parsed as markup, CSS, executable code, or a navigation URL.
window.Studio = (() => {
  const panels = new Map(), sessions = new Map(), pdfCallbacks = new Map();
  const titles = {
    ask: "Ask", outline: "Outline", inbox: "Needs you", plan: "Plan and changes", review: "Review edits", access: "Agent access",
    palette: "Jump to", reading: "Reading view", graph: "Graph", source: "Files and changes", evidence: "Evidence", experiment: "Experiment",
    theory: "Proof", views: "Views", widgets: "Agent tools", paper: "Paper", writeup: "Write-up", community: "Research brief", handoff: "Handoff", roam: "Roam import", history: "Version history", tools: "Local tools"
  };
  const shortcuts = [
    "ask", "graph", "evidence", "experiment", "theory", "paper", "handoff"
  ];
  const uid = () => {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = bytes[6] & 15 | 64;
    bytes[8] = bytes[8] & 63 | 128;
    return [...bytes].map((b, i) => ([4,6,8,10].includes(i) ? "-" : "") +
      b.toString(16).padStart(2,"0")).join("");
  };
  // Below this the old page stays; a flash of "Loading…" reads as a jump.
  const LOADING_AFTER_MS = 200;
  // These pages show the project's files, so the list is read again when one opens and when it is come back to.
  const FILE_PAGES = new Set(["source","theory","paper","experiment","evidence","handoff"]);
  const TEXT_FIELD = "textarea,input:not([type]),input[type=text],input[type=search]";
  let session, position, sequence = 0, noticeTimer, listed = "", watched = "";
  const main = document.getElementById("main");
  const banner = document.getElementById("notice");
  const toolbar = document.getElementById("toolbar");
  function notice(text, tone = "") {
    clearTimeout(noticeTimer);
    banner.hidden = false;
    banner.textContent = String(text);
    banner.className = tone;
    noticeTimer = setTimeout(() => { banner.hidden = true; }, tone === "bad" ? 12000 : 4800);
  }
  function explain(error) {
    const code = error.code;
    return ({
      local_model_unavailable: "Local model unavailable",
      sqlite_busy: "Notebook storage busy",
      sqlite_locked: "Notebook storage busy",
      io_enospc: "Disk full",
      draft_write_failed: "Draft not saved",
      local_model_failed: "Local inference failed",
      remote_provider_offline_refused: "Offline · remote model refused",
      codex_unauthenticated: "Codex sign-in required",
      codex_auth_expired: "Codex session expired",
      codex_throttled: "Codex rate limited",
      codex_usage_limit_reached: "Codex usage limit reached",
      core_sign_in_required: "Sign-in required",
      model_closed: "This project's rule keeps its text from this model",
      model_access_required: "Allow this model for the project first",
      model_access_changed: "The companies behind this model have changed",
      model_rule_unreadable: "The rules of your projects cannot be read, so nothing was sent",
      sent_log_unusable: "The record of what was sent cannot be written, so nothing was sent",
      inkling_unauthenticated: "Synth sign-in required",
      inkling_session_expired: "Synth session expired",
      inkling_throttled: "Shoal rate limited",
      inkling_budget_exhausted: "Synth allowance exhausted",
      invalid_model_provider: "Invalid model provider",
      invalid_provider_model: "Unsupported model",
      provider_inference_failed: "Model request failed",
      provider_timeout: "No answer in time",
      provider_unavailable: "Model endpoint unavailable",
      local_runtime_non_loopback_refused: "Non-loopback runtime refused",
      local_runtime_invalid_config: "Invalid local runtime",
      local_runtime_unavailable: "Local runtime unavailable",
      local_runtime_timeout: "Local runtime timed out",
      local_runtime_protocol_error: "Local runtime protocol error",
      local_runtime_cancelled: "Local turn cancelled",
      local_runtime_limit_exceeded: "Local runtime limit exceeded",
      python_env_changed: "Environment changed",
      python_prepare_failed: "Preparation failed",
      python_prepare_timed_out: "Preparation timed out",
      python_prepared_invalid: "Preparation unreadable",
      model_input_limit: "Selection exceeds the local context limit",
      stale_selection: "The selection has changed",
      stale_check: "Changed since the check",
      lean_edit_outside_declaration: "Outside the declaration",
      lean_edit_other_declaration: "More than this declaration",
      lean_edit_unreadable: "Lean text unreadable",
      ambiguous_selection: "This excerpt occurs more than once",
      stale_project_revision: "New changes on disk",
      file_watch_unavailable: "File changes not followed",
      stale_plan_revision: "The plan has changed",
      stale_plot: "The plotted data has changed",
      pdf_older_than_source: "PDF older than its source",
      line_not_in_pdf: "Line not in PDF",
      place_not_in_source: "No source for this place",
      approval_changed: "The reviewed inputs have changed",
      project_changed: "Project changed",
      concurrent_edit: "Project changed",
      preview_missing: "Preview changed",
      unsaved_text: "Unsaved text",
      page_deleted: "Page deleted",
      lines_on_another_page: "Lines now on another page",
      lines_from_another_page: "Lines from another page",
      the_day_has_another_page: "This day has another page",
      review_target_changed: "The review target changed on disk",
      native_file_changed: "New changes on disk",
      unsafe_owner: "Private storage unavailable",
      unsupported_steer: "This agent only supports queued messages",
      steer_target_finished: "The answer finished first",
      steer_limit: "Too many messages for one answer",
      steer_too_long: "Too long for a running answer",
      missing_lean: "Lean unavailable",
      paused: "Agent paused",
      view_invalid: "Invalid view",
      view_too_large: "View too large",
      view_missing: "View unavailable",
      view_project_changed: "View changed",
      view_source_refused: "Source outside the grant",
      view_agent_refused: "Agent access refused",
      view_source_invalid: "Source could not be read",
      view_source_changed: "Source changed",
      view_source_missing: "Source missing",
      view_state_invalid: "Invalid view state",
      view_state_changed: "Filters changed in another window",
      view_selection_empty: "No rows selected",
      view_selection_stale: "Selected rows are gone",
      view_selection_too_large: "Selection too large",
      view_row_missing: "Row unavailable",
      view_approval_changed: "The reviewed inputs have changed",
      view_action_missing: "Action unavailable",
      widget_invalid: "Invalid tool",
      widget_too_large: "Tool too large",
      widget_missing: "Tool unavailable",
      widget_changed: "The tool has changed",
      widget_code_changed: "The script has changed",
      widget_not_running: "Tool stopped",
      widget_data_unavailable: "Source missing",
      widget_no_message: "No message",
      widget_storage_unavailable: "The saved run could not be read",
      widget_agent_refused: "Agent access refused",
      widget_request_refused: "Not an action of this page",
      block_stale: "The rows have changed",
      block_row_missing: "Row unavailable",
      block_row_hidden: "The filter hides this row",
      block_arg_invalid: "Not a value for this filter",
      block_text_secret: "The text looks like a secret",
      writeup_record_home_unknown: "Record location unavailable",
      writeup_record_unreadable: "Record unreadable",
      writeup_nothing_supported: "No claim with standing evidence",
      writeup_review_changed: "The record has changed",
      writeup_sentence_edited: "Edited by you",
      writeup_author_missing: "No author",
      writeup_file_edited: "The paper was edited by hand",
      writeup_not_ready: "Open findings",
      review_rewrite_refused: "The new wording changes the claim",
      view_action_refused: "Action refused",
      view_action_not_started: "Run not started",
      view_request_missing: "Request unavailable",
      view_request_closed: "Request already closed",
      view_has_children: "Blocks sit under this view",
      view_storage_unavailable: "View storage unavailable",
      view_storage_full: "View storage full",
      index_bridge_whole_notebook_refused: "Narrow selection · whole notebook refused",
      index_bridge_offline_refused: "Index offline",
      index_bridge_audience_invalid: "Invalid audience scope",
      index_bridge_block_not_found: "Selected block unavailable",
      index_bridge_citation_invalid: "Invalid citation",
      index_bridge_host_path_refused: "Host path refused",
      swarms_bridge_unapproved_attachment_refused: "Unapproved attachment refused",
      swarms_bridge_offline_refused: "Swarms offline",
      swarms_bridge_brief_invalid: "Invalid investigation brief",
      swarms_bridge_receipt_invalid: "Invalid investigation receipt",
      swarms_bridge_not_found: "Investigation unavailable",
      swarms_bridge_host_path_refused: "Host path refused",
      card_not_found: "Decision card unavailable",
      card_action_not_found: "Card action unavailable",
      card_stale_digest: "Decision target changed on disk",
      card_invalid_params: "Invalid card request",
      card_store_corrupt: "Decision log unreadable",
      card_action_unsupported: "Card action unavailable"
    })[code] || error.message || "Action unavailable";
  }
  const ACTION_PAGES = new Set(["experiment","evidence","ask","paper","inbox","widgets","theory"]);
  async function action(callback) {
    const before = session;
    try { return await callback(); }
    catch (error) {
      if (session === before) notice(explain(error), "bad");
    }
  }
  function h(tag, attrs = {}, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs)) {
      if (value == null) continue;
      if (name.startsWith("on") && typeof value === "function") {
        element.addEventListener(name.slice(2), ev => action(() => value(ev)));
      } else if (["value","disabled","checked","selected","hidden","readOnly","open"].includes(name)) {
        element[name] = value;
      } else if (name === "src" && tag === "img") {
        if (/^data:image\/(?:png|jpeg);base64,/.test(String(value))) element.src = value;
      } else if (!name.startsWith("on") && !["style","href","src"].includes(name)) {
        element.setAttribute(name, String(value));
      }
    }
    for (const child of children.flat(Infinity)) {
      if (child != null && child !== false) element.append(child instanceof Node ? child : String(child));
    }
    return element;
  }
  const row = (...children) => h("div",{class:"row"},...children);
  const status = (text,tone = "") => h("span",{class:"status "+tone},text);
  const field = (label,node) => h("label",{class:"field"},h("span",{},label),node);
  const card = (label,...children) => h("section",{class:"card"},
    label ? h("h3",{},label) : null,...children);
  const detail = (label,value) => NotebookParts.isRecord(label,value) ?
    NotebookParts.record(h,button,label === "Details" ? value : {[label]:value}) :
    h("details",{},h("summary",{},label),h("pre",{},typeof value === "string" ? value :
      value.every?.(item => typeof item === "string") ? value.join("\n") : JSON.stringify(value,null,2)));
  function button(label, callback, className = "") {
    const control = h("button",{type:"button",class:className},label);
    control.addEventListener("click", ev => {
      if (control.disabled || control.hasAttribute("aria-busy")) return;
      control.setAttribute("aria-busy","true");
      action(() => callback(ev)).finally(() => {
        control.removeAttribute("aria-busy");
      });
    });
    return control;
  }
  const input = (value = "", placeholder = "", change = () => {}, multi = false) =>
    h(multi ? "textarea":"input",{value:value ?? "",placeholder,"aria-label":placeholder || undefined,
      spellcheck:false,oninput:ev => change(ev.target.value)});
  function select(options,value,change = () => {}) {
    const el = h("select",{onchange:ev => change(ev.target.value)});
    for (const option of options) {
      const [key,label] = Array.isArray(option) ? option : [option,option];
      el.append(h("option",{value:String(key)},label));
    }
    if (value != null && [...el.options].some(item => item.value === String(value))) el.value=String(value);
    return el;
  }
  const native = async (type, payload = {}, target = session) => {
    const response = await window.webkit.messageHandlers.notebook.postMessage({
      type,projectID:target?.project.id || "",generation:target?.generation || "",...payload
    });
    if (response?.error) {
      const error = new Error(response.detail || String(response.error).replaceAll("_"," "));
      error.code = response.error;
      error.message = explain(error);  // A page that prints it says the same words as a notice.
      throw error;
    }
    return response?.data;
  };
  const callFor = (target, name, params = {}) => native("request",{action:name,params},target);
  async function update(target) {
    const project = await callFor(target,"project/overview");
    if (session === target && project.id === target.project.id) target.project = project;
    await readMacros(target);
  }
  // Formulas may use what the manuscript defines. One that cannot be read defines nothing, and the Paper page says why.
  async function readMacros(target) {
    const found = await callFor(target,"paper/macros").catch(() => null);
    return session === target && NotebookMath.define((found?.sources || []).map(item => item.text));
  }
  // Files come, go and change their names in other programs. True: the list was another one than the page
  // shows, and the page is drawn again.
  async function reread(target) {
    if (!FILE_PAGES.has(target.panel)) return false;
    await update(target);
    if (session !== target || !FILE_PAGES.has(target.panel) || JSON.stringify(target.project.files) === listed) return false;
    await render();
    return true;
  }
  // Also what the files say may be new. The page is asked, and answers for itself.
  async function lookAgain(target) {
    if (await reread(target)) return true;
    for (const node of document.querySelectorAll("[data-return]")) node.dispatchEvent(new Event("return"));
    return false;
  }
  function navigateTo(target, name, patch = {}, fresh = false) {
    // The app itself marks the words of the page: no panel opens, and the one before Jump to comes back.
    if (target === session && name === "authors") {
      return native("escapePalette",{},target).then(() => native("show",{name,patch},target));
    }
    if (target !== session || !panels.has(name)) return;
    if ((position === "agents" && name !== "ask") ||
        (position === "inspector" && name === "ask" && target.sharedConversation)) {
      return native("show",{name,patch},target);
    }
    if (name === "palette" && target.panel !== "palette") {
      dismissReview();
      Object.assign(target,{previousPanel:target.panel,place:heldPlace()});
    }
    if (position === "inspector" && name !== "palette") {
      void native("saveDraft",{key:"last-inspector",value:name},target);
    }
    target.panel = name;
    target.panels[name] ||= {};
    if (name==="ask" && Object.hasOwn(patch,"thread_id") && patch.thread_id!==target.panels.ask.thread_id) {
      Object.assign(target.panels.ask,{instruction:undefined,plan:null,key:null,context:null,pendingTurn:null,
        mode:"queue",intent:"answer",includeHistory:false,focusTurn:null,follow:false});
      void native("saveDraft",{key:"last-thread",value:patch.thread_id || "new"},target);
    }
    if (name==="review") target.panels.review.blockScope=null;
    if (name==="evidence" && !patch.claimContext && target.panels.evidence.claimContext) {
      Object.assign(target.panels.evidence,{claimContext:null,preview:null,form:null});
    }
    Object.assign(target.panels[name], patch);
    return render(true, fresh || FILE_PAGES.has(name));
  }
  // A refresh builds new controls. The one that had the keyboard is found again by what it is
  // called, then by its place among those of the same name.
  const named = control => control.tagName + "|" + (control.dataset.focus || control.getAttribute("aria-label") ||
    (control.tagName === "BUTTON" || control.tagName === "SUMMARY" ? control.textContent : control.closest("label")?.textContent) || "");
  // A redraw may span a keystroke: what was typed meanwhile goes on in the new field.
  function heldTyping(scope) {
    const before = new Map([...scope.querySelectorAll(TEXT_FIELD)].map(field => [field,field.value]));
    return next => {
      for (const [field,value] of before) {
        if (field.value === value || field.dataset.composer) continue;
        const same = [...next.querySelectorAll(TEXT_FIELD)].filter(other => named(other) === named(field));
        if (same.length !== 1 || same[0].readOnly || same[0].value === field.value) continue;
        same[0].value = field.value;
        same[0].dispatchEvent(new Event("input"));
      }
    };
  }
  const reachable = scope => [...scope.querySelectorAll("button,summary,input,select,textarea,[tabindex]")]
    .filter(control => !control.disabled);
  function heldFocus(scope) {
    const control = document.activeElement, controls = reachable(scope);
    if (!controls.includes(control)) return () => {};
    const name = named(control), text = control.matches(TEXT_FIELD) ?
      [control.value,control.selectionStart,control.selectionEnd] : null;
    const place = controls.filter(other => named(other) === name).indexOf(control);
    return next => {
      if (document.activeElement && document.activeElement !== document.body) return;
      const same = reachable(next).filter(other => named(other) === name);
      const found = same[place] || same.at(-1);
      found?.focus({preventScroll:true});
      if (text && found?.matches(TEXT_FIELD) && found.value === text[0]) found.setSelectionRange(text[1],text[2]);
    };
  }
  // The palette covers a page. Escape brings it back as it was left: its scroll place, the control that
  // had the keyboard, and the selection in it.
  function heldPlace() {
    const control = document.activeElement, focus = heldFocus(main), top = main.scrollTop;
    const text = main.contains(control) && control.matches(TEXT_FIELD) ?
      [control.value,control.selectionStart,control.selectionEnd,control.scrollTop,control.scrollLeft] : null;
    return () => {
      focus(main);
      const next = document.activeElement;
      if (text && main.contains(next) && next.value === text[0]) {
        next.setSelectionRange(text[1],text[2]);
        Object.assign(next,{scrollTop:text[3],scrollLeft:text[4]});
      }
      main.scrollTop = top;
    };
  }
  function arrowKeys(event) {
    const step = {ArrowRight:1,ArrowLeft:-1}[event.key];
    const list = [...event.currentTarget.querySelectorAll("button")], at = list.indexOf(event.target);
    if (!step || at < 0) return;
    event.preventDefault();
    const next = list[(at + step + list.length) % list.length];
    next.focus();
    next.scrollIntoView({block:"nearest",inline:"nearest"});
  }
  function header(target) {
    const keep = heldFocus(toolbar);
    toolbar.replaceChildren();
    if (position === "agents") {
      toolbar.hidden = true;
      return;
    }
    toolbar.hidden = false;
    const picker = select([...new Set([...shortcuts,...Object.keys(titles)])].filter(key=>key!=="community" || target.community).map(key=>[key,titles[key]]),target.panel,name => navigateTo(target,name));
    picker.setAttribute("aria-label","Inspector");
    const close = button("×",() => native("close"),"quiet icon");
    close.title = "Hide inspector";
    close.setAttribute("aria-label","Hide inspector");
    const find = button(titles.palette,() => navigateTo(target,"palette"),"quiet");
    find.addEventListener("mousedown",event => event.preventDefault()); // the page keeps the keyboard until the palette has it
    const head = row(picker,find,close);
    head.classList.add("top");
    const tools = h("nav",{"aria-label":"Research tools",onkeydown:arrowKeys},shortcuts.map(key => {
      const b = button(titles[key],() => navigateTo(target,key),"quiet"+(target.panel === key?" selected":""));
      b.setAttribute("aria-pressed",String(target.panel === key));
      return b;
    }));
    toolbar.append(head,tools);
    tools.querySelector(".selected")?.scrollIntoView({block:"nearest",inline:"nearest"});
    keep(toolbar);
  }
  async function bindEditor(target, node, path, line, save, find) {
    const key="caret-"+path;
    node.dataset.editor=key;
    const saved=await native("loadDraft",{key},target);
    let cursor;
    try { cursor=saved ? JSON.parse(saved):null; } catch { cursor=null; }
    let last=saved;
    const remember=()=>{
      if (!node.isConnected || target!==session) return;
      const value=JSON.stringify([node.selectionStart,node.selectionEnd,node.scrollTop,node.scrollLeft]);
      if (last===value) return;
      last=value;
      void action(()=>native("saveDraft",{key,value},target));
    };
    for (const event of ["input","select","keyup","mouseup","blur","scroll"]) node.addEventListener(event,remember);
    node.addEventListener("keydown",event=>{
      if (event.isComposing || !event.metaKey) return;
      const key=event.key.toLowerCase();
      if (key==="s") { event.preventDefault(); action(save); }
      if (key==="f" && find) { event.preventDefault(); find.focus(); find.select(); }
    });
    return ()=>{
      if (!line && document.activeElement===node) return;
      if (line) {
        const index=Math.max(1,Math.floor(Number(line)));
        const offset=index===1 ? 0 : node.value.split("\n").slice(0,index-1).join("\n").length+1;
        node.setSelectionRange(offset,offset);
        node.scrollTop=Math.max(0,(index-4)*19);
      } else if (Array.isArray(cursor) && cursor.length===4 && cursor.every(Number.isFinite)) {
        node.setSelectionRange(cursor[0],cursor[1]);
        node.scrollTop=cursor[2];
        node.scrollLeft=cursor[3];
      }
    };
  }
  // The host follows the project's Lean files while the Proof page is seen, and tells the page as "stale".
  // Its watch ends with the project, so another generation asks anew.
  function watchLean(target) {
    const wanted = target.panel === "theory" && document.visibilityState !== "hidden" ? target.generation : "";
    if (wanted === watched) return;
    const ending = watched === target.generation;
    watched = wanted;
    if (wanted || ending) void action(() => native("lean-watch",{on:!!wanted},target));
  }
  // `fresh` also reads the project again, behind the new page's own tab and "Loading…".
  // Private previews are local to one rendering. Drop them before heldTyping
  // can carry text between unrelated controls with the same field label.
  let reviewEpoch = 0, reviewHidden = false, reviewTimer;
  function dismissReview() {
    clearTimeout(reviewTimer);
    reviewEpoch++;
    main.querySelector("[data-question-review]")?.remove();
    const review = main.querySelector("dialog.question-review");
    if (review) { review.close(); review.remove(); }
  }
  async function render(reset = false, fresh = false) {
    dismissReview();
    const target = session;
    if (!target) return;
    const panel = target.panel;
    const version = ++sequence;
    const epoch = reviewEpoch;
    const reviewActive = () => !reviewHidden && epoch === reviewEpoch && session === target && version === sequence;
    function expireReview(expires, close) {
      if (!reviewActive()) return;
      clearTimeout(reviewTimer);
      reviewTimer = setTimeout(() => { if (reviewActive()) close(); }, Math.max(0, expires * 1000 - Date.now()));
    }
    const previous = reset ? 0 : main.scrollTop;
    const root = h("div",{class:"stack panel "+panel});
    const state = target.panels[panel] ||= {};
    const mounted=[];
    const typed = reset ? null : heldTyping(main);
    let shown = "";
    header(target);
    watchLean(target);
    const call = (name,params) => callFor(target,name,params);
    const show = (name,patch={}) => navigateTo(target,name,patch);
    const notify = (message,tone) => target === session && notice(message,tone);
    const refresh = () => {
      if (target === session && panel === target.panel) return render();
    };
    const reload = () => {
      if (target === session && panel === target.panel) return render(false,true);
    };
    const changed = async () => {
      if (target !== session) return;
      await update(target);
      await native("changed",{},target);
      return refresh();
    };
    const ask = (selection,intent="answer") => show("ask",{
      context:{revision:target.project.revision,...selection},plan:null,
      intent,pendingTurn:null
    });
    const pdf = async (base64,page=1,callback=null,point=null) => {
      const id = uid();
      if (callback) pdfCallbacks.set(id,{target,callback});
      try { await native("pdf",{base64,page,id,interactive:!!callback,...(point ? {x:point.x,y:point.y} : {})},target); }
      catch (error) {pdfCallbacks.delete(id); throw error;}
    };
    const loading = reset ? setTimeout(() => {
      if (version === sequence) main.replaceChildren(h("div",{class:"loading"},"Loading…"));
    },LOADING_AFTER_MS) : null;
    main.setAttribute("aria-busy","true");
    try {
      if (fresh) await update(target);
      if (version !== sequence) return;
      shown = JSON.stringify(target.project.files);
      await panels.get(panel)({
        root,state,reviewActive,expireReview,project:target.project,get selection() {return target.selection;},position,entering:reset,
        openFile:target.panels.source,
        h,row,button,status,card,field,detail,input,select,uid,
        call,show,ask,changed,refresh,reload,action,notice:notify,pdf,
        reason:code => explain({code,message:String(code).replaceAll("_"," ")}),
        onMount:callback=>mounted.push(callback),
        bindEditor:async (...args)=>mounted.push(await bindEditor(target,...args)),
        active:() => session === target && target.panel===panel && version===sequence,
        community:target.community ? (operation,params={}) => native("community",{operation,...params},target) : null,
        repository:target.repository ? (operation,params={}) => native("repository",{operation,...params},target) : null,
        questionFile:params => native("questionFile",{params},target),
        choose:(kind,suggestedName="") => native("choose",{kind,suggestedName},target),
        navigate:(pageID,blockID=null) => native("navigate",{pageID,blockID},target),
        switchMode:mode => native("mode",{mode},target),
        openProject:path => native("project",{path},target),
        recentProjects:() => native("recentProjects",{},target),
        recentThread:(id,thread) => native("recentThread",{target:id,thread},target),
        recentInbox:id => native("recentInbox",{target:id},target),
        projectCommand:command => native("projectCommand",{command},target),
        saveDraft:(key,value) => native("saveDraft",{key,value},target),
        loadDraft:key => native("loadDraft",{key},target),
        focusThread:thread_id => native("thread",{thread_id},target),
        syncTree:(threads,active) => native("tree",{threads,active},target),
        beside:(pageID,blockID) => native("beside",{pageID,blockID},target),
        ...(target.liveAgentBridge ? { sendToCodingAgent: handoff => {
          // Preserve the service receipt byte for byte. Format only its resolved selection for the draft.
          const trial = handoff.selection?.kind === "trial" ? { trialQuote: NotebookQuote.text(handoff.selection) } : {};
          return native("sendToCodingAgent", { handoff, ...trial }, target);
        } } : {})
      });
    } catch (error) {
      if (version !== sequence) return;
      root.replaceChildren(card(titles[panel],status(explain(error),"bad"),row(
        button("Retry",async () => {await update(target); await refresh();}),
        panel === "tools" ? null : button("Local tools",() => show("tools"),"quiet"))));
    } finally { clearTimeout(loading); }
    if (version !== sequence) return;
    if (!reviewActive()) root.querySelector("[data-question-review]")?.remove();
    if (!root.querySelector("[data-question-review]")) typed?.(root);
    listed = shown;
    const focused = document.activeElement;
    const nextInput = root.querySelector("textarea[data-editor]");
    const editing = document.hasFocus() && focused?.dataset?.editor && !focused.readOnly &&
      nextInput?.dataset.editor === focused.dataset.editor && !nextInput.readOnly;
    // A long refresh may span a keystroke. Prefer the active, journaled draft
    // over the earlier snapshot, but never copy a submitted message back in.
    if (editing && focused.dataset.composer && focused.value===state.instruction && focused.value!==nextInput.value) {
      nextInput.value=focused.value;
    }
    const sameDraft = editing && focused.value===nextInput.value;
    const caret = sameDraft ? [focused.selectionStart,focused.selectionEnd,focused.scrollTop] : null;
    const keep = reset || caret ? null : heldFocus(main);
    main.replaceChildren(root);
    keep?.(main);
    if (caret) {
      nextInput.focus({preventScroll:true});
      nextInput.setSelectionRange(caret[0],caret[1]);
      nextInput.scrollTop=caret[2];
    }
    main.removeAttribute("aria-busy");
    main.scrollTop = previous;
    for (const ready of mounted) ready();
    // An action that this page does not have now says so.
    if (ACTION_PAGES.has(panel) && state.reveal) {
      delete state.reveal;
      notice("Not available here","warn");
    }
    if (state.press) {
      const label = state.press;
      delete state.press;
      const control = [...root.querySelectorAll("button")].find(item => item.firstChild?.textContent === label && !item.disabled);
      if (control) control.click(); else notice("Not available here","warn");
    }
    if (reset && panel === "palette") {
      const query=root.querySelector("input");
      query?.focus();
      query?.select();
    }
    if (panel === "ask" && state.follow) {
      if (position!=="agents") main.scrollTop = main.scrollHeight;
      state.follow=false;
    }
  }
  async function receive(evt) {
    if (evt.type === "init") {
      dismissReview();
      position = evt.position;
      document.body.className = position;
      const key = JSON.stringify([evt.project.id,evt.project.path]);
      const old = sessions.get(key);
      if (old && evt.generation !== old.generation) delete old.panels.community;
      session = {project:evt.project, selection:evt.selection, generation:evt.generation,
        sharedConversation:!!evt.sharedConversation, liveAgentBridge:!!evt.liveAgentBridge, community:!!evt.community, repository:!!evt.repository, panels:old?.panels || {},
        panel:old?.panel || (position === "agents" ? "ask":"palette")};
      sessions.set(key,session);
      banner.hidden = true;
      const initial = session;
      if (!old && position==="inspector") {
        const previous = await native("loadDraft",{key:"last-inspector"},initial);
        if (initial!==session || initial.panel!=="palette" || initial.shown) return;
        if (panels.has(previous) && previous!=="ask" && (previous!=="community" || initial.community)) initial.panel = previous;
      }
      if (initial!==session) return;
      await render(false);
      if (await readMacros(initial)) return render(false);
      return;
    }
    if (evt.type === "empty") {
      ++sequence; session = null;
      toolbar.replaceChildren();
      main.replaceChildren(h("div",{class:"welcome"},h("h1",{},"Synth Code"),
        status(evt.message || "Local workspace"),row(
          button("Open project",() => native("projectCommand",{command:"open"}),"primary"),
          button("New notebook",() => native("projectCommand",{command:"create"})),
          button("Research examples",() => native("projectCommand",{command:"example"})))));
      return;
    }
    if (!session || evt.generation !== session.generation) return;
    const target = session;
    if (evt.type === "community" && target.panel === "community") return render(false);
    if (evt.type === "repository" && target.panel === "handoff") return render(false);
    if (evt.type === "writeup" && target.panel === "writeup") return render(false);
    if (evt.type === "show") {
      target.shown=true;
      if (evt.selection !== undefined) target.selection = evt.selection;
      return navigateTo(target,evt.name,evt.patch || {},true);
    }
    if (evt.type === "selection") {
      const prior = target.selection;
      target.selection = evt.selection;
      if (prior?.revision !== evt.selection?.revision && evt.selection?.revision !== target.project.revision) {
        await update(target);
      }
      if (target===session && target.panel==="community" && prior?.selectedText!==evt.selection?.selectedText) return render(false);
      if (target !== session || (prior?.blockID===evt.selection?.blockID &&
          prior?.pageID===evt.selection?.pageID && prior?.revision===evt.selection?.revision)) return;
      if (["theory","experiment","evidence","palette","paper","ask","reading","graph","handoff"].includes(target.panel) &&
          !document.activeElement.matches("input,select,textarea")) return render();
    }
    if (evt.type === "pdf-selection") {
      const entry = pdfCallbacks.get(evt.id);
      if (entry?.target===session) return entry.callback(evt.page,evt.x,evt.y);
    }
    if (evt.type === "pdf-closed") pdfCallbacks.delete(evt.id);
    if (evt.type === "notice") return notice(evt.message);
    if (evt.type === "stale") {
      dismissReview();
      if (FILE_PAGES.has(target.panel)) { if (await lookAgain(target)) return; } else await update(target);
      if (target===session && !document.activeElement.matches("input,select,textarea") &&
          ["inbox","review","ask","evidence","access","graph","views","widgets","history"].includes(target.panel)) return render();
    }
    if (evt.type === "anchor") {
      const historical=await callFor(target,"project/revision",{revision:evt.revision});
      const page=historical.pages.find(p=>p.id===evt.pageID);
      if (!page || session!==target) return;
      ++sequence;
      main.replaceChildren(card("Historical reference",status(evt.revision),
        h("h2",{},page.title),...page.blocks.filter(b=>!evt.blockID||evt.blockID===b.id)
          .map(b=>NotebookMath.prose(h,b.text)),button("Back",()=>render(true))));
    }
  }
  function ready() {
    NotebookParts.copiesWith((text,from)=>native("copy",{text,...(from ? {from} : {})}));
    banner.addEventListener("click",()=>{banner.hidden=true;});
    window.addEventListener("unhandledrejection",ev=>notice(explain(ev.reason),"bad"));
    window.addEventListener("error",()=>notice("Panel failed to load","bad"));
    // Back from another program, or from another part of this window: the pointer arrives before a click does.
    let returning=false;
    const back=()=>action(async()=>{
      if (returning || !session) return;
      returning=true;
      try {
        await lookAgain(session);
      } finally { returning=false; }
    });
    window.addEventListener("focus", () => {
      if (main.querySelector("[data-question-review]")) return action(() => render());
      return back();
    });
    document.addEventListener("visibilitychange",()=>{
      if (!session) return;
      watchLean(session);
      reviewHidden = document.visibilityState === "hidden";
      if (reviewHidden) return dismissReview();
      if (session.panel === "ask") return action(() => render());
      return back();
    });
    document.addEventListener("mouseenter",event=>{ if (event.target===document.documentElement) return back(); },true);
    document.addEventListener("keydown",event => {
      if (event.key==="Escape" && session?.panel==="palette") {
        event.preventDefault();
        const original=session;
        action(async()=>{
          await native("escapePalette",{},original);
          if (original.previousPanel && original===session) {
            const {previousPanel:previous,place}=original;
            Object.assign(original,{previousPanel:null,place:null});
            await navigateTo(original,previous);
            if (original===session && original.panel===previous) place();
          }
        });
        return;
      }
      if (event.key==="Escape" && !banner.hidden) { banner.hidden=true; return; }
    });
    for (const type of ["dragover","drop"]) document.addEventListener(type,e=>e.preventDefault());
    return action(()=>native("ready"));
  }
  return {register:(name,callback)=>panels.set(name,callback),receive:e=>action(()=>receive(e)),ready};
})();
