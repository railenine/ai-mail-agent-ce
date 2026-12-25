function createMailRuleCards({cards, add, text, icon, changed, maxRules = Infinity, title = 'Название группы', noun = 'Правило',
                              extra = () => '', readExtra = () => ({}), defaults = () => undefined,
                              isVisible = () => true, search}) {
  const fields = [['subject','Тема'],['sender','Отправитель'],['recipient','Адресат'],['text','Текст письма']];
  const operators = [['contains','содержит'],['equals','равно']];
  const options = (values, active) => values.map(([value, name]) =>
    `<option value="${value}"${value === active ? ' selected' : ''}>${name}</option>`).join('');
  let serial = 0;
  function conditionRow(condition = {}) {
    return `<div class="thread-condition">
      <label>Поле<select data-condition-field aria-label="Поле условия">${options(fields,condition.field)}</select></label>
      <label>Оператор<select data-condition-op aria-label="Оператор">${options(operators,condition.operator)}</select></label>
      <label>Значение<input data-condition-value aria-label="Значение условия" placeholder="Значение" maxlength="200" value="${text(condition.value || '')}"></label>
      <button type="button" class="tab rule-action" data-rule-action="remove-condition" title="Удалить условие" aria-label="Удалить условие">×</button></div>`;
  }
  function ruleCard(rule = {name:'', match:'all', filters:[{}]}) {
    const id = cards.id + '-fields-' + ++serial;
    return `<section class="thread-rule">
      <button type="button" class="rule-summary" data-rule-toggle ${search ? 'data-filing-toggle' : ''} aria-expanded="false" aria-controls="${id}">
        <span class="rule-number"></span>
        <span class="rule-info"><strong></strong><small class="rule-target"></small><small class="rule-brief"></small></span>
        <span class="rule-chevron" aria-hidden="true"></span>
      </button>
      <div class="rule-fields" id="${id}" hidden>
        <label>${title}<input data-rule-name maxlength="80" placeholder="${title}" value="${text(rule.name)}"></label>
        ${extra(rule)}
        <label>Совпадение условий<select data-rule-match>${options([['all','Все условия (И)'],['any','Любое условие (ИЛИ)']],rule.match)}</select></label>
        <div class="rule-conditions">${rule.filters.map(conditionRow).join('')}</div>
        <div class="rule-tools">
          <button type="button" class="button" data-rule-action="add-condition">Добавить условие</button>
          <button type="button" class="button" data-rule-action="up" aria-label="Повысить приоритет" title="Повысить приоритет">↑ Выше</button>
          <button type="button" class="button" data-rule-action="down" aria-label="Понизить приоритет" title="Понизить приоритет">↓ Ниже</button>
          <button type="button" class="button" data-rule-action="remove">${icon('trash')}Удалить ${noun.toLocaleLowerCase()}</button>
        </div>
      </div></section>`;
  }
  const normalized = value => value.trim().toLocaleLowerCase('ru');
  function summarize(card) {
    const name = card.querySelector('[data-rule-name]').value.trim();
    const destination = card.querySelector('[data-filing-destination]');
    const match = card.querySelector('[data-rule-match]').value;
    const brief = [...card.querySelectorAll('.thread-condition')].map(row => {
      const field = row.querySelector('[data-condition-field]').selectedOptions[0].text;
      const op = row.querySelector('[data-condition-op]').selectedOptions[0].text;
      const value = row.querySelector('[data-condition-value]').value.trim();
      return field + ' ' + op + ' «' + (value || '…') + '»';
    }).join(match === 'any' ? ' ИЛИ ' : ' И ');
    card.querySelector('.rule-info strong').textContent = name || (search ? 'Новый фильтр' : 'Новое правило');
    const target = card.querySelector('.rule-target');
    if (destination) {
      const enabled = card.querySelector('[data-filing-enabled]')?.checked;
      const folder = destination.selectedOptions[0]?.text || 'Выберите папку';
      target.textContent = enabled == null ? 'В папку · ' + folder : folder + (enabled ? ' · Включён' : ' · Выключен');
      card.classList.toggle('rule-off', enabled === false);
    } else target.textContent = card.querySelector('[data-whole-thread]')?.textContent || '';
    card.querySelector('.rule-brief').textContent = brief || 'Нет условий';
    card.dataset.match = normalized(name + ' ' + (destination?.value || ''));
    card.querySelector('[data-rule-action=add-condition]').disabled = card.querySelectorAll('.thread-condition').length >= 8;
  }
  function expand(card) {
    const previous = cards.querySelector('[data-rule-toggle][aria-expanded=true]');
    if (previous) {
      previous.setAttribute('aria-expanded','false');
      previous.nextElementSibling.hidden = true;
    }
    if (!card) return;
    card.querySelector('[data-rule-toggle]').setAttribute('aria-expanded','true');
    card.querySelector('.rule-fields').hidden = false;
  }
  function syncCards() {
    const query = normalized(search?.value || '');
    const active = [...cards.children].filter(card => {
      if (isVisible(card)) return true;
      card.hidden = true;
      return false;
    });
    let shown = 0;
    // Filing controls are locked separately until the IMAP catalog is available.
    if (Number.isFinite(maxRules)) add.disabled = cards.children.length >= maxRules;
    active.forEach((card, index) => {
      card.hidden = !card.dataset.match.includes(query) && card.querySelector('.rule-fields').hidden;
      if (!card.hidden) shown++;
      card.querySelector('.rule-number').textContent = '№ ' + (index + 1);
      // A proposal can be narrowed down to a single rule or rejected as a whole.
      if (!add) card.querySelector('[data-rule-action=remove]').disabled = active.length === 1;
      card.querySelector('[data-rule-action=up]').disabled = Boolean(query) || index === 0;
      card.querySelector('[data-rule-action=down]').disabled = Boolean(query) || index === active.length - 1;
    });
    return shown;
  }
  cards.addEventListener('input',event => {
    summarize(event.target.closest('.thread-rule'));
    changed();
  });
  add?.addEventListener('click', () => {
    if (cards.children.length >= maxRules) return;
    if (search) search.value = '';
    cards.insertAdjacentHTML('beforeend',ruleCard(defaults()));
    const card = cards.lastElementChild;
    summarize(card);
    expand(card);
    syncCards();
    changed();
    card.querySelector('[data-rule-name]').focus();
  });
  cards.addEventListener('click', event => {
    const toggle = event.target.closest('[data-rule-toggle]');
    if (toggle) {
      expand(toggle.getAttribute('aria-expanded') === 'true' ? null : toggle.closest('.thread-rule'));
      toggle.scrollIntoView({block:'nearest'});
      return;
    }
    const button = event.target.closest('[data-rule-action]');
    if (!button || button.disabled) return;
    const card = button.closest('.thread-rule');
    const visible = [...cards.children].filter(item => !item.hidden);
    const index = visible.indexOf(card);
    switch (button.dataset.ruleAction) {
      case 'remove': card.remove(); break;
      case 'up':
        if (index > 0) cards.insertBefore(card,visible[index - 1]);
        break;
      case 'down':
        if (index < visible.length - 1) cards.insertBefore(card,visible[index + 1].nextElementSibling);
        break;
      case 'add-condition':
        card.querySelector('.rule-conditions').insertAdjacentHTML('beforeend',conditionRow());
        card.querySelector('.thread-condition:last-child input').focus();
        break;
      case 'remove-condition': button.closest('.thread-condition').remove(); break;
    }
    if (card.isConnected) summarize(card);
    syncCards();
    changed();
    if (['up','down'].includes(button.dataset.ruleAction)) {
      card.querySelector('[data-rule-toggle]').focus();
      card.scrollIntoView({block:'nearest'});
    } else if (!card.isConnected) {
      ((visible[index+1] || visible[index-1])?.querySelector('[data-rule-toggle]') || add).focus();
    }
  });
  function read() {
    return [...cards.children].map(card => ({
      ...readExtra(card), name:card.querySelector('[data-rule-name]').value.trim(), match:card.querySelector('[data-rule-match]').value,
      filters:[...card.querySelectorAll('.thread-condition')].map(row => ({
        field:row.querySelector('[data-condition-field]').value,operator:row.querySelector('[data-condition-op]').value,
        value:row.querySelector('[data-condition-value]').value.trim(),
      })),
    }));
  }
  function render(rules) {
    cards.innerHTML = rules.map(ruleCard).join('');
    for (const card of cards.children) summarize(card);
    if (rules.length === 1 && !rules[0]) expand(cards.firstElementChild);
    return syncCards();
  }
  function reveal(card) {
    if (search) search.value = '';
    expand(card);
    syncCards();
    card.querySelector('[data-rule-toggle]').focus();
  }
  return {read, sync:syncCards, render, summarize, expand, reveal};
}

