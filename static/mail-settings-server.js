(() => {
  const byId = id => document.getElementById(id);
  const dialog = byId('mailSettingsDialog');
  const {loadJSON} = window.mailSettingsWorkspace;
  const lines = id => byId(id).value.split('\n').map(s => s.trim()).filter(Boolean);
  const statuses = {ready:'Обновлён', error:'Ошибка синхронизации', starting:'Синхронизация',
    disabled:'Фоновое обновление отключено на сервере',folder_conflict:'Есть конфликт папок'};
  const date = value => new Date(value).toLocaleString('ru-RU', {dateStyle:'short',timeStyle:'short'});
  // Independent saves keep profile edits separate from mailbox-wide preferences.
  function editor({section, key, container, title, button, fields, fill, read}) {
    const form = document.createElement('form');
    form.className = 'settings-editor';
    form.autocomplete = 'off';
    form.innerHTML = `<h4>${title}</h4>
      <fieldset disabled>${fields}
        <button id="settingsSave${key}" class="button primary" type="submit">${button}</button>
      </fieldset>
      <div role="status" class="settings-status"></div>`;
    byId(container).append(form);
    const controls = form.querySelector('fieldset');
    const status = form.querySelector('[role=status]');
    const path = '/api/workspace/settings/' + key.toLowerCase();
    let revision, pending;
    function clear() {
      pending?.abort();
      pending = revision = undefined;
      form.reset();
      controls.disabled = true;
      status.textContent = '';
      for (const text of form.querySelectorAll('[data-server-info]')) text.textContent = '';
    }
    async function request(changes) {
      if (pending) return;
      const controller = pending = new AbortController();
      controls.disabled = true;
      status.textContent = changes ? 'Сохраняем…' : 'Загружаем…';
      try {
        const result = await loadJSON(path, {
          signal:controller.signal, cache:'no-store',
          ...(changes && {method:'PUT', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({revision,...changes})}),
        });
        if (controller !== pending) return;
        fill(result);
        revision = result.revision;
        status.textContent = changes ? 'Сохранено на сервере.' : '';
      } catch (error) {
        if (controller !== pending) return;
        if ([401,403].includes(error.status)) { dialog.close(); return; }
        status.textContent = error.status === 409 ? 'Изменено в другом окне. Скопируйте правки и откройте настройки заново.' :
          error.status === 422 ? 'Проверьте значения и длину строк.' :
            changes ? 'Не удалось сохранить. Повторите попытку.' : 'Настройки недоступны. Откройте раздел ещё раз.';
      } finally {
        if (controller === pending) {
          pending = undefined;
          controls.disabled = revision === undefined;
        }
      }
    }
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (revision !== undefined) request(read());
    });
    form.addEventListener('input', () => { status.textContent = ''; });
    document.addEventListener('mail-settings-section', event => {
      if (event.detail === section && revision === undefined) request();
    });
    dialog.addEventListener('close', clear);
    window.addEventListener('pagehide', () => {
      if (dialog.open) dialog.close();
      clear();
    });
  }

  editor({
    key:'Learning', section:'hermes', container:'settingsHermes',
    title:'Фоновый анализ', button:'Сохранить режим',
    fields:`
      <p class="settings-help">Для изучения рабочих терминов Hermes передаёт фрагменты писем выбранной модели. Режим действует для всего ящика.</p>
      <label class="settings-row">Какие письма изучать
        <select id="settingsLearningMode">
          <option value="new">Только новые</option>
          <option value="all">Также разобрать накопившуюся почту</option>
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
    title:'Рабочий профиль', button:'Сохранить профиль',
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
      <p data-server-info id="settingsConnection"></p>
      <p class="settings-help" data-server-info id="settingsLastScan"></p>
      <label class="settings-row"><span>Проверять почту<small class="settings-help">Уведомления IMAP могут запустить обновление раньше.</small></span>
        <select id="settingsInterval"><option value="30">Каждые 30 с</option><option value="60">Каждую минуту</option><option value="120">Раз в 2 мин</option><option value="300">Раз в 5 мин</option></select>
      </label>
      <label class="settings-row"><span>Ускоренная синхронизация<small class="settings-help">Если сервер IMAP поддерживает этот режим, запрашиваем только изменения. При расхождениях или отключении возвращаемся к обычной сверке.</small></span>
        <input type="checkbox" id="settingsIncrementalImap" role="switch">
      </label>
      <label class="settings-row"><span>Резерв места на VPS<small class="settings-help">Если свободного места меньше резерва, запись новых оригиналов приостановится. Сохранённые письма останутся в архиве.</small></span>
        <select id="settingsReserve"><option value="2">2 ГиБ</option><option value="5">5 ГиБ</option><option value="10">10 ГиБ</option></select>
      </label>
      <p class="settings-help">Действует для всего ящика на всех устройствах.</p>`,
    fill(data) {
      byId('settingsInterval').value = data.interval_seconds;
      byId('settingsReserve').value = data.reserve_gb;
      byId('settingsIncrementalImap').checked = data.incremental_imap !== false;
      byId('settingsConnection').textContent = data.connected ? 'IMAP подключён' : 'Нет подключения к IMAP';
      byId('settingsLastScan').textContent = 'Архив · ' + (statuses[data.state] || 'Ожидание') +
        (data.last_scan_at ? ' · Проверка ' + date(data.last_scan_at) : '');
    },
    read:() => ({interval_seconds:Number(byId('settingsInterval').value), reserve_gb:Number(byId('settingsReserve').value),
      incremental_imap:byId('settingsIncrementalImap').checked}),
  });
})();
