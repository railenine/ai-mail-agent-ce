(() => {
  const ui = window.mailSettingsWorkspace;
  const byId = id => document.getElementById(id);
  const opening = byId('searchOpening');
  const searchKey = 'mail.search.opening.v1';
  const notice = byId('mailSettingsStatus');
  const sessionOnly = 'Не удалось сохранить выбор в браузере. Он действует до перезагрузки страницы.';
  function restoreOpening() {
    try {
      const value = localStorage.getItem(searchKey);
      opening.value = [...opening.options].some(o => o.value === value) ? value : 'thread';
      notice.textContent = 'Выбор сохраняется в этом браузере.';
    } catch { notice.textContent = sessionOnly; }
  }
  restoreOpening();
  window.mailPreferences = {searchOpening:() => opening.value};
  window.addEventListener('storage', event => {
    if (event.key === searchKey || event.key === null) restoreOpening();
  });
  opening.addEventListener('change', () => {
    try {
      localStorage.setItem(searchKey, opening.value);
      notice.textContent = 'Сохранено в этом браузере. Действует со следующего открытия письма из поиска.';
    } catch { notice.textContent = sessionOnly; }
  });
  const local = (id, fallback, apply) => {
    const field = byId(id);
    const key = 'mail.' + id + '.v1';
    let value;
    try { value = localStorage.getItem(key); } catch {}
    if (field.type === 'checkbox') field.checked = value === '0' ? false : value === '1' ? true : fallback;
    else field.value = [...field.options].some(option => option.value === value) ? value : fallback;
    const read = () => field.type === 'checkbox' ? field.checked : field.value;
    apply(read());
    const status = document.createElement('div');
    status.className = 'settings-status';
    status.setAttribute('role','status');
    field.closest('label').after(status);
    field.addEventListener('change', () => {
      apply(read());
      try {
        localStorage.setItem(key, field.type === 'checkbox' ? Number(field.checked) : field.value);
        status.textContent = '';
      } catch { status.textContent = 'Действует до перезагрузки. Хранилище браузера недоступно.'; }
    });
  };
  const tabs = byId('settingsTabs');
  tabs.innerHTML = `
    <label class="settings-row">Использовать вкладки<input type="checkbox" id="tabsEnabled"></label>
    <label class="settings-row">Открывать переписку
      <select id="tabsTarget"><option value="current">В текущей вкладке</option><option value="new">В новой вкладке</option></select>
    </label>
    <label class="settings-row"><span>Предварительный просмотр
      <small class="settings-help">В текущей вкладке один клик заменяет предыдущий просмотр. Двойной клик оставляет вкладку открытой.</small>
    </span><input type="checkbox" id="tabsPreview"></label>
    <label class="settings-row">Восстанавливать вкладки после перезагрузки<input type="checkbox" id="tabsRestore"></label>
    <label class="settings-row"><span>Переходить в новую вкладку
      <small class="settings-help">Отключите, чтобы открывать новые вкладки в фоне.</small>
    </span><input type="checkbox" id="tabsActivate"></label>
    <label class="settings-row">Отмечать новые ответы<input type="checkbox" id="tabsUnread"></label>
    <label class="settings-row">Скрывать панель с одной вкладкой<input type="checkbox" id="tabsHideOne"></label>
    <p class="settings-help">Настройки вкладок сохраняются в этом браузере.</p>`;
  const tabPreferences = {};
  const tabFields = tabs.querySelectorAll('input, select');
  for (const {id} of tabFields) {
    local(id, id === 'tabsTarget' ? 'current' : true, value => { tabPreferences[id] = value; });
  }
  window.mailTabSettings = () => ({...tabPreferences});
  function applyTabPreferences() {
    for (const field of tabFields) field.disabled = field.id !== 'tabsEnabled' && !tabPreferences.tabsEnabled;
    window.dispatchEvent(new Event('mail-tab-settings'));
  }
  tabs.addEventListener('change', applyTabPreferences);
  applyTabPreferences();
  byId('settingsSearch').innerHTML = `
    <label class="settings-row"><span>Где искать по умолчанию<small class="settings-help">Для следующего поиска в этом браузере.</small></span>
      <select id="defaultSearchScope"><option value="folder">Текущая папка</option><option value="archive">Весь архив</option><option value="imap">Сервер (IMAP)</option></select>
    </label>`;
  local('defaultSearchScope','folder',ui.setScope);
  byId('settingsReading').innerHTML = `
    <label class="settings-row"><span>Уточнять, применять ли действие ко всей переписке
      <small class="settings-help">По умолчанию меняются только выбранные письма.</small>
    </span><input type="checkbox" id="settingsAskScope"></label>
    <label class="settings-row"><span>Подтверждать удаление в открытом письме
      <small class="settings-help">Показывать окно выбора писем и места удаления.</small>
    </span><input type="checkbox" id="settingsConfirmDeleteMessage"></label>
    <label class="settings-row"><span>Подтверждать удаление из меню ветки
      <small class="settings-help">Без подтверждения удаляется только письмо, показанное в строке списка.</small>
    </span><input type="checkbox" id="settingsConfirmDeleteList"></label>
    <p class="settings-help" id="deleteScopeHelp">Без подтверждения письмо удаляется только из текущего источника. В архиве оно попадёт в корзину архива, на IMAP сохранится архивная копия. Для нескольких писем всегда появится окно выбора.</p>
    <label class="settings-row">Сворачивать цитаты<input type="checkbox" id="settingsCollapseQuotes"></label>
    <label class="settings-row">Сворачивать подписи<input type="checkbox" id="settingsCollapseSignatures"></label>
    <label class="settings-row"><span>Загружать внешние изображения автоматически
      <small class="settings-help">Отправитель может узнать об открытии письма. Если отключить, загрузку можно разрешить для отдельного письма.</small>
    </span><input type="checkbox" id="settingsAutoImages"></label>
    <div class="settings-status" role="status" id="settingsImagesStatus"></div>
    <p class="settings-help">Настройки чтения сохраняются в этом браузере.</p>`;
  local('settingsAskScope',false,()=>{});
  const confirmations = {message:true, list:true};
  for (const [source, id] of Object.entries({message:'settingsConfirmDeleteMessage', list:'settingsConfirmDeleteList'})) {
    byId(id).setAttribute('aria-describedby', 'deleteScopeHelp');
    local(id, true, checked => { confirmations[source] = checked; });
  }
  window.MailDeletePreferences = {confirm: source => confirmations[source] !== false};
  local('settingsCollapseQuotes',true,value => ui.setCollapse('quotes',value));
  local('settingsCollapseSignatures',true,value => ui.setCollapse('signatures',value));
  const images = byId('settingsAutoImages');
  images.checked = ui.autoImages;
  images.addEventListener('change', () => {
    byId('settingsImagesStatus').textContent = ui.setAutoImages(images.checked) ? '' : 'Не удалось сохранить выбор в браузере.';
    images.checked = ui.autoImages;
  });

  byId('settingsFolders').innerHTML = `
    <label class="settings-row">Папка<select id="settingsRuleFolder"></select></label>
    <div class="settings-row"><span>Группировка писем</span><button type="button" class="button" id="settingsEditThreading">Формирование веток</button></div>
    <p class="settings-help" id="settingsFoldersHelp"></p>
    <div class="settings-row"><span>Для всего ящика<small class="settings-help">Распределение входящей почты по папкам.</small></span><button type="button" class="button" id="settingsEditFiling">Автоперенос писем</button></div>`;
  const folder = byId('settingsRuleFolder');
  const threading = byId('settingsEditThreading');
  const filing = byId('settingsEditFiling');
  let targets = [];
  const selectedFolder = () => targets.find(t => t.key === folder.value);
  threading.addEventListener('click', () => selectedFolder()?.threading());
  filing.addEventListener('click', () => {
    const tab = document.querySelector('[data-settings-nav="filing"]');
    tab.click();
    if (tab.getClientRects().length) tab.focus({preventScroll:true});
  });
  function updateActions() {
    const item = selectedFolder();
    folder.disabled = !item;
    threading.disabled = !item;
    byId('settingsFoldersHelp').textContent = !item ? 'Список папок пока недоступен.' : '';
  }
  function populate(keep) {
    const previous = keep && folder.value;
    const groups = new Map();
    targets = ui.ruleFolders();
    for (const item of targets) {
      if (!groups.has(item.group)) groups.set(item.group, Object.assign(document.createElement('optgroup'), {label:item.group}));
      groups.get(item.group).append(new Option(item.label, item.key, false, item.selected));
    }
    folder.replaceChildren(...groups.values());
    if (targets.some(t => t.key === previous)) folder.value = previous;
    updateActions();
  }
  folder.addEventListener('change', updateActions);
  document.addEventListener('mail-settings-section', event => { if (event.detail === 'folders') populate(false); });
  document.addEventListener('mail-rule-folders', () => {
    if (byId('mailSettingsDialog').open && !folder.closest('section').hidden) populate(true);
  });
})();
