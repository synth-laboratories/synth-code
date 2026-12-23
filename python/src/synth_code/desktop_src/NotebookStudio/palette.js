Studio.register('palette', async function render(ui) {
  const {root,state,selection,project,call,h,button,input,row,card,status,ask,show,navigate,notice} = ui;
  if(!project){root.append(status('No project'));return;}
  const makeRow = row || ((...children) => h('div',{class:'row'},...children));
  const labels = {pages:'Pages',blocks:'Blocks',threads:'Threads',agents:'Agents',
    experiments:'Experiments',figures:'Figures',lean:'Lean declarations',
    manuscript:'Manuscript',commands:'Commands',research_commands:'Research actions',
    evidence:'Evidence',files:'Files',history:'Timeline',actions:'Actions'};
  const kindLabels = {question:'Question',claim:'Claim',assumption:'Assumption',
    experiment:'Experiment',lean:'Lean',thread:'Thread',proposal:'Proposal',
    evidence:'Evidence',manuscript:'Manuscript'};
  const RESEARCH_ACTIONS = [
    {id:'find_counterexample',label:'Find counterexample',intent:'answer'},
    {id:'formalize_in_lean',label:'Formalize in Lean',intent:'propose'},
    {id:'design_experiment',label:'Design experiment',intent:'answer'},
    {id:'explain_result',label:'Explain result',intent:'answer'},
    {id:'draft_manuscript_section',label:'Draft manuscript section',intent:'propose'},
  ];
  const HISTORY_KINDS = [
    ['all','All'],['question','Questions'],['claim','Claims'],['assumption','Assumptions'],
    ['experiment','Experiments'],['lean','Lean'],['thread','Threads'],
    ['proposal','Proposals'],['evidence','Evidence'],['manuscript','Manuscript'],
  ];
  const groupOf = item => item.kind==='commands' && item.command_group==='research'
    ? 'research_commands' : item.kind;
  const activePageID = () => selection?.pageID || project.pages?.[0]?.id || null;
  const hasActiveScope = () => Boolean(selection?.blockID || activePageID());
  state.query ??= '';
  if (!state.recent) {
    try { state.recent=JSON.parse(await ui.loadDraft("jumps") || "[]"); }
    catch { state.recent=[]; }
  }
  const results = h('div',{class:'stack',role:'listbox','aria-label':'Search results'});
  const message = status('');
  const preview = h('div',{class:'stack', onkeydown: event => {
    if (event.key !== 'Escape' || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    void close();
  }});
  let entries=[], active=0, generation=0, pending=null, opening=null;
  const query = input(state.query,'Search local notebook',value=>{
    state.query=value; pending=search();
  });
  query.setAttribute('aria-label','Search notebook and commands');
  const nameOf = control => control.getAttribute('aria-label') || control.textContent;
  // What Return opened takes the keyboard: the control that had it before, else the main action, else the first one.
  const open = content => {
    const held = preview.contains(document.activeElement) ? nameOf(document.activeElement) : null;
    preview.replaceChildren(content);
    const controls = [...preview.querySelectorAll('button,select,input')];
    (controls.find(item => nameOf(item) === held) || preview.querySelector('.primary') || controls[0])?.focus();
  };
  const close = async () => { preview.replaceChildren(); query.focus(); };

  const jumpToTarget = async target => {
    if (!target || typeof target !== 'object') return;
    if (target.panel === 'notebook') {
      return navigate(target.page_id, target.block_id || null);
    }
    if (target.panel === 'thread') return ui.focusThread(target.thread_id);
    if (target.panel === 'review') {
      return show('review',{proposal_id:target.proposal_id,promotion:null,blockScope:null});
    }
    if (target.panel === 'evidence') {
      return show('evidence',{revision:target.revision,target_id:target.evidence_id || null});
    }
    if (target.panel === 'theory') {
      return show('theory',{file:target.file,name:target.name || '',declarations:null,preview:null,request:null});
    }
    if (target.panel === 'experiment') {
      if (target.comparison_path) {
        return show('experiment',{comparisonPath:target.comparison_path,comparison:null,
          restoreTrial:{path:target.comparison_path},comparisonRevision:null});
      }
      return show('experiment',{codePath:target.code_path || null,cellReview:null});
    }
    if (target.panel === 'paper') {
      return show('paper',{path:target.path,loaded:null,review:null,line:Number(target.line || 1)});
    }
  };

  const prepareResearchAction = async actionID => {
    const version = generation;
    const {selection} = ui;
    const blockID = selection?.blockID || null;
    const pageID = selection?.pageID || activePageID();
    if (!blockID && !pageID) {
      notice?.('No active block or page');
      return;
    }
    let rawContext = null;
    const params = {
      project_id: project.id,
      action_id: actionID,
      revision: selection?.revision || project.revision,
    };
    if (blockID) {
      const requested = selection.selectedText;
      const text = selection.text || '';
      const saved = (project.pages || []).flatMap(p => p.blocks || []).find(b => b.id === blockID);
      if (saved && text && saved.text !== text) {
        notice?.('Unsaved selection','warn');
        return;
      }
      params.block_id = blockID;
      if (selection.pageID) params.page_id = selection.pageID;
      let start = 0;
      let end = Array.from(saved?.text || text).length;
      if (requested) {
        if (!Number.isInteger(selection.start)) {
          notice?.('No saved passage selected');
          return;
        }
        params.selected_text = requested;
        params.start = selection.start;
        start = selection.start;
        end = start + Array.from(requested).length;
      }
      rawContext = {
        kind: 'block',
        target_id: blockID,
        revision: params.revision,
        excerpt: requested || saved?.text || text,
        start,
        end,
      };
    } else {
      params.page_id = pageID;
    }
    const prepared = await call('research/prepare_action', params);
    if (!ui.active() || version !== generation) return;
    // Straight to the conversation: its composer shows the passage and the words, and Send stays a person's act.
    const context = rawContext ? {...rawContext, revision: prepared.revision} : null;
    return show('ask', {
      context,
      plan: null,
      pendingTurn: null,
      instruction: prepared.prompt,
      intent: prepared.intent,
      researchAction: {
        id: prepared.action_id,
        title: prepared.label,
        group: 'research',
        intent: prepared.intent,
        prompt_template: prepared.prompt,
        prepare_digest: prepared.prepare_digest,
        context_items: prepared.context_items || [],
        context_bytes: prepared.context_bytes,
        target_id: context?.target_id || null,
        revision: prepared.revision,
        start: context?.start ?? null,
        end: context?.end ?? null,
      },
      focusComposer: true,
    });
  };

  const openHistory = async (scopeMode = 'workspace', kindFilter = 'all') => {
    const version = generation;
    const params = {project_id: project.id, limit: 200};
    if (scopeMode === 'block' && selection?.blockID) params.block_id = selection.blockID;
    else if (scopeMode === 'page' && activePageID()) params.page_id = activePageID();
    if (kindFilter && kindFilter !== 'all') params.kinds = [kindFilter];
    const report = await call('research/history', params);
    if (!ui.active() || version !== generation) return;
    const scopeControls = [
      button('Workspace', () => openHistory('workspace', kindFilter), scopeMode === 'workspace' ? 'quiet selected' : 'quiet'),
    ];
    if (activePageID()) {
      scopeControls.push(button('Page', () => openHistory('page', kindFilter), scopeMode === 'page' ? 'quiet selected' : 'quiet'));
    }
    if (selection?.blockID) {
      scopeControls.push(button('Block', () => openHistory('block', kindFilter), scopeMode === 'block' ? 'quiet selected' : 'quiet'));
    }
    const kindSelect = ui.select
      ? ui.select(HISTORY_KINDS, kindFilter, value => openHistory(scopeMode, value))
      : null;
    if (kindSelect) kindSelect.setAttribute('aria-label', 'Filter history kind');
    const historyList = h('div',{class:'list',role:'list','aria-label':'Investigation history'});
    const historyEntries = report.entries || [];
    for (const entry of historyEntries) {
      const btn = button('', () => jumpToTarget(entry.jump_target), 'item');
      btn.setAttribute('role','listitem');
      const detailText = [kindLabels[entry.kind] || entry.kind, entry.status, entry.timestamp ? entry.timestamp.slice(0,16).replace('T',' ') : '']
        .filter(Boolean).join(' · ');
      btn.append(h('div',{class:'stack'},
        h('strong',{},entry.title || entry.id),
        h('span',{class:'muted small'},detailText)
      ));
      historyList.append(btn);
    }
    const countLabel = historyEntries.length + (historyEntries.length === 1 ? ' item' : ' items');
    open(card(
      'Investigation history',
      makeRow(...scopeControls, kindSelect, h('span',{class:'grow'}),
        status(countLabel), report.truncated ? status('Truncated','warn') : null, ...NotebookParts.limited(status, report.limited),
        button('Close', close, 'quiet')),
      historyEntries.length ? historyList : status('No timeline entries')
    ));
  };

  const activate = async (item,beside=false) => {
    const current=generation;
    const ready=()=>ui.active() && current===generation;
    if (!ready()) return;
    if (item.kind==='history') return openHistory();
    if (item.kind==='views') return ui.show('views');
    if (item.kind==='actions') return show(item.panel,item.patch);
    if (item.kind!=="commands") {
      state.recent=[item.target_id,...state.recent.filter(key=>key!==item.target_id)].slice(0,14);
      await ui.saveDraft("jumps",JSON.stringify(state.recent));
      if (!ready()) return;
    }
    if (item.kind==='commands') {
      const {selection}=ui;
      const block=selection?.blockID;
      if(!block){notice('No block selected');return;}
      const requested=selection.selectedText;
      const text=selection.text||'';
      let range=null;
      if(requested){
        const start=selection.start;
        if(!Number.isInteger(start)){notice('No saved passage selected');return;}
        range=[start,start+Array.from(requested).length];
      }
      const saved=project.pages.flatMap(p=>p.blocks).find(b=>b.id===block);
      if (!saved || saved.text!==text) return notice('Unsaved selection','warn');
      const request={project_id:project.id,revision:selection.revision,
        target_id:block,command:item.command_id || item.title,selection:range,
        expected_excerpt:requested || text};
      const version=generation;
      const out=await call('navigation/preview',request);
      if (!ui.active() || version!==generation) return;
      if(requested&&out.excerpt!==Array.from(requested).slice(0,240).join('')){
        notice('Selection changed');return;
      }
      const context={kind:"block",target_id:block,revision:out.revision,excerpt:requested||text,
        start:range?.[0]??0,end:range?.[1]??Array.from(text).length};
      if(out.command_group==='research') {
        if(!out.prompt_template) return notice('Command prompt unavailable','warn');
        return show('ask',{
          context,
          plan:null,
          pendingTurn:null,
          instruction:out.prompt_template,
          intent:out.intent,
          researchAction:{
            id:out.command_id,
            title:out.command,
            group:out.command_group,
            intent:out.intent,
            prompt_template:out.prompt_template,
            target_id:context.target_id,
            revision:context.revision,
            start:context.start,
            end:context.end,
          },
          focusComposer:true,
        });
      }
      const command=out.command || item.title;
      if(command==='Ask') return ask(context);
      if(command==='Pin') return show('evidence',{revision:null,form:null,preview:null,
        target_id:null,claimContext:context});
      if(command==='Review') return show('review',{blockScope:context,proposal_id:null,promotion:null});
      if(command!=='Fork') return notice('Unknown command','warn');
      const threads=(await call("threads/list")).threads.slice().reverse();
      if (!ui.active() || version!==generation) return;
      if (!threads.length) return show("inbox",{newTitle:text.slice(0,72)});
      let parent=threads[0].id;
      const picker=ui.select(threads.map(t=>[t.id,t.title]),parent,id=>{parent=id;});
      const title=input("Branch · "+(requested||text).slice(0,60),"Branch title");
      open(card("Fork selection",ui.field("Parent thread",picker),title,
        h("blockquote",{},context.excerpt),
        makeRow(button("Create fork",async()=>{
          const branch=await call("threads/fork",{thread_id:parent,selection:context,title:title.value});
          await ui.focusThread(branch.thread.id);
        },"primary"),button('Cancel',close,'quiet'))));
      return;
    }
    if(item.anchor){
      const out=await call('navigation/open',{project_id:project.id,target_id:item.target_id,
        revision:item.revision,desktop_available:false});
      if (!ready()) return;
      if(out.revision!==project.revision){
        open(card(item.title,status('Earlier version','warn'),h('div',{class:'code'},out.excerpt)));
        return;
      }
      await (beside ? ui.beside : navigate)(out.anchor.page_id,out.anchor.block_id||null);
      return;
    }
    const panels={threads:'inbox',agents:'access',experiments:'experiment',figures:'experiment',
      lean:'theory',manuscript:'paper',evidence:'evidence'};
    if(item.kind==='threads') return ui.focusThread(item.target_id);
    if(item.kind==='agents'){
      const grant=(await call("access/grant/list")).grants.find(g=>g.grant_id===item.target_id);
      if (!ready()) return;
      if(!grant || grant.revoked || grant.expires<=Date.now()/1000 || grant.revision!==project.revision)
        return notice("Grant no longer active","warn");
      return show("access",{tab:"grants",agentID:grant.agent_id,grantID:grant.grant_id});
    }
    if(item.kind==='evidence'){show('evidence',{revision:item.revision});return;}
    if(['lean','manuscript','experiments','figures','files'].includes(item.kind)){
      const line=item.kind==='manuscript' ? /#L([0-9]+)$/.exec(item.target_id):null;
      const hash=item.kind==='lean'?item.target_id.lastIndexOf('#'):line?.index??-1;
      const path=hash<0?item.target_id:item.target_id.slice(0,hash);
      const revision=await call('files/check',{path});
      if (!ready()) return;
      if(revision.digest!==item.revision){
        notice('Source changed on disk','warn');
        return;
      }
      if(item.kind==='lean'){
        const name=hash<0?'':item.target_id.slice(hash+1);
        if(name) {
          const report=await call('theory/declarations',{file:path});
          if (!ready()) return;
          const declaration=report.declarations.find(decl=>decl.name===name);
          if(!declaration) return notice('Declaration changed','warn');
          if(!['lemma','theorem'].includes(declaration.kind))
            return show('source',{path,line:declaration.line});
        }
        return show('theory',{file:path,name,declarations:null,preview:null,request:null});
      }
      if(item.kind==='manuscript') return show('paper',{path,loaded:null,review:null,line:Number(line?.[1]||1)});
      if(item.kind==='experiments'&&path.endsWith('.py'))
        return show('experiment',{codePath:path,cellReview:null});
      if(item.kind==='experiments'&&path.endsWith('.json'))
        return show('experiment',{comparisonPath:path,comparison:null,restoreTrial:{path},comparisonRevision:null});
      if(item.kind==='figures') {
        const data=await call('files/asset',{path,digest:item.revision});
        if (!ready()) return;
        if(data.mime==='application/pdf') return ui.pdf(data.base64);
        open(card(path,h('img',{src:'data:'+data.mime+';base64,'+data.base64,alt:path})));
        return;
      }
      return show('source',{path});
    }
    if(panels[item.kind]) show(panels[item.kind],{target_id:item.target_id,revision:item.revision});
  };

  const paint=()=>{
    results.replaceChildren();
    const grouped=new Map();
    entries.forEach((item,i)=>{
      const key=groupOf(item);
      if(!grouped.has(key)) grouped.set(key,[]);
      grouped.get(key).push([item,i]);
    });
    const activeScope = hasActiveScope();
    for(const [kind,items] of grouped){
      if(kind==='research_commands' && activeScope) continue;
      if(kind==='history' || kind==='views') continue;
      const list=h('div',{class:'list'});
      for(const [item,i] of items){
        const control=button('',async event=>activate(item,event.shiftKey),i===active?'item selected':'item');
        control.setAttribute('role','option');
        control.setAttribute('aria-selected',String(i===active));
        const elsewhere=item.project&&item.project!==project.title ? item.project : null;
        const excerpt=item.excerpt&&item.excerpt!==item.title&&!/^(sha256:)?[0-9a-f]{64}$/.test(item.excerpt) ? item.excerpt : null;
        control.append(h('div',{class:'stack'},h('span',{class:'item-title'},item.title||(item.kind==='blocks'?'Empty block':item.target_id)),
          elsewhere||excerpt ? h('span',{class:'muted small'},[elsewhere,excerpt].filter(Boolean).join(' · ')) : null));
        list.append(control);
      }
      results.append(card(labels[kind]||kind,list));
    }
    const needle = (state.query || '').trim().toLowerCase();
    const matchedResearch = activeScope
      ? RESEARCH_ACTIONS.filter(act => !needle || act.label.toLowerCase().includes(needle) || act.id.includes(needle))
      : [];
    const showHistoryEntry = !needle || 'investigation history timeline'.includes(needle);
    const showViewsEntry = Boolean(needle) && 'views'.includes(needle);
    if (matchedResearch.length || showHistoryEntry) {
      results.append(h('div',{class:'rule',role:'separator'}));
    }
    if (matchedResearch.length) {
      const researchList = h('div',{class:'list'});
      for (const act of matchedResearch) {
        const isSelected = entries[active]?.command_id === act.id;
        const btn = button(act.label, () => prepareResearchAction(act.id), isSelected ? 'item selected' : 'item');
        btn.setAttribute('role','option');
        btn.setAttribute('aria-selected',String(isSelected));
        researchList.append(btn);
      }
      results.append(card('Research actions', researchList));
    }
    if (showViewsEntry) {
      const isSelected = entries[active]?.kind === 'views';
      const viewsBtn = button('Views', () => ui.show('views'), isSelected ? 'item selected' : 'item');
      viewsBtn.setAttribute('role','option');
      viewsBtn.setAttribute('aria-selected',String(isSelected));
      results.append(card('Views', h('div',{class:'list'}, viewsBtn)));
    }
    if (showHistoryEntry) {
      const isSelected = entries[active]?.kind === 'history';
      const historyBtn = button('Investigation history', () => openHistory(), isSelected ? 'item selected' : 'item');
      historyBtn.setAttribute('role','option');
      historyBtn.setAttribute('aria-selected',String(isSelected));
      results.append(card('Timeline', h('div',{class:'list'}, historyBtn)));
    }
    if(!entries.length && !matchedResearch.length && !showHistoryEntry && !showViewsEntry) {
      results.append(status('No local matches'));
    } else {
      results.querySelector('.selected')?.scrollIntoView({block:'nearest'});
    }
  };

  async function search(){
    const token=++generation;
    entries=[];results.replaceChildren();preview.replaceChildren();message.textContent='Searching…';
    try{
      const recent=[...new Set([selection?.blockID,selection?.pageID,...state.recent].filter(Boolean))].slice(0,16);
      const report=await call('navigation/palette',{project_id:project.id,query:state.query,limit:60,recent});
      if(token!==generation)return;
      const groups=new Map();
      for(const item of report.results||[]){
        const key=groupOf(item);
        if(!groups.has(key))groups.set(key,[]);
        groups.get(key).push(item);
      }
      entries=[...groups.values()].flat();
      const actions=NotebookActions.find(state.query||'').map(item=>({kind:'actions',target_id:item.page+' '+item.title,
        title:item.title,excerpt:item.page,panel:item.panel,patch:{...item.patch}}));
      const needle=(state.query || '').trim().toLowerCase();
      // Return opens what was named: a command by its whole name, else an action by its first words.
      const whole=entries.some(item=>String(item.title||'').toLowerCase()===needle);
      const named=actions.some(item=>item.title.toLowerCase().startsWith(needle));
      entries=named&&!whole ? [...actions,...entries] : [...entries,...actions];
      if (needle && 'investigation history timeline'.includes(needle)) {
        entries.push({kind:'history',target_id:'investigation_history',title:'Investigation history'});
      }
      if (needle && 'views'.includes(needle)) entries.push({kind:'views',target_id:'views',title:'Views'});
      active=0;
      message.textContent=[entries.length+(entries.length===1?' result':' results'),
        ...(report.limited||[]).map(cut=>cut.shown+' of '+cut.total+' '+cut.part+' searched')].join(' · ');paint();
    }catch(error){
      if(token!==generation)return;
      entries=[];results.replaceChildren();message.textContent=ui.reason ? ui.reason(error.code||error.message) : error.message;
    }
  }
  query.addEventListener('keydown',event=>{
    if(event.isComposing) return;
    if(event.key==='ArrowDown'||event.key==='ArrowUp'){
      event.preventDefault();
      active=Math.max(0,Math.min(entries.length-1,active+(event.key==='ArrowDown'?1:-1)));
      paint();
    }else if(event.key==='Enter'){
      event.preventDefault();
      // Search crosses the owner bridge. A quick Return belongs to this
      // exact query, even if its first result has not been painted yet.
      const token=generation;
      if (opening===token || event.repeat) return;
      opening=token;
      ui.action(async()=>{
        try {
          await pending;
          if (token!==generation || !ui.active() || document.activeElement!==query) return;
          const item=entries[active];
          if (item) await activate(item,event.shiftKey);
        } finally { if (opening===token) opening=null; }
      });
    }
  });
  root.append(card(null,query,makeRow(message)),preview,results);
  ui.onMount(()=>{pending=search();});
});
