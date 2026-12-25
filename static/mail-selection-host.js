// Display membership and mutation identity are separate. A selected item keeps
// its exact archive ID or signed live binding across list refreshes.
window.connectMailSelection = function(host) {
  const {json, context, catalog, trashPost, movePost} = host;
  const archiveKey = id => 'a:' + id;
  const liveKey = (folder,epoch,uid) => JSON.stringify([folder,epoch,uid]);
  const keys = row => row.archived ? (row.localArchiveIds || []).map(archiveKey)
    : (row.source?.uids || '').split(',').filter(Boolean).map(uid => liveKey(row.source.path,row.source.uid_validity,Number(uid)));
  const uncertain = () => Object.assign(new Error('Результат неизвестен. Проверьте папку.'),{retryable:false});
  const assertCurrent = item => {
    if (!item.context || item.context !== context()) throw new Error('Папка изменилась');
  };
  async function members(row) {
    const source = row.source, archived = row.archived, token = context();
    if (!token || !source || (archived && !row.archiveAnchor)) throw new Error('Папка недоступна');
    const query = archived
      ? 'selection?' + new URLSearchParams({path:source.path,email_id:row.archiveAnchor})
      : 'folders/messages?' + new URLSearchParams({...source,live_only:true,layout:'history'});
    const data = await json('/api/workspace/' + query,{cache:'no-store'});
    const group = new Set(keys(row));
    const items = [];
    for (const m of data.messages) {
      const loc = m.observed_location || m.mailbox_locations?.[0] || m.move_anchor;
      const folder = archived ? m.folder : loc?.folder ?? m.folder;
      const epoch = loc?.uid_validity ?? (folder===source.path ? source.uid_validity : null);
      const uid = loc?.uid ?? m.uid;
      if (archived ? !m.archive_id : !folder || !epoch || !uid || !m.read_binding) continue;
      const key = archived ? archiveKey(m.archive_id) : liveKey(folder,epoch,uid);
      const when = m.sent_at || m.received_at;
      const item = {key, context:token, folder, sender:m.sender, subject:m.subject||'Без темы',
        preview:m.preview ?? m.body_text?.slice(0,180) ?? '', date:when ? host.date(when) : '',
        time:Date.parse(when)||0, here:folder===source.path && group.has(key),
        sent:catalog().some(f=>f.path===folder && f.kind==='sent'),
        important:!!m.is_important, favorite:!!m.is_favorite, unread:m.unread, follow_up:m.follow_up,
        archiveId:archived ? m.archive_id : undefined, location:archived ? undefined : {folder,uid,uid_validity:epoch},
        target:archived ? {archive_id:m.archive_id,...(folder && {folder})} : {read_binding:m.read_binding},
        anchor:archived ? {email_id:m.archive_id,folder} : m.move_anchor};
      items.push(item);
    }
    if (!items.some(i=>i.here) || new Set(items.map(i=>i.key)).size!==items.length) throw new Error('Состав ветки изменился');
    items.sort((a,b)=>b.time-a.time);
    items.partial = data.partial || items.length!==data.messages.length;
    return items;
  }
  async function move(item, destination, includeSent) {
    const {anchor,location} = item;
    if (!anchor || !destination || (item.sent && !includeSent) || anchor.folder===destination ||
        (location && (anchor.uid!==location.uid || anchor.uid_validity!==location.uid_validity || anchor.folder!==location.folder)))
      throw new Error('Перенос недоступен');
    const plan = await movePost('preview',{anchor,destination_folder:destination,scope:'message'});
    assertCurrent(item);
    const targets = plan.rows.filter(r=>location || r.is_anchor);
    const row = targets[0];
    if (!plan.preview_id || plan.destination_folder!==destination || targets.length!==1 || row.folder!==anchor.folder ||
        !(row.state==='eligible' || (row.state==='sent_opt_in' && includeSent))) throw new Error('Перенос не подтверждён');
    let receipt;
    try {
      receipt = await movePost('confirm',{preview_id:plan.preview_id,selected_row_ids:[row.row_id],
        include_sent:row.state==='sent_opt_in'},undefined,anchor);
    } catch (e) {
      if (host.rejected(e)) throw e;
      throw uncertain();
    }
    const result = receipt.results?.find(r=>r.row_id===row.row_id);
    if (!result || result.status==='unknown') throw uncertain();
    if (result.status!=='moved') throw new Error('Не перемещено');
  }
  // A retry can only reuse the original token for explicitly failed sides.
  // Never look up a fresh IMAP copy after an ambiguous acknowledgement.
  const retries = new WeakMap();
  async function remove(item,scope) {
    let target = retries.get(item);
    if (!target) {
      const preview = await trashPost('preview',{messages:[item.target]});
      const p = preview.items[0];
      if (!p?.token || preview.items.length!==1 || !['archive','imap','both'].includes(scope) ||
          (scope!=='archive' && preview.imap_available===false)) throw new Error('Источник недоступен');
      target={token:p.token,archive:!!p.archive && scope!=='imap',imap:!!p.imap && scope!=='archive'};
      if (scope==='both' && !(target.archive && target.imap)) throw new Error('Не подтверждены обе копии');
      if (!target.archive && !target.imap) throw new Error('Нет копии в выбранном источнике');
    }
    assertCurrent(item);
    retries.delete(item);
    let response;
    try { response=await trashPost('apply',{scope,items:[target]}); }
    catch { throw uncertain(); }
    const result=response.results?.find(r=>r.token===target.token);
    const retry={...target};
    for (const side of ['archive','imap']) {
      if (!target[side]) continue;
      if (result?.[side]==='done') retry[side]=false;
      else if (result?.[side]!=='failed') throw uncertain();
    }
    if (retry.archive || retry.imap) {
      retries.set(item,retry);
      throw new Error('Остались неудалённые копии');
    }
  }
  async function apply(item,action,value,{includeSent=false}={}) {
    assertCurrent(item);
    if (action==='move') return move(item,value,includeSent);
    if (action==='delete') return remove(item,value);
    const write = (endpoint,method,body) => json(endpoint,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if (action==='read') {
      const result = await write('/api/workspace/message-read','POST',item.target);
      if (result.is_read!==true) throw new Error('Не удалось отметить письмо');
      host.changed(item,'unread',false);
      if (result.imap==='pending') throw new Error('IMAP не подтвердил прочтение');
      return;
    }
    const [field,route] = {star:['is_favorite','favorite'],important:['is_important','important'],flag:['follow_up','follow-up']}[action];
    const live = !item.archiveId;
    const endpoint = live ? '/api/workspace/message-marks' : '/api/emails/'+item.archiveId+'/'+route;
    const saved = await write(endpoint,'PATCH',{[field]:value,...(live && item.target)});
    if (saved[field]!==value || (!live && saved.id!==item.archiveId)) throw new Error('Отметка не подтверждена');
    host.changed(item,field,value,saved.id);
  }
  const ui=window.setupMailSelection({...host,members,apply});
  return {
    members,
    held: (...args)=>ui.held(...args),
    render(rows) {
      const next=context();
      if (next) for (const row of rows) {
        row.memberKeys=keys(row);
        const uid=row.shownUid || row.representative?.uid || row.unreadUid;
        row.primaryKey=row.archived ? archiveKey(row.archiveAnchor) :
          uid ? liveKey(row.source.path,row.source.uid_validity,uid) :
          row.memberKeys.length===1 ? row.memberKeys[0] : null;
      }
      ui.render(rows);
    }
  };
};
