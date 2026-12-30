Studio.register('access', async function render(ui) {
  const {
    root, state, selection, project, call, h, button, field, input, select,
    row, card, status, detail, ask, show, refresh, navigate, notice
  } = ui;
  const agentID = state.agentID || 'local-researcher';
  const access = (action, params = {}) => call('access/' + action, params);
  const [grantResult, scratchResult, inboxResult, task, localStoreStatus, outboundList, providersList, providerPresets] = await Promise.all([
    access('grant/list'), access('scratch/list'), access('review/list', {offset: state.offset || 0}),
    access('task/status',{agent_id:agentID}),
    call('local_store/status').catch(() => null),
    call('local_store/list_outbound').catch(() => null),
    call('providers/list').catch(() => ({providers: []})),
    call('providers/presets').catch(() => ({presets: []}))
  ]);
  const grants = grantResult.grants.filter(grant => grant.agent_id === agentID);
  const scratchpads = scratchResult.scratchpads;
  const reviews = inboxResult.reviews;
  const tabs = [['grants', 'Access'], ['scratch', 'Scratchpads'], ['inbox', 'Needs you']];
  state.tab ||= 'grants';
  const pending = inboxResult.pending_count;
  const short = (value, limit = 76) => {
    const text = String(value || '').trim().replace(/\s+/g, ' ');
    return text.length > limit ? text.slice(0, limit) + '…' : text;
  };
  const candidates = [];
  const blockLocations = new Map();
  for (const page of project.pages) {
    for (const block of page.blocks) {
      blockLocations.set(block.id, page.id);
      candidates.push([block.id, page.title + ' · ' + (short(block.text) || 'Untitled block')]);
    }
  }
  for (const path of project.files || []) candidates.push([path, path]);
  for (const pin of project.evidence || []) {
    candidates.push([pin.revision, 'Evidence · ' + short(pin.claim || pin.source_path)]);
  }
  for (const scratch of scratchpads) candidates.push([scratch.scratch_id, 'Scratchpad · ' + scratch.title]);
  const labels = new Map(candidates);
  const name = target => labels.get(target) || target;
  const active = grant => !grant.revoked && grant.expires > Date.now() / 1000;
  const activeGrants = grants.filter(active);
  const activeGrant = activeGrants.find(grant => grant.grant_id === state.grantID);
  const agentCall = (action, params = {}) => {
    if (!activeGrant) throw Error('No active grant');
    return access('agent/' + action, {
      ...params, agent_id: agentID, grant_id: activeGrant.grant_id,
    });
  };
  state.paused = task.paused;
  root.append(card(agentID==='local-researcher' ? 'Local researcher':grants[0]?.agent_name || agentID,
    row(
      state.paused ? status('Paused', 'warn') : null,
      status(activeGrants.length + (activeGrants.length === 1 ? ' active grant' : ' active grants')),
      state.paused
        ? button('Resume', async () => {
          state.paused = (await access('task/resume', {agent_id: agentID})).paused;
          refresh();
        }, 'quiet')
        : button('Pause', async () => {
          state.paused = (await access('task/pause', {agent_id: agentID})).paused;
          refresh();
        }, 'quiet')
    ),
    h('div', {class: 'row tabs'}, tabs.map(([id, label]) => button(
      id === 'inbox' && pending ? label + ' · ' + pending : label,
      async () => { state.tab = id; refresh(); },
      state.tab === id ? 'quiet selected' : 'quiet'
    )))
  ));
  if (state.tab === 'grants') {
    await renderConnections();
    if (!ui.active()) return;
    renderGrants();
  } else if (state.tab === 'scratch') {
    await renderScratch();
  } else {
    renderInbox();
  }
  if (typeof NotebookLocalStore !== 'undefined') {
    const localBody = NotebookLocalStore.buildContent(ui, localStoreStatus, outboundList);
    root.append(NotebookParts.part(ui, 'local_store', 'This Mac Store', localBody.summaryLabel, ...localBody.sections));
  }
  if (typeof NotebookProvidersConfig !== 'undefined') {
    const provBody = NotebookProvidersConfig.buildContent(ui, providersList, providerPresets);
    root.append(NotebookParts.part(ui, 'providers', 'Providers & keys', provBody.summaryLabel, ...provBody.sections));
  }

  // Coding runs connect from the composer. Their access ends here too, with no run attached.
  async function renderConnections() {
    const states = {active: 'Active', expired: 'Expired', revoked: 'Revoked', replaced: 'Replaced',
      disconnected: 'Disconnected', other_folder: 'Other folder'};
    const kinds = {block: 'Block', page: 'Page', pages: 'Pages', view: 'View'};
    const levels = {read: 'Read', propose: 'Read and propose'};
    const outcomes = {read: 'Read', proposed: 'Proposed', marked: 'Marked', requested: 'Requested',
      tried: 'Tried in Lean', refused: 'Refused'};
    const word = (words, value) => {
      if (!Object.hasOwn(words, value)) throw Error('Unknown connection value: ' + value);
      return words[value];
    };
    const {connections} = await call('agent/connections');
    if (!ui.active()) return;
    const items = connections.map(held => {
      const live = held.state === 'active';
      const state = word(states, held.state);
      return h('div', {class: 'item stack', 'data-connection': held.connection_id},
        row(status(state, live ? 'good' : 'warn'), h('span', {class: 'grow'}, held.label),
          held.expires === null ? null :
            h('span', {class: 'small muted'}, new Date(held.expires * 1000).toLocaleString())),
        h('div', {class: 'small'}, held.names.map(value => short(value)).join(' · ')),
        row(...[word(kinds, held.share.kind), word(levels, held.access),
          ...(held.targets === null ? [] : [held.targets + (held.targets === 1 ? ' item' : ' items')])]
          .map(value => h('span', {class: 'pill'}, value)),
          live && held.changed ? status('Notebook changed', 'warn') : null),
        held.calls.length ? detail('Calls · ' + held.call_count, held.calls.map(made =>
          [made.tool, word(outcomes, made.outcome), ...made.targets.map(name), made.query, made.code]
            .filter(Boolean).join(' · ')).join('\n')) : null,
        live ? row(button('Revoke', async () => {
          await call('agent/revoke_connection', {connection_id: held.connection_id});
          notice('Access revoked');
          refresh();
        }, 'danger')) : null);
    });
    root.append(card('Coding agents', items.length ? h('div', {class: 'list'}, items) : status('Not shared')));
  }

  function renderGrants() {
    state.targets ||= [];
    state.permissions ||= ['read'];
    state.duration ||= '3600';
    const preferred = selection && labels.has(selection.blockID) ? selection.blockID : '';
    if (!state.target || !labels.has(state.target)) state.target = preferred || candidates[0]?.[0] || '';
    const selectedTargets = state.targets.map(target => row(
      h('span', {class: 'grow'}, name(target)),
      button('Remove', async () => {
        state.targets = state.targets.filter(value => value !== target);
        refresh();
      }, 'quiet')
    ));
    const permissionLabels = [
      ['read', 'Read'], ['propose', 'Propose edits'], ['capture', 'Propose captures'],
      ['attach', 'Propose evidence'], ['scratch_write', 'Edit scratchpad'], ['complete', 'Report completion']
    ];
    const targetSelect = select(candidates.length ? candidates : [['', 'No targets']],
      state.target, value => { state.target = value; });
    const permissions = h('div', {class: 'choices'}, permissionLabels.map(([id, label]) =>
      h('label', {class: 'row'},
        h('input', {type: 'checkbox', checked: state.permissions.includes(id),
          'aria-label': label, onchange: event => {
            state.permissions = event.target.checked ?
              [...new Set([...state.permissions, id])] : state.permissions.filter(value => value !== id);
          }}), label)));
    root.append(card('New grant',
      field('Target', targetSelect),
      row(button('Add target', async () => {
        if (state.target && !state.targets.includes(state.target)) state.targets.push(state.target);
        refresh();
      }), preferred && !state.targets.includes(preferred) ? button('Add selected block', async () => {
        state.targets.push(preferred);
        refresh();
      }, 'quiet') : null),
      selectedTargets.length ? h('div', {class: 'list'}, selectedTargets) : status('No targets selected'),
      field('Permissions', permissions),
      field('Lifetime', select([['900', '15 minutes'], ['3600', '1 hour'], ['14400', '4 hours'], ['86400', '1 day']],
        state.duration, value => { state.duration = value; })),
      row(button('Create grant', async () => {
        const grant = await access('grant/create', {
          agent_id: agentID, targets: state.targets, permissions: state.permissions,
          duration_seconds: Number(state.duration)
        });
        state.grantID = grant.grant_id;
        state.targets = [];
        state.toolResult = null;
        notice('Grant created');
        refresh();
      }, 'primary'))
    ));

    const grantItems = grants.map(grant => {
      const isActive = active(grant);
      const expires = new Date(grant.expires * 1000).toLocaleString();
      return h('div', {class: 'item stack' + (state.grantID === grant.grant_id ? ' selected' : '')},
        row(status(grant.revoked ? 'Revoked' : isActive ?
            (grant.revision===project.revision ? 'Active' : 'Active · earlier revision') : 'Expired',
          grant.revoked || !isActive ? 'warn' : 'good'), h('span', {class: 'small muted'}, expires)),
        h('div', {class: 'small'}, grant.targets.map(name).join(' · ')),
        h('div', {class: 'row'}, grant.permissions.map(permission =>
          h('span', {class: 'pill'}, permissionLabels.find(item => item[0] === permission)?.[1] || permission))),
        isActive ? row(
          button(state.grantID === grant.grant_id ? 'Selected' : 'Inspect scope', async () => {
            state.grantID = grant.grant_id;
            state.toolTarget = '';
            state.toolResult = null;
            refresh();
          }, state.grantID === grant.grant_id ? 'quiet selected' : 'quiet'),
          button('Revoke', async () => {
            await access('grant/revoke', {grant_id: grant.grant_id});
            if (state.grantID === grant.grant_id) {
              state.grantID = '';
              state.toolResult = null;
            }
            notice('Grant revoked');
            refresh();
          }, 'danger')
        ) : null);
    });
    root.append(card('Grants', grantItems.length ? h('div', {class: 'list'}, grantItems) : status('No grants')));
    if (activeGrant) renderScopedTools();
  }

  function renderScopedTools() {
    state.toolAction ||= 'search';
    state.query ||= '';
    if (!activeGrant.targets.includes(state.toolTarget)) state.toolTarget = activeGrant.targets[0] || '';
    const modes = [
      ['search', 'Search notes'], ['read', 'Read target'], ['backlinks', 'Backlinks'],
      ['evidence', 'Evidence'], ['scratch-read', 'Read scratchpad']
    ];
    const mode = state.toolAction;
    const target = field('Target', select(
      activeGrant.targets.map(value => [value, name(value)]), state.toolTarget,
      value => { state.toolTarget = value; }
    ));
    const result = state.resultGrant===activeGrant.grant_id && state.resultRevision===project.revision
      ? state.toolResult : null;
    root.append(card('Granted context',
      field('Tool', select(modes, mode, value => {
        state.toolAction = value;
        state.toolResult = null;
        refresh();
      })),
      mode === 'search' ? field('Query', input(state.query, 'Search granted notes',
        value => { state.query = value; })) : target,
      button('Inspect', async () => {
        const params = mode === 'search' ? {query: state.query} :
          mode === 'evidence' ? {evidence_revision: state.toolTarget} :
          mode === 'scratch-read' ? {scratch_id: state.toolTarget} : {target: state.toolTarget};
        const queried=state.query;
        const result=await agentCall(mode, params);
        if (!ui.active() || mode!==state.toolAction || activeGrant.grant_id!==state.grantID) return;
        state.resultGrant=activeGrant.grant_id;
        state.resultRevision=project.revision;
        state.toolQuery=queried;
        state.toolResult=result;
        refresh();
      }),
      result ? renderToolResult(result) : null
    ));
  }

  function renderToolResult(result) {
    if (Array.isArray(result.hits)) {
      return result.hits.length ? h('div', {class: 'list'}, result.hits.map(hit =>
        h('div', {class: 'item stack'},
          h('span', {}, hit.text),
          row(blockLocations.has(hit.target) ?
            button('Open', async () => navigate(blockLocations.get(hit.target), hit.target), 'quiet') : null),
          hit.truncated ? status('Excerpt truncated', 'warn') :
            agentID==='local-researcher' && activeGrant?.revision===hit.revision ? button('Ask about result',()=>
              ask({kind:'block',target_id:hit.target,revision:hit.revision,start:0,excerpt:hit.text,
                filters:{lookup_grant:activeGrant.grant_id,query:state.toolQuery}})) : null,
          detail('Details', {Revision:hit.revision})
        )
      )) : status('No matching granted context');
    }
    if (typeof result.text === 'string') {
      return h('div', {class: 'item stack'}, h('pre', {class: 'code'}, result.text),
        result.revision || result.digest ? detail('Details', {Revision: result.revision, 'Content SHA-256': result.digest}) : null,
        result.truncated ? status('Excerpt truncated', 'warn') : null);
    }
    return detail('Result', result);
  }

  async function renderScratch() {
    const kinds = ['note','assumption','task','attempt','failure','finding','question']
      .map(key => [key,key[0].toUpperCase()+key.slice(1)]);
    const sourceOptions = candidates.filter(([id]) => blockLocations.has(id));
    state.scratchTitle ??= '';
    if (!state.scratchSource || !blockLocations.has(state.scratchSource)) {
      state.scratchSource = selection?.blockID && blockLocations.has(selection.blockID) ?
        selection.blockID : sourceOptions[0]?.[0] || '';
    }
    root.append(card('New scratchpad',
      field('Title', input(state.scratchTitle, 'Working notes', value => { state.scratchTitle = value; })),
      field('Source', select(sourceOptions.length ? sourceOptions : [['', 'No source block']],
        state.scratchSource, value => { state.scratchSource = value; })),
      button('Create scratchpad', async () => {
        const scratch = await access('scratch/create', {title: state.scratchTitle, source: state.scratchSource});
        state.scratchID = scratch.scratch_id;
        state.scratchTitle = '';
        notice('Scratchpad created');
        refresh();
      }, 'primary')
    ));
    if (!scratchpads.length) {
      root.append(card('Scratchpads', status('No scratchpads')));
      return;
    }
    if (!state.scratchID) state.scratchID = await ui.loadDraft("last-scratchpad");
    if (!scratchpads.some(scratch => scratch.scratch_id === state.scratchID)) {
      state.scratchID = scratchpads[0].scratch_id;
    }
    root.append(card('Scratchpads', h('div', {class: 'list'}, scratchpads.map(scratch =>
      h('div', {class: 'item stack' + (scratch.scratch_id === state.scratchID ? ' selected' : '')},
        row(h('span', {class: 'grow'}, scratch.title),
          button('Open', async () => { state.scratchID = scratch.scratch_id; refresh(); }, 'quiet')),
        status(scratch.blocks.length + ' blocks'),
        scratch.source_missing ? status('Source missing', 'warn') : status(short(name(scratch.source)))
      )
    ))));
    const scratch = await access('scratch/read', {scratch_id: state.scratchID});
    if (!ui.active()) return;
    await ui.saveDraft("last-scratchpad",scratch.scratch_id);
    const scratchGrants = activeGrants.filter(grant => grant.targets.includes(scratch.scratch_id));
    state.drafts ||= {};
    const draftKey = "scratch-"+scratch.scratch_id;
    if (!state.drafts[scratch.scratch_id]) {
      state.drafts[scratch.scratch_id] = JSON.parse(await ui.loadDraft(draftKey) || "{}");
    }
    const drafts = state.drafts[scratch.scratch_id];
    const preserve = () => ui.saveDraft(draftKey,Object.keys(drafts).length ? JSON.stringify(drafts) : "");
    const combined = scratch.blocks.map(block => "["+(block.kind || "note")+"] "+block.text).join('\n');
    const top = row(
      button('Ask agent', async () => ask({
        kind: 'scratch', target_id: scratch.scratch_id,
        excerpt: combined, filters: {revision: scratch.revision}
      }), 'primary'),
      button('Grant access', async () => {
        if (!state.targets?.includes(scratch.scratch_id)) {
          state.targets ||= [];
          state.targets.push(scratch.scratch_id);
        }
        state.permissions = ['read', 'scratch_write', 'complete'];
        state.tab = 'grants';
        refresh();
      }),
      !scratch.source_missing && blockLocations.has(scratch.source) ?
        button('Open source', async () => navigate(blockLocations.get(scratch.source), scratch.source), 'quiet') : null
    );
    const blockItems = scratch.blocks.map(block => {
      const existing = drafts[block.id];
      const stale = existing && existing.base !== scratch.revision;
      const draftBlock = () => drafts[block.id] ||= {
        base:scratch.revision, text:block.text, kind:block.kind || "note"
      };
      return h('div', {class: 'item stack'},
        row(field("Kind",select(kinds,existing?.kind || block.kind || "note",value => {
          draftBlock().kind = value;
          return preserve();
        })),status(block.author === 'owner' ? 'You' : block.author),
          stale ? status('Draft based on earlier revision', 'warn') : null),
        field('Block', input(existing?.text ?? block.text, 'Scratchpad block', value => {
          draftBlock().text = value;
          return preserve();
        }, true)),
        row(button('Save', async () => {
          const draft = drafts[block.id];
          if (!draft) return;
          const submitted = {...draft};
          try {
            await access('scratch/owner-edit', {scratch_id: scratch.scratch_id,
              expected_revision: submitted.base, block_id: block.id, text: submitted.text, kind:submitted.kind});
          } catch (error) {
            await refresh();
            throw error;
          }
          if (draft.text === submitted.text && draft.kind === submitted.kind) delete drafts[block.id];
          await preserve();
          notice('Block saved');
          refresh();
        }), stale ? button('Compare current', async () => {
          state.scratchCompare = {id: block.id, current: block.text, proposed: existing.text, revision: scratch.revision};
          refresh();
        }, 'quiet') : null,
        existing ? button('Discard draft', async () => {
          delete drafts[block.id]; await preserve(); refresh();
        }, 'quiet') : null)
      );
    });
    const newDraft = drafts.newBlock;
    const comparison = state.scratchCompare;
    root.append(card(scratch.title,
      status(scratchGrants.length + ' active scoped grants'),
      top,
      blockItems.length ? h('div', {class: 'list'}, blockItems) : status('Empty scratchpad'),
      comparison && scratch.blocks.some(block => block.id === comparison.id) ?
        h('div', {class: 'item stack'},
          detail('Current block', comparison.current), detail('Preserved draft', comparison.proposed),
          row(comparison.revision === scratch.revision && drafts[comparison.id] ?
            button('Use draft with current revision', async () => {
              drafts[comparison.id].base = scratch.revision;
              await preserve();
              state.scratchCompare = null;
              refresh();
            }) : status('Comparison is stale', 'warn'),
            button('Close comparison', async () => { state.scratchCompare = null; refresh(); }, 'quiet'))) : null,
      field("New block kind",select(kinds,newDraft?.kind || "note",kind=>{
        drafts.newBlock ||= {base:scratch.revision,text:""};
        drafts.newBlock.kind = kind;
        return preserve();
      })),
      field('New block', input(newDraft?.text || '', 'Working note',
        value => {
          drafts.newBlock ||= {base: scratch.revision, text: ''};
          drafts.newBlock.text = value;
          return preserve();
        }, true)),
      row(button('Add block', async () => {
        const draft = drafts.newBlock;
        if (!draft || !draft.text.trim()) throw Error('Empty block');
        const submitted = {...draft};
        try {
          await access('scratch/owner-edit', {scratch_id: scratch.scratch_id,
            expected_revision: draft.base, text: draft.text, kind:draft.kind || "note"});
        } catch (error) {
          await refresh();
          throw error;
        }
        if (draft.text === submitted.text && draft.kind === submitted.kind) delete drafts.newBlock;
        await preserve();
        notice('Block added');
        refresh();
      }), newDraft && newDraft.base !== scratch.revision ?
        button('Use current revision', async () => {
          drafts.newBlock.base = scratch.revision;
          await preserve();
          refresh();
        }, 'quiet') : null),
      button(state.showHistory === scratch.scratch_id ? 'Hide history' : 'History', async () => {
        state.showHistory = state.showHistory === scratch.scratch_id ? '' : scratch.scratch_id;
        refresh();
      }, 'quiet')
    ));
    if (state.showHistory === scratch.scratch_id) {
      const history = await access('scratch/history', {scratch_id: scratch.scratch_id});
      root.append(card('History', h('div', {class: 'list'}, history.history.map(revision =>
        h('div', {class: 'item stack'}, status(revision.author),
          detail('Details', {Revision: revision.revision}), detail('Blocks', revision.blocks.map(block =>
            (block.kind || "note")+" · "+block.author+"\n"+block.text).join('\n\n')))
      ))));
    }
  }

  function renderInbox() {
    const entries = reviews.map(review => {
      const payload = review.payload;
      const targetLabel = name(payload.target);
      const canReview = review.decision === 'pending' && review.kind === 'propose' &&
        review.grant_active && payload.revision === project.revision &&
        (blockLocations.has(payload.target) || (project.files || []).includes(payload.target));
      return h('div', {class: 'item stack'},
        row(status(review.decision === 'pending' ? 'Needs you' : review.decision,
          review.decision === 'pending' ? 'warn' : ''), status(review.kind), status(review.agent_name)),
        h('div', {class: 'small muted'}, targetLabel),
        h('pre', {class: 'code'}, payload.text),
        row(!review.grant_active ? status('Grant inactive', 'warn') : null,
          review.agent_paused ? status('Agent paused', 'warn') : null),
        detail('Details', {Revision: payload.revision}),
        payload.evidence?.length ? detail('Evidence', payload.evidence) : null,
        review.decision === 'pending' ? row(
          canReview ? button('Open edit review', async () => {
            const kind = blockLocations.has(payload.target) ? 'block' : 'file';
            const proposal = await call('review/propose', {
              author: review.agent_id, agent_id: review.agent_id, grant_id: review.grant_id,
              groups: [{id: review.event_id, edits: [{kind, target: payload.target, after: payload.text}],
                citations: payload.evidence || [], affected_claims: kind === 'block' ? [payload.target] : []}]
            });
            await access('review/decide', {
              agent_id: review.agent_id, event_id: review.event_id, decision: 'acknowledged'
            });
            show('review', {proposal_id:proposal.id,promotion:null});
          }, 'primary') : null,
          button('Acknowledge', async () => decide(review, 'acknowledged')),
          button('Dismiss', async () => decide(review, 'dismissed'), 'quiet')
        ) : null
      );
    });
    root.append(card('Needs you',
      entries.length ? h('div', {class: 'list'}, entries) : status('No decisions'),
      row((state.offset || 0) > 0 ? button('Previous', async () => {
        state.offset = Math.max(0, (state.offset || 0) - 32); refresh();
      }, 'quiet') : null, entries.length === 32 ? button('Next', async () => {
        state.offset = (state.offset || 0) + 32; refresh();
      }, 'quiet') : null)
    ));
  }

  async function decide(review, decision) {
    await access('review/decide', {agent_id: review.agent_id, event_id: review.event_id, decision});
    notice(decision === 'acknowledged' ? 'Decision acknowledged' : 'Decision dismissed');
    refresh();
  }
});
