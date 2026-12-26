'use strict';

// The flags on individual originals are the source of truth. Grouping and
// switching layouts never create a second task or change the mail selection.
window.createFlagTasks = function createFlagTasks(host) {
  const labels = {todo:'К исполнению', in_progress:'В процессе', done:'Завершено'};
  const states = Object.keys(labels);
  const sorts = {new:'Сначала новые', old:'Сначала старые', sender:'По отправителю', activity:'По активности переписки'};
  const paths = {
    bell:'M4 17c2-2 2-4 2-7a6 6 0 0 1 12 0c0 3 0 5 2 7H4z M10 20a2 2 0 0 0 4 0',
    calendar:'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2M7 3v4M17 3v4M3 10h18M8 15h3',
    back:'M10 5 3 12l7 7M3 12h18',
    list:'M3 5l2 2 3-4 M11 5h10 M3 12l2 2 3-4 M11 12h10 M4 19h3 M11 19h10',
    board:'M3 4h18v16H3z M9 4v16 M15 4v16',
    search:'M17 17l5 5M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0',
    filters:'M3 5h18M6 12h12M9 19h6',
    order:'M4 5h16M4 11h10M4 17h5M19 11v9l-3-3m3 3 3-3',
    group:'M3 5h18v12H3z M3 5l9 7 9-7 M6 20h12',
    todo:'M5 22V3h8l1 3h7v10h-8l-1-3H5',
    done:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6',
    in_progress:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2',
    notes:'M5 3h14a2 2 0 0 1 2 2v10l-6 6H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Zm10 18v-6h6M7 8h10M7 12h6',
    clip:'M20 11 11 20a6 6 0 0 1-8-9l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l8-8',
    star:'m12 2 3 7 7 1-5 5 1 7-6-4-6 4 1-7-5-5 7-1z',
    thread:'M6 18 18 6M7 6h11v11',
    close:'M5 5l14 14M19 5 5 19',
    refresh:'M20 4v6h-6M4 20v-6h6M20 10a8 8 0 0 0-15-2M4 14a8 8 0 0 0 15 2',
  };
  const make = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    const path = document.createElementNS(svg.namespaceURI,'path');
    path.setAttribute('d',paths[name]);
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('aria-hidden','true');
    svg.append(path);
    return svg;
  }
  function button(action,label,glyph,hide=false) {
    const b = make('button');
    b.type = 'button';
    b.dataset.td = action;
    b.title = label;
    b.setAttribute('aria-label',label);
    if (glyph) b.append(icon(glyph));
    if (!hide) b.append(make('span','td-caption',label));
    return b;
  }
  function select(label,entries,value) {
    const el = make('select');
    el.setAttribute('aria-label',label);
    for (const [k,v] of entries) el.add(new Option(v,k));
    el.value = value;
    return el;
  }
  const prefsKey = 'mail.flagTasks.v1';
  let prefs;
  try { prefs = JSON.parse(localStorage.getItem(prefsKey)); } catch {}
  let mode = prefs?.mode==='board' ? 'board' : 'list';
  let sort = Object.hasOwn(sorts,prefs?.sort) ? prefs.sort : 'new';
  let group = prefs?.group===true;
  let preview = prefs?.preview!==false;
  function persist() {
    const detail={mode,sort,group,preview};
    try { localStorage.setItem(prefsKey,JSON.stringify(detail)); } catch {}
    window.dispatchEvent(new CustomEvent('flag-task-preferences',{detail}));
  }

  const section = make('dialog','td-section');
  section.id = 'flagTasks';
  section.setAttribute('aria-labelledby','tdHeading');
  const header = make('header','td-head');
  const heading = make('h2','','Задачи');
  heading.id = 'tdHeading';
  const count = make('small','td-count');
  const reload = button('refresh','Обновить','refresh',true);
  header.append(button('back','К почте','back'),heading,count,reload);
  const tools = make('div','td-tools');
  const modes = make('div','td-switch');
  const listButton = button('list','Список','list');
  const boardButton = button('board','Доска','board');
  modes.append(listButton,boardButton);
  const query = make('input');
  query.type = 'search';
  query.autocomplete = 'off';
  query.placeholder = 'Поиск по задачам';
  query.setAttribute('aria-label',query.placeholder);
  const search = make('label','td-search');
  search.append(icon('search'),query);
  const filters = button('filters','Фильтры','filters');
  const sortBy = select('Сортировка задач',Object.entries(sorts),sort);
  sortBy.dataset.sort = '';
  const sortPicker=make('label','td-sort');
  sortPicker.append(icon('order'),sortBy);
  const grouping = button('group','Группировать по перепискам','group');
  tools.append(modes,search,filters,sortPicker,grouping);
  const pills = make('div','td-pills');
  const results = make('div','td-results');
  const announcement = make('div','td-message');
  announcement.setAttribute('role','status');
  const popup = make('div','td-filters');
  popup.id = 'flagTaskFilters';
  popup.setAttribute('popover','auto');
  filters.popoverTargetElement=popup;
  filters.setAttribute('aria-controls',popup.id);
  filters.setAttribute('aria-expanded','false');
  section.append(header,tools,pills,announcement,results,popup);
  document.body.append(section);

  let rows = [], loaded=false, loading=false, loadError=false, openError=false;
  let previous, activeKey, criteria={}, status='', column='todo', drag, queued=false;
  let sequence=0, owner=0, version=0;
  const scrolls = new Map(), folded = new Set(), pending = new Map(), errors = new Map();
  const stamp = new Intl.DateTimeFormat('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  const dates = new Intl.DateTimeFormat('sv-SE',{year:'numeric',month:'2-digit',day:'2-digit'});
  const compare = new Intl.Collator('ru',{sensitivity:'base',numeric:true});
  const folderLabel = name => /^inbox$/i.test(name) ? 'Входящие' : name;
  const folders = r => r.folders?.length ? r.folders : r.folder ? [r.folder] : [];
  const notes = r => r.noteTexts || [];
  const subject = r => r.title || r.subject || 'Без темы';
  const canNote = r => r.canNote ?? !!r.archive_id;
  const hasSource = (r,s) => s==='archive' ? r.archive_id!=null :
    (Array.isArray(r.live_keys) ? r.live_keys.length>0 : r.uid!=null);
  const byKey = key => rows.find(r=>r.key===key);
  const idFor = r => r.thread_key || r.key;
  const activeCount = () => rows.filter(r=>r.follow_up!=='done').length;

  const schedule=window.createTaskDates({make,button,icon,host,save:saveSchedule,remount});

  function filtered() {
    const c=criteria, q=query.value.trim().toLocaleLowerCase();
    const matches=rows.filter(r=>{
      if (c.folder && !folders(r).includes(c.folder) || c.source && !hasSource(r,c.source) ||
          c.sender && r.sender!==c.sender || c.fav && !r.is_favorite || c.unread && !r.unread && !(mode==='board' && expanded.has(r.key)) ||
          c.notes && !r.notes || c.clip && !r.has_attachments || !schedule.matches(r,c)) return false;
      if (c.from || c.to) {
        const time=Date.parse(r.received_at);
        if (!Number.isFinite(time)) return false;
        const day=dates.format(time);
        if (c.from && day<c.from || c.to && day>c.to) return false;
      }
      return !q || [r.title,r.subject,r.preview,r.sender,r.wait?.recipient,...notes(r)].some(s=>s?.toLocaleLowerCase().includes(q));
    });
    const date=r=>Date.parse(r.received_at)||0;
    const activity=r=>Date.parse(r.activity_at)||date(r);
    return matches.sort((a,b)=>{
      if (sort==='sender') return compare.compare(a.sender||'',b.sender||'') || date(b)-date(a);
      if (sort==='old') return date(a)-date(b);
      if (sort==='activity') return activity(b)-activity(a) || date(b)-date(a);
      return date(b)-date(a);
    });
  }

  function buildFilters() {
    const head=make('header');
    head.append(make('strong','','Фильтры задач'),button('closeFilters','Закрыть','close',true));
    popup.replaceChildren(head);
    function field(key,label,input) {
      input.dataset.tdFilter=key;
      input.setAttribute('aria-label',label);
      const wrap=make('label','',label);
      wrap.append(input);
      popup.append(wrap);
    }
    function choices(key,values) {
      const unique=new Set(values.filter(Boolean));
      if (criteria[key]) unique.add(criteria[key]);
      return [['','Все'],...[...unique].sort(compare.compare).map(v=>[v,key==='folder' ? folderLabel(v) : v])];
    }
    field('sender','Отправитель',select('Отправитель',choices('sender',rows.map(r=>r.sender)),criteria.sender||''));
    field('folder','Папка',select('Папка',choices('folder',rows.flatMap(folders)),criteria.folder||''));
    field('source','Источник',select('Источник',[['','Все'],['archive','Архив'],['server','IMAP']],criteria.source||''));
    field('due','Срок',select('Срок',[['','Все'],['today','Сегодня'],['late','Просрочено'],['week','На неделю']],criteria.due||''));
    for (const [key,label] of [['from','Получено с'],['to','Получено по']]) {
      const date=make('input');
      date.type='date';
      date.value=criteria[key]||'';
      field(key,label,date);
    }
    for (const [key,label] of [['waiting','Ожидаю ответа'],['clip','С вложениями'],['notes','С заметками'],['fav','Избранные'],['unread','Непрочитанные']]) {
      const check=make('input');
      check.type='checkbox';
      check.checked=!!criteria[key];
      field(key,label,check);
    }
    popup.append(button('reset','Сбросить фильтры'));
  }
  function positionPopup() {
    const box=filters.getBoundingClientRect();
    popup.style.left=Math.max(6,Math.min(box.left,innerWidth-popup.offsetWidth-6))+'px';
    popup.style.top=Math.max(6,Math.min(box.bottom+4,innerHeight-popup.offsetHeight-6))+'px';
  }
  // Native invoker makes the same click dismiss an open popover instead
  // of reopening it after the browser's pointer-based light dismiss.
  popup.addEventListener('beforetoggle',event=>{
    if (event.newState==='open') {
      buildFilters();
      requestAnimationFrame(()=>{ if (popup.matches(':popover-open')) positionPopup(); });
    }
  });
  popup.addEventListener('toggle',()=>{
    const opened=popup.matches(':popover-open');
    filters.setAttribute('aria-expanded',String(opened));
    if (opened) {
      positionPopup();
      popup.querySelector('button').focus({preventScroll:true});
    }
  });
  window.addEventListener('resize',()=>{ if (popup.matches(':popover-open')) positionPopup(); });

  function mark(glyph,label,value='') {
    const badge=make('span','td-mark');
    badge.title=label;
    badge.setAttribute('aria-label',label);
    badge.append(icon(glyph),value);
    return badge;
  }
  // The actual letter is scoped to the task desk. Neither the active mail
  // tab nor the preview text in the task index is the source of its body.
  const expanded=new Map();
  let nextLetter=0;
  function collapseLetter(key) {
    const entry=expanded.get(key);
    if (!entry) return;
    expanded.delete(key);
    entry.observer?.disconnect();
    entry.closePhoto?.();
    entry.controller.abort();
    entry.node.remove();
  }
  function showLetter(item,entry) {
    const title=item.querySelector('.td-title');
    const snippet=item.querySelector(':scope > .td-snippet');
    if (snippet) snippet.hidden=!!entry;
    title.setAttribute('aria-expanded',String(!!entry));
    if (entry) {
      title.setAttribute('aria-controls',entry.node.id);
      // Keep the thread action in reach even for very long messages.
      item.append(entry.node);
    } else title.removeAttribute('aria-controls');
  }
  async function toggleLetter(item,row,retry=false) {
    if (!row) return;
    const key=row.key, wasOpen=expanded.has(key);
    collapseLetter(key);
    if (wasOpen && !retry) {
      showLetter(item,null);
      if (criteria.unread && !row.unread) render();
      return;
    }
    const node=make('div','td-letter','Загружаем письмо…');
    node.id='task-letter-'+(++nextLetter);
    node.setAttribute('aria-busy','true');
    const entry={node,controller:new AbortController()};
    expanded.set(key,entry);
    showLetter(item,entry);
    const valid=()=>expanded.get(key)===entry && section.open && node.isConnected;
    try {
      const letter=await host.loadLetter(row,entry.controller.signal);
      if (!valid()) return;
      entry.closePhoto=letter.closePhoto;
      node.replaceChildren(letter.body);
      // The user may already be viewing another board column or have
      // folded the group. Defer the receipt until the letter is visible.
      const confirmVisible=()=>{
        if (!valid() || document.hidden || !node.getClientRects().length) return false;
        entry.observer?.disconnect();
        entry.observer=null;
        document.removeEventListener('visibilitychange',confirmVisible);
        letter.read();
        return true;
      };
      if (!confirmVisible()) {
        document.addEventListener('visibilitychange',confirmVisible,{signal:entry.controller.signal});
        entry.observer=new ResizeObserver(confirmVisible);
        entry.observer.observe(node);
      }
    } catch {
      if (!valid()) return;
      node.replaceChildren(make('span','','Не удалось открыть письмо.'),button('retryLetter','Повторить'));
    } finally {
      node.removeAttribute('aria-busy');
    }
  }

  function card(row) {
    const state=row.follow_up;
    const item=make('article','td-card');
    item.dataset.key=row.key;
    item.dataset.state=state;
    item.dataset.selected=String(row.key===activeKey);
    item.draggable=mode==='board' && !pending.has(row.key);
    const top=make('div','td-by');
    const badge=make('label','td-picker');
    const label='Статус задачи · '+labels[state];
    const control=select(label,[...Object.entries(labels),['','Снять флаг']],state);
    control.dataset.tdStatus='';
    control.disabled=pending.has(row.key);
    badge.title=control.disabled ? 'Сохраняем флаг…' : label;
    badge.append(icon(state),make('span','',labels[state]),control);
    const sender=make('span','td-sender',row.sender||'Отправитель не указан');
    sender.title=sender.textContent;
    const time=Date.parse(row.received_at);
    top.append(badge,sender,make('time','',Number.isFinite(time) ? stamp.format(time) : ''));
    const title=button('letter',subject(row));
    title.className='td-title';
    if (row.unread) {
      const dot=make('i');
      dot.setAttribute('aria-label','Непрочитанное');
      title.prepend(dot);
      title.setAttribute('aria-label','Непрочитанное · '+subject(row));
    }
    item.append(top,title);
    if (row.title && row.subject && row.title!==row.subject) item.append(make('small','td-original',row.subject));
    if (row.preview) item.append(make('p','td-snippet',row.preview));
    if (preview && notes(row)[0]) {
      const text=notes(row)[0];
      const lines=text.match(/^- \[[ xX]\]/gm)||[];
      const first=text.trim().split('\n')[0].replace(/^[-*] \[[ xX]\] /,'');
      const progress=lines.length ? ' · '+lines.filter(line=>/x/i.test(line)).length+' из '+lines.length : '';
      const preview=button('notes',first+progress,'notes');
      preview.className='td-preview';
      item.append(preview);
    }
    const footer=make('footer');
    const folder=make('small','td-folder',folderLabel(row.folder||folders(row)[0]||'Архив'));
    folder.title=folders(row).map(folderLabel).join(' · ');
    footer.append(folder);
    const total=row.thread_count ?? row.thread_ids?.length;
    if (total>1) footer.append(mark('group','Писем в переписке · '+total,String(total)));
    if (row.has_attachments) footer.append(mark('clip','Есть вложения'));
    if (row.is_favorite) footer.append(mark('star','В избранном'));
    schedule.append(item,footer,row,pending.has(row.key));
    if (canNote(row)) {
      const note=button('notes',row.notes ? 'Открыть заметки' : 'Добавить заметку','notes',true);
      note.append(row.notes ? String(row.notes) : '+');
      footer.append(note);
    }
    if (mode==='board') footer.append(button('thread','Открыть ветку','thread'));
    item.append(footer);
    if (mode==='board') showLetter(item,expanded.get(row.key));
    return item;
  }

  function stack(items,place) {
    const list=make('div','td-stack');
    list.dataset.scroll=place;
    if (!items.length) {
      const hint=rows.length===0 ? 'Поставьте флаг в письме, чтобы добавить задачу.' :
        mode==='list' ? 'Задач по этим условиям нет.' : 'Здесь пока нет задач';
      list.append(make('p','td-empty',hint));
    } else if (!group) {
      for (const item of items) list.append(card(item));
    } else {
      const groups=new Map();
      for (const item of items) {
        const key=idFor(item);
        if (!groups.has(key)) groups.set(key,[]);
        groups.get(key).push(item);
      }
      for (const [id,members] of groups) {
        const fold=make('details');
        fold.dataset.group=id;
        const key=JSON.stringify([place,id]);
        fold.open=!folded.has(key);
        const summary=make('summary','',subject(members[0])+' · '+members.length);
        for (const state of states) {
          const n=members.filter(r=>r.follow_up===state).length;
          if (!n) continue;
          const badge=mark(state,labels[state]+' · '+n,String(n));
          badge.dataset.state=state;
          summary.append(badge);
        }
        fold.append(summary);
        for (const item of members) fold.append(card(item));
        fold.addEventListener('toggle',()=>{
          if (!fold.isConnected) return;
          if (fold.open) folded.delete(key); else folded.add(key);
        });
        list.append(fold);
      }
    }
    return list;
  }
  function remember() {
    for (const list of results.querySelectorAll('[data-scroll]')) scrolls.set(list.dataset.scroll,list.scrollTop);
  }
  function focusCard(key,selector) {
    if (!key || !section.open) return;
    const target=results.querySelector('[data-key="'+CSS.escape(key)+'"] '+selector);
    if (target?.getClientRects().length) target.focus({preventScroll:true});
  }
  function notice() {
    announcement.replaceChildren();
    if (loadError || openError || errors.size) {
      const text=loadError ? 'Не удалось обновить задачи.' : openError ? 'Не удалось открыть письмо.' :
        'Не удалось сохранить флаг. Изменение отменено.';
      announcement.append(make('span','',text),button('retry','Повторить'));
    } else if (loading && !loaded) announcement.textContent='Загружаем задачи…';
  }
  function render(resetScroll=false) {
    if (!section.open) return;
    const focused=document.activeElement;
    const key=focused.closest('[data-key]')?.dataset.key;
    const target=focused.matches('[data-td-status]') ? 'select' :
      focused.dataset.td==='notes' ? '[data-td=notes]' :
      focused.dataset.td==='thread' ? '[data-td=thread]' : '.td-title';
    const oldPill=focused.dataset.status;
    remember();
    if (resetScroll) scrolls.clear();
    const filteredRows=filtered();
    section.dataset.mode=mode;
    count.textContent=loaded ? 'Активно · '+activeCount() : '';
    listButton.setAttribute('aria-pressed',String(mode==='list'));
    boardButton.setAttribute('aria-pressed',String(mode==='board'));
    grouping.setAttribute('aria-pressed',String(group));
    sortBy.value=sort;
    sortPicker.title=sorts[sort];
    const n=Object.values(criteria).filter(Boolean).length;
    filters.querySelector('span').textContent='Фильтры'+(n ? ' · '+n : '');
    filters.dataset.active=String(n>0);
    const buckets=new Map(states.map(state=>[state,filteredRows.filter(r=>r.follow_up===state)]));
    pills.replaceChildren();
    for (const s of mode==='list' ? ['',...states] : states) {
      const name=labels[s]||'Все';
      const total=s ? buckets.get(s).length : filteredRows.length;
      const pill=button('status',name);
      pill.dataset.status=s;
      pill.append(make('b','',total));
      pill.setAttribute('aria-label',name+' · '+total);
      pill.setAttribute('aria-pressed',String(s===(mode==='list'?status:column)));
      pills.append(pill);
      if (s===oldPill) pill.focus({preventScroll:true});
    }
    notice();
    for (const [key,entry] of expanded) {
      if (mode!=='board') collapseLetter(key);
      else entry.closePhoto?.();
    }
    results.replaceChildren();
    if (!loaded) return;
    if (mode==='list') results.append(stack(status ? buckets.get(status) : filteredRows,'list'));
    else for (const [s,items] of buckets) {
      const col=make('section','td-col');
      col.dataset.col=s;
      col.dataset.current=String(s===column);
      const h=make('h3');
      h.append(icon(s),labels[s],make('small','',items.length));
      col.append(h,stack(items,s));
      results.append(col);
    }
    for (const [key,entry] of expanded) {
      if (!entry.node.isConnected) collapseLetter(key);
    }
    for (const list of results.querySelectorAll('[data-scroll]')) list.scrollTop=scrolls.get(list.dataset.scroll)||0;
    focusCard(key,target);
  }

  // A refresh that started before a write must never restore the old flag.
  // Coalesce revision notifications while a write, drag or load is in flight.
  function drain() {
    if (queued && !loading && !pending.size && !drag && section.open) void refresh();
  }
  async function refresh() {
    if (!section.open) return;
    if (loading || pending.size || drag) { queued=true; return; }
    queued=false;
    const token=++sequence, before=version;
    loading=reload.disabled=true;
    notice();
    try {
      const fresh=await host.load();
      if (token!==sequence || before!==version || drag) { queued=true; return; }
      if (!Array.isArray(fresh)) throw Error('Invalid task response');
      // A shared note can be long. Its version, not its body, identifies a change.
      const snapshot=items=>JSON.stringify(items,(key,value)=>key==='noteTexts' ? undefined : value);
      const changed=!loaded || snapshot(rows)!==snapshot(fresh);
      rows=fresh;
      loadError=false;
      loaded=true;
      for (const [key,failure] of errors) {
        if (byKey(key)?.follow_up!==failure.previous) errors.delete(key);
      }
      host.count?.(activeCount());
      if (changed) render();
    } catch {
      if (token===sequence) loadError=true;
    } finally {
      if (token===sequence) {
        loading=reload.disabled=false;
        notice();
        drain();
      }
    }
  }
  async function saveSchedule(row,command,payload) {
    const key=row.key, account=owner;
    if (!section.open || pending.has(key) || !byKey(key)) throw Error('Task unavailable');
    version++;
    if (loading) queued=true;
    pending.set(key,row);
    try {
      const updated=await host[command](row,payload);
      if (account===owner) rows=rows.map(r=>r.key===key ? {...r,...updated} : r);
    } finally {
      if (account===owner) {
        pending.delete(key);
        if (!drag) render(); else queued=true;
        drain();
      }
    }
  }
  async function change(row,next) {
    if (!row || next===row.follow_up || pending.has(row.key) || next!==null && !Object.hasOwn(labels,next)) return;
    const account=owner, previous=row.follow_up, key=row.key, original=rows.indexOf(row);
    version++;
    if (loading) queued=true;
    pending.set(key,row);
    errors.delete(key);
    if (next) rows=rows.map(item=>item===row ? {...row,follow_up:next} : item);
    else rows=rows.filter(item=>item!==row);
    render();
    try {
      await host.change(row,next);
    } catch {
      if (account!==owner) return;
      rows=rows.filter(r=>r.key!==key);
      rows.splice(original,0,row);
      errors.set(key,{previous,next});
    } finally {
      if (account===owner) {
        pending.delete(key);
        host.count?.(activeCount());
        if (!drag) render(); else queued=true;
        drain();
      }
    }
  }
  async function enter(row,action) {
    if (!row) return;
    const account=owner;
    activeKey=row.key;
    previous=action;
    openError=false;
    remember();
    for (const item of results.querySelectorAll('[data-key]')) item.dataset.selected=String(item.dataset.key===activeKey);
    try { await host.openMail(row,action==='notes',action==='thread'); }
    catch {
      if (account!==owner) return;
      if (!section.open) open();
      openError=true;
    }
    notice();
  }
  function retry() {
    if (loadError) return refresh();
    if (openError) {
      openError=false;
      const row=byKey(activeKey);
      if (row) return enter(row,previous);
      return refresh();
    }
    const failure=errors.entries().next().value;
    if (failure) return change(byKey(failure[0]),failure[1].next);
  }

  function switchMode(next) {
    if (mode===next) return;
    if (next==='board' && status) column=status;
    mode=next;
    render();
    persist();
  }
  section.addEventListener('click',event=>{
    const action=event.target.closest('button')?.dataset.td;
    const item=event.target.closest('[data-key]');
    if (item) {
      if (drag || event.target.closest('label,select,a,summary,.mail-photo')) return;
      const row=byKey(item.dataset.key);
      if (action==='deadline' || action==='wait') schedule.edit(row,action);
      else if (mode==='list' || action==='notes' || action==='thread') void enter(row,action);
      else if (action==='retryLetter') void toggleLetter(item,row,true);
      else if (!event.target.closest('.td-letter') || (window.getSelection()?.isCollapsed && !event.target.closest('button,.td-letter details'))) {
        void toggleLetter(item,row);
      }
      return;
    }
    switch (action) {
      case 'back': host.back(); break;
      case 'refresh': void refresh(); break;
      case 'retry': void retry(); break;
      case 'list': case 'board': switchMode(action); break;
      case 'group': group=!group; render(true); persist(); break;
      case 'status': {
        const value=event.target.closest('[data-status]').dataset.status;
        if (mode==='list') status=value; else column=value;
        render(mode==='list');
        break;
      }
      case 'closeFilters': popup.hidePopover(); filters.focus(); break;
      case 'reset': criteria={}; popup.hidePopover(); render(true); filters.focus(); break;
    }
  });
  query.addEventListener('input',()=>render(true));
  sortBy.addEventListener('change',()=>{sort=sortBy.value; render(true); persist();});
  popup.addEventListener('change',event=>{
    const el=event.target;
    if (!el.dataset.tdFilter) return;
    criteria[el.dataset.tdFilter]=el.type==='checkbox' ? el.checked : el.value;
    render(true);
  });
  results.addEventListener('change',event=>{
    const el=event.target.closest('select[data-td-status]');
    if (el) void change(byKey(el.closest('[data-key]').dataset.key),el.value||null);
  });
  section.addEventListener('keydown',event=>{
    event.stopPropagation();
    if (event.key==='Escape' && !event.isComposing) {
      event.preventDefault();
      if (popup.matches(':popover-open')) { popup.hidePopover(); filters.focus(); }
      else if (event.target===query && query.value) { query.value=''; render(true); }
      else host.back();
    }
  });
  section.addEventListener('cancel',e=>{ e.preventDefault(); host.back(); });
  window.addEventListener('flag-task-settings',({detail})=>{
    if (!detail) return;
    if (['board','list'].includes(detail.mode)) mode=detail.mode;
    if (Object.hasOwn(sorts,detail.sort)) sort=detail.sort;
    if (typeof detail.group==='boolean') group=detail.group;
    if (typeof detail.preview==='boolean') preview=detail.preview;
    render(true);
  });

  function clearDrop() {
    results.querySelectorAll('.drop').forEach(el=>el.classList.remove('drop'));
  }
  function release() {
    clearDrop();
    results.querySelector('.dragging')?.classList.remove('dragging');
    drag=null;
    drain();
  }
  results.addEventListener('dragstart',event=>{
    const card=event.target.closest('[data-key]');
    if (!card || !card.draggable || event.target.closest('label,select,.td-letter,[data-td=deadline],[data-td=wait]')) {event.preventDefault(); return;}
    drag=card.dataset.key;
    event.dataTransfer.effectAllowed='move';
    event.dataTransfer.setData('application/x-mail-task','move');
    card.classList.add('dragging');
  });
  results.addEventListener('dragover',event=>{
    if (!drag) return;
    const col=event.target.closest('[data-col]');
    event.preventDefault();
    clearDrop();
    if (col && col.dataset.col!==byKey(drag)?.follow_up) {
      col.classList.add('drop');
      event.dataTransfer.dropEffect='move';
    }
  });
  results.addEventListener('dragleave',event=>{
    if (!results.contains(event.relatedTarget)) clearDrop();
  });
  results.addEventListener('drop',event=>{
    if (!drag) return;
    event.preventDefault();
    const row=byKey(drag);
    const next=event.target.closest('[data-col]')?.dataset.col;
    release();
    if (next) void change(row,next);
  });
  results.addEventListener('dragend',release);

  const desktop=matchMedia('(min-width:1001px)');
  function mount() {
    if (desktop.matches) section.show();
    else section.showModal();
  }
  desktop.addEventListener('change',remount);
  function remount() {
    if (!section.open) return;
    if (schedule.isOpen() || desktop.matches!==section.matches(':modal')) return;
    remember();
    section.close();
    mount();
    render();
  }
  let calendarTimer,calendarDay;
  function refreshCalendar() {
    if (section.open && !document.hidden && !drag && schedule.dayKey()!==calendarDay) {
      calendarDay=schedule.dayKey();
      render();
    }
  }
  document.addEventListener('visibilitychange',refreshCalendar);
  function open() {
    if (!section.open) {
      mount();
      render();
      calendarDay=schedule.dayKey();
      calendarTimer=setInterval(refreshCalendar,30000);
      focusCard(activeKey,'.td-title');
    }
    return refresh();
  }
  function close() {
    if (!section.open) return;
    remember();
    if (popup.matches(':popover-open')) popup.hidePopover();
    clearInterval(calendarTimer);
    schedule.close();
    for (const key of expanded.keys()) collapseLetter(key);
    section.close();
    release();
    sequence++;
    queued=loading=reload.disabled=false;
  }
  function reset() {
    owner++;
    close();
    rows=[];
    loaded=loadError=openError=false;
    errors.clear();
    pending.clear();
    folded.clear();
    scrolls.clear();
    criteria={};
    query.value=status='';
    column='todo';
    activeKey=previous=undefined;
    popup.replaceChildren();
    count.textContent='';
    results.replaceChildren();
    pills.replaceChildren();
    announcement.replaceChildren();
  }
  return {open,close,refresh,reset,isOpen:()=>section.open};
};
