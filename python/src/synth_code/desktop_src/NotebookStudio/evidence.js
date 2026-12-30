Studio.register('evidence', async function render(ui) {
  const {root,state,selection,project,call,h,button,input,select,row,card,status,detail,field,changed,refresh} = ui;
  const {author,loadAuthor,menu,part} = NotebookParts;
  if(!project){root.append(status('No project'));return;}
  const words={current:'Current',stale:'Stale',unpinned:'Unpinned',withdrawn:'Withdrawn',historical:'Historical',
    informal:'Informal',experiment:'Experiment',formal:'Formal',supporting:'Supporting',contrary:'Contrary',failed:'Failed',
    inconclusive:'Inconclusive',neutral:'Neutral',needs_review:'Needs review'};
  const RELATIONS=['supporting','contrary','inconclusive','neutral','failed'];
  const relationTone={supporting:'good',contrary:'bad',failed:'warn',inconclusive:'warn',neutral:'',needs_review:'warn'};
  const word=text=>words[text] || String(text || '').replaceAll('_',' ');
  const digest=/^(sha256:)?[0-9a-f]{64}$/;
  const badge=pin=>status(word(pin.status),pin.status==='current'?'good':['stale','unpinned'].includes(pin.status)?'warn':'');
  const place=pin=>[pin.source_path,digest.test(pin.locator)?'':pin.locator].filter(Boolean).join(' · ');
  const when=pin=>pin.created_at?new Date(pin.created_at).toLocaleString():'Date unknown';
  const view=(label,source,uncopied='Digest only')=>card(label,
    status(source.missing?'Unavailable':source.bytes.toLocaleString()+' bytes'),
    source.text!==null&&source.text!==undefined?h('pre',{class:'code'},source.text):
      source.copied===false?status(uncopied,'warn'):status(source.binary?'Binary source':'Unavailable'),
    source.digest?detail('SHA-256',source.digest):null);
  const selectPin=async revision=>{state.revision=revision===state.revision?null:revision;state.target_id=null;
    state.comparison=false;state.review='';state.decision='';state.withdraw=null;state.history=false;await refresh();};
  await loadAuthor(ui);
  const pins=(await call('evidence/list',{})).pins||[];
  if(!state.revision&&state.target_id&&pins.some(pin=>pin.revision===state.target_id))state.revision=state.target_id;
  const heads=new Map();
  for(const pin of pins)heads.set(pin.evidence_id,pin);
  // An earlier version of a pin is open: its evidence stays the chosen row.
  const chosen=pins.find(pin=>pin.revision===state.revision);

  const context=state.claimContext;
  const moved=context && (context.target_id!==selection?.blockID || context.revision!==project.revision ||
    context.revision!==selection?.revision);
  const canPin=!!selection?.blockID&&!moved;
  if(context&&!moved&&state.offered!==context){state.offered=context;state.reveal='pin';}
  if(state.reveal==='pin'&&canPin){delete state.reveal;state.pinning=true;state.enter='pin';}
  if(state.reveal==='verify'){delete state.reveal;state.verifying=true;state.enter='verify';}
  if(state.packageAudit||state.packageAuditError)state.verifying=true;
  const verify=async()=>{state.verifying=true;state.enter='verify';await refresh();};
  root.append(h('div',{class:'row page-head pin-actions'},pins.length?h('strong',{class:'grow'},heads.size+(heads.size===1?' pin':' pins')):status('No pinned evidence'),
    globalThis.NotebookQuestions?.browse(ui),
    canPin&&!state.pinning?button('Pin claim',async()=>{state.pinning=true;state.enter='pin';await refresh();},pins.length?'quiet':'primary'):null,
    menu(ui,'Evidence actions',[{label:'Verify package',run:verify},{label:'Refresh',run:refresh}])));
  const selected=(project.pages||[]).flatMap(page=>page.blocks).find(block=>block.id===selection?.blockID);
  const from=NotebookParts.promotion.origin(ui,selected);
  if(from)root.append(from);
  if(moved)root.append(row(status('Selection changed','warn'),
    button('Clear selection',()=>ui.show('evidence'),'quiet')));

  // An action's form opens above the claims, on the first field, and closes with Cancel.
  const action=(key,title,close,...content)=>{
    const section=card(title,...content,close);
    if(state.enter===key){delete state.enter;ui.onMount(()=>{
      const fields=[...section.querySelectorAll('input,select,textarea')];
      (fields.find(control=>!control.value)||fields[0])?.focus();});}
    root.append(section);
  };
  if(state.verifying)packageAudit();
  if(state.pinning&&canPin)pinForm();

  const counts=new Map();
  for(const pin of heads.values())counts.set(pin.relation,(counts.get(pin.relation)||0)+1);
  if(chosen&&state.relationFilter&&heads.get(chosen.evidence_id).relation!==state.relationFilter)
    delete state.relationFilter;
  if(!counts.has(state.relationFilter))delete state.relationFilter;
  if(counts.size>1)root.append(field('Evidence relation',select([
    ['','All ('+heads.size+')'],
    ...[...RELATIONS,'needs_review'].filter(id=>counts.has(id)).map(id=>[id,word(id)+' ('+counts.get(id)+')'])
  ],state.relationFilter||'',async value=>{
    state.relationFilter=value;state.revision=null;state.target_id=null;await refresh();
  })));
  const groups=new Map();
  for(const pin of [...heads.values()].reverse()){
    if(state.relationFilter&&pin.relation!==state.relationFilter)continue;
    const key=JSON.stringify([pin.block_id,pin.claim]);
    groups.set(key,[...(groups.get(key)||[]),pin]);
  }
  for(const held of groups.values()){
    const claim=h('section',{class:'claim'},h('p',{class:'claim-text'},held[0].claim));
    const ordered=[...held].sort((a,b)=>RELATIONS.indexOf(a.relation)-RELATIONS.indexOf(b.relation));
    for(const pin of ordered){
      const open=chosen?.evidence_id===pin.evidence_id;
      const control=button('',()=>selectPin(pin.revision),open?'item selected':'item');
      control.append(h('div',{class:'row pin'},status(word(pin.relation),relationTone[pin.relation]),
        h('span',{class:'grow'},place(pin)),badge(pin)));
      claim.append(control);
      if(open)claim.append(await pinned());
    }
    root.append(claim);
  }

  async function pinned(){
    const inspected=await call('evidence/inspect',{revision:state.revision});
    const pin=inspected.pin;
    const history=pins.filter(item=>item.evidence_id===pin.evidence_id).reverse();
    const latest=heads.get(pin.evidence_id);
    const mutable=latest?.revision===pin.revision&&!pin.withdrawn;
    const conflict=pin.relation==='needs_review';
    const addToChat=async()=>{
      const context={kind:"evidence",target_id:pin.source_path,revision:project.revision,
        filters:{pin_revision:pin.revision,source_digest:pin.source_digest,status:pin.status}};
      const handoff=await call('agent/handoff_context',{context,intent:"answer"});
      if(!ui.active()||state.revision!==pin.revision)return;
      const item=handoff.selection;
      if(item?.kind!=="evidence"||item.target_id!==pin.source_path||item.filters?.pin_revision!==pin.revision
          ||handoff.sha256!==pin.source_digest||item.filters.status!==pin.status||handoff.share!=null)
        throw Error("Evidence changed");
      await ui.sendToCodingAgent(handoff);
    };
    const revise=async()=>{
      state.form={source_path:pin.source_path,locator:pin.locator,method:pin.method,
        outcome:pin.outcome,kind:pin.kind,relation:conflict?'':pin.relation,
        inputs:pin.inputs.map(item=>item[0]).join('\n'),run_id:pin.run_id,trial_id:pin.trial_id,
        empirical_grade:pin.empirical_grade,evidence_id:pin.evidence_id,expected_revision:pin.revision};
      state.author=pin.author;state.formBlock=selection.blockID;state.formRevision=selection.revision;
      state.preview=null;state.pinning=true;state.enter='pin';await refresh();
    };
    const compared=state.comparison?await call('evidence/compare',{revision:pin.revision}):null;
    return h('div',{class:'stack pinned'},
      latest?.revision===pin.revision?null:status('Earlier version · '+when(pin),'warn'),
      conflict?status('Decision and evidence relation disagree','warn'):null,
      pin.comparison_decision?status('Decision · '+word(pin.decision)):null,
      h('div',{class:'small'},[inspected.block.page_title,pin.method].filter(Boolean).join(' · ')),
      pin.outcome&&!/^[\s]*[{\[]/.test(pin.outcome)?h('p',{},pin.outcome):null,
      inspected.block.historical_block_unavailable?status('Historical claim retained'):null,
      pin.status!=='withdrawn'?globalThis.NotebookQuestions?.keep(ui,()=>({kind:'pin',evidence_revision:pin.revision})):null,
      row(ui.sendToCodingAgent&&pin.status!=='withdrawn'?button('Add to chat',addToChat,'quiet'):null,
        button(state.comparison?'Hide current':'Compare with current',async()=>{state.comparison=!state.comparison;await refresh();},'quiet'),
        menu(ui,'Pin actions',[
          {label:state.history?'Hide history':'History',run:async()=>{state.history=!state.history;await refresh();}},
          mutable&&selection?.blockID===pin.block_id?{label:'Revise pin',run:revise}:null,
          mutable&&!conflict?{label:'Record review',run:async()=>{state.reveal='review';await refresh();}}:null,
          mutable?{label:'Withdraw',tone:'danger',run:async()=>{state.withdraw=pin.revision;await refresh();}}:null])),
      mutable&&state.withdraw===pin.revision?row(button('Confirm withdrawal',async()=>{
        const result=await call('evidence/withdraw',{revision:pin.revision});
        state.revision=result.pin.revision;state.withdraw=null;await changed();
      },'danger'),button('Cancel',async()=>{state.withdraw=null;await refresh();},'quiet')):null,
      state.history?h('div',{class:'list'},history.map(item=>button(
        when(item)+' · '+word(item.status),async()=>{state.revision=item.revision;await refresh();},
        item.revision===pin.revision?'item selected':'item'))):null,
      view(pin.source_path,inspected.source),
      compared?card('Current comparison',view('Current source',compared.current.source,'Too large to show'),
        h('div',{class:'code'},compared.current.block.text||'Block unavailable')):null,
      mutable&&!conflict?part(ui,'review','Independent review','',
        field('Review',input(state.review||'','',next=>{state.review=next;},true)),
        pin.comparison_decision?null:field('Decision',input(state.decision||'','',next=>{state.decision=next;},true)),
        button('Record review',async()=>{
          const result=await call('evidence/review',{revision:pin.revision,review:state.review||'',decision:pin.comparison_decision?'':state.decision||''});
          state.revision=result.pin.revision;state.review='';state.decision='';state.parts.review=false;await changed();
        },'primary')):null,
      pin.claim_start!=null?detail('Original passage',{start:pin.claim_start,
        end:pin.claim_start+Array.from(pin.claim).length,block:inspected.block.text}):null,
      detail('Details',pin));
  }

  // What the selection already says: the file its last pin used, else a project file it names, else the open file.
  function offered(){
    const text=context?.excerpt||selection.text||'';
    const last=[...heads.values()].reverse().find(pin=>pin.block_id===selection.blockID);
    const named=project.files.filter(path=>text.includes(path)).sort((a,b)=>b.length-a.length)[0];
    const source_path=named||last?.source_path||ui.openFile?.path||'';
    const line=text.match(/\blines? \d+(?:[-–]\d+)?/i)?.[0];
    return {source_path,locator:line||(last&&last.source_path===source_path&&!digest.test(last.locator)?last.locator:'')};
  }
  function pinForm(){
    if(!state.form||state.formBlock!==selection.blockID||state.formRevision!==selection.revision){
      state.formBlock=selection.blockID;state.formRevision=selection.revision;
      state.form={...offered(),method:'',outcome:'',kind:'informal',relation:'supporting',inputs:'',run_id:'',trial_id:'',empirical_grade:''};
      state.preview=null;
    }
    const value=key=>state.form?.[key]||'';
    const review=h('div',{class:'stack'});
    const edited=(key,next)=>{state.form[key]=next;state.preview=null;review.replaceChildren();};
    const pick=(key,options)=>select(options,value(key),next=>edited(key,next));
    const edit=(key,multi=false)=>input(value(key),'',next=>edited(key,next),multi);
    const close=()=>{state.pinning=false;state.preview=null;state.form=null;return refresh();};
    const showPreview=current=>{
      review.replaceChildren();
      if(!current)return;
      review.append(card('Review pin',status(word(current.candidate.relation)),
        NotebookMath.prose(h,current.claim),view('Source snapshot',current.source),
        detail('Input digests',current.input_digests),
        row(button('Pin revision',async()=>{
          const result=await call('evidence/pin',{preview:{candidate:current.candidate,preview_digest:current.preview_digest}});
          state.revision=result.pin.revision;state.preview=null;state.pinning=false;state.form=null;await changed();
        },'primary'))));
    };
    const preview=button('Preview pin',async()=>{
      const submitted=JSON.stringify(state.form);
      const checked=await call('evidence/preview',{
        block_id:selection.blockID,project_revision:selection.revision,...state.form,author:state.author||'',
        claim_selection:context ? {start:context.start,end:context.end,excerpt:context.excerpt} : null,
        inputs:state.form.inputs.split('\n').map(line=>line.trim()).filter(Boolean)});
      if (!ui.active() || JSON.stringify(state.form)!==submitted) return;
      state.preview=checked;
      showPreview(checked);
    },'primary');
    action('pin',state.form.evidence_id?'Revise pin':'Pin claim',row(preview,button('Cancel',close,'quiet')),
      h('p',{class:'claim-text'},NotebookMath.inline(h,context?.excerpt || selection.text || '')),
      field('Relation',pick('relation',[
        ...(!value('relation')?[['','Needs review']]:[]),...RELATIONS.map(id=>[id,word(id)])
      ])),
      field('Source',pick('source_path',[['','No source selected'],...project.files])),
      field('Locator',edit('locator')),
      field('Method',edit('method')),field('Outcome',edit('outcome',true)),
      author(ui,()=>{state.preview=null;review.replaceChildren();}),
      h('details',{},h('summary',{},'More'),h('div',{class:'stack'},
        field('Kind',pick('kind',['informal','experiment','formal'].map(id=>[id,word(id)]))),
        field('Input paths',edit('inputs',true)),row(field('Run',edit('run_id')),field('Trial',edit('trial_id'))),
        field('Empirical grade',edit('empirical_grade')))));
    root.append(review);
    showPreview(state.preview);
  }

  function packageAudit(){
    const audit=state.packageAudit;
    const integrity=audit?.integrity||{};
    const findings=audit?{
      refusal_reasons:audit.refusal_reasons||[],
      warning_reasons:audit.warning_reasons||[],
      corrupt_files:integrity.corrupt_files||[],
      missing_files:integrity.missing_files||[],
      undeclared_files:integrity.undeclared_files||[],
      leak_findings:audit.leak_findings||[],
      symlinks:audit.symlinks||[],
      path_traversals:audit.path_traversals||[],
      auto_exec_findings:audit.auto_exec_findings||[],
    }:{};
    const verdict={verified:['Verified','good'],warnings:['Warnings','warn']}[audit?.verdict]||['Refused','bad'];
    const count=(items,name)=>items?items+' '+name:null;
    const check=(ok,good,bad)=>status(ok?good:bad,ok?'good':'bad');
    action('verify','Package audit',row(
      button('Verify package',async()=>{
        const source=String(state.packagePath||'').trim();
        if(!source)return;
        state.packageAuditError=null;
        try{state.packageAudit=await call('evidence/verify_portable',{source});}
        catch(error){state.packageAudit=null;state.packageAuditError='Failed · '+error.message;}
        await refresh();
      },'primary'),
      button('Close',async()=>{state.packageAudit=null;state.packageAuditError=null;state.verifying=false;await refresh();},'quiet')),
      field('Package path',input(state.packagePath||'','',next=>{state.packagePath=next;})),
      state.packageAuditError?status(state.packageAuditError,'bad'):null,
      audit?row(status(...verdict),
        check(!integrity.corrupt_files?.length&&!integrity.missing_files?.length,
          (integrity.verified_count??0)+'/'+(integrity.declared_count??0)+' files',
          (integrity.verified_count??0)+'/'+(integrity.declared_count??0)+' files'),
        check(audit.privacy_clean,'Privacy clean',(audit.leak_findings?.length||0)+' leaks'),
        check(!audit.symlinks?.length,'Symlinks: 0',audit.symlinks?.length+' symlinks'),
        check(audit.auto_exec_safe,'Auto-exec safe','Auto-exec unsafe')):null,
      audit?h('p',{class:'muted small'},[count(audit.questions_count,'questions'),count(audit.claims_count,'claims'),
        count(audit.evidence_count,'evidence'),count(audit.lean_receipts_count,'Lean'),count(audit.figures_count,'figures'),
        count(audit.manuscripts_count,'manuscripts')].filter(Boolean).join(' · ')):null,
      Object.values(findings).some(items=>items.length)?detail('Findings',findings):null);
  }
});
