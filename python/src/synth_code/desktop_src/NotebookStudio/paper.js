Studio.register('paper', async function render(ui) {
  const ISSUES = 6;  // Shown at once; the rest is one step away.
  const UNCHECKED = {tex_not_text: 'Not UTF-8 text', bib_not_text: 'Not UTF-8 text', bib_entries_left: 'Entries left out',
    input_unreadable: 'Input unreadable', run_store_unsafe: 'Run record not private', run_store_unreadable: 'Run record unreadable',
    run_malformed: 'Run damaged', lean_unreadable: 'Lean file unreadable', lean_malformed: 'Lean file not parsed',
    assumptions_not_recorded: 'Assumptions not recorded', lean_too_large: 'Lean file too large', lean_files_left: 'Lean files left out from'};
  const {root, state, selection, project, call, h, button, field, input, select, row,
    card, status, detail, ask, show, refresh, navigate, changed, uid, pdf, action} = ui;
  const run = (name, params = {}) => call('paper/' + name, params);
  const {author, loadAuthor, menu, part, elapsed} = NotebookParts;
  const {insertBlock, insertInline, sourceDiff, scopeMarks, askedWords, noticeCard} = NotebookPaperSource;
  const prism = typeof NotebookPaperPrism !== 'undefined' ? NotebookPaperPrism : null;
  state.page = ui;  // The page as it is drawn now: a build outlives several.
  let manuscriptCard,buildCard;
  function invalidateManuscript() {
    state.manuscriptReview = null;
    state.manuscriptParams = null;
    manuscriptCard?.remove();
  }
  const set = (key, value) => {
    if (key !== 'pdfPath') invalidateManuscript();
    state[key] = value;
  };
  await loadAuthor(ui);
  let inventory;
  try { inventory = await run('inspect'); }
  catch (error) {
    root.append(row(status('Unavailable · ' + error.message, 'warn'), button('Refresh', refresh, 'quiet')));
    return;
  }
  const files = inventory.files.map(item => item.path);
  const editable = files.filter(path => /\.(tex|bib|cls|sty)$/i.test(path) && !inventory.unsupported.includes(path));
  if (state.root===undefined) state.root=await ui.loadDraft("paper-root");
  if (state.path===undefined) state.path=await ui.loadDraft("paper-source");
  state.root = inventory.roots.includes(state.root) ? state.root : (inventory.root || '');
  const file = state.path && editable.includes(state.path) ? state.path : (state.root || editable[0] || '');
  // Deleted or renamed elsewhere: its unsaved text stays, one step away.
  if (state.path && state.path!==file) state.lost=state.path;
  if (state.lost && !editable.includes(state.lost) && await ui.loadDraft("source-"+state.lost)) root.append(row(
    status('File unavailable · '+state.lost,'warn'),button('Unsaved source',()=>show('source',{path:state.lost}),'quiet')));
  const trails=inventory.manuscripts || [];
  state.citationPath=trails.includes(file) ? file : (trails.includes(state.root) ? state.root : '');
  const draftKey="source-"+file, discarded=discardedDraft(ui,file);
  const undoKey="paper-undo-"+file;
  async function openFile(path, line) {
    state.path=path;
    state.line=line;
    state.review=null;
    state.traceResult=null;
    await ui.saveDraft("paper-source",path);
    return refresh();
  }
  let conflict=false;
  let base='';
  if (file) {
    const [current,stored,undo]=await Promise.all([run('read',{path:file}),
      ui.loadDraft(draftKey),ui.loadDraft(undoKey)]);
    if (!ui.active()) return;
    const draft=stored ? JSON.parse(stored):null;
    if (draft && (draft.path!==file || typeof draft.text!=='string')) throw Error("Invalid source draft");
    if (state.rememberedFile!==file) {
      await ui.saveDraft("paper-source",file);
      if (!ui.active()) return;
      state.rememberedFile=file;
    }
    state.path=file;
    state.loaded=current;
    state.text=draft?.text ?? current.text;
    state.undo=undo;
    base=draft?.base || current.sha256;
    conflict=base!==current.sha256 && state.text!==current.text;
    if (state.review?.path!==file || state.review?.before!==current.sha256 ||
        state.review?.after_text!==state.text) state.review=null;
  } else { state.loaded=null; }
  // Macros are defined in the root and in what its preamble reads.
  async function macroSources() {
    if (!file.toLowerCase().endsWith('.tex')) return [];
    const cache = state.macroCache ||= {};
    const load = async path => {
      const sha = inventory.files.find(item => item.path === path).sha256;
      if (path === file) return state.loaded.text;
      if (cache[path]?.sha !== sha) cache[path] = {sha, text: (await run('read', {path})).text};
      return cache[path].text;
    };
    if (!editable.includes(state.root)) return [];
    const root = await load(state.root);
    const body = root.indexOf('\\begin{document}');
    const preamble = body < 0 ? Infinity : root.slice(0, body).split('\n').length;
    const read = inventory.references.filter(item => item.source === state.root && item.line <= preamble &&
      ['input', 'include', 'usepackage', 'documentclass'].includes(item.kind)).flatMap(item => item.matches);
    const others = [...new Set(read)].filter(path => path !== file && editable.includes(path)).slice(0, 8);
    return [...await Promise.all(others.map(load)), ...(state.root === file ? [] : [root])];
  }
  const macroTexts = await macroSources();
  if (!ui.active()) return;
  const rootSelect = select([['', 'No root selected'], ...inventory.roots.map(path => [path, path])],
    state.root, async value => {
      state.root = value; state.buildReview = null;
      await ui.saveDraft("paper-root",value);
      if (value) return openFile(value,1);
      return refresh();
    });
  const [buildList, evidenceListing, auditReport, bibInitial, enginesReport, prismStatus] = await Promise.all([
    run('builds'), call('evidence/list', {}), run('audit', {}),
    run('bib_search', {query: state.bibQuery || '', limit: 50}), run('engines', {probe: false}), run('prism_status', {}),
  ]);
  if (!ui.active()) return;
  const engineLabels = {pdflatex: 'pdfLaTeX', xelatex: 'XeLaTeX', lualatex: 'LuaLaTeX'};
  const allowedEngines = Array.isArray(enginesReport?.allowed_engines) && enginesReport.allowed_engines.length
    ? enginesReport.allowed_engines : ['pdflatex', 'xelatex', 'lualatex'];
  if (!allowedEngines.includes(state.engine)) state.engine = 'pdflatex';
  const engineInfo = enginesReport?.engines || {};
  const engineSelect = select(allowedEngines.map(name => {
    const info = engineInfo[name];
    const suffix = enginesReport.available && info?.available === false ? ' · unavailable' : '';
    return [name, (engineLabels[name] || name) + suffix];
  }), state.engine, value => {
    state.engine = value;
    state.buildReview = null;
    return refresh();
  });
  const engineHint=inventory.engine_hints?.[state.root];
  const setup = [row(field('Document root', rootSelect), field('Engine', engineSelect),
      button('Import ZIP', () => { state.prismImportOpen = true; return refresh(); }, 'quiet')),
    state.root && engineHint && engineHint!==state.engine ? status(engineHint==="other" ?
      "Unsupported engine directive":"Source requests "+engineHint,"warn") : null,
    inventory.unsupported.length ? detail('Unsupported encoding',inventory.unsupported) : null,
    inventory.unsafe_names?.length ? detail('Names a build refuses',inventory.unsafe_names) : null];
  const blockChoices = project.pages.flatMap(page => page.blocks.map(block => ({page, block})));
  const pinHeads = new Map();
  for (const pin of evidenceListing.pins || []) pinHeads.set(pin.evidence_id, pin);
  const insertablePins = [...pinHeads.values()].filter(pin => !pin.withdrawn).reverse();
  if (state.snippetRevision && !insertablePins.some(pin => pin.revision === state.snippetRevision)) {
    state.snippetRevision = '';
    state.snippetPreview = null;
  }
  const place = item => item.location || item.path + ':' + item.line;
  const problem = (name, target, item, tone) => {
    const control = button('', () => openFile(item.file || item.path, item.line), 'item');
    control.append(h('div', {class: 'row problem'}, h('span', {class: 'mark ' + tone}), h('span', {class: 'problem-name'}, name),
      h('span', {class: 'grow'}, target), h('span', {class: 'muted small'}, place(item))));
    return control;
  };
  const issues = auditReport?.issues || [], warnings = auditReport?.bib_warnings || [];
  const listed = issues.slice(0, state.allIssues ? 100 : ISSUES);
  const unchecked = auditReport?.unchecked || [];
  const audit = issues.length || warnings.length || unchecked.length ? card(
    auditReport.issue_count + (auditReport.issue_count === 1 ? ' issue' : ' issues'),
    unchecked.length ? row(status('Not fully checked', 'warn')) : null,
    unchecked.length ? detail('Not checked · ' + unchecked.length,
      unchecked.map(item => (UNCHECKED[item.code] || item.code.replaceAll('_', ' ')) + ' · ' + item.target)) : null,
    h('div', {class: 'list'}, ...listed.map(item =>
      problem(item.label, item.target, item, item.severity === 'error' ? 'bad' : 'warn'))),
    listed.length < issues.length ? button('All ' + auditReport.issue_count + ' issues',
      () => { state.allIssues = true; return refresh(); }, 'quiet') : null,
    warnings.length ? detail('.bib warnings · ' + warnings.length, warnings) : null) : null;
  const builds = buildList.builds.filter(item=>!state.root || item.root===state.root);
  state.build = builds.some(item => item.id === state.build) ? state.build : builds.at(-1)?.id || '';
  const currentBuild = builds.find(item => item.id === state.build);
  const lastPDF = builds.filter(item=>item.root===currentBuild?.root && item.state==='succeeded').at(-1);
  const parts = [];
  const displayed = currentBuild?.state==='succeeded' ? currentBuild : lastPDF;
  async function viewPDF(buildId, page = 1, point = null) {
    const result = await run('pdf', {build_id: buildId});
    if (result.stale && !prism) { ui.notice("Historical PDF · source changed", "warn"); return pdf(result.base64, page); }
    if (result.stale) ui.notice("Stale PDF · source changed", "warn");
    return pdf(result.base64, page, async (pageNumber, x, y) => action(async () => {
      if (prism) return prism.inverseJump(ui, run, openFile, {buildId, page: pageNumber, x, y});
      const mapped = await run('pdf_to_source', {build_id: buildId, page: pageNumber, x, y});
      await openFile(mapped.results[0].Input, mapped.results[0].Line);
    }), point);
  }
  // With two papers in a project, the PDF of one says nothing about a file of the other.
  const outside = item => item.state === 'succeeded' && !item.source_files.includes(file);
  const builtWord = item => ({succeeded: outside(item) ? 'Not in PDF' : item.stale ? 'PDF stale' : 'PDF current', failed: 'Build failed',
    cancelled: 'Build cancelled', in_doubt: 'Build in doubt'})[item.state] || item.state;
  let write = async () => true, caretLine = () => 1;
  async function showInPDF(build) {
    if (build.stale || !file.toLowerCase().endsWith('.tex') || !build.source_files.includes(file)) return viewPDF(build.id);
    if (prism) {
      try { return await prism.forwardJump(ui, run, viewPDF, {buildId: build.id, file, line: caretLine()}); }
      catch { return viewPDF(build.id); }
    }
    try {
      const [place] = (await run('source_to_pdf', {build_id: build.id, path: file, line: caretLine()})).results;
      return viewPDF(build.id, Number(place.Page), {x: Number(place.x), y: Number(place.y)});
    } catch (error) { if (error.code !== 'line_not_in_pdf') throw error; return viewPDF(build.id); }
  }
  async function compile(preview, params, drafts) {
    if (state.pendingBuild) return;
    Object.assign(state, {pendingBuild: preview.id, buildSince: Date.now()});
    state.buildReview = null;
    let built;
    try {
      const completion = run('build', {...params, approval_digest: preview.approval_digest});
      void refresh();
      built = await completion;
      state.build = built.id;
    } finally {
      state.pendingBuild = null;
      await changed();
    }
    if (!state.page.active()) return;
    if (drafts.length) ui.notice(drafts.length + ' unsaved, not in PDF', 'warn');
    if (built.state === 'succeeded') return showInPDF(built); // Else the first error opens at its line, unless the person types.
    const {path, file: named = path, line} = built.locations?.[0] || {};
    if (editable.includes(named) && !document.activeElement?.matches?.('textarea,input')) await openFile(named, line);
  }
  // Saves the open source and compiles. A person approves the tools and inputs once, and again
  // only when something they did not write here has changed.
  const buildButton = button('Build', async () => {
    if (!state.root) return ui.notice('No document root selected');
    if (state.pendingBuild) return ui.notice('Build in progress');
    if (!await write()) return refresh();
    const params = {id: uid(), root: state.root, engine: state.engine || 'pdflatex'};
    const preview = await run('build_preview', params);
    if (!state.page.active() || state.root !== params.root) return;
    const drafts = [];
    for (const path of preview.source_files) {
      if (path !== file && editable.includes(path) && await ui.loadDraft('source-' + path)) drafts.push(path);
    }
    if (!preview.asks.length) return compile(preview, params, drafts);
    state.buildReview = {preview, params, drafts};
    return changed();
  }, enginesReport.available && !state.buildReview && !state.review ? 'primary' : '');
  buildButton.title = '⌘↩';
  const inPDF = displayed && !displayed.stale && displayed.source_files.includes(file);
  const pdfButton = displayed && button(displayed!==currentBuild ? 'Last PDF' : inPDF ? 'Show in PDF' : 'Open PDF',
    () => showInPDF(displayed), 'quiet');
  if (inPDF) pdfButton.title = '⌥⌘J';
  const faults = currentBuild && currentBuild.state !== 'succeeded' ? currentBuild.locations || [] : [];
  const prismErrors = prism ? prism.normalizeErrors(prismStatus, faults) : faults;
  const pdfState = () => [
    state.pendingBuild ? elapsed(status, 'Compiling', state.buildSince, () => state.pendingBuild) : currentBuild ? status(builtWord(currentBuild) + (faults.length ? ' · ' + faults.length + (faults.length === 1 ? ' error' : ' errors') : ''),
      outside(currentBuild) ? '' : currentBuild.state !== 'succeeded' ? 'bad' : currentBuild.stale ? 'warn' : 'good') :
      enginesReport.available ? status('No PDF') : null,
    state.pendingBuild ? button('Cancel build', async () => {
      if (!state.pendingBuild) return;
      await run('cancel', {build_id: state.pendingBuild});
      ui.notice('Cancellation requested');
    }, 'quiet') : null,
    ...(prism ? prism.statusBadges(ui, prismStatus) : []),
    displayed && displayed!==currentBuild && displayed.stale && !prismStatus?.pdf_stale ? status('Stale PDF', 'warn') : null,
    displayed ? pdfButton : null,
    enginesReport.available ? null : status('No TeX toolchain', 'warn'),
    enginesReport.available ? null : button('Local tools', () => show('tools'), 'quiet')];
  const buildErrors = () => prism
    ? prism.renderErrors(ui, prismErrors, openFile, {file, stale: currentBuild?.stale, saved: state.text === state.loaded?.text, text: state.text})
    : (!faults.length ? [] : [h('div', {class: 'list'}, problem(faults[0].message, '', faults[0], 'bad'))]);
  function reviewBuild() {
    if (!state.buildReview) return null;
    const {preview, params, drafts} = state.buildReview;
    buildCard=card('Approve build',
      row(status(preview.root), status(engineLabels[preview.engine] || preview.engine), status('Shell escape off')),
      ...askedWords(preview.asks).map(([name, tone, items]) => row(status(name, tone),
        h('span', {class: 'small grow'}, items.slice(0, ISSUES).join(', ') + (items.length > ISSUES ? ' +' + (items.length - ISSUES) : '')))),
      drafts.length ? row(status('Not saved', 'warn'), ...drafts.map(path => button(path, () => openFile(path), 'quiet'))) : null,
      row(button('Approve and build', () => {
        if (state.buildReview?.preview !== preview) return;
        return compile(preview, params, drafts);
      }, 'primary'), button('Cancel', () => { state.buildReview = null; return refresh(); }, 'quiet')),
      preview.missing.length ? detail('Missing inputs', preview.missing) : null,
      preview.claim_review?.length ? detail('Claims needing review',preview.claim_review):null,
      detail('Inputs · ' + Object.keys(preview.inputs).length, preview.inputs),
      detail('Tools · ' + Object.keys(preview.tools).length, preview.tools));
    return buildCard;
  }
  const buildReview = reviewBuild();
  if (file && state.loaded) {
    const persist=()=>ui.saveDraft(draftKey, state.text===state.loaded.text ? "" :
      JSON.stringify({text:state.text,base,path:file}));
    const dirty=()=>state.text!==state.loaded.text;
    // A textarea normalizes line endings. Map both draft and quote offsets back
    // to the source convention before comparing them to disk.
    const sourceText=sourceEncoding(state.text || state.loaded.text);
    const editor=input(state.text,'TeX source',async value=>{
      state.text=sourceText(value);
      state.review=null;
      state.buildReview=null;
      buildCard?.remove();
      indicator.textContent=dirty() ? 'Unsaved source':'Saved';
      saveButton.disabled=conflict;
      edits.hidden=!dirty();
      for (const back of [undoButton,recovered]) if (back) back.hidden=dirty();
      reviewCard?.remove();
      scheduleMath();
      await persist();
    },true);
    editor.classList.add('mono');
    editor.rows=18;
    editor.setAttribute('aria-label',file+' · source');
    editor.autocapitalize='off';
    editor.autocorrect='off';
    const indicator=status(dirty()?'Unsaved source':'Saved');
    const keep=async reviewed=>{
      const saved=await run('edit',{path:file,text:reviewed.after_text,approval_digest:reviewed.approval_digest});
      await ui.saveDraft(undoKey,saved.edit_id);
      if (state.path!==file) return;
      base=saved.sha256;
      state.loaded={...state.loaded,text:reviewed.after_text,sha256:base};
      state.review=null;
      await persist();
    };
    // A person's own text is written as it stands; Undo has the text before it. False: not written.
    write=async()=>{
      if (!conflict && !dirty()) return true;
      if (conflict || (await run('read',{path:file})).sha256!==base) {
        ui.notice("Source changed on disk","warn");
        return false;
      }
      await keep(await run('edit_preview',{path:file,text:state.text,base_digest:base}));
      return true;
    };
    const save=async()=>{
      if (!conflict && !dirty()) return;
      return await write() ? changed() : refresh();
    };
    const saveButton=button('Save',save);
    saveButton.title='⌘S';
    saveButton.disabled=conflict;
    const sourceLine = caretLine = () => editor.value.slice(0,editor.selectionStart).split('\n').length;
    const edits=h('span',{class:'edits'},saveButton,button('Discard',()=>{ state.review=null; return discarded.drop(); },'quiet'));
    edits.hidden=!dirty();
    const recovered=dirty() ? null : await discarded.offer(state.loaded.text);
    const isTex = file.toLowerCase().endsWith('.tex');
    const askAgent=()=>{
      const excerpt=sourceText(editor.value.slice(editor.selectionStart,editor.selectionEnd));
      if (!excerpt || dirty()) return ui.notice('No saved passage selected');
      return ask({kind:'source',target_id:file,excerpt,
        start:Array.from(sourceText(editor.value.slice(0,editor.selectionStart))).length});
    };
    const trace=async () => {
      state.traceResult = await run('trace_evidence', {tex_path: file, line: sourceLine()});
      await refresh();
    };
    const chords={
      Enter:event=>!event.altKey && !event.shiftKey && buildButton,
      KeyJ:event=>event.altKey && !event.shiftKey && pdfButton,
    };
    editor.addEventListener('keydown',event=>{
      if (event.isComposing || !event.metaKey) return;
      const control=chords[event.code]?.(event);
      if (control) { event.preventDefault(); control.click(); }
    });
    const undo=async()=>{
      await run('undo',{edit_id:state.undo});
      await ui.saveDraft(undoKey,"");
      await changed();
    };
    const undoButton=button('Undo save',undo,'quiet');
    const find=input(state.query||"","Find in manuscript",value=>{state.query=value;});
    const matches=h("div",{class:"list"});
    const search=async()=>{
      const query=find.value.trim();
      if (!query) { matches.replaceChildren();return; }
      const result=await run("search",{query});
      if (find.value.trim()!==query) return;
      matches.replaceChildren(status(result.matches.length+" saved matches"+(result.limited?" · limited":"")),
        ...result.matches.map(match=>button(match.path+" · "+match.line+"  "+match.excerpt,
          ()=>openFile(match.path,match.line),"item")));
    };
    find.addEventListener("keydown",event=>{
      if (event.key==="Enter" && !event.isComposing) { event.preventDefault();action(search); }
    });
    const equations=h("div",{class:"list"});
    const mathBadge=status("");
    let mathReport, mathWindow = '', mathQueued = false;
    function jumpEditor(item) {
      editor.focus();
      editor.setSelectionRange(item.at,item.end);
      editor.scrollTop=Math.max(0,(item.line-4)*19);
      showEquations();
    }
    function readMath() {
      if (!isTex) return;
      state.macros = NotebookMath.definitions(...macroTexts, editor.value);
      mathReport = NotebookMath.diagnoseMath(editor.value, undefined, undefined, state.macros);
      const shown = NotebookMath.summary(mathReport);
      mathBadge.textContent = shown.text;
      mathBadge.className = 'status ' + shown.tone;
      mathWindow = '';
    }
    function showEquations() {
      if (!state.equations || !mathReport) return;
      const caret = editor.selectionStart || 0;
      const under = mathReport.segments.findIndex(item => item.end >= caret);
      const key = under + ':' + (mathReport.segments[under]?.at <= caret);
      if (key === mathWindow) return;
      mathWindow = key;
      equations.replaceChildren(...NotebookMath.renderPreview(h, status, button, row, editor.value, jumpEditor,
        undefined, {report: mathReport, caret, macros: state.macros}));
    }
    // One reading for each painted frame, however fast the keys arrive.
    function scheduleMath() {
      if (mathQueued) return;
      mathQueued = true;
      requestAnimationFrame(() => { mathQueued = false; readMath(); showEquations(); });
    }
    readMath();
    showEquations();
    for (const event of ['keyup', 'mouseup']) editor.addEventListener(event, showEquations);
    const fileSelect=select(editable,file,value=>openFile(value));
    const math=!isTex ? null : button("Equations",()=>{
      state.equations=!state.equations;
      mathWindow = '';
      if (state.equations) showEquations(); else equations.replaceChildren();
      math.setAttribute("aria-pressed",String(state.equations));
    },"quiet");
    math?.setAttribute("aria-pressed",String(!!state.equations));
    fileSelect.setAttribute("aria-label","File");
    // Finding opens on ⌘F or from the menu.
    const finder=row(find,button("Find",search,"quiet"));
    finder.hidden=!state.query;
    const finding={focus:()=>{finder.hidden=false;find.focus();},select:()=>find.select()};
    root.append(h("div",{class:"row page-head"},fileSelect,buildButton,menu(ui,"Paper actions",[
        {label:"Find in manuscript",run:()=>finding.focus()},
        {label:"Import ZIP",run:()=>{state.prismImportOpen=!state.prismImportOpen;return refresh();}},
        {label:"Ask agent",run:askAgent},
        isTex ? {label:"Trace evidence",run:trace} : null,
        {label:"Refresh",run:ui.reload}])),
      row(indicator,edits,state.undo && !dirty() ? undoButton : null,recovered,auditReport?.status==="consistent" ? status("Consistent","good") : null,...pdfState()),
      ...buildErrors());
    const source=h("section",{class:"stack source-editor"},finder,matches,editor,
      isTex ? row(math,mathBadge) : null,equations);
    let reviewCard;
    if (conflict) {
      source.append(status("Source changed on disk · draft retained","warn"),
        detail("On disk",state.loaded.text),row(
          button("Use disk copy",discarded.drop),
          button("Keep draft against current",async()=>{
            base=state.loaded.sha256; await persist(); await refresh();
          })));
    }
    await ui.bindEditor(editor,file,state.line,save,finding);
    state.line=null;
    if (state.review) {
      const reviewed=state.review;
      reviewCard=card('Review insertion',
        reviewed.scope ? row(...scopeMarks(ui, reviewed.scope, blockChoices),
          ...reviewed.review_reasons.map(reason => status(reason, 'warn'))) : null,
        ...sourceDiff(ui, reviewed.before_text, reviewed.after_text),
        row(button('Apply reviewed edit', async () => {
          if (reviewed!==state.review || reviewed.after_text!==state.text) return;
          await keep(reviewed);
          await changed();
        }, 'primary'), button('Cancel review', () => {state.review=null;refresh();})));
      root.append(reviewCard);
    }
    const notices = noticeCard(ui, auditReport?.notices || [], blockChoices, place, openFile, 3);
    root.append(...[prism?.renderImportForm(ui, run, openFile), buildReview, audit, notices, source,
      prism?.renderEvidenceJumps(ui, openFile, openFigure)].filter(Boolean));
    if (isTex) {
      const traced = state.traceResult?.tex_path === file ? state.traceResult : null;
      if (traced) {
        const tc = traced.counts || {};
        const traceTone = v => ['current', 'verified'].includes(v) ? 'good' : ['missing', 'withdrawn'].includes(v) ? 'bad' : 'warn';
        const jumpFor = t => {
          const jt = t.jump_target || {};
          if (jt.kind === 'evidence' && jt.revision) return button('Evidence', () => show('evidence', {revision: jt.revision}), 'quiet');
          if (jt.kind === 'figure' && jt.revision) return button('Evidence', () => show('evidence', {revision: jt.revision}), 'quiet');
          if (jt.kind === 'figure' && jt.exists) return button('Figure', () => openFigure(jt.path), 'quiet');
          if (jt.kind === 'citation' && jt.path) return button(jt.path + ' #' + jt.line, () => openFile(jt.path, jt.line), 'quiet');
          if (jt.kind === 'lean' && jt.path) return button('Proof', () => show('theory', {file: jt.path, name: jt.declaration}), 'quiet');
          return null;
        };
        root.append(card('Evidence trace',
          row(status('L' + traced.line + ' · ' + (tc.total || 0) + ' traces'),
            tc.unresolved ? status(tc.unresolved + ' unresolved', 'warn') : null,
            button('Clear', () => { state.traceResult = null; refresh(); }, 'quiet')),
          traced.traces?.length
            ? h('div', {class: 'list'}, ...traced.traces.map(t => h('div', {class: 'item'}, row(
                h('span', {class: 'pill'}, t.kind),
                status(t.status === 'not_checked' ? 'Not checked' : t.status, traceTone(t.status)),
                h('span', {class: 'mono small grow'}, t.label),
                jumpFor(t),
                t.jump_target?.page_id && t.jump_target?.block_id
                  ? button('Block', () => navigate(t.jump_target.page_id, t.jump_target.block_id), 'quiet') : null))))
            : status('No provenance links')));
      }
      const consistency = state.loaded.evidence_consistency;
      if (consistency?.counts.total) {
        const counts = consistency.counts;
        const toneFor = value => value === 'current' ? 'good' : value === 'stale' ? 'warn' : 'bad';
        parts.push(part(ui, 'cited', 'Cited evidence',
          ['current', 'stale', 'missing'].filter(key => counts[key]).map(key => counts[key] + ' ' + key).join(' · '),
          dirty() ? status('Saved file', 'warn') : null,
          consistency.items.length
            ? h('div', {class: 'list'}, ...consistency.items.map(item =>
                h('div', {class: 'item'}, row(
                  status(item.evidence_status, toneFor(item.status)),
                  h('span', {class: 'mono small grow'},
                    'ev:' + item.short_id + (item.source_path ? ' · ' + item.source_path : '')),
                  button('Line ' + item.line, () => openFile(file, item.line), 'quiet'),
                  item.revision ? button('Evidence', () => show('evidence', {revision: item.revision}), 'quiet') : null))))
            : null));
      }
      const applySnippetToDraft = async openReview => {
        const snippet = state.snippetPreview;
        if (!snippet || snippet.revision !== state.snippetRevision) return;
        const nextText = sourceText(insertBlock(
          editor.value, snippet.latex, editor.selectionStart, editor.selectionEnd));
        state.text = nextText;
        state.buildReview = null;
        buildCard?.remove();
        await persist();
        if (!ui.active()) return;
        if (!openReview) {
          state.review = null;
          state.snippetPreview = null;
          return refresh();
        }
        if (conflict) {
          ui.notice('Source changed on disk', 'warn');
          return refresh();
        }
        const preview = await run('edit_preview', {path: file, text: nextText, base_digest: base});
        if (!ui.active() || state.text !== nextText) return;
        if (preview.before !== base) { ui.notice('Source changed on disk', 'warn'); return refresh(); }
        state.review = {...preview, scope: snippet.scope, review_reasons: snippet.review_reasons};
        state.snippetPreview = null;
        return refresh();
      };
      const snippet = state.snippetPreview?.revision === state.snippetRevision ? state.snippetPreview : null;
      const pinOptions = [
        ['', 'No evidence selected'],
        ...insertablePins.map(pin => [
          pin.revision,
          (pin.source_path || pin.claim.slice(0, 48)) + ' · ' + pin.kind + ' · ' + pin.status
        ]),
      ];
      const snippetBtn = button('Preview LaTeX', async () => {
        if (!state.snippetRevision) return;
        const revision = state.snippetRevision;
        const mode = state.snippetMode || 'auto';
        const generated = await run('evidence_snippet', {revision, mode});
        if (!ui.active() || state.snippetRevision !== revision) return;
        state.snippetPreview = generated;
        return refresh();
      });
      snippetBtn.disabled = !state.snippetRevision;
      const insertReviewBtn = button('Insert & review edit', () => applySnippetToDraft(true), 'primary');
      insertReviewBtn.disabled = conflict;
      const sectionOptions = [
        ['', 'End of document'],
        ...(state.loaded.sections || []).map(sec => [sec.title, sec.title + ' · L' + sec.line]),
      ];
      if (state.insertSection && !(state.loaded.sections || []).some(s => s.title === state.insertSection)) {
        state.insertSection = '';
      }
      const blockOptions = [
        ['', 'No block selected'],
        ...blockChoices.map(({page, block}) => [block.id, page.title + ' · ' + block.text.slice(0, 56)]),
      ];
      if (state.insertBlock && !blockChoices.some(({block}) => block.id === state.insertBlock)) {
        state.insertBlock = '';
      }
      const sectionInsertBtn = button('Insert in section', async () => {
        if (conflict) { ui.notice('Source changed on disk', 'warn'); return refresh(); }
        if (dirty()) { ui.notice('Unsaved source changes', 'warn'); return; }
        const req = {
          path: file,
          mode: state.snippetMode || 'auto',
          base_digest: base,
          ...(state.insertBlock ? {block_id: state.insertBlock} : {}),
          ...(state.snippetRevision ? {evidence_revision: state.snippetRevision} : {}),
          ...(state.insertSection ? {section: state.insertSection} : {}),
        };
        const preview = await run('insert_preview', req);
        if (!ui.active() || state.path !== file) return;
        state.text = preview.after_text;
        state.buildReview = null;
        buildCard?.remove();
        await persist();
        if (!ui.active()) return;
        state.review = preview;
        state.snippetPreview = null;
        return refresh();
      });
      sectionInsertBtn.disabled = conflict || (!state.insertBlock && !state.snippetRevision);
      parts.push(part(ui, 'insert', 'Insert evidence',
        insertablePins.length ? insertablePins.length + (insertablePins.length === 1 ? ' pin' : ' pins') : 'None',
        row(
          field('Block', select(blockOptions, state.insertBlock || '', value => {
            state.insertBlock = value; refresh();
          })),
          field('Section', select(sectionOptions, state.insertSection || '', value => {
            state.insertSection = value; refresh();
          }))),
        insertablePins.length
          ? row(
              field('Evidence', select(pinOptions, state.snippetRevision || '', value => {
                state.snippetRevision = value;
                state.snippetPreview = null;
                refresh();
              })),
              field('Format', select([['auto', 'Auto'], ['citation', 'Citation'], ['figure', 'Figure']],
                state.snippetMode || 'auto', value => {
                  state.snippetMode = value;
                  state.snippetPreview = null;
                  refresh();
                })))
          : null,
        row(insertablePins.length ? snippetBtn : null, sectionInsertBtn),
        snippet ? row(
          status(snippet.mode),
          status(snippet.status, snippet.status === 'current' ? 'good' : snippet.status === 'stale' ? 'warn' : 'bad'),
          h('span', {class: 'pill mono'}, snippet.tag), ...scopeMarks(ui, snippet.scope, blockChoices),
          snippet.review_required ? status('Needs review', 'warn') : null) : null,
        snippet?.review_reasons?.length ? detail('Review flags', snippet.review_reasons) : null,
        snippet ? h('pre', {class: 'code', 'aria-label': 'LaTeX insertion preview'}, snippet.latex) : null,
        snippet ? detail('Bibitem', snippet.bibitem) : null,
        snippet ? row(
          insertReviewBtn,
          button('Insert in draft', () => applySnippetToDraft(false), 'quiet'),
          button('Clear', () => { state.snippetPreview = null; refresh(); }, 'quiet')) : null));
      if (bibInitial && Array.isArray(bibInitial.entries)) {
        const bibMatches = h('div', {class: 'list'});
        const bibCount = status(bibInitial.total + ' entries');
        const renderBibEntries = result => {
          bibCount.textContent = result.total + ' entries';
          bibMatches.replaceChildren(...(result.entries || []).slice(0, 25).map(entry =>
            h('div', {class: 'item'}, row(
              h('span', {class: 'mono small'}, entry.key),
              h('span', {class: 'small grow'},
                [entry.author, entry.year, entry.title, entry.venue].filter(Boolean).join(' · ').slice(0, 140)),
              button('\\cite', async () => {
                const cited = await run('bib_cite', {key: entry.key});
                if (!ui.active()) return;
                const nextText = sourceText(insertInline(
                  editor.value, cited.latex, editor.selectionStart, editor.selectionEnd));
                state.text = nextText;
                state.review = null;
                state.buildReview = null;
                buildCard?.remove();
                await persist();
                return refresh();
              }, 'quiet'),
              button(entry.source + ' #' + entry.line, () => openFile(entry.source, entry.line), 'quiet')))));
          if (!result.entries?.length) bibMatches.append(status('No matching entries'));
        };
        renderBibEntries(bibInitial);
        const bibInput = input(state.bibQuery || '', 'Filter .bib', value => { state.bibQuery = value; });
        const searchBib = async () => {
          const query = bibInput.value;
          const result = await run('bib_search', {query, limit: 50});
          if (!ui.active() || bibInput.value !== query) return;
          renderBibEntries(result);
        };
        bibInput.addEventListener('keydown', event => {
          if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); action(searchBib); }
        });
        parts.push(part(ui, 'citations', 'Citations', bibInitial.total + (bibInitial.total === 1 ? ' entry' : ' entries'),
          row(bibInput, button('Filter', searchBib, 'quiet'), bibCount,
            bibInitial.warnings?.length ? status(bibInitial.warnings.length + ' warnings', 'warn') : null),
          bibMatches));
      }
    }
  }
  const unresolved = inventory.references.filter(item => item.state === 'missing');
  const dependencies = inventory.references.filter(item => item.source === state.path);
  const figure=h("div",{class:"stack"});
  async function openFigure(path) {
    const entry=inventory.files.find(f=>f.path===path);
    const result=await call("files/asset",{path,digest:entry.sha256});
    if (!ui.active()) return;
    if (result.mime==="application/pdf") return pdf(result.base64);
    figure.replaceChildren(row(h("strong",{},path),
      button("Close",()=>figure.replaceChildren(),"quiet")),
      result.mime ? h("img",{alt:path,src:"data:"+result.mime+";base64,"+result.base64}) :
        status("Preview unavailable · "+result.size+" bytes"));
  }
  const definitions=new Map();
  for (const item of inventory.labels) {
    if (!["label","bibitem"].includes(item.kind)) continue;
    const key=item.kind+"|"+item.label;
    if (!definitions.has(key)) definitions.set(key,[]);
    definitions.get(key).push(item);
  }
  const references=inventory.labels.filter(item=>item.source===file &&
    !["label","bibitem"].includes(item.kind));
  const keyRows=references.slice(0,200).map(item=>{
    const kind=item.kind.startsWith("cite") ? "bibitem":"label";
    const targets=definitions.get(kind+"|"+item.label) || [];
    return row(h("span",{class:"grow"},item.kind+" · "+item.label),
      targets.length>8 ? status(targets.length+" possible definitions","warn") :
        targets.length ? targets.map(t=>button(t.source+" #"+t.line,()=>openFile(t.source,t.line),"quiet")) :
          status("Unresolved","warn"));
  });
  if (file) parts.push(part(ui, 'references', 'References',
    unresolved.length ? unresolved.length + ' unresolved' : inventory.labels.length + ' keys',
    h('div', {class: 'list'}, ...dependencies.map(ref =>
      h('div', {class: 'item'}, row(h('span', {class: 'grow'}, ref.kind + ' · ' + ref.target),
        ref.matches.length
          ? row(...ref.matches.map(path=>inventory.unsupported.includes(path) ?
            status(path+" · Unsupported encoding","warn") :
            button(path,()=>editable.includes(path)?openFile(path):openFigure(path),"quiet")))
          : status(ref.state, ref.state === 'missing' ? 'warn' : ''))))),
    figure,keyRows.length ? h("div",{class:"list"},...keyRows) : null,
    h("details",{},h("summary",{},"Labels and citation keys · "+inventory.labels.length),
      h("div",{class:"list"},...inventory.labels.slice(0,200).map(item=>
        button(item.kind+" · "+item.label+"  "+item.source+" #"+item.line,
          ()=>openFile(item.source,item.line),"item"))))));
  const buildOptions = [['', 'No build selected'], ...builds.map(item =>
    [item.id, item.root + ' · ' + builtWord(item) + ' · ' + new Date(item.started_at_ns / 1e6).toLocaleString()])];
  const savePDF = currentBuild?.state !== 'succeeded' ? [] : [
    field('Project file', input(state.pdfPath || 'selected-paper.pdf', '', value => {
      state.pdfReview = null; set('pdfPath', value);
    })),
    row(...[false, true].map(portable => button(portable?'Review static copy':'Review original', async () => {
      state.pdfParams = {build_id: currentBuild.id, path: state.pdfPath || 'selected-paper.pdf', portable};
      state.pdfReview = await run('pdf_preview', state.pdfParams);
      if (portable) await pdf(state.pdfReview.base64);
      refresh();
    }))),
    state.pdfReview ? row(status(state.pdfReview.path), status(state.pdfReview.stale ? 'Historical revision' : 'Current PDF',
      state.pdfReview.stale ? 'warn' : 'good'), button(state.pdfReview.portable?'Save static copy':'Save exact PDF', async () => {
      if (!state.pdfReview || state.pdfParams.build_id !== currentBuild.id) return refresh();
      await run('pdf_copy', {...state.pdfParams, approval_digest: state.pdfReview.approval_digest});
      state.pdfReview = null;
      await changed();
    }, 'primary')) : null];
  parts.push(part(ui, 'build', 'Build', [state.root, engineLabels[state.engine]].filter(Boolean).join(' · '),
    ...setup,
    builds.length ? field('Build', select(buildOptions, state.build, value => { state.build = value; refresh(); })) : null,
    currentBuild?.diagnostics?.length ? detail('Diagnostics', currentBuild.diagnostics) : null, ...savePDF));
  if (!state.blocks) state.blocks = selection?.blockID ? [selection.blockID] : [];
  const findings = [field('Title', input(state.title || project.title, '', value => set('title', value))),
    author(ui, invalidateManuscript),
    field('Draft file', input(state.draftPath || 'manuscript.tex', '', value => set('draftPath', value))),
    h('div', {class: 'list'}, ...blockChoices.map(({page, block}) =>
      h('label', {class: 'item'}, row(h('input', {type: 'checkbox', checked: state.blocks.includes(block.id),
        onchange: event => {
          state.blocks = event.target.checked ? [...state.blocks, block.id] : state.blocks.filter(id => id !== block.id);
          invalidateManuscript();
        }}), h('span', {class: 'grow'}, NotebookMath.brief(h, block.text, 160)),
        button(page.title, () => navigate(page.id, block.id), 'quiet'))))),
    button('Review manuscript', async () => {
      invalidateManuscript();
      const params = {blocks: state.blocks, draft_path: state.draftPath || 'manuscript.tex',
        title: state.title || project.title, author: state.author || 'Owner'};
      state.manuscriptParams = params;
      const result = await run('manuscript_preview', params);
      if (!ui.active() || state.manuscriptParams !== params) return;
      state.manuscriptReview = result;
      refresh();
    })];
  if (state.manuscriptReview) {
    const preview = state.manuscriptReview;
    manuscriptCard = card('Review manuscript',
      ...preview.claims.map(claim => h('div', {class:'item'},
        row(status(claim.review_required ? 'Needs review' : 'Reviewed', claim.review_required ? 'warn' : 'good'),
          ...scopeMarks(ui, claim.scope, blockChoices), claim.evidence.length + ' citations'),
        ...claim.qualifications.map(item => h('div', {}, h('strong', {}, item.label + '. '), item.text)))),
      detail('TeX draft', preview.text), detail('Claim evidence', preview.claims),
      row(button('Create manuscript', async () => {
        if (state.manuscriptReview !== preview) return;
        const saved = await run('manuscript', {...state.manuscriptParams, approval_digest: preview.approval_digest});
        state.manuscriptReview = null;
        state.citationPath = saved.path;
        state.path = saved.path;
        state.root = saved.path;
        state.buildReview = null;
        state.loaded = null;
        await ui.saveDraft('paper-source',saved.path);
        await ui.saveDraft('paper-root',saved.path);
        await changed();
      }, 'primary'), button('Cancel', invalidateManuscript)));
    findings.push(manuscriptCard);
  }
  parts.push(part(ui, 'findings', 'From findings', blockChoices.length + (blockChoices.length === 1 ? ' finding' : ' findings'), ...findings));
  if (state.citationPath) {
    try {
      const citation = await run('citations', {path: state.citationPath});
      parts.push(part(ui, 'trail', 'Claim trail',
        citation.claims.length + (citation.claims.length === 1 ? ' claim' : ' claims'), ...citation.claims.map(claim => {
        const anchor = blockChoices.find(item => item.block.id === claim.block_id);
        return h('div', {class: 'item'}, row(status(claim.review_required ? 'Needs review' : 'Reviewed',
          claim.review_required ? 'warn' : 'good'), ...scopeMarks(ui, claim.scope, blockChoices),
          claim.line ? button('Line ' + claim.line, () => openFile(citation.path, claim.line), 'quiet') : null,
          anchor ? button('Open finding', () => navigate(anchor.page.id, claim.block_id), 'quiet') : null),
          ...claim.review_reasons.map(reason=>h('div',{class:'muted'},reason)),
          ...claim.evidence.map(item => row(status(item.relation + ' · ' + item.status,
            item.status === 'current' ? 'good' : 'warn'), button('Evidence',
            () => show('evidence', {revision: item.revision}), 'quiet'))));
      })));
    } catch (error) { parts.push(part(ui, 'trail', 'Claim trail', 'Unavailable', status('Unavailable · ' + error.message, 'warn'))); }
  }
  if (!file) root.append(...[row(status('No manuscript'),
    button('New manuscript', () => { state.reveal = 'findings'; return refresh(); }, 'primary'),
    button('Import ZIP', () => { state.prismImportOpen = !state.prismImportOpen; return refresh(); }, 'quiet')),
    prism?.renderImportForm(ui, run, openFile)].filter(Boolean));
  root.append(...parts);
});
