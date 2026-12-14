function createMailFilingFilters({byId, text, icon, loadJSON}) {
  const endpoint = '/api/workspace/filing-filters';
  const dialog = byId('mailSettingsDialog'), cards = byId('filingRules');
  const scroll = byId('filingForm').querySelector('.filing-scroll');
  const cancel = byId('filingCancel');
  const status = byId('filingStatus'), result = byId('filingPreviewResult');
  const catalogStatus = byId('filingCatalogStatus'), recovery = byId('filingRecovery');
  const add = byId('filingAdd'), save = byId('filingSave'), preview = byId('filingPreview');
  const retry = byId('filingRetry');
  let session;

  function destinationOptions(current) {
    const paths = session?.paths || [];
    const option = (path, label) => `<option value="${text(path)}"${path === current ? ' selected' : ''}>${text(label)}</option>`;
    return option('', 'Выбрать папку…') +
      (current && !paths.includes(current) ? option(current, current + (session?.paths ? ' · недоступна' : '')) : '') +
      paths.map(path => option(path, path)).join('');
  }

  const editor = createMailRuleCards({
    cards, add, text, icon, title:'Название фильтра', noun:'Фильтр', changed,
    defaults:() => ({name:'', enabled:true, destination:'',
                     match:'all', filters:[{}]}),
    extra:rule => `<div class="filing-destination"><label>Переместить в<select data-filing-destination>${destinationOptions(rule.destination)}</select></label>
      <label class="check"><input type="checkbox" data-filing-enabled ${rule.enabled ? 'checked' : ''}>Включён</label></div>`,
    readExtra:card => ({destination:card.querySelector('[data-filing-destination]').value,
                         enabled:card.querySelector('[data-filing-enabled]').checked}),
  });

  function controls() {
    const locked = !session?.loaded || session.saving;
    byId('filingEditor').inert = Boolean(locked);
    save.disabled = Boolean(locked);
    retry.disabled = locked || !session.hasIssue || JSON.stringify(editor.read()) !== session.initialShape;
    add.disabled = locked || !session.paths?.length;
    preview.disabled = locked || !cards.children.length || Boolean(session.preview);
    cancel.disabled = Boolean(session?.saving || session?.loading);
    cancel.textContent = session?.failed ? 'Загрузить снова' : 'Сбросить правки';
    byId('mailSettingsClose').disabled = Boolean(session?.saving);
  }

  function changed() {
    session?.preview?.abort();
    if (session) session.preview = undefined;
    result.replaceChildren();
    status.textContent = '';
    controls();
  }

  function showRecovery(data) {
    const causes = {
      source_epoch_changed:'Сервер изменил идентификаторы исходной папки.',
      destination_epoch_changed:'Сервер изменил идентификаторы папки назначения.',
      destination_unavailable:'Папка назначения недоступна.',
      ambiguous_source:'На сервере обнаружено несколько исходных копий.',
      stale_source:'Исходное письмо на сервере изменилось.',
      reconciliation_required:'Требуется сверка письма с архивом.',
      outcome_unknown:'Сервер не подтвердил результат переноса.',
      destination_copy_exists:'В папке назначения уже есть копия. Письмо оставлено на месте.',
      incomplete_text:'Не удалось проверить текст письма. Оно оставлено на месте.',
      imap_unavailable:'Сервер IMAP временно недоступен.',
      move_busy:'Сейчас выполняется другой перенос.',
      preview_capacity:'Очередь переносов занята.',
      sync_required:'Ожидается сверка архива с IMAP.',
      move_not_completed:'Сервер не завершил перенос.',
      move_refused:'IMAP-сервер отклонил перенос этого письма.',
    };
    recovery.hidden = !data.last_error;
    if (data.last_error) {
      const where = [data.last_error_folder, data.last_error_uid && 'UID ' + data.last_error_uid].filter(Boolean).join(' · ');
      const reason = causes[data.last_error] || 'Не удалось подтвердить перенос.';
      const retries = ['imap_unavailable','move_busy','preview_capacity','sync_required','move_not_completed'];
      const hint = retries.includes(data.last_error) ? 'Автоматический повтор при следующей синхронизации.' :
        'Обработка остальных писем продолжается. Перед повторным применением проверь письмо и папку назначения.';
      byId('filingIssue').textContent = 'Последнее сообщение об обработке' + (where ? ' (' + where + ')' : '') + '. ' + reason + ' ' + hint;
    }
  }

  async function loadDestinations(view) {
    try {
      const data = await loadJSON(endpoint + '/destinations', {signal:view.controller.signal,cache:'no-store'});
      if (view !== session) return;
      view.paths = data.destinations;
      for (const select of cards.querySelectorAll('[data-filing-destination]')) {
        select.innerHTML = destinationOptions(select.value);
      }
      catalogStatus.hidden = view.paths.length > 0;
      catalogStatus.textContent = view.paths.length ? '' : 'Нет доступных серверных папок для переноса.';
    } catch (error) {
      if (view !== session || view.controller.signal.aborted) return;
      catalogStatus.hidden = false;
      catalogStatus.textContent = 'Список папок IMAP недоступен. Сохранённые фильтры можно отключить или удалить.';
    } finally { if (view === session) controls(); }
  }

  function reset() {
    session?.controller.abort();
    session?.preview?.abort();
    session = undefined;
    cards.replaceChildren();
    result.replaceChildren();
    status.textContent = byId('filingIssue').textContent = '';
    recovery.hidden = catalogStatus.hidden = true;
    scroll.scrollTop = 0;
    controls();
  }

  async function load(notice = '') {
    reset();
    const view = session = {controller:new AbortController(), loading:true};
    status.textContent = 'Загрузка фильтров…';
    controls();
    void loadDestinations(view);
    try {
      const data = await loadJSON(endpoint,{signal:view.controller.signal,cache:'no-store'});
      if (view !== session) return;
      view.revision = data.revision;
      view.loaded = true;
      view.savedRules = data.rules;
      view.hasIssue = Boolean(data.last_error && data.rules.some(rule => rule.enabled));
      editor.render(data.rules);
      view.initialShape = JSON.stringify(editor.read());
      controls();
      showRecovery(data);
      status.textContent = notice || (data.rules.length ? '' : 'Фильтров пока нет.');
    } catch (error) {
      if (view !== session) return;
      view.failed = true;
      status.textContent = (notice ? notice + '. ' : '') + 'Не удалось загрузить фильтры.';
    } finally {
      if (view === session) {
        view.loading = false;
        controls();
      }
    }
  }

  function payload() {
    const rules = editor.read(), names = new Set();
    for (const [index, rule] of rules.entries()) {
      if (!rule.name || !rule.destination || !rule.filters.length || rule.filters.some(condition => !condition.value)) {
        status.textContent = `Фильтр ${index + 1}: укажи название, папку и хотя бы одно заполненное условие.`;
        return;
      }
      const key = rule.name.toLocaleLowerCase();
      if (names.has(key)) {
        status.textContent = 'У каждого фильтра должно быть своё название.';
        return;
      }
      names.add(key);
    }
    return {revision:session.revision, rules};
  }

  preview.addEventListener('click',async () => {
    const view = session;
    if (!view?.loaded || view.saving) return;
    const body = payload();
    if (!body) return;
    const request = view.preview = new AbortController();
    controls();
    status.textContent = ''; result.textContent = 'Проверяем совпадения…';
    try {
      const data = await loadJSON(endpoint + '/preview',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body),signal:request.signal});
      if (view !== session || request.signal.aborted) return;
      result.innerHTML = `<p>Проверено писем: ${text(data.examined)}. ${data.truncated ? 'Показана выборка из последних писем. ' : ''}Письма при проверке остаются на месте.</p>` +
        (data.groups.length ? '<ul>' + data.groups.map(g=>`<li>${text(g.name)} → ${text(g.destination)} · к переносу: ${text(g.messages)}</li>`).join('') + '</ul>' : '') +
        (data.already_in_destination ? `<p>Уже в нужной папке: ${text(data.already_in_destination)}.</p>` : '') +
        (data.unavailable ? `<p>Недоступны для переноса: ${text(data.unavailable)}.</p>` : '') +
        (data.unreadable ? `<p>Не удалось проверить писем: ${text(data.unreadable)}.</p>` : '');
    } catch (error) {
      if (view === session && !request.signal.aborted) result.textContent = 'Не удалось проверить письма. Проверь доступность IMAP и архива.';
    } finally {
      if (view === session && view.preview === request) { view.preview = undefined; controls(); }
    }
  });

  async function persist(retrySkipped) {
    const view = session;
    if (!view?.loaded || view.saving) return;
    if (retrySkipped && (!view.hasIssue || JSON.stringify(editor.read()) !== view.initialShape)) return;
    const body = retrySkipped ? {revision:view.revision,rules:view.savedRules,retry_skipped:true} : payload();
    if (!body) return;
    view.preview?.abort();
    view.saving = true; controls();
    status.textContent = retrySkipped ? 'Запускаем повторную проверку…' : 'Сохраняем фильтры…';
    try {
      await loadJSON(endpoint,{method:'PUT',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body),signal:view.controller.signal},{readConflict:true,readBusy:true});
      if (view !== session) return;
      await load(retrySkipped ? 'Повторная проверка пропущенных писем запущена' :
        body.rules.some(rule => rule.enabled) ? 'Фильтры сохранены' : 'Автоперенос выключен');
    } catch (error) {
      if (view !== session || view.controller.signal.aborted) return;
      view.saving = false; controls();
      status.textContent = error.code === 'filing_changed' ? 'Фильтры изменились в другом окне. Открой настройки снова.' :
        error.status === 503 ? 'Не удалось подтвердить настройку. Проверь подключение к IMAP и открой фильтры снова.' :
        [403,409,422].includes(error.status) ? 'Не удалось сохранить фильтры. Проверь доступность папок и условия.' :
        'Не удалось подтвердить сохранение. Открой фильтры снова.';
    }
  }
  retry.addEventListener('click',() => void persist(true));
  byId('filingForm').addEventListener('submit', event => { event.preventDefault(); void persist(false); });
  cancel.addEventListener('click', () => void load());
  document.addEventListener('mail-settings-section', event => {
    if (event.detail === 'filing' && !session) void load();
  });
  dialog.addEventListener('cancel',event => { if (session?.saving) event.preventDefault(); });
  dialog.addEventListener('close',() => {
    if (!dialog.open) reset();
  });
  return {reset() {
    if (session && dialog.open) dialog.close();
    reset();
  }};
}

