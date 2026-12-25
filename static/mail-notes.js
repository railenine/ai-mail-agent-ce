// Notes are private to the account. The host resolves visible messages and owns
// the server revision. Never put editor text in the URL or browser storage.
window.createMailNotes = function (host) {
  'use strict';
  function el(tag, name, text) {
    const node = document.createElement(tag);
    if (name) node.className = name;
    if (text != null) node.textContent = text;
    return node;
  }
  const glyphs = {
    note:'M5 3h14a2 2 0 0 1 2 2v10l-6 6H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Zm10 18v-6h6M7 8h10M7 12h6',
    pin:'m15 3 6 6-2 2-1-1-5 5v4l-8-8h4l5-5-1-1 2-2ZM9 15l-6 6',
    edit:'m15 5 4 4M4 16 17 3a1.4 1.4 0 0 1 2 0l2 2a1.4 1.4 0 0 1 0 2L8 20l-5 1Z',
    delete:'M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15M10 10v7m4-7v7',
    check:'M9 11l2 2 4-4M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z',
    bullet:'M8 6h13M8 12h13M8 18h13M3 6h.5M3 12h.5M3 18h.5',
    link:'m9 15 6-6M7 11l-2 2a4.25 4.25 0 1 0 6 6l2-2m4-4 2-2a4.25 4.25 0 1 0-6-6l-2 2',
  };
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    const path = document.createElementNS(svg.namespaceURI,'path');
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('aria-hidden','true');
    path.setAttribute('d',glyphs[name]);
    svg.append(path);
    return svg;
  }
  function button(action,label,run,text=label) {
    const b = el('button','note-btn',text);
    b.type = 'button';
    b.dataset.noteAction = action;
    b.setAttribute('aria-label',label);
    if (label!==text) b.title = label;
    if (glyphs[action]) b.prepend(icon(action));
    b.addEventListener('click',run);
    return b;
  }
  const btnClose = (label,run) => {
    const b = button('close',label,run,'');
    b.className = 'dialog-close';
    return b;
  };
  const panel = el('dialog'), confirm = el('dialog');
  panel.id = 'note-panel';
  panel.setAttribute('aria-label','Личные заметки');
  confirm.id = 'note-confirm';
  confirm.setAttribute('aria-labelledby','note-confirm-title');
  const grip = el('div','note-grip');
  grip.tabIndex = 0;
  grip.setAttribute('role','separator');
  grip.setAttribute('aria-label','Ширина панели заметок');
  grip.setAttribute('aria-orientation','vertical');
  const heading = el('header','dialog-heading');
  const dismiss = btnClose('Закрыть заметки',()=>close());
  heading.append(icon('note'),el('h2','','Личные заметки'),dismiss);
  const title = el('h3');
  const search = el('input');
  search.type = 'search';
  search.id = 'note-search';
  search.placeholder = 'Поиск в заметках ветки';
  search.setAttribute('aria-label',search.placeholder);
  const tools = el('div','note-add');
  const status = el('div','note-status');
  status.setAttribute('role','status');
  const scroll = el('div','note-scroll');
  const editor = el('div');
  const feed = el('div','note-feed');
  scroll.append(editor,feed);
  panel.append(grip,heading,title,search,tools,status,scroll);
  const reader = document.getElementById('reader');
  const assistant = document.getElementById('mailAssistant');
  document.body.append(panel,confirm);
  let key, selected, editing, trigger, serial=0, width=360, maximum=360, drag;
  const local = new Set();
  const context = () => host.context() ?? {ids:[],messages:[],items:[]};
  const source = id => id == null ? 'Ко всей переписке' :
    context().messages.find(item=>item.id===id)?.label || 'К письму';
  const date = t => new Date(t).toLocaleString('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  const byTime = (a,b) => Number(!!b.pinned)-Number(!!a.pinned) || b.updated-a.updated;
  const message = n => n.scope==='message' ? n.ids[0] : null;
  const records = () => context().items.filter(n=>n.kind==='note').sort(byTime);

  function layout() {
    if (!panel.open) return;
    const rect = reader.getBoundingClientRect();
    const available = innerWidth-rect.left;
    const side = innerWidth>=1024 && rect.width>0 && available>=800;
    document.body.toggleAttribute('data-notes-side',side);
    if (side===panel.matches(':modal')) {
      const active = panel.contains(document.activeElement) ? document.activeElement : dismiss;
      panel.close();
      if (side) panel.show(); else panel.showModal();
      active.focus({preventScroll:true});
    }
    const viewport = window.visualViewport;
    const top = side ? Math.max(0,rect.top) : viewport?.offsetTop || 0;
    panel.style.top = top+'px';
    panel.style.height = (side ? innerHeight-top : viewport?.height || innerHeight)+'px';
    grip.hidden = !side;
    if (!side) return;
    maximum = Math.floor(available-480);
    const current = Math.min(maximum,Math.max(320,width));
    document.body.style.setProperty('--notes-width',current+'px');
    grip.setAttribute('aria-valuemin','320');
    grip.setAttribute('aria-valuemax',String(maximum));
    grip.setAttribute('aria-valuenow',String(current));
  }
  function resize(value) { width = Math.min(maximum,Math.max(320,value)); layout(); }
  grip.addEventListener('pointerdown',e => {
    if (e.button!==0 || !e.isPrimary) return;
    drag = {x:e.clientX,width:panel.offsetWidth};
    grip.setPointerCapture(e.pointerId);
  });
  grip.addEventListener('pointermove',e => { if (drag) resize(drag.width+drag.x-e.clientX); });
  grip.addEventListener('lostpointercapture',() => {drag=null;});
  grip.addEventListener('dblclick',() => resize(360));
  grip.addEventListener('keydown',e => {
    const keys = {ArrowLeft:panel.offsetWidth+16,ArrowRight:panel.offsetWidth-16,Home:320,End:maximum};
    if (Object.hasOwn(keys,e.key)) { e.preventDefault(); resize(keys[e.key]); }
  });
  new ResizeObserver(layout).observe(reader);
  window.addEventListener('resize',layout);
  window.visualViewport?.addEventListener('resize',()=>{
    layout();
    if (editing?.field===document.activeElement) editing.field.scrollIntoView({block:'nearest'});
  });
  if (assistant) new MutationObserver(()=>{
    if (assistant.open && panel.open) close(false);
  }).observe(assistant,{attributes:true,attributeFilter:['open']});

  function say(text,error=false) {
    status.textContent = text;
    status.classList.toggle('note-error',error);
  }
  // One editor, one draft queue. Mount it outside .letter so personal text
  // is never part of a reply, translation or document preview.
  const inlineId = () => editing && editor.parentElement!==scroll ? message(editing) : null;
  function clearEditor() {
    editor.replaceChildren();
    editor.inert=false;
    if (editor.parentElement!==scroll) {
      editor.className='';
      scroll.prepend(editor);
    }
  }
  function place(card) {
    card.insertBefore(editor,card.querySelector(':scope > [data-personal-inline]'));
  }
  function syncInline(card) {
    if (inlineId()==null) return;
    if (!card) {leaveEditor();return;}
    // New replies can change the thread key without changing the original.
    key=editing.key=context().key;
    if (editor.parentElement!==card) place(card);
  }
  function openInline(card,id,quote='') {
    if (editing?.saving || !context().ids.includes(id)) return;
    if (inlineId()!==id || key!==context().key) {
      if (panel.open) close(false);
      else leaveEditor();
      key=context().key;
      editor.className='note-block note-inline-editor';
      place(card);
      start(id);
      if (!editing) {clearEditor();return;}
    } else if (editor.parentElement!==card) place(card);
    if (quote) {
      // Append to the restored private draft. Keep quoted lists and checkboxes literal.
      const field=editing.field;
      const block=(field.value ? '\n\n' : '')+quote.replace(/^/gm,'> ')+'\n\n';
      if (field.value.length+block.length>field.maxLength) {
        hint(editing,'Цитата не добавлена. Сократите выделение или заметку до 16 000 символов.',true);
      } else {
        field.setRangeText(block,field.value.length,field.value.length,'end');
        field.dispatchEvent(new Event('input'));
        field.scrollTop=field.scrollHeight;
      }
    }
    editing.field.focus({preventScroll:true});
    editor.scrollIntoView({block:'nearest'});
  }
  editor.addEventListener('keydown',event=>{
    if (inlineId()!=null && event.key==='Escape' && !event.isComposing && !editing.saving) {
      event.preventDefault();
      event.stopPropagation();
      const card=editor.parentElement;
      leaveEditor();
      card.querySelector('[data-personal-message]')?.focus({preventScroll:true});
    }
  });
  function open(id=null,edit=false) {
    if (inlineId()!=null) leaveEditor();
    if (panel.open && key!==context().key) close(false);
    if (assistant?.open) document.getElementById('assistantClose')?.click();
    if (!panel.open) {
      trigger = document.activeElement;
      key = context().key;
      panel.show();
      layout();
    }
    selected = id;
    search.value = '';
    say('');
    refresh();
    if (edit) start(id);
    else dismiss.focus();
  }
  function close(focus=true) {
    if (!panel.open) {
      if (inlineId()!=null) leaveEditor();
      return;
    }
    if (confirm.open) confirm.close();
    leaveEditor();
    panel.close();
    document.body.removeAttribute('data-notes-side');
    feed.replaceChildren();
    title.textContent = search.value = '';
    tools.replaceChildren();
    say('');
    host.closed();
    if (focus && trigger?.isConnected) trigger.focus({preventScroll:true});
    trigger = null;
  }
  function reset() {
    serial++;
    for (const e of local) clearTimeout(e.timer);
    local.clear();
    editing = null;
    clearEditor();
    if (confirm.open) confirm.close();
    close(false);
  }
  panel.addEventListener('cancel',event => {event.preventDefault(); close();});
  panel.addEventListener('keydown',event => {
    if (event.key==='Escape' && !event.isComposing) {
      event.preventDefault();
      event.stopPropagation();
      if (search.value && event.target===search) {search.value=''; renderFeed();}
      else if (editing) {leaveEditor(); refresh(); dismiss.focus();}
      else close();
    }
  });

  function refresh() {
    const c = context();
    if (confirm.open && confirm.owner!==c.key) confirm.close();
    if (!panel.open) return;
    if (c.key!==key) {close(false);return;}
    title.textContent = c.subject || 'Переписка';
    if (selected!=null && !c.ids.includes(selected)) selected = null;
    const add = button('thread','Добавить к переписке',()=>start(null),'＋ Заметка к переписке');
    add.disabled = !c.ids.length || !!editing?.saving;
    tools.replaceChildren(add);
    if (selected!=null) tools.append(button('message','Добавить к письму',()=>start(selected),'＋ К письму'));
    renderFeed();
  }
  function focusNote(id) {
    if (!panel.open) open();
    search.value = '';
    renderFeed();
    const entry = feed.querySelector('[data-note-id="'+CSS.escape(id)+'"]');
    if (!entry) return;
    const fold = entry.querySelector('details');
    if (fold) fold.open = true;
    entry.focus({preventScroll:true});
    entry.scrollIntoView({block:'nearest'});
  }

  search.addEventListener('input',renderFeed);
  function renderFeed() {
    const query = search.value.trim().toLocaleLowerCase();
    const c = context();
    const entries = [];
    const includes = value => value.toLocaleLowerCase().includes(query);
    const active = [...local].filter(e=>e.key===key);
    for (const e of active) {
      if (e===editing || e.saving || !e.text.trim() || !includes(e.text)) continue;
      entries.push(draftRow(e,()=>editDraft(e)));
    }
    for (const d of c.items.filter(n=>n.kind==='draft').sort(byTime)) {
      if (!active.some(e=>e.draft?.id===d.id) && includes(d.text)) {
        entries.push(draftRow(d,()=>restore(d)));
      }
    }
    const notes = records().filter(n=>includes(n.text) || includes(source(message(n))));
    if (selected!=null) notes.sort((a,b)=>Number(message(b)===selected)-Number(message(a)===selected));
    for (const n of notes) entries.push(row(n,true));
    if (!entries.length && (!editing || query)) entries.push(el('p','note-empty',
      query ? 'Совпадений нет.' : 'У этой переписки пока нет личных заметок.'));
    const expanded = [...feed.querySelectorAll('details[open]')].map(d=>d.closest('[data-note-id]').dataset.noteId);
    feed.replaceChildren(...entries);
    for (const id of expanded) {
      const d = feed.querySelector('[data-note-id="'+CSS.escape(id)+'"] details');
      if (d) d.open = true;
    }
  }
  function draftRow(d,run) {
    const item = el('section','note-entry note-draft');
    if (d.id) item.dataset.noteId = d.id;
    item.append(el('small','',d.error?'Черновик только в этом окне':'Черновик · '+source(message(d))),
      el('div','note-snippet',d.text),button('resume','Продолжить черновик',run,'Продолжить'));
    return item;
  }
  function linked(text) {
    const fragment = document.createDocumentFragment();
    for (const part of text.split(/(https?:\/\/[^\s<>]+)/gi)) {
      if (/^https?:\/\//i.test(part)) {
        const a = el('a','',part);
        a.href = part;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        fragment.append(a);
      } else fragment.append(part);
    }
    return fragment;
  }
  function row(n,showSource) {
    const item = el('section','note-entry');
    item.dataset.noteId = n.id;
    item.tabIndex = -1;
    const id = message(n);
    if (showSource) item.append(id==null ? el('strong','',source(id)) :
      button('origin',source(id),()=>{close(false);host.reveal(id);},source(id)+' ↗'));
    const lines = n.text.split('\n');
    const long = n.text.length>190 || lines.length>4;
    const content = el(long?'details':'div','note-text');
    if (long) content.append(el('summary','',n.text.slice(0,85)+'…'));
    lines.forEach((s,i)=>{
      const match = s.match(/^[-*] \[([ xX])\] (.*)$/);
      if (match) {
        const label = el('label','note-check');
        const input = el('input');
        input.type='checkbox';
        input.dataset.noteLine = i;
        input.checked = match[1]!==' ';
        label.append(input,linked(match[2]));
        input.addEventListener('change',() => {
          input.disabled=true;
          const copy = [...lines];
          copy[i] = '- ['+(input.checked?'x':' ')+'] '+match[2];
          revise(n,copy.join('\n'),n.pinned).then(saved=>{
            input.disabled=false;
            if (!saved) input.checked=match[1]!==' ';
          });
        });
        content.append(label);
      } else {
        const quote=s.startsWith('> ');
        const p = el('div',quote?'note-quote':'');
        const line=quote ? s.slice(2) : s.replace(/^[-*] /,'• ');
        p.append(line ? linked(line) : el('br'));
        content.append(p);
      }
    });
    const footer = el('footer');
    const pin = button('pin',n.pinned?'Открепить заметку':'Закрепить заметку',()=>revise(n,n.text,!n.pinned),'');
    pin.setAttribute('aria-pressed',String(n.pinned));
    footer.append(el('small','',(n.pinned?'Закреплена · ':'')+date(n.created)+(n.version>1?' · изменено':'')),pin,
      button('share','Передать заметку в Hermes',()=>share(n),'Hermes'),
      button('edit','Редактировать заметку',()=>{if(!panel.open) open(id); start(id,n);},''),
      button('delete','Удалить заметку',()=>remove(n),''));
    item.append(content,footer);
    return item;
  }
  function renderInline(container,id) {
    const notes = records().filter(n=>message(n)===id);
    const signature = JSON.stringify(notes.map(n=>[n.id,n.version]));
    if (container.dataset.noteVersions===signature) return;
    container.dataset.noteVersions=signature;
    container.hidden = !notes.length;
    container.classList.add('note-block');
    container.replaceChildren();
    if (!notes.length) return;
    const h = el('header');
    h.append(icon('note'),el('strong','','Личные заметки'));
    container.append(h,...notes.slice(0,2).map(n=>row(n,false)));
    if (notes.length>2) {
      const rest = el('details');
      rest.append(el('summary','','Ещё заметки · '+(notes.length-2)),...notes.slice(2).map(n=>row(n,false)));
      container.append(rest);
    }
  }

  // A draft remembers the note version where editing began. A newer version
  // on another device must still trigger a comparison after a page reload.
  function restore(d) {
    const n = context().items.find(item=>item.id===d.edit_id && item.kind==='note');
    const base = d.edit_id ? {...(n||{}),id:d.edit_id,version:d.edit_version} : null;
    editDraft({key,serial,base,draft:d,text:d.text,scope:d.scope,ids:d.ids});
  }
  function start(id,n=null) {
    if (editing?.saving) return;
    const c = context();
    const ids = n?.ids || (id==null ? c.ids : [id]);
    if (!ids.length || id!=null && !c.ids.includes(id)) return;
    const same = e => message(e)===id && (e.edit_id??e.base?.id??null)===(n?.id??null);
    const localDraft = [...local].find(e=>e.key===key && same(e));
    if (localDraft) {editDraft(localDraft);return;}
    const draft = c.items.filter(e=>e.kind==='draft' && same(e)).sort(byTime)[0];
    if (draft) {restore(draft);return;}
    editDraft({key,serial,base:n,draft:null,text:n?.text || '',scope:id==null?'thread':'message',ids:[...ids]});
  }
  function editDraft(e) {
    if (editing?.saving || e.saving) return;
    if (editing===e) {e.field.focus();return;}
    leaveEditor();
    local.add(e);
    editing=e;
    say('');
    const form = el('div','note-editor');
    const label = el('label','','Личная заметка');
    const field = e.field = el('textarea');
    field.rows = 3;
    field.value = e.text;
    field.maxLength = 16000;
    field.placeholder = 'Например, уточнить стоимость';
    field.setAttribute('aria-label','Личная заметка');
    label.append(el('small','',source(message(e))),field);
    const tools = el('div','note-tools');
    const insert = (value,line=false)=>{
      const start = line ? field.value.lastIndexOf('\n',field.selectionStart-1)+1 : field.selectionStart;
      if (field.value.length-(line?0:field.selectionEnd-start)+value.length>field.maxLength) {
        hint(e,'Не более 16 000 символов',true);
      } else {
        field.setRangeText(value,start,line ? start : field.selectionEnd,'end');
        change();
      }
      field.focus();
    };
    const link = button('link','Вставить ссылку',()=>{
      const url = el('input');
      url.type='url';
      url.placeholder='https://…';
      url.setAttribute('aria-label','Адрес ссылки');
      const accept = button('insert','Вставить',()=>{
        if (!/^https?:\/\/\S+$/i.test(url.value) || !url.validity.valid) {
          url.setCustomValidity('Введите адрес с https:// или http://');
          url.reportValidity();
          return;
        }
        url.replaceWith(link);
        accept.remove();
        insert(url.value);
      });
      url.addEventListener('input',()=>url.setCustomValidity(''));
      url.addEventListener('keydown',ev=>{
        if (ev.key==='Escape') {
          ev.stopPropagation(); ev.preventDefault(); url.replaceWith(link); accept.remove(); field.focus();
        }
        if (ev.key==='Enter') {ev.preventDefault();accept.click();}
      });
      link.replaceWith(url,accept);
      url.focus();
    },'Ссылка');
    tools.append(button('bullet','Маркированный список',()=>insert('- ',true),'Список'),
      button('check','Чек-лист',()=>insert('- [ ] ',true)),link);
    const footer = el('div','note-foot');
    e.hint = el('small');
    e.hint.setAttribute('role','status');
    hint(e,e.error || (e.draft?'Черновик сохранён':'Только для вас'),!!e.error);
    footer.append(e.hint,button('cancel','Отмена',()=>cancel(e)),button('save','Сохранить',()=>publish(e)));
    form.append(label,tools,footer);
    editor.replaceChildren(form);
    refresh();
    if (panel.open) scroll.scrollTop=0;
    field.focus();
    function grow() {
      field.style.height='auto';
      field.style.height=(field.scrollHeight+3)+'px';
    }
    function change() {
      grow();
      e.text=field.value;
      e.error='';
      clearTimeout(e.timer);
      hint(e,'Сохраняю черновик…');
      e.timer=setTimeout(()=>flush(e),450);
    }
    field.addEventListener('input',change);
    field.addEventListener('keydown',ev=>{
      if (ev.key!=='Enter' || ev.isComposing) return;
      if (ev.ctrlKey || ev.metaKey) { ev.preventDefault(); publish(e); }
      else if (!ev.shiftKey && field.selectionStart===field.selectionEnd) {
        const line=field.value.slice(0,field.selectionStart).split('\n').pop();
        const match=line.match(/^([-*] (?:\[[xX ]\] )?)(.*)$/);
        if (!match) return;
        ev.preventDefault();
        if (match[2]) insert('\n'+match[1].replace(/\[[xX]\]/,'[ ]'));
        else {
          field.setRangeText('',field.selectionStart-line.length,field.selectionStart,'end');
          change();
        }
      }
    });
    grow();
  }
  function hint(e,text,error=false) {
    if (editing!==e) return;
    e.hint.textContent=text;
    e.hint.classList.toggle('note-error',error);
  }
  function leaveEditor() {
    const e=editing;
    if (!e) return;
    editing=null;
    clearEditor();
    clearTimeout(e.timer);
    if (!e.saving) void flush(e);
  }
  function dirty(e) { return e.text.trim() ? e.text!==(e.draft?.text ?? e.base?.text ?? '') : !!e.draft; }
  window.addEventListener('beforeunload',event=>{
    if ([...local].some(e=>e.pending || e.saving || dirty(e))) {
      event.preventDefault();
      event.returnValue=true;
    }
  });
  document.addEventListener('visibilitychange',()=>{
    if (document.hidden && editing && !editing.saving) void flush(editing);
  });

  async function flush(e) {
    clearTimeout(e.timer);
    if (e.pending) return e.pending.catch(()=>{});
    if (e.saving || serial!==e.serial) return;
    // Serialize writes so that a slower, earlier request can never replace
    // newer editor text. Keep a failed buffer in memory for explicit retry.
    e.pending=(async()=>{
      while (serial===e.serial && dirty(e) && !e.saving) {
        const text=e.text;
        if (!text.trim()) {
          if (e.draft) {
            await host.remove(e.draft);
            e.draft=null;
          }
          if (e.text!==text) continue;
          break;
        }
        e.draft=await host.save({...e.draft,text,kind:'draft',scope:e.scope,ids:e.ids,
          edit_id:e.base?.id??null,edit_version:e.base?.version??null});
      }
    })();
    try {
      await e.pending;
      e.error='';
      hint(e,e.draft?'Черновик сохранён':'Только для вас');
      if (e!==editing && !e.saving) local.delete(e);
    } catch (error) {
      e.error=error.status===409 ? 'Черновик изменён на другом устройстве' : 'Черновик только в этом окне';
      hint(e,e.error,true);
    } finally {
      e.pending=null;
      if (serial===e.serial && panel.open) refresh();
    }
  }
  async function begin(e) {
    if (e.saving || e!==editing) return false;
    e.saving=true;
    editor.inert=true;
    clearTimeout(e.timer);
    if (e.pending) await e.pending.catch(()=>{});
    return serial===e.serial;
  }
  function end(e,done) {
    e.saving=false;
    if (done) local.delete(e);
    if (e!==editing) {
      if (panel.open && e.key===key) refresh();
      return;
    }
    editor.inert=false;
    if (done) {
      const card=inlineId()!=null ? editor.parentElement : null;
      editing=null;
      clearEditor();
      card?.querySelector('[data-personal-message]')?.focus({preventScroll:true});
    }
    refresh();
  }
  async function cancel(e) {
    if (!await begin(e)) return;
    try {
      if (e.draft) await host.remove(e.draft);
      end(e,true);
      if (panel.open && e.key===key) dismiss.focus();
    } catch (error) {
      if (error.status===404 || error.status===409) {
        end(e,true);
        const info='Версия с другого устройства оставлена без изменений.';
        if (panel.open) say(info); else host.toast(info,'warning');
      } else {
        end(e,false);
        hint(e,'Не удалось удалить черновик. Повторите попытку.',true);
      }
    }
  }
  async function publish(e,base=e.base) {
    const text=e.text.trim();
    if (!text) {e.field.focus();return;}
    if (!await begin(e)) return;
    hint(e,'Сохраняю…');
    try {
      const note=await host.save({...base,kind:'note',ids:base?.ids||e.ids,scope:e.scope,text,pinned:!!base?.pinned});
      if (serial!==e.serial) return;
      let warning='';
      if (e.draft) {
        try {await host.remove(e.draft);}
        catch (error) {if (error.status!==404) warning='Черновик не удалён.';}
      }
      end(e,true);
      if (panel.open && e.key===key) {
        say('Заметка сохранена. '+warning,!!warning);
        focusNote(note.id);
      } else if (warning) host.toast(warning,'warning');
    } catch (error) {
      end(e,false);
      if (editing!==e) return;
      if (base && [404,409].includes(error.status)) compare(e,base);
      else {
        hint(e,'Не удалось сохранить. Повторите попытку.',true);
        editor.querySelector('[data-note-action=save]').focus();
      }
    }
  }

  function dialog(label) {
    if (confirm.open) confirm.close();
    const box = el('div','form');
    const header = el('header','dialog-heading');
    const h = el('h2','',label);
    h.id = 'note-confirm-title';
    const cancel = button('keep','Отмена',()=>confirm.close());
    cancel.classList.add('button');
    cancel.autofocus=true;
    header.append(h,btnClose('Закрыть',()=>confirm.close()));
    const footer=el('footer');
    footer.append(cancel);
    const body=el('div','note-question');
    box.append(header,body,footer);
    confirm.owner=context().key;
    confirm.replaceChildren(box);
    return {body,footer,show(){confirm.showModal();cancel.focus();}};
  }
  confirm.addEventListener('close',()=>{ if (!confirm.open) confirm.replaceChildren(); });
  function compare(e,base) {
    const remote=records().find(n=>n.id===base.id);
    const {body,footer,show}=dialog('Одновременная правка');
    body.append(el('p','',remote?'Выберите версию или объедините правки в первом поле.':'Исходная заметка недоступна. Сохранить текст отдельно?'));
    function field(label,text,readonly) {
      const wrap=el('label','',label);
      const input=el('textarea');
      input.value=text;
      input.readOnly=readonly;
      input.rows=4;
      input.maxLength=16000;
      wrap.append(input);
      body.append(wrap);
      return input;
    }
    const localField=field('На этом устройстве',e.text,false);
    if (remote) {
      field('На сервере',remote.text,true);
      footer.append(button('use-remote','Оставить серверную',()=>{
        confirm.close();
        void cancel(e);
      }));
    }
    footer.append(button('use-local',remote?'Сохранить мою':'Сохранить отдельно',()=>{
      if (!localField.value.trim()) {localField.focus();return;}
      confirm.close();
      e.field.value=e.text=localField.value;
      void publish(e,remote||null);
    }));
    show();
  }
  function failed(n,error) {
    if (!panel.open) open(message(n));
    say(error.status===409 ? 'Заметка изменилась. Проверьте актуальную версию.' :
      'Не удалось сохранить изменения. Повторите попытку.',true);
  }
  async function revise(n,text,pinned) {
    const token=serial, sourceKey=context().key;
    try {
      await host.save({...n,text,pinned});
      if (token===serial && panel.open && key===sourceKey) refresh();
      return true;
    } catch (error) {
      if (token===serial && sourceKey===context().key) failed(n,error);
    }
  }
  function remove(n) {
    const {body,footer,show}=dialog('Удалить заметку?');
    body.append(el('blockquote','',n.text));
    footer.append(button('remove','Удалить',async()=>{
      confirm.close();
      const token=serial, sourceKey=context().key;
      try {
        await host.remove(n);
        if (token===serial && panel.open && sourceKey===context().key) {
          say('Заметка удалена.');
          refresh();
        }
      } catch (error) {
        if (token===serial && sourceKey===context().key) failed(n,error);
      }
    }));
    show();
  }
  function share(n) {
    const {body,footer,show}=dialog('Передать заметку в Hermes?');
    const token=serial, sourceKey=context().key;
    body.append(el('p','','Hermes и выбранный провайдер получат только эту заметку для одного ответа. Заметка и ответ будут видны в этом чате до перезагрузки. В следующие запросы они не войдут.'),
      el('blockquote','',n.text));
    footer.append(button('share-confirm','Передать эту заметку',async()=>{
      confirm.close();
      if (token!==serial || sourceKey!==context().key) return;
      close(false);
      try { await host.share(n); }
      catch {
        if (token===serial && sourceKey===context().key && !assistant?.open) {
          open(message(n));
          say('Не удалось передать заметку. Повторите попытку.',true);
        }
      }
    }));
    show();
  }
  return {open,openInline,inlineId,syncInline,close,reset,refresh,renderInline,focusNote,isOpen:()=>panel.open};
};
