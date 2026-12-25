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
    if (field.type === 'checkbox') field.checked = value === null || value === undefined ? fallback : value === '1';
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
  byId('settingsSearch').innerHTML = `
    <label class="settings-row"><span>Где искать по умолчанию<small class="settings-help">Для следующего поиска в этом браузере.</small></span>
      <select id="defaultSearchScope"><option value="folder">Текущая папка</option><option value="archive">Весь архив</option><option value="imap">Сервер (IMAP)</option></select>
    </label>`;
  local('defaultSearchScope','folder',ui.setScope);
  byId('settingsReading').innerHTML = `
    <label class="settings-row">Сворачивать цитаты<input type="checkbox" id="settingsCollapseQuotes"></label>
    <label class="settings-row">Сворачивать подписи<input type="checkbox" id="settingsCollapseSignatures"></label>
    <label class="settings-row"><span>Загружать внешние изображения автоматически
      <small class="settings-help">Отправитель может узнать об открытии письма. Если отключить, загрузку можно разрешить для отдельного письма.</small>
    </span><input type="checkbox" id="settingsAutoImages"></label>
    <div class="settings-status" role="status" id="settingsImagesStatus"></div>
    <p class="settings-help">Настройки чтения сохраняются в этом браузере.</p>`;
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
