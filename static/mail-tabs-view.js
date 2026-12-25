'use strict';

window.createMailTabsView = function createMailTabsView({icon, action, personalTitle}) {
  const reader = document.getElementById('reader');
  const menu = document.querySelector('.list-menu');
  const statusLabels = {
    error: 'Ошибка или неизвестный результат отправки',
    draft: 'Черновик', sending: 'Отправляется', thinking: 'Hermes готовит ответ', ready: 'Ответ Hermes готов'
  };
  const symbols = {
    error: icon('warning'), draft: icon('draft'), sending: icon('send'), ready: icon('check'),
    thinking: '<picture><source media="(prefers-reduced-motion: reduce)" srcset="/static/hermes-core.svg">' +
      '<img src="/static/hermes-core-thinking.svg" alt=""></picture>'
  };
  const pin = '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24">' +
    '<path d="m15 3 6 6-3 1-4 5-1 5-9-9 5-1 5-4zM8 16l-5 5"/></svg>';
  const escape = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;').replaceAll('"', '&quot;');
  const source = t => t.source === 'imap' ? 'Сервер (IMAP)' : 'Архив';
  const locationLabel = t => [source(t), t.folder].filter(Boolean).join(' · ');
  const title = t => personalTitle?.(t.route) || t.title || 'Без темы';
  const isUnread = t => t.unread && model.settings?.tabsUnread !== false;
  const label = t => [title(t), locationLabel(t), t.pin && 'Закреплена', t.preview && 'Предпросмотр',
    isUnread(t) && 'Новое письмо', statusLabels[t.status]].filter(Boolean).join(' · ');
  const entry = key => model.tabs.find(t => t.key === key);
  const element = (tag, cls, html = '') => {
    const node = document.createElement(tag);
    node.className = cls;
    node.innerHTML = html;
    return node;
  };
  const strip = element('nav', 'mail-tab-strip',
    '<div class="mail-tab-track" role="tablist" aria-label="Переписки"></div>');
  const track = strip.firstElementChild;
  strip.setAttribute('aria-label', 'Открытые переписки');
  strip.hidden = true;
  reader.before(strip);

  const command = element('button', 'tab tab-list-command', icon('thread') + 'Открытые вкладки');
  command.id = 'openThreadTabs';
  menu.querySelector('.tabs').after(command);
  const counter = element('button', 'tab tab-counter', icon('thread') + '<span></span>');
  document.querySelector('.pane-nav').append(counter);
  for (const button of [command, counter]) {
    button.hidden = true;
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'dialog');
    button.addEventListener('click',showManager);
  }

  const popup = element('div', 'tab-popup');
  popup.popover = 'auto';
  popup.setAttribute('role', 'menu');
  popup.setAttribute('aria-label', 'Действия вкладки');
  const dialog = element('dialog', 'tab-manager',
    '<header><strong>Открытые вкладки</strong><button class="dialog-close" data-tab-action="dismiss" aria-label="Закрыть">' +
    icon('dismiss') + '</button></header>' +
    '<input type="search" aria-label="Поиск по вкладкам" placeholder="Найти вкладку" autofocus>' +
    '<div class="tab-results"></div><footer><button data-tab-action="compose">' + icon('pencil') +
    'Новое письмо</button><button data-tab-action="restore">Восстановить закрытую вкладку</button></footer>');
  dialog.id = 'mailTabManager';
  dialog.setAttribute('aria-label', 'Открытые вкладки');
  document.body.append(dialog);
  const search = dialog.querySelector('input');
  const results = dialog.querySelector('.tab-results');
  let model = {tabs: [], active: null, closed: [], visits: [], position: -1};
  let menuKey, dragKey, swipe, lastList;

  function badges(t) {
    const dot = isUnread(t) ? '<span class="thread-arrival" title="Новое письмо"></span>' : '';
    if (!Object.hasOwn(symbols, t.status)) return dot;
    return dot + '<span class="tab-badge" data-status="' + t.status + '" title="' + statusLabels[t.status] +
      '">' + symbols[t.status] + '</span>';
  }

  // Keep the same buttons during refresh, editing and double clicks.
  function render(next) {
    const previous = model.active;
    model = next;
    const {tabs, active, settings} = model;
    const enabled = settings?.tabsEnabled !== false;
    const wasHidden = strip.hidden;
    command.hidden = !enabled;
    counter.hidden = !enabled || !tabs.length;
    counter.lastElementChild.textContent = tabs.length;
    counter.setAttribute('aria-label', 'Открытые вкладки, ' + tabs.length);
    strip.hidden = counter.hidden || (tabs.length === 1 && settings?.tabsHideOne !== false);
    if (!enabled || !entry(menuKey)) hidePopup();
    if ((!enabled || (!tabs.length && !model.closed.length && !model.visits.length)) && dialog.open) dialog.close();
    const rows = new Map(Array.from(track.children, row => [row.dataset.key, row]));
    const fallback = entry(active) || tabs[0];
    const focused = track.contains(document.activeElement) && document.activeElement;
    tabs.forEach((t, i) => {
      const row = rows.get(t.key) || element('div', 'mail-tab',
        '<button role="tab" aria-controls="reader" aria-haspopup="menu"></button>' +
        '<button data-tab-action="close">' + icon('dismiss') + '</button>');
      rows.delete(t.key);
      row.dataset.key = t.key;
      row.dataset.pinned = !!t.pin;
      row.draggable = true;
      const button = row.firstElementChild;
      button.tabIndex = t === fallback ? 0 : -1;
      button.classList.toggle('preview', !!t.preview);
      button.setAttribute('aria-selected', t.key === active);
      const info = label(t);
      if (button.title !== info) {
        button.setAttribute('aria-label', info);
        button.title = info;
        button.innerHTML = (t.pin ? pin : icon(t.source === 'imap' ? 'refresh' : 'mail')) +
          '<span class="tab-name">' + escape(title(t)) + '</span>' + badges(t);
        row.lastElementChild.setAttribute('aria-label', 'Закрыть ' + title(t));
      }
      if (track.children[i] !== row) track.insertBefore(row, track.children[i] || null);
    });
    rows.forEach(row => row.remove());
    const selected = track.querySelector('[aria-selected=true]');
    if (focused && document.activeElement !== focused) {
      (focused.isConnected ? focused : selected || track.querySelector('[role=tab]'))?.focus({preventScroll: true});
    }
    if (selected && !strip.hidden && (wasHidden || previous !== active)) {
      const bounds = track.getBoundingClientRect();
      const row = selected.parentElement.getBoundingClientRect();
      if (row.left < bounds.left) track.scrollLeft += row.left - bounds.left;
      else if (row.right > bounds.right) track.scrollLeft += row.right - bounds.right;
    }
    if (dialog.open) drawList();
  }

  function drawList() {
    const {tabs, closed, visits, position} = model;
    const q = search.value.trim().toLowerCase();
    const matches = t => (title(t) + ' ' + t.title + ' ' + locationLabel(t)).toLowerCase().includes(q);
    const groups = [true, false].map(pinned => {
      const filtered = tabs.filter(t => !!t.pin === pinned && matches(t));
      if (!filtered.length) return '';
      return '<h3>' + (pinned ? 'Закреплённые' : 'Открытые') + '</h3>' + filtered.map(t =>
        '<div class="tab-result" data-key="' + escape(t.key) + '">' +
        '<button class="tab-choice" aria-current="' + (t.key === model.active) + '" aria-label="' +
        escape(label(t)) + '">' + badges(t) + '<span class="tab-caption">' + escape(title(t)) +
        '<small>' + escape(locationLabel(t)) + '</small></span></button>' +
        '<button data-tab-action="options" aria-label="Действия вкладки" aria-haspopup="menu">' +
        icon('more') + '</button></div>').join('');
    }).join('');
    const section = (name, items, kind) => {
      const buttons = items.map((t, i) => matches(t) ?
        '<button data-visit="' + kind + '" data-index="' + i + '" aria-current="' +
        (kind === 'history' && i === position) + '"><span class="tab-caption">' + escape(title(t)) +
        '<small>' + escape(locationLabel(t)) + '</small></span></button>' : '').filter(Boolean);
      if (kind === 'history') buttons.reverse();
      return '<details class="visit-list" data-kind="' + kind + '"><summary>' + name + ' · ' +
        buttons.length + '</summary>' + (buttons.join('') || '<p>Нет записей</p>') + '</details>';
    };
    const html = (groups || '<p>' + (q ? 'Подходящих вкладок нет' : 'Нет открытых вкладок') + '</p>') +
      '<div class="history-steps"><button data-step="-1"' + (position < 1 ? ' disabled' : '') +
      '>← Назад</button><button data-step="1"' + (position >= visits.length - 1 ? ' disabled' : '') +
      '>Вперёд →</button></div>' + section('Недавно закрытые', closed, 'closed') +
      section('История переходов', visits, 'history');
    dialog.querySelector('[data-tab-action=restore]').disabled = !closed.length;
    if (html === lastList) return;
    lastList = html;
    const opened = Array.from(results.querySelectorAll('details[open]'), n => n.dataset.kind);
    const focus = document.activeElement.closest('.tab-result');
    const focused = results.contains(document.activeElement);
    const offset = results.scrollTop;
    results.innerHTML = html;
    for (const section of results.querySelectorAll('details')) section.open = opened.includes(section.dataset.kind);
    if (focused) {
      const row = Array.from(results.querySelectorAll('.tab-result')).find(r => r.dataset.key === focus?.dataset.key);
      (row?.querySelector('[data-tab-action=options]') || search).focus({preventScroll: true});
    }
    results.scrollTop = offset;
  }
  search.addEventListener('input', () => { drawList(); results.scrollTop = 0; });
  function showManager() {
    if (menu.open) {
      menu.open = false;
      menu.querySelector('summary').focus();
    }
    hidePopup();
    for (const section of results.querySelectorAll('details[open]')) section.open = false;
    search.value = '';
    lastList = null;
    drawList();
    search.autofocus = !matchMedia('(max-width: 700px)').matches;
    dialog.showModal();
    results.scrollTop = 0;
  }
  function hidePopup() {
    if (popup.matches(':popover-open')) popup.hidePopover();
  }
  function showMenu(key, anchor, x, y) {
    hidePopup();
    const t = entry(key);
    if (!t) return;
    menuKey = key;
    const {tabs} = model;
    const index = tabs.indexOf(t);
    const sameGroup = i => tabs[i] && !!tabs[i].pin === !!t.pin;
    const items = [
      ...(t.preview ? [['keep', 'Оставить открытой']] : []),
      ['pin', t.pin ? 'Открепить' : 'Закрепить'],
      ['left', 'Сдвинуть влево', !sameGroup(index - 1)],
      ['right', 'Сдвинуть вправо', !sameGroup(index + 1)],
      ['close', 'Закрыть'],
      ['others', 'Закрыть остальные', !tabs.some(other => other !== t && !other.pin)],
      ['after', 'Закрыть вкладки справа', !tabs.some((other, i) => i > index && !other.pin)],
      ['all', tabs.some(other => other.pin) ? 'Закрыть незакреплённые' : 'Закрыть все',
        !tabs.some(other => !other.pin)],
      ['restore', 'Восстановить закрытую вкладку', !model.closed.length]
    ];
    popup.innerHTML = items.map(([name, text, disabled]) =>
      '<button role="menuitem" data-tab-action="' + name + '"' + (disabled ? ' disabled' : '') +
      '>' + text + '</button>').join('');
    (dialog.open ? dialog : document.body).append(popup);
    anchor.focus({preventScroll: true});
    const rect = anchor.getBoundingClientRect();
    popup.showPopover();
    popup.style.left = Math.max(6, Math.min(x ?? rect.left, innerWidth - popup.offsetWidth - 6)) + 'px';
    popup.style.top = Math.max(6, Math.min(y ?? rect.bottom, innerHeight - popup.offsetHeight - 6)) + 'px';
    popup.querySelector('button:enabled').focus({preventScroll: true});
  }

  popup.addEventListener('click', e => {
    const button = e.target.closest('button');
    if (!button) return;
    const name = button.dataset.tabAction;
    hidePopup();
    if (dialog.open && name === 'restore') dialog.close();
    action(name, menuKey);
  });
  popup.onkeydown = e => {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const items = Array.from(popup.querySelectorAll('button:enabled'));
    const i = items.indexOf(document.activeElement);
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 :
      (i + items.length + (e.key === 'ArrowDown' ? 1 : -1)) % items.length;
    items[next].focus();
  };
  dialog.addEventListener('click', e => {
    if (popup.contains(e.target)) return;
    const button = e.target.closest('button');
    if (!button) return;
    const key = button.closest('.tab-result')?.dataset.key;
    const {tabAction, step, visit, index} = button.dataset;
    if (tabAction === 'options') return showMenu(key, button);
    dialog.close();
    if (tabAction === 'dismiss') return;
    if (step) return action('step', null, Number(step));
    if (visit) return action(visit, null, Number(index));
    action(tabAction || 'activate', key);
  });
  dialog.onkeydown = e => {
    e.stopPropagation();
    if (e.key === 'Enter' && e.target === search) {
      e.preventDefault();
      results.querySelector('.tab-choice')?.click();
    }
  };
  results.onpointerdown = e => {
    swipe = null;
    const row = e.target.closest('.tab-result');
    if (row && e.pointerType === 'touch') swipe = {x: e.clientX, y: e.clientY, key: row.dataset.key};
  };
  results.onpointercancel = () => { swipe = null; };
  results.onpointerup = e => {
    if (swipe && Math.abs(e.clientX - swipe.x) > 75 && Math.abs(e.clientY - swipe.y) < 40) {
      // Consume the tap synthesized after the swipe, even if the row has gone away.
      const stop = event => { event.stopPropagation(); event.preventDefault(); };
      dialog.addEventListener('click', stop, {capture: true, once: true});
      setTimeout(() => dialog.removeEventListener('click', stop, true), 350);
      action('close', swipe.key);
    }
    swipe = null;
  };

  const rowKey = e => e.target.closest('.mail-tab')?.dataset.key;
  track.addEventListener('click', e => {
    const key = rowKey(e);
    if (key) action(e.target.closest('[data-tab-action=close]') ? 'close' : 'activate', key);
  });
  track.ondblclick = e => {
    if (e.target.closest('[role=tab]') && entry(rowKey(e))?.preview) action('keep', rowKey(e));
  };
  track.onauxclick = e => {
    if (e.button !== 1 || !rowKey(e)) return;
    e.preventDefault();
    action('close', rowKey(e));
  };
  track.oncontextmenu = e => {
    if (!rowKey(e)) return;
    e.preventDefault();
    showMenu(rowKey(e), e.target.closest('.mail-tab').firstElementChild, e.clientX, e.clientY);
  };
  track.onkeydown = e => {
    const key = rowKey(e);
    if (!key || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
      e.preventDefault();
      return showMenu(key, e.target);
    }
    if (e.key === 'Delete') {
      e.preventDefault();
      return action('close', key);
    }
    if (!['Home', 'End', 'ArrowLeft', 'ArrowRight'].includes(e.key)) return;
    e.preventDefault();
    const {tabs} = model;
    const i = tabs.indexOf(entry(key));
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 :
      (i + tabs.length + (e.key === 'ArrowRight' ? 1 : -1)) % tabs.length;
    track.children[next].firstElementChild.focus();
    action('activate', tabs[next].key);
  };
  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || !e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || command.hidden ||
        !['ArrowLeft', 'ArrowRight'].includes(e.key) || e.target.isContentEditable ||
        e.target.closest('input,textarea,select,[role=textbox]') || document.querySelector('dialog[open]')) return;
    const step = e.key === 'ArrowLeft' ? -1 : 1;
    if (model.visits[model.position + step]) {
      e.preventDefault();
      action('step', null, step);
    }
  });
  track.addEventListener('wheel', e => {
    if (!e.ctrlKey && e.deltaY && track.scrollWidth > track.clientWidth) {
      e.preventDefault();
      track.scrollLeft += e.deltaY;
    }
  }, {passive: false});
  track.ondragstart = e => {
    dragKey = rowKey(e);
    if (!dragKey) return;
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('application/x-mail-tab', 'move');
  };
  track.ondragover = e => {
    if (!dragKey || !rowKey(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
  };
  track.ondragend = () => { dragKey = null; };
  track.ondrop = e => {
    if (!dragKey) return;
    e.preventDefault();
    const dest = rowKey(e);
    if (dest && dragKey !== dest) action('move', dragKey, dest);
    dragKey = null;
  };

  // Reader contents may be replaced by a background mail refresh while an
  // unavailable tab is selected. Keep its recovery actions until navigation.
  const box = element('section', 'tab-unavailable');
  box.id = 'mailTabUnavailable';
  box.setAttribute('role', 'status');
  const observer = new MutationObserver(() => {
    if (box.parentElement !== reader) reader.prepend(box);
  });
  function unavailable(heading, detail, options = []) {
    const h = element('h2', 'tab-unavailable-title');
    h.textContent = heading;
    const p = document.createElement('p');
    p.textContent = detail;
    box.replaceChildren(h, p);
    for (const {label, run} of options) {
      const button = element('button', 'button');
      button.type = 'button';
      button.textContent = label;
      button.addEventListener('click',run);
      box.append(button);
    }
    reader.prepend(box);
    observer.observe(reader, {childList: true});
    box.querySelector('button')?.focus({preventScroll: true});
  }
  function clearUnavailable() {
    observer.disconnect();
    box.remove();
  }
  return {render, showManager, unavailable, clearUnavailable};
};
