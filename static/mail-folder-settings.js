function createMailRuleCards({cards, add, text, icon, changed, maxRules = Infinity, title = 'Название группы', noun = 'Правило',
                              extra = () => '', readExtra = () => ({}), defaults = () => undefined,
                              isVisible = () => true}) {
  const fields = [['subject','Тема'],['sender','Отправитель'],['recipient','Адресат'],['text','Текст письма']];
  const operators = [['contains','содержит'],['equals','равно']];
  const options = (values, active) => values.map(([value, name]) =>
    `<option value="${value}"${value === active ? ' selected' : ''}>${name}</option>`).join('');
  function conditionRow(condition = {}) {
    return `<div class="thread-condition"><select data-condition-field aria-label="Поле условия">${options(fields,condition.field)}</select>
      <select data-condition-op aria-label="Оператор">${options(operators,condition.operator)}</select>
      <input data-condition-value aria-label="Значение условия" placeholder="Значение" maxlength="200" value="${text(condition.value || '')}">
      <button type="button" class="tab rule-action" data-rule-action="remove-condition" title="Удалить условие" aria-label="Удалить условие">×</button></div>`;
  }
  function ruleCard(rule = {name:'', match:'all', filters:[{}]}) {
    return `<fieldset class="thread-rule"><legend>Правило</legend>
      <div class="rule-name-row"><label>${title}<input data-rule-name maxlength="80" placeholder="${title}" value="${text(rule.name)}"></label>
      <div class="rule-tools"><button type="button" class="tab rule-action" data-rule-action="up" aria-label="Повысить приоритет" title="Повысить приоритет">↑</button>
      <button type="button" class="tab rule-action" data-rule-action="down" aria-label="Понизить приоритет" title="Понизить приоритет">↓</button>
      <button type="button" class="tab rule-action" data-rule-action="remove" aria-label="Удалить правило" title="Удалить правило">${icon('trash')}</button></div></div>
      ${extra(rule)}<label>Условия <select data-rule-match>${options([['all','Все вместе (И)'],['any','Любое из условий (ИЛИ)']],rule.match)}</select></label>
      <div class="rule-conditions">${rule.filters.map(conditionRow).join('')}</div>
      <button type="button" class="tab" data-rule-action="add-condition">Добавить условие</button></fieldset>`;
  }
  function syncCards() {
    for (const card of cards.children) card.hidden = !isVisible(card);
    const list = [...cards.children].filter(card => !card.hidden);
    add.disabled = cards.children.length >= maxRules;
    list.forEach((card, index) => {
      card.querySelector('legend').textContent = `${noun} ${index + 1}`;
      card.querySelector('[data-rule-action=up]').disabled = index === 0;
      card.querySelector('[data-rule-action=down]').disabled = index === list.length - 1;
      const conditions = card.querySelectorAll('.thread-condition');
      card.querySelector('[data-rule-action=add-condition]').disabled = conditions.length >= 8;
    });
  }
  cards.addEventListener('input',changed);
  add.addEventListener('click', () => {
    if (cards.children.length >= maxRules) return;
    cards.insertAdjacentHTML('beforeend',ruleCard(defaults()));
    syncCards();
    changed();
    cards.lastElementChild.querySelector('[data-rule-name]').focus();
  });
  cards.addEventListener('click', event => {
    const button = event.target.closest('[data-rule-action]');
    if (!button) return;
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
    syncCards();
    changed();
    if (['up','down'].includes(button.dataset.ruleAction)) card.querySelector('[data-rule-name]').focus({preventScroll:true});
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
  return {read, sync:syncCards, render(rules) { cards.innerHTML = rules.map(ruleCard).join(''); syncCards(); }};
}

function createMailFolderSettings({byId, text, icon, source, createVirtual, afterCreate, afterRules, loadJSON}) {
  const make = byId('physicalFolderDialog'), rulesDialog = byId('threadingDialog');
  let creating, editing;
  const mode = byId('threadingMode'), cards = byId('threadingRules');
  const allowedParents = () => byId('physicalFolderParent');
  const saveButton = byId('physicalFolderSubmit');
  function lockCreation(saving) {
    for (const id of ['physicalFolderCancel','physicalFolderName','physicalFolderSource','newVirtualFolder']) byId(id).disabled = saving;
    saveButton.disabled = saving || !creating?.ready;
    allowedParents().disabled = saving || !creating?.ready;
  }
  async function loadParents(parent = '') {
    const session = creating;
    if (!session) return;
    session.controller?.abort();
    const controller = session.controller = new AbortController();
    const selectedSource = byId('physicalFolderSource').value;
    session.ready = false;
    allowedParents().innerHTML = '<option value="">Верхний уровень</option>';
    lockCreation(false);
    const status = byId('physicalFolderStatus');
    status.textContent = 'Загружаем папки…';
    try {
      const data = await loadJSON('/api/workspace/physical-folders?source=' + selectedSource, {signal: controller.signal, cache:'no-store'});
      if (creating !== session || controller.signal.aborted) return;
      for (const folder of data.folders.filter(item => item.can_have_children && !item.folder_conflict)) allowedParents().add(new Option(folder.path, folder.path));
      if (parent) {
        if (![...allowedParents().options].some(opt => opt.value === parent)) {
          status.textContent = 'Эта папка недоступна для создания подпапок. Выбери другого родителя.';
          allowedParents().selectedIndex = -1;
        } else {
          allowedParents().value = parent;
          status.textContent = '';
        }
      } else status.textContent = '';
      session.ready = true;
      lockCreation(false);
    } catch (error) {
      if (creating !== session || controller.signal.aborted) return;
      status.textContent = selectedSource === 'imap' ? 'Не удалось получить папки с IMAP.' : 'Не удалось получить папки архива.';
    }
  }
  function openCreate(parent, preferredSource = source()) {
    creating = {ready:false, saving:false, parent};
    byId('physicalFolderTitle').textContent = parent ? 'Создать подпапку' : 'Создать папку';
    byId('physicalFolderSource').value = preferredSource;
    byId('physicalFolderName').value = '';
    byId('newVirtualFolder').hidden = Boolean(parent);
    make.showModal();
    byId('physicalFolderName').focus();
    void loadParents(parent);
  }
  byId('physicalFolderSource').addEventListener('change', () => loadParents(creating?.parent));
  byId('physicalFolderCancel').addEventListener('click', () => make.close());
  byId('newVirtualFolder').addEventListener('click', () => { make.close(); createVirtual(); });
  make.addEventListener('cancel', event => { if (creating?.saving) event.preventDefault(); });
  make.addEventListener('close', () => { creating?.controller?.abort(); creating = null; });
  byId('physicalFolderForm').addEventListener('submit', async event => {
    event.preventDefault();
    const session = creating, name = byId('physicalFolderName').value.trim(), parent = allowedParents();
    if (!session?.ready || session.saving) return;
    if (!name || parent.selectedIndex < 0) {
      byId('physicalFolderStatus').textContent = !name ? 'Введи название папки.' : 'Выбери родительскую папку или верхний уровень.';
      return;
    }
    const selectedSource = byId('physicalFolderSource').value;
    session.saving = true;
    lockCreation(true);
    byId('physicalFolderStatus').textContent = 'Создание папки…';
    try {
      const result = await loadJSON('/api/workspace/physical-folders', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:JSON.stringify({name, source:selectedSource, parent:parent.value || null})});
      if (creating !== session) return;
      make.close();
      await afterCreate(result, selectedSource);
    } catch (error) {
      if (creating !== session) return;
      byId('physicalFolderStatus').textContent = error.status === 409 ? 'Название уже занято или родительская папка изменилась.' :
        error.status === 422 ? 'Проверь название и родительскую папку.' : 'Не удалось подтвердить создание папки. Проверь каталог перед повтором.';
      session.saving = false;
      lockCreation(false);
    }
  });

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
  return {openCreate,openThreading,reset() { if (rulesDialog.open) rulesDialog.close(); if (make.open) make.close(); }};
}
