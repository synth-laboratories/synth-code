Studio.register('handoff', async function renderHandoff(ui) {
  const {root, state, project, selection, call, h, button, field, input, row,
    card, status, detail, show, refresh, choose, navigate} = ui;
  if (!state.form) state.form = {
    blocks: [], views: [], files: [], evidence: [], scope: [], sketches: [], questions: [],
    title: 'Selected result', authors: '',
    rights: '', tools: [], generation: 0
  };
  if (!state.tab) state.tab = 'export';
  const form = state.form;
  const knownBlocks = new Map();
  for (const page of project.pages || []) {
    for (const block of page.blocks || []) knownBlocks.set(block.id, {page, block});
  }
  const reservedFiles = new Set(['manifest.json', 'notebook/graph.json', 'notebook/notes.md',
    'notebook/provenance.json']);
  const availableFiles = (project.files || []).filter(path => !reservedFiles.has(path));
  const knownFiles = new Set(availableFiles);
  const pins = (project.evidence || []).filter(pin => !pin.withdrawn);
  const knownEvidence = new Map(pins.map(pin => [pin.revision, pin]));
  for (const [key, known] of [['blocks', knownBlocks], ['files', knownFiles], ['evidence', knownEvidence]]) {
    const retained = form[key].filter(value => known.has(value));
    if (retained.length !== form[key].length) {
      form[key] = retained;
      form.generation++;
    }
  }

  const tab = (label, name) => button(label, async () => { state.tab = name; refresh(); },
    state.tab === name ? 'quiet selected' : 'quiet');
  root.append(h('div', {class: 'stack'},
    row(h('strong', {class: 'grow'}, 'Research handoff'),
      status(state.tab === 'share' && ui.repository ? 'Optional transfer' : 'Local only', 'good'),
      NotebookParts.menu(ui, 'Handoff actions', [
        project.files.includes('notebook/provenance.json') ? {label: 'Parent revision', run: async () => {
          const {parent} = await call('handoff/parent');
          if (!parent) throw new Error('Parent unavailable');
          Object.assign(state, {tab:'open', publicPin:null, inspected:parent, opened:parent.retained, asset:null,
            source:null, derivative:null, derivativeTitle:parent.title || project.title});
          return refresh();
        }} : null,
        ui.community ? {label: 'Research brief', run: async () => show('community')} : null,
        {label: 'Roam import', run: async () => show('roam')}])),
    h('div', {class: 'row tabs'}, tab('Export revision', 'export'), tab('Open package', 'open'),
      ui.repository ? tab('Synth Cloud', 'share') : null)
  ));

  function formatBytes(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  }

  function textBytes(data) {
    const binary = atob(data);
    return new TextDecoder('utf-8').decode(Uint8Array.from(binary, letter => letter.charCodeAt(0)));
  }

  function textFile(path) {
    return /\.(md|txt|lean|tex|bib|csv|tsv|json|toml|yaml|yml|py|ipynb|svg|html|log)$/i.test(path);
  }

  function artifactView(path, bytes) {
    if (path.toLowerCase().endsWith('.png')) {
      const image = h('img', {class: 'grow', 'aria-label': path, src: 'data:image/png;base64,' + bytes});
      image.alt = path;
      image.style.maxWidth = '100%';
      image.style.height = 'auto';
      return image;
    }
    if (textFile(path)) return h('pre', {class: 'code'}, textBytes(bytes));
    return status('Native asset · static bytes retained');
  }

  function check(label, checked, onChange, disabled = false) {
    return h('label', {class: 'row'},
      h('input', {type: 'checkbox', checked, disabled, 'aria-label': label,
        onchange: event => onChange(event.target.checked)}),
      h('span', {class: 'grow'}, NotebookMath.brief(h, label)));
  }

  function toggle(values, id, selected) {
    const output = new Set(values);
    if (selected) output.add(id); else output.delete(id);
    return Array.from(output);
  }

  function matches(query, ...values) {
    const needle = (query || '').trim().toLowerCase();
    return !needle || values.some(value => String(value || '').toLowerCase().includes(needle));
  }

  function receiptView(result, claim, receipt) {
    if (!receipt) return null;
    const body = h('div',{class:'stack'});
    const historical = receipt.historical_check;
    if (historical) {
      body.append(row(status('Historical Lean check','good'),status('Parent question open')),
        h('div',{class:'mono'},historical.name),
        detail('Checked statement',historical.statement),
        row(status('Axioms'),h('span',{},(Array.isArray(historical.axioms) ?
          historical.axioms : []).join(', ') || 'None')),
        status(historical.compiler),detail('Details',{'Tool SHA-256':historical.tool_digest}));
      let review = null;
      try {review = JSON.parse(receipt.review);} catch {}
      if (review?.rationale) body.append(h('p',{},review.rationale),
        status([review.author,review.correspondence].join(' · ')));
    } else if (receipt.decision) {
      body.append(row(status(receipt.empirical_grade || 'Reported'),status(receipt.decision)));
    }
    if (result.retained && receipt.payload) {
      const display = h('div',{class:'stack'});
      const isPDF = receipt.payload.toLowerCase().endsWith('.pdf');
      body.append(row(button(isPDF?'View figure':historical?'View Lean source':'Open snapshot',async()=>{
        if (display.childNodes.length) return display.replaceChildren();
        const data = await call('handoff/artifact',{revision:result.revision,path:receipt.payload});
        if (isPDF) return ui.pdf(data.content_base64);
        return display.append(artifactView(receipt.payload,data.content_base64));
      })),display);
    }
    if (result.retained && receipt.points?.length) {
      const raw=h('div',{class:'stack'});
      const points=ui.select(receipt.points.map(point=>[point.id,
        point.id+'   ·   '+Number(point.y.toPrecision(5))]),null,()=>raw.replaceChildren());
      points.setAttribute('aria-label','Plotted point');
      body.append(status(receipt.caption || 'Saved selection'),row(points,button('Trace point',async()=>{
        const data=await call('handoff/trace',{revision:result.revision,claim_id:claim.id,point_id:points.value});
        raw.replaceChildren(status(data.path+' · row '+(data.index+1)),
          detail('Details',{'Source row':data.row,'File SHA-256':data.sha256}));
      })),raw);
    }
    return body;
  }

  function ageWords(seconds) {
    if (seconds < 60) return 'just now';
    for (const [size, name] of [[86400, 'd'], [3600, 'h'], [60, 'min']])
      if (seconds >= size) return Math.floor(seconds / size) + ' ' + name + ' ago';
  }

  // Rows as they were at one moment. They are read here, never chosen, sorted or run.
  function frozenViews(views) {
    return (views || []).map(view => card(view.title,
      row(view.clock === 'behind' ? status('Age unknown', 'warn') : status('Frozen ' + ageWords(view.age_seconds)),
        h('span', {class: 'small muted', title: view.frozen_at}, new Date(view.frozen_at).toLocaleString())),
      row(NotebookViews.badges(ui, view)),
      view.controls.length ? row(view.controls.map(item => status(item.label + ' ' +
        (item.value === null ? 'All' : item.value === true ? 'on' : item.value === false ? 'off' : NotebookViews.word(item.value))))) : null,
      ...NotebookViews.draw(ui, view, NotebookViews.blank)));
  }

  function claimSection(manifest,result=null) {
    const claims = manifest.claims || [];
    const omissions = manifest.omissions || [];
    const tools = manifest.tool_requirements || [];
    const parts = [];
    if (claims.length) {
      parts.push(h('strong', {}, 'Claims and evidence'));
      for (const claim of claims) {
        const evidence = (claim.required_evidence || []).map(id =>
          (manifest.artifacts || []).find(artifact => artifact.id === id)?.path || id);
        parts.push(h('div', {class: 'item stack'},
          status(claim.status==='checker_receipt'?'Recorded check':claim.status.replaceAll('_', ' ')),
          h('span', {}, NotebookMath.inline(h, claim.statement)),
          result ? receiptView(result,claim,result.receipts?.[claim.id]) : null,
          evidence.length ? detail('Evidence files', evidence.join('\n')) : null,
          claim.omitted_evidence?.length
            ? status(claim.omitted_evidence.length + ' unavailable', 'warn') : null));
      }
    }
    if (omissions.length) {
      parts.push(h('strong', {}, 'Unavailable references'));
      for (const omission of omissions) {
        parts.push(h('div', {class: 'item stack'},
          status(omission.reason, 'warn'), detail('Details', {Reference: omission.id})));
      }
    }
    if (tools.length) {
      parts.push(h('strong', {}, 'Tool requirements'));
      parts.push(h('span', {class: 'small'}, tools.map(tool =>
        tool.name + ' ' + tool.version).join(' · ')));
    }
    return parts;
  }

  if (state.tab === 'share' && ui.repository) {
    return NotebookRepositoryControls(ui);
  }

  if (state.tab === 'open') {
    const retained = state.opened;
    root.append(card('Offline package',
      row(button('Choose ZIP…', async () => {
        const source = await choose('open-file');
        if (!source) return;
        const result = await call('handoff/inspect', {source});
        state.publicPin = null;
        state.source = source;
        state.inspected = result;
        state.opened = false;
        state.asset = null;
        state.derivative = null;
        state.derivativeTitle = result.title || 'Imported research';
        refresh();
      }, 'primary'),
      state.source ? h('span', {class: 'small mono'}, state.source.split('/').pop()) : null),
      state.inspected ? status(retained ? 'Retained · read only' : 'Validated · read only', 'good')
        : status('No package selected')
    ));
    const result = state.inspected;
    if (!result) return;
    const manifest = result.manifest;
    root.append(card(result.title || 'Selected revision',
      status('Read only', 'good'),
      h('div', {class: 'stack'},
        h('span', {}, (manifest.authors || []).join(' · ')),
        h('span', {class: 'muted small'}, manifest.rights),
        manifest.parent_revision ? status('Derived from an earlier revision') : null),
      detail('Details', {Revision: result.revision, 'Parent revision': manifest.parent_revision,
        'Public revision': state.publicPin, Manifest: manifest}),
      ...claimSection(manifest,result),
      !retained && state.source ? button('Retain revision', async () => {
        state.inspected = await call('handoff/open', {
          source: state.source, expected_revision: result.revision
        });
        state.opened = true;
        refresh();
      }, 'primary') : null
    ));
    const pages = result.pages || [];
    root.append(card('Selected notebook',
      status(pages.length + ' pages'),
      ...pages.map(page => h('div', {class: 'item stack'},
        h('strong', {}, page.title),
        ...(page.blocks || []).map(block => h('div', {class: 'stack'},
          NotebookMath.prose(h,block.text),
          block.metadata?.question ? row(status(block.metadata.question.status),
            detail('Question details',block.metadata.question)) : null,
          (block.metadata?.question?.assumptions || []).map(item=>NotebookMath.prose(h,item)),
          Object.entries(block.metadata?.proof_notes || {}).filter(([,value])=>value).map(
            ([key,value])=>h('div',{class:'stack'},status(key),NotebookMath.prose(h,value))),
          (block.references || []).length
            ? h('span', {class: 'mono small muted'}, block.references.join(' · ')) : null
        ))
      ))
    ));
    root.append(...frozenViews(result.views));
    root.append(card('Artifacts',
      ...(result.files || []).filter(file => file.path !== 'manifest.json').map(file => {
        const content = state.asset?.path === file.path ? state.asset : null;
        return h('div', {class: 'item stack'},
          row(h('span', {class: 'mono grow'}, file.path), status(formatBytes(file.bytes))),
          row(retained ? button(content ? 'Hide' : 'Inspect', async () => {
              if (content) { state.asset = null; refresh(); return; }
              const asset = await call('handoff/artifact', {revision: result.revision, path: file.path});
              if (asset.sha256 !== file.sha256) throw new Error('Artifact digest changed');
              if (file.path.toLowerCase().endsWith('.pdf')) {
                ui.pdf(asset.content_base64);
                return;
              }
              state.asset = {path: file.path, bytes: asset.content_base64};
              refresh();
            }, 'quiet') : null, detail('Details', {'SHA-256': file.sha256})),
          content ? artifactView(file.path, content.bytes) : null);
      })
    ));
    if (retained && state.publicPin && manifest.rights === 'CC-BY-ND-4.0') {
      root.append(card('Reuse', status('Derivatives restricted', 'warn')));
    } else if (retained) {
      root.append(card('Editable derivative',
        field('Project title', input(state.derivativeTitle || result.title, '', value => {
          state.derivativeTitle = value;
        })),
        row(status('From ' + result.title),
          button('Create working copy…', async () => {
            const destination = await choose('new-folder', state.derivativeTitle || 'Research copy');
            if (!destination) return;
            const params = { revision: result.revision, destination,
              title: (state.derivativeTitle || result.title).trim() };
            state.derivative = state.publicPin && ui.repository
              ? await ui.repository('derive', params) : await call('handoff/derive', params);
            refresh();
          }, 'primary')),
        state.derivative?.parent_revision === result.revision
          ? h('div', {class: 'item stack'},
            status('Working copy created', 'good'),
            h('span', {class: 'small mono'}, state.derivative.project_path),
            button('Open working copy', async () =>
              ui.openProject(state.derivative.project_path), 'primary')) : null
      ));
    }
    return;
  }

  const {views: savedViews} = await call('views/list');
  if (!ui.active()) return;
  const readableViews = new Set(savedViews.filter(view => !view.error).map(view => view.view_id));
  if (form.views.some(id => !readableViews.has(id))) {
    form.views = form.views.filter(id => readableViews.has(id));
    form.generation++;
  }
  let exportControl = null;
  let reviewIndicator = null;
  function stale() {
    return state.preview && (state.previewGeneration !== form.generation ||
      state.previewProjectRevision !== project.revision);
  }
  function dirty(rerender = false) {
    form.generation++;
    state.bridgeIndex = null;
    state.bridgeSwarms = null;
    if (exportControl) exportControl.disabled = true;
    if (reviewIndicator) reviewIndicator.textContent = 'Selection changed · preview required';
    if (rerender) refresh();
  }
  function annotationChoices(block) {
    const {question,proof_notes:notes}=NotebookMath.metadata(block);
    const choice=(key,title,items)=>{
      if(!items.some(value=>value)) return null;
      return h("div",{class:"stack"},check(title,form[key].includes(block.id),included=>{
        form[key]=toggle(form[key],block.id,included);
        dirty(true);
      }), detail("Local text",items.filter(Boolean).join("\n\n")));
    };
    const basics=[...(question?.assumptions || []),...(question?.change_conditions || [])];
    return h("div",{class:"stack"},
      basics.length ? detail("Assumptions and conditions · included",basics.join("\n\n")) : null,
      choice("scope","Proof scope and open obligations",
        [notes?.scope,notes?.quantifiers,notes?.definitions,notes?.obligations]),
      choice("sketches","Proof sketch",[notes?.sketch]),
      choice("questions","Subquestions, alternatives and contrary evidence",[
        ...(question?.subquestions || []),...(question?.possible_answers || []),
        ...(question?.contrary_evidence || [])]));
  }
  function markBlock(id, included) {
    form.blocks = toggle(form.blocks, id, included);
    if(!included) for (const key of ["scope","sketches","questions"]) form[key]=toggle(form[key],id,false);
    if (!included) form.evidence = form.evidence.filter(revision => {
      const pin = knownEvidence.get(revision);
      return pin && (pin.block_id || pin.blockID) !== id;
    });
    dirty(true);
  }
  function filterField(value) {
    state.filter = value;
    for (const item of root.querySelectorAll('[data-handoff-filter]')) {
      item.hidden = !matches(value, item.dataset.handoffFilter);
    }
  }
  function searchable(item, value) {
    item.dataset.handoffFilter = value;
    item.hidden = !matches(state.filter, value);
    return item;
  }

  const count = form.blocks.length + form.views.length + form.files.length + form.evidence.length;
  const currentId = selection?.blockID;
  const indexBlockIds = form.blocks.length
    ? form.blocks.slice()
    : (currentId && knownBlocks.has(currentId) ? [currentId] : []);
  const swarmsBlockId = (currentId && knownBlocks.has(currentId))
    ? currentId
    : (form.blocks[0] || null);
  const indexKey = JSON.stringify(indexBlockIds);
  const swarmsKey = JSON.stringify([swarmsBlockId, form.files]);
  async function previewIndexScope(audience = state.bridgeIndexAudience || 'private') {
    state.bridgeIndexAudience = audience;
    const data = await call('bridges/index_query_preview', {
      selection_block_ids: indexBlockIds,
      audience_scope: audience
    });
    state.bridgeIndex = {revision: project.revision, generation: form.generation, key: indexKey, data};
    refresh();
  }
  async function previewSwarmsBrief(
    audience = state.bridgeSwarmsAudience || 'private',
    budget = state.bridgeSwarmsBudget || '5.00'
  ) {
    state.bridgeSwarmsAudience = audience;
    state.bridgeSwarmsBudget = budget;
    const data = await call('bridges/swarms_brief_preview', {
      question_block_id: swarmsBlockId,
      selected_attachment_paths: form.files.slice(),
      budget_cap_usd: budget,
      audience
    });
    state.bridgeSwarms = {revision: project.revision, generation: form.generation, key: swarmsKey, data};
    refresh();
  }
  root.append(card('Selection',
    row(status(form.blocks.length + (form.blocks.length === 1 ? ' block' : ' blocks')),
      status(form.views.length + (form.views.length === 1 ? ' view' : ' views')), status(form.files.length + (form.files.length === 1 ? ' file' : ' files')),
      status(form.evidence.length + (form.evidence.length === 1 ? ' evidence revision' : ' evidence revisions'))),
    row(currentId && knownBlocks.has(currentId) ? button(
      form.blocks.includes(currentId) ? 'Remove current block' : 'Select current block',
      async () => markBlock(currentId, !form.blocks.includes(currentId)), 'quiet') : null,
      count ? button('Clear selection', async () => {
        for (const key of ["blocks","views","files","evidence","scope","sketches","questions"]) form[key]=[];
        dirty(true);
      }, 'quiet') : null),
    (indexBlockIds.length || swarmsBlockId) ? row(
      indexBlockIds.length ? button('Scope for Index', () => previewIndexScope(), 'quiet') : null,
      swarmsBlockId ? button('Brief for Swarms', () => previewSwarmsBrief(), 'quiet') : null
    ) : null,
    field('Filter', input(state.filter || '', 'Find blocks or files', filterField))
  ));

  if (state.bridgeIndex?.data && state.bridgeIndex.revision === project.revision &&
      state.bridgeIndex.generation === form.generation && state.bridgeIndex.key === indexKey) {
    const idx = state.bridgeIndex.data;
    const audienceSelect = ui.select(
      [['private', 'Private'], ['private_org', 'Private org'], ['public', 'Public']],
      idx.audience_scope,
      value => previewIndexScope(value)
    );
    audienceSelect.setAttribute('aria-label', 'Index audience');
    root.append(card('Index query preview',
      row(status('Offline preview', 'good'),
        status(idx.selection_bytes + ' / ' + idx.max_selection_bytes + ' B'),
        status(idx.selection_block_ids.length + ' blocks'),
        status(idx.notebook_uploaded ? 'Uploaded' : 'Local only', idx.notebook_uploaded ? 'bad' : 'good')),
      row(audienceSelect,
        button('Dismiss', () => { state.bridgeIndex = null; refresh(); }, 'quiet')),
      detail('Scoped query', idx.query_text),
      detail('Details', {'Selection SHA-256': idx.selection_digest_sha256, 'Query payload': idx})
    ));
  }
  if (state.bridgeSwarms?.data && state.bridgeSwarms.revision === project.revision &&
      state.bridgeSwarms.generation === form.generation && state.bridgeSwarms.key === swarmsKey) {
    const sw = state.bridgeSwarms.data;
    const audienceSelect = ui.select(
      [['private', 'Private'], ['public', 'Public']],
      sw.output_audience,
      value => previewSwarmsBrief(value, sw.budget_cap_usd)
    );
    audienceSelect.setAttribute('aria-label', 'Swarms audience');
    const budgetSelect = ui.select(
      [['1.00', '$1.00'], ['2.50', '$2.50'], ['5.00', '$5.00'], ['10.00', '$10.00'], ['25.00', '$25.00']],
      sw.budget_cap_usd,
      value => previewSwarmsBrief(sw.output_audience, value)
    );
    budgetSelect.setAttribute('aria-label', 'Budget cap');
    root.append(card('Swarms brief preview',
      row(status('Offline preview', 'good'),
        status(sw.authority_class),
        status('$' + sw.budget_cap_usd + ' ' + sw.currency),
        status((sw.attachments || []).length + ' attachments')),
      row(audienceSelect, budgetSelect,
        button('Dismiss', () => { state.bridgeSwarms = null; refresh(); }, 'quiet')),
      detail('Question', sw.question_text),
      detail('Details', {'Brief ID': sw.brief_id, 'Brief payload': sw})
    ));
  }

  const blockRows = [];
  for (const page of project.pages || []) {
    // The block of a view holds its title alone. Its rows are chosen under Views, so it stands there once.
    const blocks = (page.blocks || []).filter(block => !readableViews.has(block.id));
    if (!blocks.length) continue;
    blockRows.push(h('div', {class: 'stack'},
      h('strong', {}, page.title),
      ...blocks.map(block => {
        const selected = form.blocks.includes(block.id);
        return searchable(h('div', {class: 'item stack' + (selected ? ' selected' : '')},
          check(block.text || 'Empty block', selected, value => markBlock(block.id, value)),
          selected ? annotationChoices(block) : null,
          selected ? row(button('Open block', async () => navigate(page.id, block.id), 'quiet')) : null),
          page.title + ' ' + block.text);
      })));
  }
  root.append(card('Notebook blocks', ...(blockRows.length ? blockRows : [status('No blocks')])));

  const viewRows = savedViews.map(view => {
    const selected = form.views.includes(view.view_id);
    return searchable(h('div', {class: 'item stack' + (selected ? ' selected' : '')},
      check(view.title, selected, included => {
        form.views = toggle(form.views, view.view_id, included);
        dirty(true);
      }, !readableViews.has(view.view_id)),
      row(status(view.page), view.error ? status('Invalid view', 'bad') : null)), view.page + ' ' + view.title);
  });
  root.append(card('Views', ...(viewRows.length ? viewRows : [status('No views')])));

  const fileRows = availableFiles.map(path => {
    const selected = form.files.includes(path);
    return searchable(h('div', {class: 'item' + (selected ? ' selected' : '')},
      check(path, selected, included => {
        form.files = toggle(form.files, path, included);
        dirty(true);
      })), path);
  });
  root.append(card('Native files and static assets', ...(
    fileRows.length ? fileRows : [status('No project files')]
  )));

  const pinRows = pins.map(pin => {
    const blockId = pin.block_id || pin.blockID;
    const eligible = form.blocks.includes(blockId);
    const selected = form.evidence.includes(pin.revision);
    const label = pin.claim || pin.source_path || pin.sourcePath || 'Unnamed evidence';
    return searchable(h('div', {class: 'item stack' + (selected ? ' selected' : '')},
      check(label, selected, included => {
        form.evidence = toggle(form.evidence, pin.revision, included);
        dirty(true);
      }, !eligible),
      row(status(({informal:'Informal',experiment:'Experiment',formal:'Formal'})[pin.kind] || pin.kind || 'Evidence'),
        eligible ? null : status('Claim not selected'))),
      label + ' ' + pin.revision);
  });
  root.append(card('Pinned evidence', ...(pinRows.length ? pinRows : [status('No pinned evidence')])));

  root.append(card('Attribution and requirements',
    field('Title', input(form.title, '', value => { form.title = value; dirty(); })),
    field('Authors', input(form.authors, 'Comma-separated names', value => {
      form.authors = value; dirty();
    })),
    field('Rights', input(form.rights, 'License or rights statement', value => {
      form.rights = value; dirty();
    })),
    ...form.tools.map((tool, index) => h('div', {class: 'item stack'},
      field('Tool', input(tool.name, 'Name', value => { tool.name = value; dirty(); })),
      field('Version', input(tool.version, 'Version', value => { tool.version = value; dirty(); })),
      button('Remove requirement', async () => { form.tools.splice(index, 1); dirty(true); }, 'quiet')
    )),
    row(button('Add tool requirement', async () => {
      form.tools.push({name: '', version: ''}); dirty(true);
    }, 'quiet'),
    button('Preview selection', async () => {
      if (!form.blocks.length && !form.views.length && !form.files.length && !form.evidence.length)
        throw new Error('Empty selection');
      if (!form.title.trim() || !form.authors.trim() || !form.rights.trim())
        throw new Error('Title, author and rights are required');
      if (form.tools.some(tool => !tool.name.trim() || !tool.version.trim()))
        throw new Error('Complete or remove unfinished tool requirements');
      if (state.preview?.token) {
        await call('handoff/cancel', {token: state.preview.token});
        state.preview.token = null;
      }
      const generation = form.generation, views = [];
      // The rows go as the person has them on screen now: the filters and the chosen run.
      for (const view_id of form.views) {
        const {state: {values, runs}} = await call('views/get', {view_id});
        views.push({view_id, values, runs});
      }
      state.preview = await call('handoff/preview', {
        block_ids: form.blocks.slice(), views, file_paths: form.files.slice(),
        proof_scope_ids: form.scope.slice(), proof_sketch_ids: form.sketches.slice(),
        question_detail_ids: form.questions.slice(),
        evidence_revisions: form.evidence.slice(), title: form.title.trim(),
        authors: form.authors.split(',').map(author => author.trim()).filter(Boolean),
        rights: form.rights.trim(),
        tool_requirements: form.tools.map(tool => ({name: tool.name.trim().replace(/\s+/g,'-'), version: tool.version.trim()}))
      });
      state.previewGeneration = generation;
      state.previewProjectRevision = project.revision;
      state.previewAsset = null;
      state.exported = null;
      refresh();
    }, state.preview?.token && !stale() || state.exported && !stale() ? '' : 'primary'))
  ));

  const preview = state.preview;
  if (!preview) return;
  const tone = stale() ? 'warn' : preview.ready ? 'good' : 'bad';
  reviewIndicator = status(stale() ? 'Selection changed · preview required'
    : preview.ready ? 'Reviewed bytes ready' : 'Privacy review blocked', tone);
  const issues = preview.issues || [];
  const manifest = preview.manifest;
  root.append(card('Review revision',
    row(reviewIndicator),
    row(status((preview.files || []).length + ' entries'),
      status(formatBytes((preview.files || []).reduce((sum, file) => sum + file.bytes, 0)))),
    ...issues.map(issue => h('div', {class: 'item stack'},
      status(issue.code.replaceAll('_', ' '), 'bad'), h('span', {class: 'mono small'}, issue.path))),
    ...(preview.index_notices || []).map(why => status('Index citation without its text: ' + why, 'warn')),
    ...claimSection(manifest),
    detail('Details', {'Export fingerprint': preview.revision,
      'File SHA-256': Object.fromEntries((preview.files || []).map(file => [file.path, file.sha256])), Manifest: manifest})
  ));
  root.append(...frozenViews(preview.views));
  root.append(card('Exact selected bytes',
    ...(preview.files || []).map(file => {
      const content = state.previewAsset?.path === file.path ? state.previewAsset : null;
      const staticFile = /\.(pdf|png)$/i.test(file.path);
      return h('div', {class: 'item stack'},
        row(h('span', {class: 'mono grow'}, file.path), status(formatBytes(file.bytes))),
        file.text !== null && file.text !== undefined
          ? detail('Content', file.text) : status('Static asset'),
        staticFile && preview.ready && preview.token && !stale()
          ? button(content ? 'Hide preview' : 'View exact asset', async () => {
            if (content) { state.previewAsset = null; refresh(); return; }
            if (stale()) throw new Error('Selection preview expired');
            const asset = await call('handoff/preview_artifact', {token: preview.token, path: file.path});
            if (asset.sha256 !== file.sha256) throw new Error('Artifact digest changed');
            if (/\.pdf$/i.test(file.path)) { ui.pdf(asset.content_base64); return; }
            state.previewAsset = {path: file.path, bytes: asset.content_base64};
            refresh();
          }, 'quiet') : null,
        content && !stale() ? artifactView(file.path, content.bytes) : null);
    })
  ));

  exportControl = button('Export ZIP…', async () => {
    if (stale() || !preview.ready || !preview.token) throw new Error('Selection preview expired');
    const destination = await choose('save-file', 'research-' + preview.revision.slice(0, 8) + '.zip');
    if (!destination) return;
    state.exported = await call('handoff/export', {token: preview.token, destination});
    state.preview.token = null;
    refresh();
  }, state.exported ? '' : 'primary');
  exportControl.disabled = Boolean(stale() || !preview.ready || !preview.token);
  root.append(card('Offline export',
    row(exportControl, preview.token ? button('Discard preview', async () => {
      await call('handoff/cancel', {token: preview.token});
      state.preview = null;
      refresh();
    }, 'quiet') : null),
    state.exported ? h('div', {class: 'item stack'},
      status('Exported · local ZIP', 'good'),
      h('span', {class: 'small mono'}, state.exported.destination),
      detail('Details', {'ZIP SHA-256': state.exported.archive_sha256}),
      ui.repository ? button('Share this export…', async () => {
        state.tab = 'share';
        refresh();
      }, 'primary') : null,
      button('Inspect exported revision', async () => {
        state.tab = 'open';
        state.publicPin = null;
        state.source = state.exported.destination;
        state.inspected = await call('handoff/inspect', {source: state.source});
        state.opened = false;
        state.asset = null;
        state.derivativeTitle = state.inspected.title;
        refresh();
      }, 'quiet')) : null
  ));
});
