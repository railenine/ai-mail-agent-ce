'use strict';

// Personal data lives in a separate index. Never write into a mail object,
// the composer, a tab's saved title, or the summary/translation context.
window.createPersonalMail = function (host) {
  const endpoint='/api/workspace/personal';
  const reader=document.getElementById('reader');
  const positive=id=>Number.isSafeInteger(id) && id>0;
  const locationKey=k=>JSON.stringify([k.folder,k.uid_validity,k.uid]);
  const unique=ids=>[...new Set(ids.filter(positive))];
  const noteIcon='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h9l7-7V5a2 2 0 0 0-2-2h-5Zm0 18v-7h7M7 8h10M7 12h4"/></svg>';
  const pen='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 16 16 4q2-2 4 0t0 4L8 20l-5 1zM14 6l4 4"/></svg>';
  const node=(tag,cls,text)=>{
    const el=document.createElement(tag);
    el.className=cls;
    if (text!=null) el.textContent=text;
    return el;
  };
  function button(label,cls,svg) {
    const b=node('button',cls);
    b.type='button';
    b.title=label;
    b.setAttribute('aria-label',label);
    if (svg) b.innerHTML=svg;
    else b.textContent=label;
    return b;
  }
  let items=[],byId=new Map(),locations=new Map(),resolved=new Map();
  let generation=0,serial=0,loaded=false,inFlight,revision,failed=false,accountKey,activeBox;
  let latestContext=null, renderedKey, pendingFocus;
  const panel=window.createMailNotes({
    context:()=>latestContext,save,remove,toast:host.toast,closed:()=>setExpanded(false),
    reveal:id=>host.reveal(id),
    share:async record=>{
      const anchor=host.assistant(host.current(),record.ids[0]);
      if (!anchor) throw Error('Для Hermes откройте эту переписку в архиве.');
      return window.mailPersonalHermes.share(anchor,record.text);
    },
  });
  const scope=document.getElementById('searchScope');
  scope.add(new Option('Заметки и названия','personal'));
  function index(next) {
    items=next;
    byId=new Map();
    locations=new Map();
    for (const entry of items) {
      for (const id of entry.ids) {
        if (!byId.has(id)) byId.set(id,[]);
        byId.get(id).push(entry);
      }
      for (const k of entry.live_keys||[]) locations.set(locationKey(k),k.id);
    }
  }
  function reset() {
    generation++; serial++;
    panel.reset();
    activeBox?.close();
    loaded=failed=false;
    inFlight=revision=latestContext=renderedKey=pendingFocus=accountKey=null;
    resolved.clear();
    index([]);
    host.syncResults(null);
    host.tabs();
    for (const element of document.querySelectorAll('[data-personal-ui]')) element.remove();
    document.querySelectorAll('[data-original-subject]').forEach(restoreSubject);
  }
  function account(key) {
    if (key && accountKey && key!==accountKey) reset();
    accountKey=key;
    if (!loaded) void refresh().catch(()=>{});
  }
  async function refresh(force=false) {
    if (inFlight && !force) return inFlight;
    const seq=++serial;
    const request=host.json(endpoint,{cache:'no-store'}).then(data=>{
      if (seq!==serial) return;
      if (!Array.isArray(data.items)) throw Error('Invalid personal data');
      if (!failed && loaded && data.revision===revision) return;
      loaded=true;failed=false;revision=data.revision;
      index(data.items); paint();
    }).catch(error=>{
      if (seq===serial) {failed=true;paint();}
      throw error;
    }).finally(()=>{if (inFlight===request) inFlight=null;});
    inFlight=request;
    return request;
  }
  const notify=typeof BroadcastChannel==='function' ? new BroadcastChannel('mail-personal-change') : null;
  const reload=()=>{if (!document.hidden && loaded) void refresh().catch(()=>{});};
  if (notify) notify.onmessage=reload;
  window.addEventListener('focus',reload);
  document.addEventListener('visibilitychange',reload);
  setInterval(reload,60000);
  async function write(record,deleting) {
    const stamp=generation;
    const {id,version,kind,scope,ids,text,pinned,edit_id,edit_version}=record;
    try {
      const updated=await host.json(deleting ? endpoint+'/'+encodeURIComponent(id)+'?version='+version : endpoint,
        deleting ? {method:'DELETE'} : {method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({id,version,kind,scope,ids,text,pinned,edit_id,edit_version})},{readConflict:true});
      if (stamp!==generation) throw Error('Сеанс изменился.');
      serial++; inFlight=null; revision=null;
      const next=items.filter(row=>row.id!==(id||updated.id));
      if (!deleting) next.unshift(updated);
      index(next);
      paint();
      notify?.postMessage('refresh');
      return updated;
    } catch (error) {
      if (error.status===409 && stamp===generation) await refresh(true).catch(()=>{});
      throw error;
    }
  }
  function save(r) { return write(r,false); }
  function remove(r) { return write(r,true); }
  function location(m,t) {
    if (!positive(m?.bodyUid)) return null;
    const folder=m.reportedFolder || t.source?.path;
    const uid_validity=m.bodyEpoch ?? (folder===t.source?.path ? t.source.uid_validity : null);
    return folder && positive(uid_validity) ? {folder,uid_validity,uid:m.bodyUid} : null;
  }
  function messageId(m,t) {
    if (positive(m.attachmentEmailId)) return m.attachmentEmailId;
    const loc=location(m,t);
    if (loc) return resolved.get(locationKey(loc)) || locations.get(locationKey(loc));
  }
  function threadIds(t) {
    const ids=[t.archiveAnchor,t.agentSource?.anchorId,...(t.localArchiveIds||[])];
    if (t.source && !t.archived) {
      for (const uid of t.source.uids?.split(',')||[]) {
        const key=locationKey({folder:t.source.path,uid_validity:t.source.uid_validity,uid:Number(uid)});
        ids.push(locations.get(key),resolved.get(key));
      }
    }
    for (const m of t.messages||[]) ids.push(messageId(m,t));
    return unique(ids);
  }
  const associated=ids=>[...new Set(ids.flatMap(id=>byId.get(id)||[]))];
  const titleOf=records=>{
    const names=records.filter(r=>r.kind==='title');
    return names.length===1 ? names[0] : null;
  };
  const full=t=>!!t?.messages?.length && !t.loadingHistory && !t.groupPage?.cursor && !t.partial && !host.single(t);
  function details(t) {
    const ids=threadIds(t), all=associated(ids);
    const set=new Set(ids);
    const uncertain=new Set();
    const groups=all.filter(r=>r.scope==='thread');
    if (full(t)) {
      // A new reply is a superset. A split or two distinct sets of former
      // anchors require the owner's decision before inheriting private text.
      for (const r of groups) if (r.ids.some(id=>!set.has(id))) uncertain.add(r);
      const titles=groups.filter(r=>r.kind==='title');
      if (titles.length>1) for (const r of titles) uncertain.add(r);
      if (groups.length>1) {
        const first=new Set(groups[0].ids);
        if (groups.some(r=>!r.ids.some(id=>first.has(id)))) {
          for (const r of groups) if (r.ids.length!==ids.length || !r.ids.every(id=>set.has(id))) uncertain.add(r);
        }
      }
    }
    const records=all.filter(r=>!uncertain.has(r));
    return {ids,records,uncertain:[...uncertain],title:titleOf(records)};
  }
  const badge=records=>{
    const n=records.filter(r=>r.kind==='note').length;
    const draft=records.some(r=>r.kind==='draft');
    if (!n && !draft) return null;
    const b=node('span','personal-mark');
    b.dataset.personalUi='';
    b.innerHTML=noteIcon;
    b.append(n ? String(n) : '•');
    b.title=[n && 'Заметок: '+n,draft && 'Есть черновик заметки'].filter(Boolean).join(' · ');
    b.setAttribute('aria-label',b.title);
    return b;
  };
  function restoreSubject(el) {
    el.textContent=el.dataset.originalSubject;
    el.removeAttribute('data-original-subject');
    el.removeAttribute('title');
  }
  function subject(el,name,original) {
    if (!el) return;
    if (!name) {
      if (el.hasAttribute('data-original-subject')) restoreSubject(el);
      return;
    }
    el.dataset.originalSubject=original;
    el.textContent=name.text;
    el.title='Исходная тема · '+original;
  }
  function list() {
    if (!items.length && !document.querySelector('#rows [data-original-subject],#rows .personal-mark')) return;
    const map=new Map(host.rows().map(t=>[String(t.id),t]));
    for (const row of document.querySelectorAll('#rows [data-thread]')) {
      const t=map.get(row.dataset.thread);
      if (!t) continue;
      const el=row.querySelector('.subject');
      const {records,title}=details(t);
      row.querySelector('.personal-mark')?.remove();
      subject(el,title,t.subject);
      const mark=badge(records);
      let preview=row.querySelector('.mark-preview');
      if (!mark) {
        if (preview?.hasAttribute('data-personal-ui')) preview.remove();
        continue;
      }
      if (!preview) {
        preview=node('span','mark-preview');
        preview.dataset.personalUi='';
        row.append(preview);
      }
      preview.append(mark);
    }
  }
  function setExpanded(value) {
    reader.querySelector('[data-personal-notes]')?.setAttribute('aria-expanded',String(value));
  }
  function paint() {
    if (!failed) host.notesChanged?.();
    host.syncResults(items);
    list(); host.tabs(); render();
  }
  let resolving;
  const misses=new WeakMap();
  async function resolve(t) {
    const previous=misses.get(t);
    const keys=(t.messages||[]).filter(m=>!messageId(m,t)).map(m=>location(m,t))
      .filter(k=>k && !(previous?.generation===generation && previous.until>Date.now() && previous.keys.has(locationKey(k))));
    if (!keys.length || resolving===t) return;
    const stamp=generation;
    resolving=t;
    // A just-arrived live message may be waiting for archival. Repainting
    // the reader while changing its flag must not retry the same lookup.
    misses.set(t,{generation,until:Date.now()+15000,keys:new Set(keys.map(locationKey))});
    try {
      for (let i=0;i<keys.length;i+=1000) {
        const chunk=keys.slice(i,i+1000);
        const data=await host.json(endpoint+'/resolve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({keys:chunk})});
        if (stamp!==generation || host.current()!==t) return;
        chunk.forEach((k,j)=>{if (positive(data.ids[j])) resolved.set(locationKey(k),data.ids[j]);});
      }
      if (host.current()===t) {list();render(false);}
    } catch { /* No matching archive identity means the personal controls stay unavailable. */ }
    finally {if (resolving===t) resolving=null;}
  }
  function ctx(t,data) {
    const messages=(t.messages||[]).map(m=>({id:messageId(m,t),label:[m.sender,m.date].filter(Boolean).join(' · ')})).filter(m=>positive(m.id));
    const key=JSON.stringify([t.source?.path,t.agentSource?.folderId,t.archived ? null : t.source?.uid_validity,t.id]);
    return {key,subject:t.detailThreadSubject||t.subject,ids:data.ids,messages,items:data.records};
  }
  function render(lookup=true) {
    const t=host.current();
    if (t?.messages?.length && lookup && !t.archived) void resolve(t);
    const data=t?.messages?.length ? details(t) : null;
    const old=latestContext;
    latestContext=data?.ids.length ? ctx(t,data) : null;
    if (activeBox && activeBox.owner && activeBox.owner!==latestContext?.key) activeBox.close();
    if (!latestContext) {
      if (old) panel.refresh();
      panel.syncInline(null);
      return;
    }
    const signature=JSON.stringify([latestContext.key,data.ids,data.records.map(r=>[r.id,r.version])]);
    if (renderedKey!==signature) {
      renderedKey=signature;
      panel.refresh();
    }
    const line=reader.querySelector('.reader-title-line');
    const original=latestContext.subject || 'Без темы';
    if (line) {
      subject(line.querySelector('h1'),data.title,original);
      line.querySelectorAll('[data-personal-ui]').forEach(el=>el.remove());
      const tools=node('span','personal-tools');
      tools.dataset.personalUi='';
      const edit=button('Личное название ветки','personal-icon',pen);
      edit.dataset.personalTitle='';
      edit.addEventListener('click',()=>rename(t));
      const notes=button('Заметки к переписке','personal-icon',noteIcon);
      notes.dataset.personalNotes='';
      const n=data.records.filter(r=>r.kind==='note').length;
      notes.append(node('span','personal-label','Заметки'));
      if (n) notes.append(node('span','personal-count',n));
      notes.addEventListener('click',()=>panel.isOpen() ? panel.close() : openNotes());
      tools.append(edit,notes);
      line.insertBefore(tools,line.querySelector(':scope > .assistant-launcher'));
      setExpanded(panel.isOpen());
      if (data.title) {
        const label=node('small','personal-original','Исходная тема · '+original);
        label.dataset.personalUi='';
        line.append(label);
      }
      if (data.uncertain.length) {
        const conflict=button('Изменился состав ветки · Уточнить привязку','personal-conflict');
        conflict.dataset.personalUi='';
        conflict.addEventListener('click',()=>resolveConflict(t));
        line.append(conflict);
      }
    }
    const notesById=new Map();
    for (const r of data.records) {
      if (r.scope!=='message') continue;
      if (!notesById.has(r.ids[0])) notesById.set(r.ids[0],[]);
      notesById.get(r.ids[0]).push(r);
    }
    let editingCard, taskCard;
    for (const card of reader.querySelectorAll('details.message[data-mail-index]')) {
      const message=host.message(card);
      const id=message && messageId(message,t);
      if (!id) continue;
      if (id===t.taskNote?.id) taskCard=card;
      if (id===panel.inlineId() && (!editingCard || card.querySelector(':scope > .note-inline-editor'))) editingCard=card;
      const actions=card.querySelector('[data-message-actions]');
      if (actions && !actions.querySelector('[data-personal-message]')) {
        const b=button('Заметка к письму','message-tool personal-icon',noteIcon);
        b.dataset.personalMessage='';
        b.dataset.personalUi='';
        b.addEventListener('click',async()=>{
          if (!await ready() || !reader.contains(card) || !latestContext) return;
          const currentId=messageId(host.message(card),host.current());
          if (currentId===id) panel.openInline(card,id);
        });
        actions.insertBefore(b,actions.querySelector('[data-action="archive-move"]'));
      }
      const records=notesById.get(id)||[];
      const heading=card.querySelector('summary .msg-heading');
      heading?.querySelector('.personal-mark')?.remove();
      const mark=badge(records);
      if (mark) heading?.querySelector('strong')?.after(mark);
      let slot=card.querySelector(':scope > [data-personal-inline]');
      if (!records.length) {slot?.remove();continue;}
      if (!slot) {
        slot=node('div','personal-inline');
        slot.dataset.personalInline='';
        slot.dataset.personalUi='';
        card.append(slot);
      }
      const key=records.map(r=>r.id+':'+r.version).join(',');
      if (slot.dataset.items!==key) {slot.dataset.items=key; panel.renderInline(slot,id);}
    }
    panel.syncInline(editingCard);
    if (t.taskNote && (!t.loadingHistory || !t.taskNote.note || data.records.some(r=>r.id===t.taskNote.note)) &&
        latestContext.messages.some(m=>m.id===t.taskNote.id)) {
      const {id,note}=t.taskNote;
      delete t.taskNote;
      const record=data.records.find(r=>r.id===note);
      if (!note && taskCard) {
        panel.openInline(taskCard,id);
      } else if (record) {
        panel.open(id);
        panel.focusNote(note);
        setExpanded(true);
      } else if (data.uncertain.length) resolveConflict(t);
      else host.toast('Заметка изменилась. Откройте список заметок ещё раз.','warning');
    }
    const hit=t.searchHit?.personalId;
    if (hit && data.records.some(r=>r.id===hit && r.kind!=='title') && pendingFocus!==t) {
      pendingFocus=t;
      panel.open();
      panel.focusNote(hit);
      setExpanded(true);
    }
  }
  async function ready() {
    if (!loaded || failed) {
      try {await refresh(true);}
      catch {host.toast('Не удалось получить личные записи. Проверьте соединение и повторите попытку.','error');return false;}
    }
    return true;
  }
  function quoteId(card) {
    const thread=host.current();
    const message=thread && host.message(card);
    if (!message || !reader.contains(card) || !card.open) return;
    const id=messageId(message,thread);
    if (positive(id) && latestContext?.ids.includes(id)) return id;
  }
  async function quote(card,id,text) {
    const stamp=generation;
    if (!id || quoteId(card)!==id || !await ready()) return;
    if (generation===stamp && quoteId(card)===id) panel.openInline(card,id,text);
  }
  async function openNotes(messageId=null,edit=false) {
    const key=latestContext?.key;
    if (!key || !await ready() || latestContext?.key!==key) return;
    panel.open(messageId,edit);
    setExpanded(true);
  }
  function box(title,owner) {
    activeBox?.removeAttribute('id');
    activeBox?.close();
    const dialog=node('dialog','personal-dialog');
    activeBox=dialog;
    dialog.owner=owner;
    dialog.setAttribute('aria-label',title);
    dialog.id='personalDialog';
    const head=node('header','dialog-heading');
    const close=button('Закрыть','dialog-close',host.icon('dismiss'));
    close.addEventListener('click',()=>dialog.close());
    head.append(node('h2','',title),close);
    dialog.append(head);
    dialog.addEventListener('close',()=>{
      if (activeBox===dialog) activeBox=null;
      dialog.remove();
    },{once:true});
    document.body.append(dialog);
    return dialog;
  }
  async function rename(t) {
    const owner=t===host.current() ? latestContext?.key : null;
    if (!await ready() || owner && owner!==latestContext?.key) return;
    const data=details(t);
    if (!data.ids.length) return host.toast('Дождитесь сохранения письма в архиве.','warning');
    if (data.uncertain.some(r=>r.kind==='title')) return resolveConflict(t);
    const original=t.detailThreadSubject || t.subject || 'Без темы';
    const dialog=box('Личное название ветки',owner);
    const form=node('form','form');
    form.append(dialog.firstElementChild);
    const label=node('label','','Личное название');
    const input=node('input','');
    input.type='text';input.maxLength=160;input.autocomplete='off';input.id='personal-name';
    const previous=data.title;
    input.value=previous?.text || '';
    input.placeholder='Например, согласование поставки';
    label.append(input);
    const status=node('p','personal-hint','Название видно только вам. В ответах останется исходная тема.');
    status.setAttribute('role','status');
    const actions=node('footer','');
    const restore=button('Вернуть исходную тему','personal-plain');
    restore.hidden=!previous;
    const commit=button('Сохранить','button primary personal-primary');
    commit.type='submit';
    const suggest=button('Предложить с Hermes','personal-suggest');
    const anchor=host.assistant(t,data.ids[0]);
    suggest.hidden=!anchor || !window.mailPersonalHermes;
    const controller=new AbortController();
    dialog.addEventListener('close',()=>controller.abort(),{once:true});
    suggest.addEventListener('click',async()=>{
      const initial=input.value;
      suggest.disabled=true;
      status.textContent='Hermes предлагает название…';
      try {
        const name=await window.mailPersonalHermes.suggest(anchor,controller.signal);
        if (!dialog.open) return;
        if (input.value===initial) {
          input.value=name;
          status.textContent='Проверьте название перед сохранением.';
          input.focus();
        } else {
          status.textContent='Предложение Hermes · ';
          const proposal=button(name,'personal-plain');
          proposal.addEventListener('click',()=>{input.value=name;status.textContent='Проверьте название перед сохранением.';});
          status.append(proposal);
        }
      } catch(error) {status.textContent=error.message || 'Не удалось получить предложение.';}
      finally {suggest.disabled=false;}
    });
    async function apply(clear) {
      if (commit.disabled) return;
      const title=input.value.trim();
      if (!clear && !title) {input.focus();status.textContent='Введите название.';return;}
      commit.disabled=restore.disabled=true;
      try {
        if (clear) await remove(previous);
        else await save({id:previous?.id,version:previous?.version,scope:'thread',kind:'title',
          ids:previous?.ids||data.ids,text:title});
        dialog.close();
      } catch(error) {
        commit.disabled=restore.disabled=false;
        if (error.status===409) {
          const latest=details(t).title;
          status.textContent='Название изменилось в другом окне. '+(latest ? 'Сейчас · '+latest.text : 'Обновите данные.');
          const retry=button('Сравнить с текущим','personal-plain');
          retry.addEventListener('click',async()=>{
            const local=input.value;
            dialog.close();
            await rename(t);
            const field=activeBox?.querySelector('#personal-name');
            if (field) {
              const copy=button('Использовать мой вариант','personal-plain');
              copy.addEventListener('click',()=>{field.value=local;field.focus();});
              field.after(copy);
            }
          });
          status.append(retry);
        } else status.textContent='Не удалось сохранить название. Проверьте подключение и повторите.';
      }
    }
    restore.addEventListener('click',()=>apply(true));
    form.addEventListener('submit',e=>{e.preventDefault();void apply(false);});
    actions.append(restore,commit);
    form.append(node('p','personal-hint','Исходная тема · '+original),label,suggest,status,actions);
    dialog.append(form);
    dialog.showModal();
    input.select();
  }
  function resolveConflict(t) {
    const data=details(t);
    const dialog=box('К какой ветке относятся записи?',latestContext?.key);
    const choices=node('div','form');
    choices.append(dialog.firstElementChild);
    dialog.append(choices);
    choices.append(node('p','personal-hint','Часть писем теперь в другой ветке или несколько переписок объединились. Выберите записи для текущей ветки. Остальные сохранят прежнюю привязку.'));
    for (const record of data.uncertain) {
      const row=node('section','personal-choice');
      row.append(node('small','personal-hint',({title:'Название',note:'Заметка',draft:'Черновик'})[record.kind]+' · '+record.subject),
        node('p','',record.text.slice(0,320)));
      const attach=button('Связать с этой веткой','personal-plain');
      const change=async clear=>{
        if (!dialog.open || t!==host.current()) return;
        attach.disabled=true;
        try {
          if (clear) await remove(record);
          else await save({...record,ids:data.ids});
          dialog.close();
          if (details(t).uncertain.length) resolveConflict(t);
        } catch (e) {
          attach.disabled=false;
          row.append(node('p','personal-hint',e.status===409 ?
            'Проверьте версию. Если у ветки два названия, сначала сбросьте лишнее.' : 'Сохранить не удалось.'));
        }
      };
      attach.addEventListener('click',()=>change(false));
      row.append(attach);
      if (record.kind==='title') {
        const drop=button('Сбросить название','personal-plain');
        drop.addEventListener('click',()=>{drop.textContent='Подтвердить сброс';drop.addEventListener('click',()=>change(true),{once:true});},{once:true});
        row.append(drop);
      }
      choices.append(row);
    }
    dialog.showModal();
  }
  async function search(params) {
    const specific=params.scope==='personal';
    if (!loaded || failed) {
      if (!specific) return [];
      await refresh();
    }
    if (!specific && (params.scope==='imap'||params.source==='imap'||params.collection||params.agent_folder_id||
        params.filter==='unread'||params.filter==='favorite'||params.filter==='important')) return [];
    const key=params.q.trim().toLocaleLowerCase();
    const result=[];
    for (const r of items) {
      if (!specific && r.kind!=='title') continue;
      if (params.path && !r.folders?.includes(params.path)) continue;
      if (!r.text.toLocaleLowerCase().includes(key) && !(specific && r.subject.toLocaleLowerCase().includes(key))) continue;
      result.push({archive_id:r.ids[0],personalId:r.id,subject:r.subject,
        sender:({note:'Личная заметка',title:'Личное название',draft:'Черновик заметки'})[r.kind],
        preview:r.text.slice(0,200),folder:r.folders?.[0]||'Архив',unread:false,is_favorite:false});
    }
    return result;
  }
  function tabTitle(route) {
    if (!route) return;
    const id=route.source==='archive' ? route.id :
      locations.get(locationKey({folder:route.folder,uid_validity:route.epoch,uid:route.id}));
    return titleOf(byId.get(id)||[])?.text;
  }
  function taskInfo(item,groups,members) {
    if (!item.archive_id || item.legacy_key || !loaded || failed) return {canNote:false,notes:0,noteTexts:[]};
    const key=item.thread_key||item.key;
    if (!groups.has(key)) {
      const ids=members?.length ? members : [item.archive_id];
      const data=details({archived:true,localArchiveIds:ids,messages:[{attachmentEmailId:item.archive_id}]});
      const thread=[],messages=new Map();
      for (const entry of data.records) {
        if (entry.kind!=='note') continue;
        if (entry.scope==='thread') thread.push(entry);
        else {
          const id=entry.ids[0];
          if (!messages.has(id)) messages.set(id,[]);
          messages.get(id).push(entry);
        }
      }
      groups.set(key,{title:data.title?.text,thread,messages});
    }
    const {title,thread,messages}=groups.get(key);
    const notes=[...(messages.get(item.archive_id)||[]),...thread]
      .sort((a,b)=>Number(b.scope==='message')-Number(a.scope==='message') || Number(b.pinned)-Number(a.pinned) || b.updated-a.updated);
    return {canNote:true,title,notes:notes.length,noteId:notes[0]?.id,noteTexts:notes.map(n=>n.text),
      noteVersions:notes.map(n=>n.id+':'+n.version).join(',')};
  }
  return {list,render,reset,account,rename,search,tabTitle,taskInfo,quoteId,quote,
    ensure:()=>loaded&&!failed ? undefined : refresh().catch(()=>{}),closeNotes:()=>panel.close()};
};
