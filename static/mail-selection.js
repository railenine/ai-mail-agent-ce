// Folder selection uses the identities in the original click, never a row index,
// thread title or the current membership of a previously selected conversation.
window.setupMailSelection = function setupMailSelection(host) {
  const rows = document.getElementById('rows');
  const bar = document.createElement('div'), status = document.createElement('div');
  bar.className = 'bulk-bar';
  bar.setAttribute('role','group');
  bar.setAttribute('aria-label','Действия с выбранными письмами');
  status.className = 'bulk-result';
  status.setAttribute('role','status');
  bar.hidden = status.hidden = true;
  rows.before(bar,status);
  const dialog = document.createElement('dialog');
  dialog.className = 'bulk-dialog';
  dialog.setAttribute('aria-labelledby','bulk-title');
  document.body.append(dialog);

  const paths = {
    exit:'M19 12H5m7-7-7 7 7 7', close:'M6 6l12 12m0-12L6 18', expand:'M6 9l6 6 6-6',
    menu:'M12 5h.01M12 12h.01M12 19h.01',
    read:'M4 13l5 5L20 6', important:'M4 5h11l5 7-5 7H4l4-7z',
    star:'M12 3l2.9 5.9 6.5 1-4.7 4.5 1.1 6.5-5.8-3.1-5.8 3.1 1.1-6.5L2.6 10l6.5-1z',
    flag:'M5 21V4m0 1q4-3 8 0t7 0v9q-3 3-7 0t-8 0',
    move:'M3 19V5h6l2 3h10v11H3zm5-5h8m-3-3 3 3-3 3',
    delete:'M4 6h16M9 6V3h6v3m-9 0 1 15h10l1-15m-8 4v7m4-7v7'
  };
  const labels = {read:'Отметить прочитанными', important:'Отметить как важные',
    star:'Добавить в избранное', flag:'Флаг задачи', move:'Переместить', delete:'Удалить'};
  const icon = action => '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="'+paths[action]+'"/></svg>';
  const escape = value => String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const button = (action,title) => '<button type="button" class="bulk-button" data-bulk="'+action+
    '" title="'+title+'" aria-label="'+title+'">'+icon(action)+'</button>';
  const rules = new Intl.PluralRules('ru');
  const plural = (n,one,few,many) => n+' '+({one,few}[rules.select(n)] || many);
  const letters = n => plural(n,'письмо','письма','писем');
  const summary = m => '<span><bdi>'+escape(m.sender || 'Без отправителя')+'</bdi> · '+escape(m.date)+
    '<small>'+escape(m.preview || m.subject)+'</small></span>';

  let context, epoch = 0, pending = 0, busy = false, anchor, retry, returnFocus;
  let order = [], groups = new Map(), queue = Promise.resolve();
  const marked = new Map();
  const open = new Set();
  const keyOf = row => JSON.stringify(row.memberKeys);
  const valid = () => context != null && context === host.context();
  const locked = () => busy || pending > 0;
  const active = () => marked.size > 0 || locked();
  const unchanged = stamp => stamp === epoch && valid();

  function reset() {
    epoch++;
    queue = Promise.resolve();
    pending = 0;
    marked.clear();
    open.clear();
    anchor = retry = null;
    status.hidden = true;
    if (dialog.open) dialog.close();
  }
  function notify(message, again = null) {
    retry = again;
    status.hidden = false;
    status.innerHTML = '<span>'+escape(message)+'</span>'+(again?
      '<button class="tab" data-bulk="retry">Повторить для ошибок</button>':'')+button('close','Закрыть уведомление');
  }
  bar.innerHTML = button('exit','Выйти из выбора')+'<strong aria-live="polite"></strong><div>'+
    Object.entries(labels).map(([name,label])=>button(name,label)).join('')+'</div>';
  function paintBar() {
    bar.hidden = !context || !active();
    if (bar.hidden) return;
    bar.querySelector('strong').textContent = busy ? 'Применяем…' : pending ? 'Загрузка…' : 'Выбрано '+letters(marked.size);
    for (const b of bar.querySelectorAll('button')) {
      const action = b.dataset.bulk;
      b.disabled = action === 'exit' ? busy : locked() || !marked.size;
      if (action === 'important' || action === 'star') {
        const remove = action === 'star' ? 'Убрать из избранного' : 'Снять отметку «Важно»';
        b.title = allMarked([...marked.values()],action) ? remove : labels[action];
        b.setAttribute('aria-label',b.title);
      }
    }
  }
  function install(node) {
    const target = node.closest('.clip-group') || node;
    if (target.parentElement.classList.contains('bulk-entry')) return target.parentElement;
    const entry = document.createElement('div');
    entry.className = 'bulk-entry';
    entry.innerHTML = '<div class="bulk-pick"><label title="Выбрать письма этой папки"><input type="checkbox" data-bulk-group aria-label="Выбрать письма этой папки"></label>'+
      button('expand','Письма этой папки')+'</div>'+button('menu','Действия с веткой');
    target.before(entry);
    entry.append(target);
    const marks = [...node.querySelectorAll('.mark-set .mail-mark:not([data-mark=important])')];
    if (marks.length > 2) {
      const title = marks.slice(2).map(m=>m.title).join(', ');
      marks.at(-1).insertAdjacentHTML('afterend','<span class="bulk-more" title="'+escape(title)+'" aria-label="'+escape(title)+'">+'+(marks.length-2)+'</span>');
    }
    return entry;
  }
  function paintGroup(g) {
    const {entry,keys,items} = g;
    const checkbox = entry.querySelector('[data-bulk-group]');
    const count = keys.reduce((n,k)=>n+Number(marked.has(k)),0);
    checkbox.checked = count === keys.length;
    checkbox.indeterminate = count > 0 && count < keys.length;
    entry.classList.toggle('bulk-picked',count > 0);
    const expand = entry.querySelector('[data-bulk=expand]');
    expand.setAttribute('aria-expanded',String(g.expanded));
    let children = entry.querySelector('.bulk-children');
    if (!g.expanded) { children?.remove(); return; }
    if (!children) {
      children = document.createElement('div');
      children.className = 'bulk-children';
      entry.append(children);
    }
    if (g.error) {
      children.innerHTML = 'Не удалось загрузить письма. <button class="tab" data-bulk="reload">Повторить</button>';
      return;
    }
    if (!items) { children.textContent = 'Загрузка писем…'; return; }
    if (!children.querySelector('input')) {
      children.innerHTML = items.filter(m=>m.here).map(m=>
        '<label><input type="checkbox" data-bulk-key="'+escape(m.key)+'">'+summary(m)+'</label>').join('');
    }
    for (const child of children.querySelectorAll('input')) child.checked = marked.has(child.dataset.bulkKey);
  }
  function paint() {
    paintBar();
    for (const g of order) paintGroup(g);
  }

  // Fetch only on expansion or selection. For a changing IMAP snapshot, refuse
  // a range instead of silently substituting different messages.
  function load(g) {
    if (g.items) return Promise.resolve(g.items);
    if (!g.request) {
      g.error = false;
      g.request = Promise.resolve().then(()=>host.members(g.row)).then(items=>{
        const local = new Set(items.filter(m=>m.here).map(m=>m.key));
        if (local.size !== g.keys.length || g.keys.some(k=>!local.has(k))) throw Error('Membership changed');
        return g.items = items;
      }).catch(e=>{ g.error = true; throw e; }).finally(()=>{
        g.request = null;
        if (g.entry.isConnected) paintGroup(g);
      });
      paintGroup(g);
    }
    return g.request;
  }
  function expand(g,value) {
    g.expanded = value;
    for (const k of g.keys) value ? open.add(k) : open.delete(k);
    paintGroup(g);
    if (value) load(g).catch(()=>{}); // Inline retry button in paintGroup.
  }
  function render(threads) {
    const next = host.context();
    if (next !== context) { reset(); groups.clear(); context = next; }
    paintBar();
    const previous = groups;
    groups = new Map();
    order = [];
    if (!valid()) return;
    const lookup = new Map(threads.map(row=>[String(row.id),row]));
    const retained = new Set();
    let arrival = false;
    for (const node of rows.querySelectorAll('.thread[data-thread]')) {
      const row = lookup.get(node.dataset.thread);
      if (!row?.memberKeys?.length) continue;
      const keys = row.memberKeys;
      const existing = previous.get(keyOf(row));
      const entry = install(node);
      const g = existing || {keys};
      if (!existing && keys.some(k=>marked.has(k)) && keys.some(k=>!open.has(k))) arrival = true;
      g.entry = entry;
      g.row = row;
      g.expanded = keys.some(k=>open.has(k));
      for (const k of keys) retained.add(k);
      order.push(g);
      groups.set(keyOf(row),g);
      paintGroup(g);
      if (g.expanded && !existing) expand(g,true);
    }
    if (arrival && !locked() && !retry) notify('Состав ветки обновился. По-прежнему выбрано '+letters(marked.size));
    if ((order.length || rows.querySelector(':scope > .empty')) && !locked() && !retry) {
      for (const k of marked.keys()) if (!retained.has(k)) marked.delete(k);
      paintBar();
    }
  }

  function select(g,key,shift,group = false) {
    if (!valid() || busy) return;
    const stamp = epoch;
    const sequence = order;
    // Capture the displayed message now. A newer reply may have a later
    // timestamp than the unread message represented by this row.
    const target = key || g.row.primaryKey;
    pending++;
    expand(g,true);
    paintBar();
    queue = queue.then(async()=>{
      if (!unchanged(stamp)) return;
      await load(g);
      if (!group && !g.keys.includes(target)) throw Error('Representative changed');
      let keys = group ? g.keys : [target];
      let range = [g];
      if (shift && anchor && target) {
        const a = sequence.findIndex(item=>item.keys.includes(anchor));
        const b = sequence.indexOf(g);
        if (a >= 0 && b >= 0) {
          range = sequence.slice(Math.min(a,b),Math.max(a,b)+1);
          const ordered = [];
          for (const part of range) {
            if (!unchanged(stamp)) return;
            for (const item of await load(part)) if (item.here) ordered.push(item.key);
          }
          const i = ordered.indexOf(anchor), j = ordered.indexOf(target);
          keys = ordered.slice(Math.min(i,j),Math.max(i,j)+1);
        }
      }
      if (!unchanged(stamp)) return;
      const selected = shift || !keys.every(k=>marked.has(k));
      const chosen = new Set(keys);
      for (const part of range) {
        if (!groups.has(keyOf(part.row))) throw Error('Folder changed');
      }
      status.hidden = true;
      retry = null;
      for (const part of range) for (const m of part.items) {
        if (!m.here || !chosen.has(m.key)) continue;
        if (selected) marked.set(m.key,m);
        else marked.delete(m.key);
      }
      anchor = target || null;
    }).catch(()=>{
      if (unchanged(stamp)) notify('Не удалось выбрать письма. Обновите список и повторите выбор.');
    }).finally(()=>{
      if (unchanged(stamp)) { pending--; paint(); }
    });
  }

  function modal(title,body,label,commit) {
    if (!dialog.open) returnFocus = document.activeElement;
    dialog.innerHTML = '<header class="dialog-heading"><h2 id="bulk-title">'+escape(title)+
      '</h2><button class="dialog-close" type="button" aria-label="Закрыть" data-bulk="cancel"></button></header>'+
      '<section>'+body+'</section><footer><button type="button" class="button" data-bulk="cancel">Отмена</button>'+
      '<button type="button" id="bulk-commit" class="button '+(label==='В корзину'?'bulk-danger':'primary')+'">'+label+'</button></footer>';
    const go = dialog.querySelector('#bulk-commit');
    go.addEventListener('click',commit);
    if (!dialog.open) dialog.showModal();
    dialog.querySelector('[data-bulk=cancel]').focus();
    return go;
  }
  dialog.addEventListener('click',e=>{
    if (e.target.closest('[data-bulk=cancel]')) dialog.close();
  });
  dialog.addEventListener('close',()=>{
    if (returnFocus?.isConnected && !bar.hidden) returnFocus.focus({preventScroll:true});
  });
  const allMarked = (items,action) => items.every(m=>action==='star'?m.favorite:m.important);
  async function apply(items,action,value,options) {
    if (!valid() || locked() || !items.length) return;
    if (dialog.open) dialog.close();
    if (action === 'delete') {
      if (host.deleteMessages(items, value)) {
        marked.clear();
        anchor = retry = null;
        status.hidden = true;
        paint();
      }
      return;
    }
    const stamp = epoch;
    busy = true;
    retry = null;
    status.hidden = true;
    paintBar();
    const failed = [];
    let unknown = 0, success = 0, warning = '';
    // A user can navigate mid-request. A new folder has different permissions
    // and locations, so never start another write after the context changes.
    try {
      for (const item of items) {
        if (!unchanged(stamp)) break;
        try {
          await host.apply(item,action,value,options);
          success++;
        } catch (e) {
          if (e?.retryable === false) unknown++;
          else failed.push(item);
        }
      }
      if (unchanged(stamp)) {
        // A refresh may reuse row identities even though a flag just changed.
        open.clear();
        for (const g of order) {
          g.expanded = false;
          g.items = null;
        }
      }
      try { await host.refresh(); }
      catch { warning = ' Обновите список для сверки.'; }
    } finally { busy = false; paintBar(); }
    const done = {read:'Отмечено прочитанными',important:'Отметка «Важно» обновлена',star:'Избранное обновлено',
      flag:'Флаг обновлён',move:'Перемещено'};
    const message = (success === items.length ? done[action]+' · '+success :
      done[action]+' · '+success+' из '+items.length) +
      (unknown ? ' Проверьте результат вручную · '+unknown : '') + warning;
    if (!unchanged(stamp)) { host.toast(message); return; }
    marked.clear();
    anchor = null;
    notify(message,failed.length ? ()=>apply(failed,action,value,options) : null);
    paint();
  }

  function configure(action,items,destination) {
    if (!['flag','move','delete'].includes(action)) {
      apply(items,action,action==='read' || !allMarked(items,action));
      return;
    }
    const options = action==='move' ? host.destinations().map(d=>[d.path,d.label]) :
      action==='flag' ? [['todo','К исполнению'],['in_progress','В процессе'],['done','Завершено'],['','Снять флаг']] :
      [['archive','Только архив'],['imap','Только сервер (IMAP)'],['both','Архив и сервер (IMAP)']];
    const field = {move:'Папка назначения',flag:'Статус задачи',delete:'Источник удаления'}[action];
    const includeSent = action==='move' && items.some(m=>m.sent);
    const warning = action==='move' ?
      '<p>При переносе в папку IMAP привязанные серверные копии также переместятся.</p>' :
      action==='delete' ? '<p>Для обоих источников нужны две подтверждённые копии.</p>' : '';
    const confirm = includeSent ? '<label><input id="bulk-sent" type="checkbox">Переместить также письма из «Отправленных»</label>' : '';
    const go = modal(labels[action],'<p>'+letters(items.length)+'</p><label>'+field+
      '<select id="bulk-value"><option disabled selected>'+(options.length ? 'Выберите вариант' : 'Нет доступных папок')+'</option>'+
      options.map(([key,label])=>'<option value="'+escape(key)+'">'+escape(label)+'</option>').join('')+
      '</select></label>'+warning+confirm,action==='delete'?'В корзину':'Применить',()=>{
        if (select.selectedIndex > 0) apply(items,action,select.value || null,{includeSent});
      });
    const select = dialog.querySelector('select');
    if (destination) select.value = destination;
    const sent = dialog.querySelector('#bulk-sent');
    const update = ()=>go.disabled = select.selectedIndex < 1 || (includeSent && !sent.checked);
    select.addEventListener('change',update);
    sent?.addEventListener('change',update);
    update();
  }
  function start(action,destination) {
    if (!valid() || locked() || !marked.size) return;
    const items = [...marked.values()];
    const visible = new Set(order.flatMap(g=>g.keys));
    if (items.some(m=>!visible.has(m.key))) {
      notify('Список обновился. Проверьте выбор и повторите действие.');
      return;
    }
    if (!host.askScope()) return configure(action,items,destination);
    const extras = new Map();
    const selected = order.filter(g=>g.keys.some(k=>marked.has(k)));
    if (!selected.length || selected.some(g=>!g.items)) {
      notify('Состав ветки обновился. Проверьте выбор и повторите действие.');
      return;
    }
    for (const g of selected) for (const m of g.items) if (!marked.has(m.key)) extras.set(m.key,m);
    const partial = selected.some(g=>g.items.partial);
    if (!extras.size && !partial) return configure(action,items,destination);
    const all = [...items,...extras.values()];
    modal('К каким письмам применить действие?',
      (partial ? '<p>История неполная. Для расширенного выбора доступны только известные письма.</p>' : '')+
      '<label><input type="radio" name="bulk-scope" checked>Только выбранные · '+letters(items.length)+'</label>'+
      '<label><input type="radio" name="bulk-scope" id="bulk-all">'+plural(selected.length,'ветка','ветки','веток')+
      ', '+letters(all.length)+'</label><details><summary>Дополнительные письма · '+extras.size+'</summary>'+
      [...extras.values()].map(m=>'<div class="bulk-detail">'+summary(m)+'<small>'+escape(m.folder)+'</small></div>').join('')+
      '</details>','Продолжить',()=>configure(action,dialog.querySelector('#bulk-all').checked ? all : items,destination));
  }
  function exit() {
    if (busy) return;
    reset();
    for (const g of order) g.expanded = false;
    paint();
    rows.querySelector('[data-bulk-group]')?.focus({preventScroll:true});
  }
  bar.addEventListener('click',e=>{
    const action = e.target.closest('[data-bulk]')?.dataset.bulk;
    if (action === 'exit') exit();
    else if (Object.hasOwn(labels,action)) start(action);
  });
  status.addEventListener('click',e=>{
    const action = e.target.closest('[data-bulk]')?.dataset.bulk;
    if (action === 'close') { retry = null; status.hidden = true; }
    if (action === 'retry') retry?.();
  });
  function target(e) {
    const entry = e.target.closest('.bulk-entry');
    return entry && order.find(g=>g.entry===entry);
  }
  rows.addEventListener('click',e=>{
    if (!valid()) return;
    const g = target(e);
    if (!g) return;
    const b = e.target.closest('[data-bulk]');
    if (b) {
      if (b.dataset.bulk === 'menu') {
        const rect = b.getBoundingClientRect();
        host.menu(g.row,rect.left,rect.bottom);
      } else if (b.dataset.bulk === 'reload') expand(g,true);
      else if (b.dataset.bulk === 'expand') expand(g,!g.expanded);
      return;
    }
    if (e.target.matches('[data-bulk-group],[data-bulk-key]')) {
      if (busy) paintGroup(g);
      else select(g,e.target.dataset.bulkKey,e.shiftKey,e.target.hasAttribute('data-bulk-group'));
      return;
    }
    if (e.target.closest('.bulk-more')) {
      e.stopImmediatePropagation();
      host.toast(e.target.closest('.bulk-more').title);
      return;
    }
    if (!e.target.closest('[data-thread]') || !(active() || e.ctrlKey || e.metaKey || e.shiftKey)) return;
    e.stopImmediatePropagation();
    e.preventDefault();
    select(g,null,e.shiftKey);
  },true);
  rows.addEventListener('keydown',e=>{
    if (!valid() || !target(e)) return;
    if (e.shiftKey && (e.key===' ' || e.key==='Enter')) {
      e.preventDefault();
      select(target(e),e.target.dataset.bulkKey,true);
    }
  },true);
  document.addEventListener('keydown',e=>{
    if (!valid() || !active() || e.defaultPrevented || e.repeat || e.isComposing ||
        document.querySelector('dialog[open],:popover-open,details.panel-menu[open]') ||
        e.target.closest('textarea,[contenteditable=true],input:not([type=checkbox])')) return;
    if (e.key==='Escape') exit();
    else if (e.target.closest('.list') && (e.key==='Delete' || (e.shiftKey && e.code==='KeyM'))) {
      e.preventDefault();
      e.stopImmediatePropagation();
      start(e.key==='Delete'?'delete':'move');
    }
  },true);

  let dragging = false, highlight;
  function clearDrag() {
    dragging = false;
    highlight?.classList.remove('mail-drop-target');
    highlight = null;
  }
  rows.addEventListener('dragstart',e=>{
    if (!valid() || !active()) return;
    e.stopImmediatePropagation();
    const g = target(e);
    if (!g || locked() || !g.keys.some(k=>marked.has(k)) || !e.dataTransfer) return e.preventDefault();
    dragging = true;
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('application/x-mail-selection','move');
  },true);
  document.addEventListener('dragend',clearDrag,true);
  function dragTarget(e) {
    const folder = e.target.closest('[data-server-folder]');
    const path = folder && host.dropPath(folder.dataset.serverFolder);
    return path && host.destinations().some(d=>d.path===path) && {path,folder};
  }
  document.addEventListener('dragover',e=>{
    if (!dragging) return;
    const dest = dragTarget(e);
    highlight?.classList.remove('mail-drop-target');
    if (!dest) return;
    e.stopImmediatePropagation();
    e.preventDefault();
    highlight = dest.folder;
    highlight.classList.add('mail-drop-target');
    e.dataTransfer.dropEffect = 'move';
  },true);
  document.addEventListener('drop',e=>{
    if (!dragging) return;
    clearDrag();
    e.preventDefault();
    e.stopImmediatePropagation();
    const dest = dragTarget(e);
    if (dest && e.dataTransfer.getData('application/x-mail-selection')==='move') start('move',dest.path);
  },true);

  return {render,held(row) {
    if (!valid()) return false;
    const g = order.find(g=>g.row.id===row.id);
    if (!g) return false;
    select(g,null,false);
    return true;
  }};
};
