(() => {
  const byId = id => document.getElementById(id);
  const dialog = byId('mailSettingsDialog');
  const guard = window.mailSettingsGuard;
  const {loadJSON} = window.mailSettingsWorkspace;
  const lines = id => byId(id).value.split('\n').map(s => s.trim()).filter(Boolean);
  const statuses = {ready:'Обновлён', error:'Ошибка синхронизации', starting:'Синхронизация',
    disabled:'Фоновое обновление отключено на сервере',folder_conflict:'Есть конфликт папок'};
  const date = value => new Date(value).toLocaleString('ru-RU', {dateStyle:'short',timeStyle:'short'});
  function profileIssue(data) {
    for (const [id, label, values] of [
      ['settingsDuties', 'Задачи', data.duties],
      ['settingsPreferences', 'Предпочтения', data.preferences],
    ]) {
      if (values.length > 12) return [id, 'В поле «' + label + '» можно указать до 12 строк.'];
      if (values.some(value => [...value].length > 220)) {
        return [id, 'В поле «' + label + '» сократите каждую строку до 220 символов.'];
      }
    }
  }

  // Each server form owns its revision. Never retry a stale write with a newer revision.
  function editor({section, key, container, title, button, fields, fill, read, validate}) {
    const form = document.createElement('form');
    form.className = 'settings-editor';
    form.autocomplete = 'off';
    form.setAttribute('aria-labelledby', 'settingsTitle' + key);
    form.innerHTML = `<h4 id="settingsTitle${key}">${title}</h4>
      <fieldset disabled>${fields}
        <button id="settingsSave${key}" class="button primary" type="submit" disabled>${button}</button>
      </fieldset>
      <div role="status" id="settingsStatus${key}" class="settings-status" aria-atomic="true"></div>
      <button id="settingsReload${key}" type="button" class="button" hidden>Повторить загрузку</button>
      <div hidden data-confirm-reload>
        <p class="settings-help">Загрузить сохранённую версию? Несохранённые правки в форме «${title}» будут потеряны.</p>
        <button id="settingsKeep${key}" type="button" class="button">Оставить правки</button>
        <button id="settingsDiscard${key}" type="button" class="button">Загрузить без моих правок</button>
      </div>`;
    byId(container).append(form);
    const check = form.querySelector('[data-check-sync]');
    const controls = form.querySelector('fieldset');
    const status = form.querySelector('[role=status]');
    const submit = byId('settingsSave' + key);
    const reload = byId('settingsReload' + key);
    const confirm = form.querySelector('[data-confirm-reload]');
    const keep = byId('settingsKeep' + key);
    const path = '/api/workspace/settings/' + key.toLowerCase();
    let revision, pending, baseline;
    let saving = false, conflict = false;
    const dirty = () => revision !== undefined && JSON.stringify(read()) !== baseline;
    function refresh() {
      controls.disabled = !!pending || revision === undefined;
      submit.disabled = !!pending || conflict || !dirty();
      if (check) check.disabled = !!pending || conflict || dirty();
      guard.refresh();
    }
    function clear() {
      pending?.abort();
      pending = revision = baseline = undefined;
      saving = conflict = false;
      reload.hidden = confirm.hidden = true;
      form.reset();
      form.querySelector('[aria-invalid]')?.removeAttribute('aria-invalid');
      status.textContent = '';
      for (const text of form.querySelectorAll('[data-server-info]')) text.textContent = '';
      refresh();
    }
    async function request(changes) {
      if (pending) return false;
      const controller = pending = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 20000);
      saving = !!changes;
      reload.hidden = confirm.hidden = true;
      status.textContent = saving ? 'Сохраняем…' : 'Загружаем…';
      refresh();
      try {
        const result = await loadJSON(path, {
          signal:controller.signal, cache:'no-store',
          ...(changes && {method:'PUT', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({revision,...changes})}),
        });
        if (controller !== pending) return false;
        fill(result);
        revision = result.revision;
        baseline = JSON.stringify(read());
        conflict = false;
        status.textContent = changes ? 'Сохранено на сервере.' : '';
        return true;
      } catch (error) {
        if (controller !== pending) return false;
        if ([401,403].includes(error.status)) { dialog.close(); return false; }
        if (changes && controller.signal.aborted) {
          status.textContent = 'Сервер не подтвердил сохранение. Правки остались в форме. Проверьте сохранённую версию перед повтором.';
          reload.hidden = false;
          reload.textContent = 'Загрузить сохранённую версию';
          return false;
        }
        if (!changes) {
          status.textContent = conflict ? 'Не удалось загрузить новую версию. Ваши правки сохранены в форме.' :
            'Не удалось загрузить настройки. Повторите попытку.';
        } else if (error.status === 409) {
          conflict = true;
          status.textContent = 'Настройки изменились в другом окне. Скопируйте нужные правки перед загрузкой новой версии.';
        } else {
          status.textContent = error.status === 422 ? 'Проверьте значения и длину строк.' :
            'Не удалось сохранить. Проверьте подключение и повторите сохранение.';
        }
        reload.hidden = !!changes && !conflict;
        reload.textContent = conflict ? 'Загрузить сохранённую версию' : 'Повторить загрузку';
        return false;
      } finally {
        clearTimeout(timeout);
        if (controller === pending) {
          pending = undefined;
          saving = false;
          refresh();
        }
      }
    }
    async function save() {
      if (pending || conflict || !dirty() || !form.reportValidity()) return false;
      const changes = read();
      const issue = validate?.(changes);
      if (issue) {
        status.textContent = issue[1];
        byId(issue[0]).setAttribute('aria-invalid','true');
        byId(issue[0]).focus();
        return false;
      }
      return request(changes);
    }
    guard.register(form, {dirty, busy:() => saving, save});
    form.addEventListener('submit', event => { event.preventDefault(); void save(); });
    form.addEventListener('input', () => {
      form.querySelector('[aria-invalid]')?.removeAttribute('aria-invalid');
      if (!conflict) status.textContent = dirty() ? 'Есть несохранённые изменения.' : '';
      else { confirm.hidden = true; reload.hidden = false; }
      refresh();
    });
    check?.addEventListener('click', () => { if (!dirty()) void request(); });
    reload.addEventListener('click', () => {
      if (!dirty()) return void request();
      reload.hidden = true;
      confirm.hidden = false;
      keep.focus();
    });
    keep.addEventListener('click', () => {
      confirm.hidden = true;
      reload.hidden = false;
      reload.focus();
    });
    byId('settingsDiscard' + key).addEventListener('click', () => void request());
    document.addEventListener('mail-settings-section', event => {
      if (event.detail === section && revision === undefined) void request();
    });
    dialog.addEventListener('close', clear);
    window.addEventListener('pagehide', () => {
      if (dialog.open) dialog.close();
      clear();
    });
  }

  editor({
    key:'Learning', section:'hermes', container:'settingsHermes',
    title:'Фоновая обработка', button:'Сохранить режим',
    fields:`
      <p class="settings-help">Для изучения рабочих терминов Hermes передаёт фрагменты писем выбранной модели. Режим действует для всего ящика.</p>
      <label class="settings-row">Письма для анализа
        <select id="settingsLearningMode">
          <option value="new">Только новые</option>
          <option value="all">Новые и накопившиеся</option>
        </select>
      </label>
      <p data-server-info id="settingsLearningState"></p>
      <p class="settings-help">В режиме «Только новые» обрабатываются письма, полученные после переключения. Начатый запрос может завершиться. Изученные термины сохраняются. Ручной перевод и чат доступны в обоих режимах.</p>`,
    fill(data) {
      byId('settingsLearningMode').value = data.mode;
      byId('settingsLearningState').textContent = !data.enabled ? 'Фоновый анализ отключён на сервере. Сохранение его не включит.' :
        data.mode === 'new' ? 'Только новые с ' + date(data.since) : 'Сейчас учитывается и накопившаяся почта.';
    },
    read:() => ({mode:byId('settingsLearningMode').value}),
  });

  editor({
    key:'Profile', section:'hermes', container:'settingsHermes',
    title:'Рабочий профиль', button:'Сохранить профиль', validate:profileIssue,
    fields:`
      <p class="settings-help">Hermes учитывает эти сведения в рабочих запросах к выбранной модели. Указывайте только деловую информацию.</p>
      <label class="settings-row">Имя<input type="text" id="settingsProfileName" maxlength="160"></label>
      <label class="settings-row">Должность<input type="text" id="settingsProfileRole" maxlength="160"></label>
      <label class="settings-row">Задачи<textarea rows="3" id="settingsDuties"></textarea></label>
      <label class="settings-row">Предпочтения<textarea rows="3" id="settingsPreferences"></textarea></label>
      <p class="settings-help">Каждая задача или пожелание с новой строки. До 12 строк по 220 символов в каждом списке.</p>`,
    fill(data) {
      byId('settingsProfileName').value = data.name || '';
      byId('settingsProfileRole').value = data.role || '';
      byId('settingsDuties').value = data.duties.join('\n');
      byId('settingsPreferences').value = data.preferences.join('\n');
    },
    read:() => ({name:byId('settingsProfileName').value.trim() || null,
      role:byId('settingsProfileRole').value.trim() || null,
      duties:lines('settingsDuties'), preferences:lines('settingsPreferences')}),
  });

  editor({
    key:'Sync', section:'sync', container:'settingsSync',
    title:'Сервер и архив', button:'Сохранить параметры',
    fields:`
      <div class="settings-row"><span>Статус IMAP</span><span data-server-info id="settingsConnection"></span></div>
      <div class="settings-row"><span>Архив</span><span data-server-info id="settingsArchiveState"></span></div>
      <div class="settings-row"><span>Последняя проверка</span><span data-server-info id="settingsLastScan"></span></div>
      <button type="button" class="button" id="settingsCheckSync" data-check-sync>Обновить статус</button>
      <label class="settings-row"><span>Интервал проверки<small class="settings-help">Уведомления IMAP могут запустить обновление раньше.</small></span>
        <select id="settingsInterval"><option value="30">30 секунд</option><option value="60">1 минута</option><option value="120">2 минуты</option><option value="300">5 минут</option></select>
      </label>
      <label class="settings-row"><span>Ускоренная синхронизация<small class="settings-help">Если сервер IMAP поддерживает этот режим, запрашиваем только изменения. При расхождениях или отключении возвращаемся к обычной сверке.</small></span>
        <input type="checkbox" id="settingsIncrementalImap" role="switch">
      </label>
      <label class="settings-row"><span>Резерв места<small class="settings-help">Если свободного места меньше резерва, запись новых оригиналов приостановится. Сохранённые письма останутся в архиве.</small></span>
        <select id="settingsReserve"><option value="2">2 ГиБ</option><option value="5">5 ГиБ</option><option value="10">10 ГиБ</option></select>
      </label>
      <p class="settings-help">Действует для всего ящика на всех устройствах.</p>`,
    fill(data) {
      byId('settingsInterval').value = data.interval_seconds;
      byId('settingsReserve').value = data.reserve_gb;
      byId('settingsIncrementalImap').checked = data.incremental_imap !== false;
      byId('settingsConnection').textContent = data.connected ? 'Подключён' : 'Нет подключения';
      byId('settingsArchiveState').textContent = statuses[data.state] || 'Ожидание';
      byId('settingsLastScan').textContent = data.last_scan_at ? date(data.last_scan_at) : 'Ещё не выполнялась';
    },
    read:() => ({interval_seconds:Number(byId('settingsInterval').value), reserve_gb:Number(byId('settingsReserve').value),
      incremental_imap:byId('settingsIncrementalImap').checked}),
  });
})();