function createSmartFiling({byId, text, plural, shortTime, loadJSON}) {
  const dialog = byId('smartFilingDialog'), result = byId('smartFilingResult'), status = byId('smartFilingStatus');
  const confirm = byId('smartFilingConfirm'), retry = byId('smartFilingRetry'), close = byId('smartFilingClose');
  const fields = {subject:'Тема', sender:'Отправитель', recipient:'Адресат', text:'Текст'};
  const operators = {contains:'содержит', equals:'равно'};
  let session;

  function renderProposal(data, view) {
    const newNames = new Set(data.rules.map(entry => entry.rule.name));
    const rules = data.rules.map(({rule, reason}) => {
      const filters = rule.filters.map(f =>
        `<li>${text(fields[f.field])} ${text(operators[f.operator])} «${text(f.value)}»</li>`).join('');
      return `<li class="smart-filing-rule" data-smart-filing-rule>
        <strong>${text(rule.name)}</strong><span>В папку <bdi>${text(rule.destination)}</bdi></span>
        <p>${text(reason)}</p><small>${rule.match === 'any' ? 'Любое из условий' : 'Все условия'}</small>
        <ul>${filters}</ul></li>`;
    }).join('');
    result.innerHTML = `<h3>Предложенные правила · ${data.rules.length}</h3>
      <ol class="smart-filing-rules">${rules}</ol>`;
    if (!data.token) return;
    const total = data.total ?? data.messages.length;
    result.insertAdjacentHTML('beforeend', `<p class="threading-note">Действующие правила имеют приоритет. После подтверждения автоперенос обработает старые и новые подходящие письма во всех обычных папках IMAP. Архивные копии перейдут в те же папки.</p>
      <h3>К переносу сейчас · ${plural(total)}</h3><small class="threading-note">По данным последней синхронизации</small>
      <ul class="smart-filing-messages"></ul>`);
    if (!total) {
      result.insertAdjacentHTML('beforeend', '<p class="threading-note">Сейчас переносов нет. Правила будут учитывать новые подходящие письма.</p>');
      return;
    }
    const list = result.querySelector('.smart-filing-messages');
    const more = document.createElement('button');
    more.type = 'button'; more.className = 'button'; more.dataset.smartFilingMore = '';
    list.after(more);
    let rowsInPage = data.messages, position = 0, nextOffset = data.next_offset ?? null;
    function appendBatch(focusNew) {
      const start = list.childElementCount;
      const rows = rowsInPage.slice(position, position + 40).map(m => {
        const subject = text(m.subject || '(Без темы)');
        const title = Number.isSafeInteger(m.archive_id) && m.archive_id > 0
          ? `<a href="/mail/thread/${m.archive_id}" target="_blank" rel="noopener noreferrer">${subject}</a>` : subject;
        const meta = [m.sender, shortTime(m.received_at)].filter(Boolean).join(' · ');
        return `<li data-smart-filing-message="${text(m.archive_id)}">
          <strong>${title}</strong><small>${text(meta)}</small>
          <div class="smart-filing-route"><bdi>${text(m.source)}</bdi> → <bdi>${text(m.destination)}</bdi></div>
          <small>${newNames.has(m.rule_name) ? 'Правило' : 'Действующее правило'} · ${text(m.rule_name)}</small></li>`;
      });
      position += rows.length;
      list.insertAdjacentHTML('beforeend', rows.join(''));
      if (focusNew) list.children[start]?.querySelector('a')?.focus();
      if (position < rowsInPage.length || nextOffset !== null) more.textContent = 'Показать ещё · осталось ' + (total - list.childElementCount);
      else more.remove();
    }
    more.addEventListener('click', async () => {
      if (view !== session || view.saving || view.paging) return;
      if (position < rowsInPage.length) { appendBatch(true); return; }
      if (nextOffset === null) return;
      view.paging = true;
      more.disabled = confirm.disabled = true;
      more.textContent = 'Загружаем письма…';
      try {
        const page = await request('page', {...confirmationBody(view), offset:nextOffset}, view);
        if (view !== session) return;
        if (page.total !== total || !page.messages.length ||
            (page.next_offset != null && page.next_offset <= nextOffset)) throw new Error('Invalid preview page');
        rowsInPage = page.messages;
        position = 0;
        nextOffset = page.next_offset ?? null;
        status.textContent = data.reason || '';
        appendBatch(true);
      } catch (error) {
        if (view !== session || view.controller.signal.aborted) return;
        if ([401,403,409].includes(error.status)) {
          status.textContent = failure(error, false);
          view.proposal = null;
          confirm.hidden = true;
          result.replaceChildren();
          retry.hidden = false;
          retry.focus();
        } else {
          status.textContent = 'Не удалось загрузить следующую страницу. Попробуйте ещё раз.';
          more.textContent = 'Повторить загрузку';
        }
      } finally {
        if (session === view) {
          view.paging = false;
          confirm.disabled = more.disabled = false;
        }
      }
    });
    appendBatch(false);
  }

  function confirmationBody(view) {
    return {path:view.path, rules:view.proposal.rules.map(entry => entry.rule), token:view.proposal.token};
  }
  function request(action, payload, view) {
    return loadJSON('/api/workspace/smart-filing/' + action, {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload),
      signal:view.controller.signal, cache:'no-store',
    }, {readConflict:true, readForbidden:true});
  }
  function failure(error, saving) {
    if (error.code === 'move_disabled') return 'Автоперенос по IMAP отключён в настройках панели.';
    if (error.status === 401 || error.status === 403) {
      return 'Сеанс завершён. Откройте панель снова и войдите в почту.';
    }
    if (error.code === 'sync_required') return 'Идёт сверка папок с IMAP. Обновите предложение после синхронизации.';
    if (error.code === 'move_busy') return 'Выполняется другой перенос. Обновите предложение немного позже.';
    if (error.status === 409) {
      return 'Состав писем, состояние папок или правила изменились. Обновите предложение.';
    }
    if (saving) return 'Не удалось подтвердить результат. Проверьте раздел «Автоперенос писем» и обновите предложение.';
    if (error.status === 429) return 'Hermes занят. Повторите запрос немного позже.';
    if (error.status === 504) return 'Hermes не успел ответить. Запросите предложение ещё раз.';
    if (error.status === 503) return 'Проверьте доступность Hermes и синхронизации IMAP, затем повторите запрос.';
    return 'Не удалось получить предложение. Попробуйте ещё раз.';
  }
  async function propose() {
    const view = session;
    view.proposal = null;
    retry.hidden = confirm.hidden = true;
    close.textContent = 'Отмена';
    result.replaceChildren();
    status.textContent = 'Hermes подбирает правила и проверяет, куда попадут письма…';
    try {
      const data = await request('propose', {path:view.path}, view);
      if (view !== session) return;
      status.textContent = data.reason || (data.rules.length ? '' : 'Подходящих правил пока не найдено.');
      if (data.rules.length) renderProposal(data, view);
      if (data.token && data.rules.length) {
        view.proposal = data;
        confirm.hidden = false;
      } else {
        close.textContent = 'Закрыть';
        retry.hidden = false;
      }
    } catch (error) {
      if (view !== session || view.controller.signal.aborted) return;
      status.textContent = failure(error, false);
      retry.hidden = false;
    }
  }
  async function applyProposal() {
    const view = session, data = view?.proposal;
    if (!data || view.saving || view.paging) return;
    view.saving = true;
    confirm.disabled = close.disabled = true;
    const more = result.querySelector('[data-smart-filing-more]');
    if (more) more.disabled = true;
    status.textContent = 'Сверяем список писем и сохраняем правила…';
    try {
      const saved = await request('confirm', confirmationBody(view), view);
      if (view !== session) return;
      result.replaceChildren();
      status.textContent = `Правила сохранены · ${saved.saved}. К фоновому переносу · ${plural(saved.queued)}.`;
      close.textContent = 'Готово';
    } catch (error) {
      if (view !== session || view.controller.signal.aborted) return;
      status.textContent = failure(error, true);
      result.replaceChildren();
      retry.hidden = false;
    } finally {
      if (view === session) {
        view.saving = false;
        view.proposal = null;
        confirm.hidden = true;
        confirm.disabled = close.disabled = false;
        (retry.hidden ? close : retry).focus();
      }
    }
  }
  function reset(restoreFocus = false) {
    const opener = session?.opener;
    session?.controller.abort();
    session = undefined;
    result.replaceChildren();
    status.textContent = '';
    if (dialog.open) dialog.close();
    if (restoreFocus && opener?.isConnected) opener.focus({preventScroll:true});
  }
  close.addEventListener('click', () => reset(true));
  retry.addEventListener('click', () => void propose());
  confirm.addEventListener('click', () => void applyProposal());
  dialog.addEventListener('cancel', event => { if (session?.saving) event.preventDefault(); });
  dialog.addEventListener('close', () => { if (!dialog.open) reset(true); });
  return {reset, open(path, opener) {
    if (dialog.open) return;
    session = {path, opener, controller:new AbortController()};
    byId('smartFilingSource').textContent = 'Подбор по папке · ' + path;
    close.disabled = confirm.disabled = false;
    dialog.showModal();
    close.focus();
    void propose();
  }};
}
