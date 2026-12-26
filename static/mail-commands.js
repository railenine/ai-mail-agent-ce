// D6 quick actions. The workspace owns mail access, read state and navigation.
(() => {
  'use strict';
  const sizes = [14, 16, 18, 20, 24];
  const sizeKey = 'mail.readingSize';
  const meta = message => [message.sender, message.date].filter(Boolean).join(' · ');
  function node(tag, className = '', text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text != null) element.textContent = text;
    return element;
  }
  function button(label, action, className = 'button') {
    const element = node('button', className, label);
    element.type = 'button';
    element.addEventListener('click', action);
    return element;
  }
  function choice(caption, options, value) {
    const label = node('label', '', caption);
    const select = node('select');
    options.forEach(([key, text]) => select.add(new Option(text, key)));
    select.value = String(value);
    label.append(select);
    return {label, select};
  }

  // Only copy the already rendered letter. Import into an inert document first:
  // a preview must not reissue requests for pixels, images or framed content.
  function letter(message, printing = false) {
    const result = node('div', 'mc-letter');
    if (!(message.body instanceof Node)) {
      result.append(node('div', 'letter-body', message.body || 'Нет текста письма'));
      return result;
    }
    const template = document.createElement('template');
    const fragment = template.content;
    fragment.append(fragment.ownerDocument.importNode(message.body, true));
    fragment.querySelectorAll('script,style,link,iframe,object,embed,form,input,select,textarea,video,audio,source,svg,.mail-controls,.mail-photo-tools,[data-mail-letter-meta]').forEach(n => n.remove());
    fragment.querySelectorAll('button').forEach(n => n.replaceWith(...n.querySelectorAll('img')));
    fragment.querySelectorAll('img').forEach(img => {
      if (!/^(blob:|data:image\/)/i.test(img.getAttribute('src') || '')) img.replaceWith(img.alt || '');
    });
    for (const n of fragment.querySelectorAll('*')) {
      for (const attr of [...n.attributes]) {
        if (!['class','dir','lang','alt','rowspan','colspan','open'].includes(attr.name) &&
            !(n.localName === 'img' && attr.name === 'src')) n.removeAttribute(attr.name);
      }
      if (printing && n.localName === 'details') n.open = true;
    }
    result.append(fragment);
    return result;
  }

  function tableText(table) {
    const cell = td => {
      const value = td.textContent.replace(/\s+/g, ' ').trim();
      // Keep pasted mail data from becoming a formula in a spreadsheet.
      return /^[=+@-]/.test(value) && !/^[+-]\d+([.,]\d+)?$/.test(value) ? "'" + value : value;
    };
    return Array.from(table.rows, row => Array.from(row.cells, cell).join('\t')).join('\n');
  }

  window.createMailCommands = function (host) {
    // Keep both account choices legible even beside all six header actions.
    const server = document.querySelector('#sourcePicker option[value=server]');
    if (server) {
      const narrow = matchMedia('(max-width: 470px)');
      const full = server.label;
      const update = () => { server.label = narrow.matches ? 'IMAP' : full; };
      narrow.addEventListener('change', update);
      update();
    }
    let request;
    let size = 16;
    try {
      const stored = Number(localStorage.getItem(sizeKey));
      if (sizes.includes(stored)) size = stored;
    } catch { /* Storage can be disabled. */ }
    const setSize = () => document.documentElement.style.setProperty('--mc-size', size + 'px');
    setSize();

    const dialog = node('dialog');
    dialog.id = 'mailCommandsDialog';
    dialog.setAttribute('aria-labelledby', 'mcTitle');
    document.body.append(dialog);

    function close() {
      request?.abort();
      request = null;
      if (dialog.open) dialog.close();
      dialog.replaceChildren();
    }
    function clearPrint() {
      document.body.classList.remove('mc-printing');
      document.getElementById('mc-print')?.remove();
    }
    function clear() {
      close();
      clearPrint();
    }
    dialog.addEventListener('close', () => { if (!dialog.open) close(); });
    window.addEventListener('pagehide', clear);
    window.addEventListener('afterprint', clearPrint);

    function show(title, content, primary, run) {
      request?.abort();
      request = new AbortController();
      const form = node('div', 'form');
      const heading = node('header', 'dialog-heading');
      const caption = node('h2', '', title);
      caption.id = 'mcTitle';
      const cross = button('', close, 'dialog-close');
      cross.title = 'Закрыть';
      cross.setAttribute('aria-label', cross.title);
      heading.append(caption, cross);
      const main = node('div', 'mc-content');
      main.append(...content);
      form.append(heading, main);
      if (run) {
        const footer = node('footer');
        footer.append(button('Закрыть', close), button(primary, run, 'button primary'));
        form.append(footer);
      }
      dialog.replaceChildren(form);
      const focus = main.querySelector('input,select,textarea') || cross;
      focus.autofocus = true;
      if (!dialog.open) dialog.showModal();
      dialog.scrollTop = 0;
      focus.focus({preventScroll:true});
      return request.signal;
    }

    async function copy(value) {
      const signal = request.signal;
      try {
        await navigator.clipboard.writeText(value);
      } catch {
        if (signal.aborted) return;
        const field = node('textarea');
        field.value = value;
        field.rows = 6;
        field.readOnly = true;
        field.setAttribute('aria-label', 'Текст для копирования');
        show('Скопируйте текст', [field]);
        field.select();
        return;
      }
      if (signal.aborted) return;
      close();
      host.toast('Скопировано');
    }

    function copyTable(tables) {
      if (tables.length === 1) return copy(tableText(tables[0]));
      const {select, label} = choice('Таблица', tables.map((table, i) => [
        i, (i + 1) + '. ' + (table.rows[0]?.textContent || '').trim().slice(0, 64),
      ]), 0);
      show('Скопировать таблицу', [label], 'Скопировать', () => copy(tableText(tables[select.value])));
    }

    function sizeDialog() {
      const {select, label} = choice('Размер', sizes.map(n => [n, n + ' px']), size);
      const sample = node('p', 'mc-sample', 'Добрый день! Спасибо за письмо.');
      const update = () => { sample.style.fontSize = select.value + 'px'; };
      select.addEventListener('change', update);
      update();
      show('Размер текста письма', [label, sample], 'Применить', () => {
        if (sizes.includes(Number(select.value))) {
          size = Number(select.value);
          setSize();
          try { localStorage.setItem(sizeKey, String(size)); } catch { /* Current page only. */ }
        }
        close();
      });
    }

    function preview(ctx) {
      const list = ctx.messages;
      const title = node('h3', '', ctx.subject);
      const info = node('small');
      const body = node('div', 'mc-preview');
      const {select, label} = choice('Письмо', list.map((m, i) => [i, meta(m)]), Math.max(0, list.indexOf(ctx.selected)));
      const content = [title, list.length > 1 ? label : info, body];
      if (ctx.partial) content.push(node('small', '', 'Показана только загруженная часть переписки.'));
      const signal = show('Быстрый просмотр', content, 'Открыть письмо', () => {
        const message = list[select.value];
        close();
        host.open(ctx, message);
      });
      const update = async () => {
        const message = list[select.value];
        info.textContent = meta(message);
        if (message.body != null) return body.replaceChildren(letter(message));
        body.textContent = 'Загружаем письмо…';
        try {
          const loaded = await host.printable(ctx, message, signal);
          if (!signal.aborted && list[select.value] === message) body.replaceChildren(letter(loaded.selected));
        } catch {
          if (!signal.aborted && list[select.value] === message) body.textContent = 'Не удалось загрузить письмо.';
        }
      };
      select.addEventListener('change', update);
      update();
    }

    async function peek(row) {
      const status = node('p', '', 'Загружаем письмо…');
      status.setAttribute('role', 'status');
      const signal = show('Быстрый просмотр', [status]);
      try {
        const ctx = await host.preview(row, signal);
        if (signal.aborted) return;
        if (ctx?.messages?.length) preview(ctx);
        else status.textContent = 'Письмо недоступно.';
      } catch {
        if (!signal.aborted) status.textContent = 'Не удалось загрузить письмо. Повторите попытку.';
      }
    }

    function printMail(subject, messages) {
      clearPrint();
      const root = node('main');
      root.id = 'mc-print';
      root.append(node('h1', '', subject));
      for (const message of messages) {
        const article = node('article');
        article.append(node('h2', '', message.sender), node('p', '', message.date));
        if (message.to) article.append(node('p', '', 'Кому · ' + message.to));
        if (message.cc) article.append(node('p', '', 'Копия · ' + message.cc));
        article.append(letter(message, true));
        root.append(article);
      }
      close();
      document.body.append(root);
      document.body.classList.add('mc-printing');
      try { window.print(); } catch {
        clearPrint();
        host.toast('Не удалось открыть окно печати.', 'error');
      }
    }

    function printChoice(ctx, pdf, loadedOnly = false) {
      const options = [['one', 'Выбранное письмо · ' + ctx.selected.sender]];
      if (ctx.messages.length > 1 || (ctx.partial && !loadedOnly)) options.push(['all',
        (loadedOnly ? 'Загруженные письма' : 'Вся переписка') + (ctx.partial && !loadedOnly ? '' : ' · ' + ctx.messages.length)]);
      const {select, label} = choice('Состав', options, loadedOnly && options.length > 1 ? 'all' : 'one');
      const content = [node('p', '', ctx.subject), label];
      if (ctx.partial) content.push(node('small', '', loadedOnly ?
        'Не удалось получить всю историю. Для печати доступны только загруженные письма.' :
        'История неполная. При выборе всей переписки попробуем загрузить остальные письма.'));
      if (pdf) content.push(node('p', '', 'В окне печати выберите «Сохранить как PDF».'));
      show(pdf ? 'Экспорт в PDF' : 'Печать', content, pdf ? 'Перейти к сохранению PDF' : 'Открыть печать', async () => {
        const all = select.value === 'all';
        if (loadedOnly) return printMail(ctx.subject, all ? ctx.messages : [ctx.selected]);
        const status = node('p', '', 'Готовим письма к печати…');
        status.setAttribute('role', 'status');
        const signal = show(pdf ? 'Экспорт в PDF' : 'Печать', [status]);
        try {
          const loaded = await host.printable(ctx, all ? null : ctx.selected, signal);
          if (signal.aborted) return;
          const rows = all ? loaded.messages : [loaded.selected];
          if (!rows.length || rows.some(row => row?.body == null)) {
            status.textContent = 'Не удалось подготовить письма. Повторите попытку.';
          } else if (all && loaded.partial) printChoice(loaded, pdf, true);
          else printMail(loaded.subject, rows);
        } catch {
          if (!signal.aborted) status.textContent = 'Не удалось подготовить письма. Повторите попытку.';
        }
      });
    }

    function palette(card) {
      const ctx = host.current(card);
      const message = ctx?.selected;
      const input = node('input');
      input.type = 'search';
      input.placeholder = 'Найти команду…';
      input.setAttribute('aria-label', 'Найти команду');
      const list = node('div', 'mc-options');
      const actions = [];
      const add = (name, title, action) => {
        const item = button(title, action, 'mc-option');
        item.dataset.mc = name;
        actions.push(item);
      };
      if (message) {
        add('peekCurrent', 'Быстрый просмотр', () => preview(ctx));
        if (message.linkable !== false) add('link', 'Скопировать ссылку на письмо', () => copy(host.link(ctx, message)));
      }
      add('size', 'Размер текста', sizeDialog);
      if (message) {
        if (message.canUnread !== false) add('unread', 'Непрочитано отсюда', () => {
          close();
          host.unread(ctx, message);
        });
        const tables = message.body?.querySelectorAll?.('table:not(.mail-layout)');
        if (tables?.length) add('table', 'Скопировать таблицу', () => copyTable(tables));
        add('print', 'Печать', () => printChoice(ctx, false));
        add('pdf', 'Экспорт в PDF', () => printChoice(ctx, true));
      }
      add('search', 'Поиск по почте', () => { close(); host.search(); });
      if (host.canSave()) add('save', 'Сохранить запрос', () => { close(); host.save(); });
      if (host.canManage()) add('manage', 'Сохранённые запросы', () => { close(); host.manage(); });
      for (const item of host.items()) {
        add('saved', 'Поиск · ' + item.name, () => { close(); host.openSaved(item.id); });
      }
      const filter = () => {
        const term = input.value.toLowerCase().trim();
        list.replaceChildren(...actions.filter(item => item.textContent.toLowerCase().includes(term)));
        if (!list.childElementCount) list.append(node('p', '', 'Команда не найдена'));
      };
      filter();
      const navigate = e => {
        if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
        const items = [...list.querySelectorAll('button')];
        if (e.key === 'Enter' && e.target === input) {
          e.preventDefault();
          items[0]?.click();
        } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault();
          const index = [input, ...items].indexOf(e.target);
          const next = index + (e.key === 'ArrowDown' ? 1 : -1);
          [input, ...items].at(next % (items.length + 1)).focus();
        }
      };
      input.addEventListener('input', filter);
      input.addEventListener('keydown', navigate);
      list.addEventListener('keydown', navigate);
      const content = [input];
      if (message) content.push(node('small', 'mc-meta', [ctx.subject, message.sender].filter(Boolean).join(' · ')));
      show('Панель команд', [...content, list]);
    }

    document.addEventListener('click', event => {
      const trigger = event.target.closest('#mailCommandsOpen,[data-mail-commands],#rows [data-quick-preview]');
      if (!trigger || event.defaultPrevented) return;
      const row = trigger.closest('[data-thread]') || trigger.closest('.search-hit-wrap')?.querySelector('[data-thread]');
      if (trigger.hasAttribute('data-quick-preview') && !row) return;
      event.preventDefault();
      event.stopPropagation();
      if (trigger.hasAttribute('data-quick-preview')) peek(row);
      else palette(trigger.closest('details.message'));
    }, true);

    window.addEventListener('keydown', event => {
      if (event.isComposing || event.defaultPrevented || event.altKey || event.shiftKey ||
          event.target.closest?.('input,textarea,select,[contenteditable]:not([contenteditable=false]),[role=textbox],.compose-card') ||
          document.querySelector('dialog[open]:modal')) return;
      if (event.ctrlKey || event.metaKey) {
        if (event.code !== 'KeyK' && event.key.toLowerCase() !== 'k') return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (!event.repeat) palette();
      } else if ((event.code === 'Space' || event.key === ' ') && event.target.matches?.('#rows [data-thread]')) {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (!event.repeat) peek(event.target);
      }
    }, true);
    return {clear, peek, palette};
  };
})();
