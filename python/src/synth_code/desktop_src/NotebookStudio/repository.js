// The host owns pairing, progress and receipts. This view sees only public
// display records, the last explicit export and an in-memory confirmation ID.
async function NotebookRepositoryControls(ui) {
  const {root,state,h,row,button,card,status,detail,repository,refresh} = ui;
  const info = await repository('info');
  const share = info.transfer;
  const text = value => h('span', {class: 'mono small'}, value);
  const count = value => Number(value).toLocaleString() + ' B';
  const act = async (operation, payload = {}) => {
    await repository(operation, payload);
    refresh();
  };
  const labels = {
    pairing:'Opening browser',waiting:'Awaiting account',checking:'Checking transfer',
    uploading:'Ready for confirmation',sending:'Sending privately',
    staged:'Private staging',reviewed:'Awaiting publication',cancelling:'Cancelling',
    interrupted:'Transfer interrupted',another_project:'Active in another notebook'
  };
  if (share) {
    const active = share.state;
    const blocked = active === 'interrupted';
    const changeable = active === 'uploading';
    const sent = active === 'staged' || active === 'reviewed';
    const pending = active === 'waiting' || blocked || sent;
    root.append(card('Synth Cloud',
      status(labels[active] || 'Unavailable', blocked ? 'warn' : 'good'),
      blocked ? status(String(share.reason).replaceAll('_',' '), 'warn') : null,
      share.handle ? h('div',{class:'stack'},
        row(h('strong',{},share.name),status('@' + share.handle)),
        row(status('Repository'),text(share.slug + ' · r' + share.version)),
        detail('Details', {'Current revision':share.head,'Parent revision':share.parent,'Account and target':{
          publisher:share.publisher,repository:share.repository,candidate:share.candidate
        }})) : null,
      info.selected ? h('div',{class:'stack'},
        row(status('Selected export'),text(info.selected.file),status(count(info.selected.total))),
        detail('Details',{Transfer:info.selected})) : null,
      info.selected && info.export && info.selected.archive_sha256 !== info.export.archive_sha256
        ? status('Newer local export · outside this transfer','warn') : null,
      share.total ? row(h('progress',{max:share.total,value:share.received}),
        text(count(share.received) + ' / ' + count(share.total))) : null,
      changeable && share.card ? h('div',{class:'stack'},h('strong',{},share.card.title),
        h('pre',{class:'small'},share.card.text)) : null,
      row(changeable && share.card ? button('Send',()=>act('send',{consent:share.consent,agreed:share.card.shown}),'primary') : null,
        pending ? button('Open browser',()=>act('browser'),sent?'primary':'quiet') : null,
        blocked ? button('Check again',()=>act('retry'),'primary') : null,
        !['pairing','cancelling','another_project'].includes(active)
          ? button('Cancel transfer',()=>act('cancel'),'quiet') : null),
      blocked ? row(status('Staging status unknown','warn'),
        button('Disconnect locally',()=>act('dismiss'),'quiet')) : null));
  } else if (info.export) {
    const file = info.export;
    root.append(card('Selected export',
      row(h('strong',{class:'grow'}, file.file),status(count(file.total))),
      detail('Details', {Revision:file.revision,'ZIP SHA-256':file.archive_sha256}),
      row(status('Pairing · file fingerprint and size only'),
        button('Choose account in browser',()=>act('begin',{digest:file.archive_sha256}),'primary'))));
  } else {
    root.append(card('Selected export', status('No local ZIP'),
      button('Export revision',async()=>{state.tab='export';refresh();})));
  }
  if (info.receipt) {
    const item = info.receipt;
    root.append(card('Publication receipt',status('Published · ' + item.published_at.slice(0,10),'good'),
      text(info.url),detail('Details',{Revision:item.package_revision,Receipt:item}),button('View public revision',()=>act('published'),'quiet')));
  }
  if (info.snapshot) {
    root.append(card('Saved release',status('Offline · read only','good'),
      detail('Details',{Revision:info.snapshot.package_revision}),
      button('Open retained revision',async()=>{
        const result = await repository('snapshot');
        Object.assign(state,{tab:'open',inspected:result.snapshot,publicPin:result.pin,opened:true,derivative:null,
          source:null,asset:null,derivativeTitle:result.snapshot.title});
        refresh();
      })));
  }
}
