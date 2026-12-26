'use strict';

// A saved search stores its parameters, not mail IDs, cursors or result bodies.
window.createSavedSearches = function (host) {
  const endpoint = '/api/workspace/settings/saved-searches';
  const tree = document.getElementById('savedSearchTree');
  const tools = document.getElementById('savedSearchTools');
  const fields = ['q','scope','filter','source','path','agent_folder_id','collection','conditions'];
  const paramsOf = params => Object.fromEntries(fields.filter(key=>params[key] != null).map(key=>[key,params[key]]));
  let owner, store, current, active, read, write, opening, loadError;
  const items = () => store?.items || [];
  const find = id => items().find(row=>row.id === id);
  const title = () => find(active)?.name;

  function node(tag, label, cls) {
    const el = document.createElement(tag);
    if (label) el.textContent = label;
    if (cls) el.className = cls;
    return el;
  }
  function button(key, label, run, cls='button') {
    const el = node('button',label,cls);
    el.type = 'button';
    el.dataset.savedAction = key;
    if (run) el.addEventListener('click',run);
    return el;
  }
  function describe(params) {
    const {scope, source, path, collection, agent_folder_id:id, q, filter} = params;
    const origin = {folder:source === 'imap' ? 'Сервер (IMAP)' : 'Архив', archive:'Весь архив',
      personal:'Заметки и названия', imap:'Сервер (IMAP)'}[scope];
    const location = (path === 'INBOX' ? 'Входящие' : path) || (id && (host.folderNameById?.(id) || 'Папка по фильтру №' + id)) ||
      {active:'Входящие', archived:'Архив', favorites:'Избранное', important:'Важно'}[collection];
    const mark = {important:'Важно', favorite:'Избранное', unread:'Непрочитанные'}[filter];
    const c=params.conditions;
    return [origin, location, mark, c?.sender && 'От: '+c.sender,
      c?.clip && 'С вложениями', {week:'За неделю',today:'Сегодня'}[c?.period], c?.period && c.timezone,
      q && '«' + q + '»'].filter(Boolean).join(' · ');
  }
  const details = node('details', '', 'server-folders');
  const rows = node('ul','','server-folder-list');
  rows.setAttribute('aria-label','Динамические папки');
  details.open = true;
  details.append(node('summary','Динамические папки'),rows);
  tree.append(details);
  const saveButton = button('save','Сохранить как папку',()=>save());
  const original = button('conditions','Исходные условия',()=>conditions());
  original.hidden = true;
  const manageButton = button('manage','Сохранённые запросы',()=>manage());
  tools.append(saveButton,original,manageButton);
  function paint() {
    tree.hidden = !items().length && !loadError;
    rows.replaceChildren();
    for (const {id,name} of items()) {
      const row = node('li','','server-folder');
      const link = button('open','',()=>open(id),'folder');
      link.title = name;
      link.dataset.savedId = id;
      link.innerHTML = host.icon('folder');
      link.append(node('bdi',name));
      const more = button('menu','',event=>{
        event.stopPropagation();
        menu(id);
      },'tree-more');
      more.innerHTML = host.icon('more');
      more.title = 'Условия и управление · ' + name;
      more.setAttribute('aria-label',more.title);
      more.setAttribute('aria-haspopup','dialog');
      row.append(link,more);
      rows.append(row);
    }
    if (loadError) {
      const retry = node('li','','catalog-note');
      retry.append('Не удалось обновить запросы. ',button('retry','Повторить',()=>load(),'tab'));
      rows.append(retry);
    }
    if (!find(active)) active = undefined;
    update(true);
    host.refreshTitle();
  }
  let highlighted;
  function update(rebuilt = false) {
    tools.hidden = !current || !owner;
    if (!rebuilt && highlighted === active) return;
    highlighted = active;
    original.hidden = !active;
    saveButton.textContent = active ? 'Сохранить условия' : 'Сохранить как папку';
    tools.toggleAttribute('data-active',Boolean(active));
    for (const link of rows.querySelectorAll('[data-saved-id]')) {
      link.setAttribute('aria-pressed',String(link.dataset.savedId === active));
    }
  }
  function sync(params) {
    current = params?.q || params?.conditions ? paramsOf(params) : undefined;
    if (!current) active = undefined;
    update();
  }

  const dialog = node('dialog');
  dialog.id = 'savedSearchDialog';
  dialog.setAttribute('aria-labelledby','savedSearchTitle');
  dialog.addEventListener('cancel',event=>{ if (write) event.preventDefault(); });
  dialog.addEventListener('close',()=>{ if (!dialog.open) dialog.replaceChildren(); });
  document.body.append(dialog);
  function close() { dialog.close(); }
  function panel(name) {
    const form = node('form','','form');
    const header = node('header','','dialog-heading');
    const heading = node('h2',name);
    heading.id = 'savedSearchTitle';
    const dismiss = button('close','',close,'dialog-close');
    dismiss.setAttribute('aria-label','Закрыть');
    dismiss.title = 'Закрыть';
    header.append(heading,dismiss);
    const status = node('small');
    status.setAttribute('role','status');
    const content = node('div','','saved-content');
    const footer = node('footer');
    form.append(header,content,status,footer);
    return {content,footer,status,form,show(focus) {
      dialog.replaceChildren(form);
      if (!dialog.open) dialog.showModal();
      dialog.scrollTop = 0;
      (focus || dismiss).focus({preventScroll:true});
    }};
  }
  function reset() {
    read?.abort();
    write?.abort();
    owner = store = current = active = highlighted = read = write = opening = loadError = undefined;
    close();
    dialog.replaceChildren();
    rows.replaceChildren();
    tree.hidden = tools.hidden = true;
    update(true);
  }
  function unauthorized(error) {
    if (![401,403].includes(error.status)) return false;
    reset();
    host.refreshTitle();
    host.notify('Доступ к сохранённым запросам закрыт. Войдите в панель заново.','warning');
    return true;
  }
  async function load() {
    if (!owner || write) return;
    read?.abort();
    const request = read = new AbortController();
    try {
      const data = await host.loadJSON(endpoint,{cache:'no-store',signal:request.signal});
      if (request !== read) return;
      loadError = false;
      if (data.revision !== store?.revision) store = data;
    } catch (error) {
      if (request !== read || unauthorized(error)) return;
      loadError = true;
    } finally {
      if (request === read) {
        read = undefined;
        paint();
      }
    }
  }
  function account(context) {
    if (owner === context) return;
    reset();
    owner = context;
    if (owner) void load();
  }
  async function ready() {
    const account = owner;
    if (!account || write) return false;
    if (!store || loadError) await load();
    if (account !== owner || write) return false;
    if (store && !loadError) return true;
    host.notify('Не удалось получить сохранённые запросы. Повторите попытку.','warning');
    return false;
  }
  async function put(page,next,selectedId,message) {
    if (!owner || !store || write || !page.form.isConnected) return;
    read?.abort();
    read = undefined;
    const request = write = new AbortController();
    const lock = disabled=>{
      for (const el of page.form.elements) el.disabled = disabled;
    };
    lock(true);
    page.status.textContent = 'Сохраняем…';
    try {
      const result = await host.loadJSON(endpoint,{method:'PUT',signal:request.signal,
        headers:{'Content-Type':'application/json'},body:JSON.stringify({revision:store.revision,items:next})});
      if (write !== request) return;
      store = result;
      active = current ? selectedId : undefined;
      close();
      paint();
      host.notify(message,'success');
    } catch (error) {
      if (write !== request || unauthorized(error)) return;
      if (error.status === 409) {
        close();
        write = undefined;
        await load();
        if (owner && !request.signal.aborted) host.notify('Запросы изменились в другой вкладке. Проверьте список и повторите действие.','warning');
        return;
      }
      lock(false);
      page.status.textContent = error.status === 422 ? 'Проверьте название и условия поиска.' :
        'Не удалось сохранить изменения. Повторите попытку.';
    } finally {
      if (write === request) write = undefined;
    }
  }
  async function open(id,edit=false) {
    const row = find(id);
    if (!row || write) return;
    close();
    const token = opening = {};
    try {
      const result = await host.open({...row.params},edit);
      if (opening !== token) return;
      if (result === false) {
        host.notify('Исходные условия поиска сейчас недоступны.','warning');
        return;
      }
      if (current && find(id)) {
        active = id;
        update();
        host.refreshTitle();
      }
    } catch {
      if (opening === token) host.notify('Не удалось открыть запрос. Проверьте исходную папку.','warning');
    }
  }
  function conditions() {
    if (active) return open(active,true);
    if (current) host.notify(describe(current),'info');
  }
  async function save(id=active,rename=false) {
    if (!await ready()) return;
    const row = find(id);
    const params = rename ? row?.params : current;
    if (!params || (id && !row)) {
      host.notify('Сначала выполните поиск писем.','info');
      return;
    }
    const p = panel(rename ? 'Переименовать папку' : row ? 'Сохранить условия' : 'Сохранить как динамическую папку');
    const label = node('label','Название папки');
    const input = node('input');
    input.type = 'text';
    input.autocomplete = 'off';
    input.maxLength = 100;
    input.required = true;
    input.value = row?.name ?? (params.q || describe(params)).slice(0,100);
    input.addEventListener('input',()=>{ p.status.textContent = ''; });
    label.append(input);
    p.content.append(node('p',describe(params)),label);
    const submit = button('submit','Сохранить',null,'button primary');
    submit.type = 'submit';
    p.footer.append(button('cancel','Отмена',close),submit);
    p.form.addEventListener('submit',event=>{
      event.preventDefault();
      const name = input.value.trim();
      if (!name || items().some(item=>item.id !== id && item.name.toLocaleLowerCase('ru') === name.toLocaleLowerCase('ru'))) {
        p.status.textContent = name ? 'Папка с таким названием уже есть.' : 'Укажите название папки.';
        input.focus();
        return;
      }
      const updated = {id:id ?? crypto.randomUUID(),name,params};
      const next = row ? items().map(item=>item.id === id ? updated : item) : [...items(),updated];
      void put(p,next,rename ? active : updated.id, rename ? 'Папка переименована' : 'Динамическая папка сохранена');
    });
    p.show(input);
    input.select();
  }
  function remove(row) {
    const p = panel('Удалить сохранённый запрос?');
    p.content.append(node('p','«' + row.name + '». Письма останутся в своих папках.'));
    const cancel = button('cancel','Отмена',close);
    p.footer.append(cancel,button('confirm-delete','Удалить запрос',()=>
      put(p,items().filter(item=>item.id !== row.id),active,'Сохранённый запрос удалён'),'button saved-danger'));
    p.show(cancel);
  }
  function menu(id) {
    const row = find(id);
    if (!row) return;
    const p = panel(row.name);
    const actions = node('div','','saved-options');
    actions.append(button('conditions','Открыть исходные условия',()=>open(id,true)),
      button('rename','Переименовать',()=>save(id,true)),
      button('delete','Удалить сохранённый запрос',()=>remove(row),'button saved-danger'));
    p.content.append(node('p',describe(row.params)),actions);
    p.footer.append(button('manage','Все запросы',()=>manage()));
    p.show();
  }
  async function manage() {
    if (!await ready()) return;
    const p = panel('Сохранённые запросы');
    if (!items().length) p.content.append(node('p','Выполните поиск и выберите «Сохранить как папку».'));
    for (const row of items()) {
      const entry = node('section');
      entry.append(node('h3',row.name),node('p',describe(row.params)),button('open','Открыть',()=>open(row.id)),
        button('menu','Управление',()=>menu(row.id)));
      p.content.append(entry);
    }
    p.footer.append(button('close','Закрыть',close));
    p.show();
  }
  return {account,reset,sync,title,manage,save,conditions,open,items:()=>items().map(({id,name})=>({id,name}))};
};
