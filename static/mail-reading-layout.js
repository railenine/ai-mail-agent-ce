(() => {
  const mast = document.querySelector('.mast');
  const search = document.getElementById('search');
  const toggle = document.getElementById('toggleFolderSearch');
  const searchLabel = document.getElementById('folderSearch');
  const phone = matchMedia('(max-width: 700px)');
  const paneNav = document.querySelector('.pane-nav');
  const listHeader = document.querySelector('.list-header');
  const foldersButton = paneNav.querySelector('[data-pane-target="folders"]');
  const readerButton = paneNav.querySelector('[data-pane-target="reader"]');
  const settings = document.getElementById('mailSettingsDialog');
  const settingsButton = document.getElementById('mailSettingsButton');
  const settingsStatus = document.getElementById('mailSettingsStatus');
  const searchOptions = [...settings.querySelectorAll('input[name="searchOpening"]')];
  const searchKey = 'mail.search.opening.v1';
  const nextSearch = 'Новый режим действует со следующего открытия письма из поиска.';
  const sessionOnly = 'Не удалось сохранить выбор в браузере. Он действует до перезагрузки страницы.';
  let searchOpening = 'thread';
  window.mailPreferences = {searchOpening: () => searchOpening};

  function restoreSearchOpening() {
    try {
      const saved = localStorage.getItem(searchKey);
      searchOpening = searchOptions.find(option => option.value === saved)?.value ?? 'thread';
      settingsStatus.textContent = 'Выбор сохраняется в этом браузере. ' + nextSearch;
    } catch {
      settingsStatus.textContent = sessionOnly;
    }
    for (const option of searchOptions) option.checked = option.value === searchOpening;
  }
  restoreSearchOpening();
  window.addEventListener('storage', event => {
    if (event.key === searchKey || event.key === null) restoreSearchOpening();
  });
  const tabs = settings.querySelector('.settings-tabs');
  const sections = [...settings.querySelectorAll('[data-settings-nav]')].map(tab => {
    const name = tab.dataset.settingsNav;
    const panel = settings.querySelector('[data-settings-section="' + name + '"]');
    tab.id = 'settingsTab-' + name;
    panel.id = 'settingsPanel-' + name;
    tab.setAttribute('aria-controls', panel.id);
    panel.setAttribute('aria-labelledby', tab.id);
    panel.tabIndex = 0;
    tab.addEventListener('click', () => selectSection(name));
    return {name, tab, panel};
  });
  function orientTabs() {
    tabs.setAttribute('aria-orientation', phone.matches ? 'horizontal' : 'vertical');
    if (settings.open) tabs.querySelector('[aria-selected=true]')?.scrollIntoView({block:'nearest', inline:'center'});
  }
  phone.addEventListener('change', orientTabs);
  function selectSection(name) {
    for (const item of sections) {
      const current = item.name === name;
      item.panel.hidden = !current;
      item.tab.setAttribute('aria-selected', String(current));
      item.tab.tabIndex = current ? 0 : -1;
      if (current) item.panel.scrollTop = 0;
    }
    if (!settings.open) settings.showModal();
    orientTabs();
    document.dispatchEvent(new CustomEvent('mail-settings-section', {detail: name}));
  }
  tabs.addEventListener('keydown', event => {
    const index = sections.findIndex(item => item.tab === event.target);
    if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
    const keys = phone.matches ? ['ArrowLeft', 'ArrowRight'] : ['ArrowUp', 'ArrowDown'];
    const size = sections.length;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? size - 1 :
      event.key === keys[0] ? (index + size - 1) % size : event.key === keys[1] ? (index + 1) % size : -1;
    if (next < 0) return;
    event.preventDefault();
    selectSection(sections[next].name);
    sections[next].tab.focus({preventScroll:true});
  });
  settingsButton.addEventListener('click', () => {
    for (const option of searchOptions) option.autofocus = option.checked;
    selectSection('search');
  });
  document.getElementById('mailSettingsClose').addEventListener('click', () => settings.close());
  settings.addEventListener('change', event => {
    if (!searchOptions.includes(event.target) || !event.target.checked) return;
    searchOpening = event.target.value;
    try {
      localStorage.setItem(searchKey, searchOpening);
      settingsStatus.textContent = 'Сохранено в этом браузере. ' + nextSearch;
    } catch {
      settingsStatus.textContent = sessionOnly;
    }
  });

  function placeNavigation() {
    if (phone.matches) {
      listHeader.prepend(foldersButton);
      listHeader.insertBefore(readerButton, listHeader.querySelector('.list-menu'));
    } else {
      paneNav.prepend(foldersButton);
      paneNav.append(readerButton);
    }
  }
  placeNavigation();
  phone.addEventListener('change', placeNavigation);
  function setSearch(open) {
    if (open && phone.matches && document.body.dataset.pane !== 'list') {
      document.querySelector('[data-pane-target="list"]').click();
    }
    mast.classList.toggle('is-searching', open);
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? 'Свернуть поле поиска' : 'Поиск писем');
    if (open) search.focus();
    else if (phone.matches) toggle.focus();
  }
  toggle.addEventListener('click', () => setSearch(!mast.classList.contains('is-searching')));
  document.addEventListener('keydown', event => {
    if (event.isComposing || document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return;
    // KeyF produces А on a Russian keyboard. Leave unshifted Find to the browser.
    const findKey = event.code === 'KeyF' || /^f$/i.test(event.key) || (!event.code && /^а$/i.test(event.key));
    if (!event.defaultPrevented && (event.ctrlKey || event.metaKey) && event.shiftKey && !event.altKey &&
        findKey && !searchLabel.hidden && !search.disabled) {
      event.preventDefault();
      setSearch(true);
      search.select();
    } else if (event.key === 'Escape' && phone.matches && mast.classList.contains('is-searching')) {
      setSearch(false);
    }
  });
  document.querySelectorAll('.panel-menu').forEach(menu => {
    const opener = menu.querySelector('summary');
    document.addEventListener('click', event => {
      if (menu.open && (!menu.contains(event.target) || event.target.closest('button'))) menu.open = false;
    });
    menu.addEventListener('keydown', event => {
      if (event.key !== 'Escape') return;
      menu.open = false;
      opener.focus();
    });
  });
  const shell = document.querySelector('.shell');
  const wide = matchMedia('(min-width: 1001px)');
  const dividers = [document.getElementById('treeDivider'), document.getElementById('listDivider')];
  const storageKey = 'mail.reading.columns.v1';
  const minTree = 152;
  const minList = 218;
  const minReader = 340;
  let preferred = null;
  let widths = [];
  try {
    const stored = JSON.parse(localStorage.getItem(storageKey));
    if (Array.isArray(stored) && stored.length === 2 && stored.every(n => Number.isFinite(n) && n > 0)) preferred = stored;
  } catch {}
  const clamp = (value, min, max) => Math.max(min, Math.min(value, max));
  function layout() {
    if (!wide.matches) return;
    const available = shell.clientWidth;
    const desired = preferred || [Math.round(available * 0.15), Math.round(available * 0.235)];
    widths[0] = clamp(desired[0], minTree, available - minReader - minList);
    widths[1] = clamp(desired[1], minList, available - minReader - widths[0]);
    shell.style.setProperty('--tree-width', widths[0] + 'px');
    shell.style.setProperty('--list-width', widths[1] + 'px');
    for (const [i, divider] of dividers.entries()) {
      divider.setAttribute('aria-valuemin', String(i ? minList : minTree));
      divider.setAttribute('aria-valuemax', String(available - minReader - widths[1 - i]));
      divider.setAttribute('aria-valuenow', String(widths[i]));
      divider.setAttribute('aria-valuetext', widths[i] + ' пикселей');
    }
  }
  function changeWidth(i, value) {
    preferred = [...widths];
    preferred[i] = clamp(value, i ? minList : minTree, shell.clientWidth - minReader - widths[1 - i]);
    layout();
  }
  function save() {
    try {
      if (preferred) localStorage.setItem(storageKey, JSON.stringify(preferred));
      else localStorage.removeItem(storageKey);
      return true;
    } catch { return false; }
  }
  document.getElementById('settingsResetWidths').addEventListener('click', () => {
    preferred = null;
    layout();
    const chatSaved = window.mailChatLayout.resetWidth();
    document.getElementById('settingsAppearanceStatus').textContent = save() && chatSaved
      ? 'Восстановлена стандартная ширина всех панелей.'
      : 'Ширина панелей сброшена до перезагрузки страницы. Браузер не сохранил изменения.';
  });
  for (const [i, divider] of dividers.entries()) {
    let drag;
    divider.addEventListener('pointerdown', event => {
      if (!wide.matches || event.button !== 0 || !event.isPrimary) return;
      drag = {id: event.pointerId, x: event.clientX, width: widths[i]};
      divider.setPointerCapture(event.pointerId);
      divider.setAttribute('data-dragging', '');
    });
    divider.addEventListener('pointermove', event => {
      if (drag?.id === event.pointerId) changeWidth(i, drag.width + event.clientX - drag.x);
    });
    divider.addEventListener('lostpointercapture', () => {
      if (!drag) return;
      drag = undefined;
      divider.removeAttribute('data-dragging');
      save();
    });
    divider.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const direction = event.key === 'ArrowLeft' ? -1 : 1;
      const value = event.key === 'Home' ? 0 : event.key === 'End' ? shell.clientWidth :
        widths[i] + direction * (event.shiftKey ? 48 : 12);
      changeWidth(i, value);
      save();
    });
    divider.addEventListener('dblclick', () => { preferred = null; layout(); save(); });
  }
  new ResizeObserver(layout).observe(shell);
  wide.addEventListener('change', layout);
  layout();
})();
