(() => {
  // Route the header button through the existing cancel action. This preserves
  // save locks, focus restoration and the dialog's own cancellation result.
  for (const cancel of document.querySelectorAll('dialog [data-dialog-cancel]')) {
    const dialog = cancel.closest('dialog');
    const close = dialog.querySelector('.dialog-heading .dialog-close');
    close.addEventListener('click', () => {
      if (dialog.open && !cancel.closest('[hidden]')) cancel.click();
    });
  }
  const mast = document.querySelector('.mast');
  const search = document.getElementById('search');
  const toggle = document.getElementById('toggleFolderSearch');
  const searchLabel = document.getElementById('folderSearch');
  const phone = matchMedia('(max-width: 700px)');
  const paneNav = document.querySelector('.pane-nav');
  const listHeader = document.querySelector('.list-header');
  const foldersButton = paneNav.querySelector('[data-pane-target="folders"]');
  const readerButton = paneNav.querySelector('[data-pane-target="reader"]');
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
    if (event.isComposing || event.target.closest?.('.compose-card,[contenteditable=true],[role=textbox],textarea') ||
        document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return;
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