// The physical and filtered folders use different APIs. Keep separate inputs
// so switching the kind cannot turn a filter into an IMAP operation.
function createFolderEditor({byId, text, source, buildAgentTree, afterCreate, afterView, loadJSON}) {
  const dialog = byId('physicalFolderDialog'), kind = byId('folderKind');
  const physical = byId('physicalFolderForm'), view = byId('folderForm');
  const location = byId('physicalFolderSource'), parent = byId('physicalFolderParent');
  const name = byId('physicalFolderName'), status = byId('physicalFolderStatus');
  const submit = byId('physicalFolderSubmit'), retry = byId('physicalFolderRetry');
  const viewName = byId('folderName'), viewParent = byId('folderParent');
  const viewStatus = byId('virtualFolderStatus'), preview = byId('folderPreview');
  const rules = byId('folderRules'), add = byId('addRule');
  const remove = byId('deleteVirtualDialog');
  let session;

  function lock(value) {
    session.saving = value;
    kind.disabled = value;
    for (const control of dialog.querySelectorAll('form :is(input, select, button)')) control.disabled = value;
    if (!value) {
      parent.disabled = !session.folders;
      add.disabled = rules.children.length >= 10;
    }
  }
  function updatePath() {
    const archive = location.value === 'archive';
    byId('physicalFolderHint').textContent = archive ?
      'Папка появится только в архиве.' : 'Папка будет создана на сервере IMAP и появится в архиве после синхронизации.';
    const leaf = name.value.trim();
    const prefix = archive ? 'Архив' : 'Сервер (IMAP)';
    byId('physicalFolderPath').textContent = [prefix, parent.value, leaf].filter(Boolean).join(' / ');
    submit.disabled = true;
    if (!session?.folders || session.saving) return;
    const folders = session.folders;
    const selected = folders.find(item => item.path === parent.value);
    const root = folders.find(item => item.path.toUpperCase() === 'INBOX');
    const delimiter = selected ? selected.delimiter || '/' : archive ? '/' : (root || folders[0])?.delimiter;
    const path = parent.value ? parent.value + delimiter + leaf : leaf;
    let message = '';
    if (parent.selectedIndex < 0) message = 'Родительская папка здесь недоступна. Выберите другую папку или верхний уровень.';
    else if (name.value && !leaf) message = 'Введите название папки.';
    else if (leaf === '.' || leaf === '..') message = 'Выберите другое название.';
    else if (delimiter && leaf.includes(delimiter)) message = 'Название не должно содержать «' + delimiter + '».';
    else if (path.length > 1024) message = 'Сократите название папки.';
    else if (leaf && (path.toUpperCase() === 'INBOX' || folders.some(item => item.path === path))) {
      message = 'Папка с таким названием уже есть.';
    }
    status.textContent = message;
    submit.disabled = !leaf || !!message;
  }
  async function loadParents(preferred) {
    const current = session;
    current.catalog?.abort();
    const controller = current.catalog = new AbortController();
    const selected = location.value;
    current.parent = preferred;
    current.folders = null;
    parent.replaceChildren(new Option('Верхний уровень', ''));
    parent.disabled = retry.hidden = true;
    status.textContent = 'Загружаем папки…';
    updatePath();
    try {
      const result = await loadJSON('/api/workspace/physical-folders?source=' + selected,
        {signal:controller.signal, cache:'no-store'});
      if (current !== session || controller.signal.aborted) return;
      for (const item of result.folders) {
        if (item.can_have_children && !item.folder_conflict) parent.add(new Option(item.path, item.path));
      }
      parent.value = preferred;
      parent.disabled = false;
      current.folders = result.folders;
      updatePath();
    } catch {
      if (current !== session || controller.signal.aborted) return;
      status.textContent = selected === 'imap' ? 'Не удалось получить папки IMAP.' : 'Не удалось получить папки архива.';
      retry.hidden = false;
    }
  }
  retry.addEventListener('click', () => loadParents(session.parent));
  location.addEventListener('change', () => loadParents(session.parent));
  parent.addEventListener('change', () => { session.parent = parent.value; updatePath(); });
  name.addEventListener('input', updatePath);
  physical.addEventListener('submit', async event => {
    event.preventDefault();
    if (!session || physical.hidden || session.saving) return;
    updatePath();
    if (submit.disabled) return;
    const current = session;
    const body = {name:name.value.trim(), source:location.value, parent:parent.value || null};
    lock(true);
    status.textContent = 'Создаём папку…';
    let result;
    try {
      result = await loadJSON('/api/workspace/physical-folders', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    } catch (error) {
      if (session !== current) return;
      lock(false);
      status.textContent = [404,409].includes(error.status) ? 'Название уже занято или родительская папка изменилась.' :
        error.status === 422 ? 'Проверьте название и родительскую папку.' : 'Создание не подтверждено. Проверьте список папок перед повтором.';
      retry.hidden = false;
      return;
    }
    if (session !== current || !dialog.open) return;
    dialog.close();
    await afterCreate(result, body.source);
  });

  const ruleFields = [['sender', 'Отправитель'], ['recipient', 'Адресат'], ['subject', 'Тема'], ['text', 'Текст письма']];
  const ruleOperators = [['contains', 'содержит'], ['equals', 'равно']];
  const option = (list, value) => list.map(([id, label]) => `<option value="${id}"${id === value ? ' selected' : ''}>${label}</option>`).join('');

  function addRuleRow(rule = {field: 'sender', operator: 'contains', value: ''}) {
    const row = document.createElement('div');
    row.className = 'rule';
    row.innerHTML = `<select aria-label="Поле" data-rule="field">${option(ruleFields, rule.field)}</select>
      <select aria-label="Условие" data-rule="operator">${option(ruleOperators, rule.operator)}</select>
      <input aria-label="Значение" data-rule="value" maxlength="200" value="${text(rule.value)}">
      <button class="button" type="button" data-remove-rule aria-label="Убрать условие">×</button>`;
    byId('folderRules').append(row);
  }

  function viewData() {
    const filters = [...rules.children].map(row => ({
      field:row.querySelector('[data-rule=field]').value,
      operator:row.querySelector('[data-rule=operator]').value,
      value:row.querySelector('[data-rule=value]').value.trim(),
    }));
    return {name:viewName.value.trim(), match:byId('folderMatch').value,
      parent_id:viewParent.value ? Number(viewParent.value) : null,
      filters, flatten_threads:byId('folderFlattenThreads').checked, create_in_imap:false};
  }
  function updateViewPath() {
    const path = viewParent.value && viewParent.selectedOptions[0]?.text;
    byId('virtualFolderPath').textContent = ['Архив', path, viewName.value.trim()].filter(Boolean).join(' / ');
    viewStatus.textContent = '';
  }
  function stopPreview() {
    clearTimeout(session?.timer);
    session?.preview?.abort();
  }
  function schedulePreview() {
    stopPreview();
    preview.textContent = viewStatus.textContent = '';
    add.disabled = rules.children.length >= 10;
    const {match,filters} = viewData();
    if (!filters.length || filters.some(rule => !rule.value)) return;
    const controller = session.preview = new AbortController();
    preview.textContent = 'Считаем совпадения…';
    session.timer = setTimeout(async () => {
      try {
        const data = await loadJSON('/api/workspace/agent-folders/preview', {
          method:'POST', headers:{'Content-Type':'application/json'}, signal:controller.signal,
          body:JSON.stringify({match,filters}),
        });
        if (!controller.signal.aborted) preview.textContent = `Найдено писем: ${data.messages}, веток: ${data.threads}`;
      } catch {
        if (!controller.signal.aborted) preview.textContent = 'Не удалось посчитать совпадения.';
      }
    }, 300);
  }
  add.addEventListener('click', () => {
    addRuleRow();
    schedulePreview();
    rules.lastElementChild.querySelector('input').focus();
  });
  rules.addEventListener('click', event => {
    const button = event.target.closest('[data-remove-rule]');
    if (!button) return;
    button.closest('.rule').remove();
    schedulePreview();
    add.focus();
  });
  rules.addEventListener('input', schedulePreview);
  byId('folderMatch').addEventListener('change', schedulePreview);
  viewName.addEventListener('input', updateViewPath);
  viewParent.addEventListener('change', updateViewPath);

  function initView(item, parentId) {
    const excluded = new Set();
    if (item) excluded.add(item.id);
    // The tree is in parent-first order. Exclude the complete subtree when editing.
    viewParent.replaceChildren(new Option('Верхний уровень', ''));
    for (const entry of buildAgentTree()) {
      if (excluded.has(entry.parent_id)) excluded.add(entry.id);
      if (!excluded.has(entry.id)) viewParent.add(new Option(entry.path, entry.id));
    }
    viewParent.value = String(item?.parent_id ?? parentId ?? '');
    viewName.value = item?.name || '';
    byId('folderMatch').value = item?.match ?? 'any';
    byId('folderFlattenThreads').checked = item?.flatten_threads ?? false;
    rules.replaceChildren();
    for (const rule of item?.filters || [undefined]) addRuleRow(rule);
    byId('deleteFolder').hidden = !item;
    byId('saveVirtualFolder').textContent = item ? 'Сохранить' : 'Создать';
    updateViewPath();
  }
  async function persistView(deleting) {
    const current = session;
    if (!current || current.saving || view.hidden) return;
    const body = viewData();
    if (!deleting) {
      if (!body.name || viewParent.selectedIndex < 0) {
        viewStatus.textContent = 'Укажите название и родительскую папку.';
        return;
      }
      if (!body.filters.length || body.filters.some(rule => !rule.value)) {
        viewStatus.textContent = 'Заполните все условия или удалите пустые. Нужно хотя бы одно условие.';
        return;
      }
    }
    stopPreview();
    preview.textContent = '';
    lock(true);
    viewStatus.textContent = deleting ? 'Удаляем папку…' : 'Сохраняем папку…';
    const url = '/api/workspace/agent-folders' + (current.item ? '/' + current.item.id : '');
    let saved;
    try {
      if (deleting) {
        const response = await fetch(url, {method:'DELETE'});
        if (!response.ok) throw new Error();
      } else {
        saved = await loadJSON(url, {method:current.item ? 'PUT' : 'POST',
          headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      }
    } catch (error) {
      if (session !== current) return;
      lock(false);
      viewStatus.textContent = deleting ? 'Не удалось подтвердить удаление папки.' :
        error.status === 409 ? 'Папка с таким названием уже есть.' : 'Не удалось сохранить папку. Проверьте условия и список папок.';
      return;
    }
    if (session !== current || !dialog.open) return;
    dialog.close();
    await afterView(saved);
  }
  view.addEventListener('submit', event => { event.preventDefault(); void persistView(false); });
  byId('deleteFolder').addEventListener('click', () => {
    const item = session.item;
    const descendants = new Set([item.id]);
    const names = [];
    for (const entry of buildAgentTree()) {
      if (!descendants.has(entry.parent_id)) continue;
      descendants.add(entry.id);
      names.push(entry.name);
    }
    byId('deleteVirtualSummary').textContent = 'Будет удалена папка «' + item.name + '»' +
      (names.length ? ' и вложенные папки по фильтру (' + names.length + ') — ' + names.join(', ') : '') +
      '. Письма останутся в архиве.';
    remove.showModal();
  });
  byId('deleteVirtualCancel').addEventListener('click', () => remove.close());
  byId('deleteVirtualApply').addEventListener('click', () => {
    remove.close();
    if (session?.item) void persistView(true);
  });

  function showKind() {
    const filtered = kind.value === 'view';
    physical.hidden = filtered;
    view.hidden = !filtered;
    byId('physicalFolderTitle').textContent = session.item ? 'Изменить папку по фильтру' :
      session.child ? 'Создать подпапку' : 'Создать папку';
    if (filtered) {
      session.catalog?.abort();
      schedulePreview();
    } else {
      stopPreview();
      if (!session.folders) void loadParents(session.parent);
      else updatePath();
    }
  }
  function open({item, parentId, path = '', preferred = source(), filtered}) {
    if (dialog.open) return;
    reset();
    session = {item, parent:path, child:Boolean(path || parentId)};
    kind.value = filtered ? 'view' : 'folder';
    byId('folderKindLabel').hidden = Boolean(item || session.child);
    physical.reset();
    location.value = preferred;
    initView(item, parentId);
    lock(false);
    showKind();
    dialog.showModal();
    dialog.scrollTop = 0;
    (filtered ? viewName : name).focus({preventScroll:true});
  }
  function reset() {
    stopPreview();
    session?.catalog?.abort();
    session = null;
    if (remove.open) remove.close();
    if (dialog.open) dialog.close();
  }
  kind.addEventListener('change', showKind);
  byId('physicalFolderCancel').addEventListener('click', () => dialog.close());
  byId('cancelFolder').addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => { if (session?.saving) event.preventDefault(); });
  dialog.addEventListener('close', () => { if (!dialog.open) reset(); });
  return {reset, openCreate:(path, preferred) => open({path,preferred}),
    openView:(item, parentId) => open({item,parentId,filtered:true})};
}

function createMailFolderSettings(options) {
  const {byId, text, icon, afterRules, loadJSON} = options;
  const folders = createFolderEditor(options);
  const rulesDialog = byId('threadingDialog');
  let editing;
  const mode = byId('threadingMode'), cards = byId('threadingRules');
  const ruleEditor = byId('threadingRuleEditor'), addRule = byId('threadingAdd');
  const note = ruleEditor.querySelector('.threading-note'), rulesNote = note.textContent;
  const editor = createMailRuleCards({cards, add:addRule, text, icon, maxRules:12, changed:refreshRuleEditor,
    extra:rule => rule.whole_thread ? '<small data-whole-thread>Объединяет целые ветки во всех режимах</small>' : '',
    readExtra:card => card.querySelector('[data-whole-thread]') ? {whole_thread:true} : {},
    isVisible:card => mode.value === 'rules' || card.querySelector('[data-whole-thread]')});
  function clearPreview() {
    editing?.preview?.abort();
    byId('threadingPreviewResult').replaceChildren();
    byId('threadingPreview').disabled = !editing?.loaded || editing.saving;
  }
  function refreshRuleEditor() {
    const custom = mode.value === 'rules';
    addRule.hidden = !custom;
    ruleEditor.hidden = !custom && !cards.querySelector('[data-whole-thread]');
    note.textContent = custom ? rulesNote : 'Подтверждённые правила объединяют связанные ветки и в этом режиме.';
    clearPreview();
  }
  function syncMode() {
    if (mode.value === 'rules' && !cards.children.length) editor.render([undefined]);
    editor.sync();
    refreshRuleEditor();
  }
  mode.addEventListener('change', syncMode);
  function formPayload() {
    // Discard the empty placeholder when leaving the custom rules mode.
    const rules = editor.read().filter(rule => mode.value === 'rules' || rule.whole_thread ||
      rule.name || rule.filters.some(condition => condition.value));
    const invalid = rules.some(rule => !rule.name || !rule.filters.length || rule.filters.some(condition => !condition.value));
    const duplicate = new Set(rules.map(rule => rule.name.toLocaleLowerCase())).size !== rules.length;
    if ((mode.value === 'rules' && !rules.length) || invalid || duplicate) {
      byId('threadingStatus').textContent = mode.value !== 'rules' && rules.some(rule => !rule.whole_thread) ?
        'Проверь названия и условия. Все правила видны в режиме «Ветки по условиям».' : duplicate ? 'Названия групп должны различаться.' :
        'Для каждой группы укажи название и хотя бы одно заполненное условие.';
      return null;
    }
    return {mode:mode.value, rules, revision:editing.revision};
  }
  function lockEditor(disabled) {
    mode.disabled = disabled;
    byId('threadingRuleEditor').inert = disabled;
    byId('threadingSave').disabled = byId('threadingPreview').disabled = disabled;
    byId('threadingCancel').disabled = Boolean(editing?.saving);
  }
  async function openThreading(target) {
    const session = editing = {target, loaded:false, controller:new AbortController()};
    byId('threadingFolder').textContent = target.label;
    byId('threadingStatus').textContent = 'Загрузка настроек…';
    cards.replaceChildren(); mode.value = 'normal'; syncMode(); lockEditor(true);
    rulesDialog.showModal();
    try {
      const data = await loadJSON('/api/workspace/folder-threading?' + target.query,{signal:session.controller.signal,cache:'no-store'});
      if (editing !== session) return;
      session.revision = data.revision;
      session.loaded = true;
      mode.value = data.mode;
      editor.render(data.rules);
      syncMode(); lockEditor(false);
      byId('threadingStatus').textContent = '';
    } catch (error) {
      if (editing === session && !session.controller.signal.aborted) byId('threadingStatus').textContent = 'Не удалось загрузить правила папки.';
    }
  }
  byId('threadingPreview').addEventListener('click', async () => {
    if (!editing?.loaded) return;
    const body = formPayload();
    if (!body) return;
    const session = editing;
    session.preview?.abort();
    const controller = session.preview = new AbortController();
    const result = byId('threadingPreviewResult');
    result.textContent = 'Проверяем письма…';
    byId('threadingStatus').textContent = '';
    byId('threadingPreview').disabled = true;
    try {
      const data = await loadJSON('/api/workspace/folder-threading/preview?' + session.target.query,
        {method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if (editing !== session || controller.signal.aborted) return;
      result.innerHTML = `<p>Писем: ${text(data.total_messages)} · Веток: ${text(data.thread_count)}</p>` +
        (data.unreadable_html > 0 ? `<p>Предпросмотр неполный. Не удалось проверить HTML в письмах (${text(data.unreadable_html)}).</p>` : '') +
        data.groups.map(group => `<div>${text(group.name)} · писем: ${text(group.messages)}</div>`).join('') +
        (data.samples.length ? `<ul>${data.samples.map(row => `<li>${text(row.subject || 'Без темы')} · ${text(row.message_count)}</li>`).join('')}</ul>` : '');
    } catch (error) {
      if (editing === session && !controller.signal.aborted) result.textContent = error.status === 503 ?
        'Архив временно недоступен для проверки.' : 'Не удалось проверить условия.';
    } finally { if (editing === session && !controller.signal.aborted) byId('threadingPreview').disabled = false; }
  });
  byId('threadingForm').addEventListener('submit',async event => {
    event.preventDefault();
    const session = editing;
    if (!session?.loaded || session.saving) return;
    const body = formPayload(); if (!body) return;
    session.preview?.abort();
    session.saving = true; lockEditor(true);
    byId('threadingStatus').textContent = 'Сохраняем…';
    try {
      await loadJSON('/api/workspace/folder-threading?' + session.target.query,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if (editing !== session) return;
      rulesDialog.close();
      afterRules(session.target);
    } catch (error) {
      if (editing !== session) return;
      session.saving = false; lockEditor(false);
      byId('threadingStatus').textContent = error.status === 409 ? 'Правила уже изменились. Закрой настройки и открой их снова.' :
        error.status === 422 ? 'Проверь правила и значения условий.' : 'Не удалось сохранить правила.';
    }
  });
  byId('threadingCancel').addEventListener('click',() => rulesDialog.close());
  rulesDialog.addEventListener('cancel',event => { if (editing?.saving) event.preventDefault(); });
  rulesDialog.addEventListener('close',() => {
    editing?.controller?.abort(); editing?.preview?.abort(); editing = null;
  });
  return {...folders, openThreading, reset() {
    if (rulesDialog.open) rulesDialog.close();
    folders.reset();
  }};
}
