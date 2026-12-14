'use strict';

const mailCompose = (() => {
  const ownerScope = document.querySelector('meta[name="mail-draft-scope"]')?.content || '';
  const enabled = /^[0-9a-f]{64}$/.test(ownerScope);
  const receiptsKey = 'mail-send-receipts:' + ownerScope;
  let receiptIds = [];
  try {
    const saved = JSON.parse(sessionStorage.getItem(receiptsKey) || '[]');
    if (enabled && Array.isArray(saved)) receiptIds = saved.filter(id => typeof id === 'string').slice(-24);
  } catch { /* The server can still restore active drafts when storage is disabled. */ }
  const modes = {reply: 'Ответить', reply_all: 'Ответить всем', forward: 'Переслать'};
  const titles = {new: 'Новое письмо', reply: 'Ответ', reply_all: 'Ответ всем', forward: 'Пересылка'};
  const delivery = {
    sending: 'Отправляется…',
    unknown: 'Сервер не подтвердил результат. Проверьте отправку, прежде чем создавать новое письмо.',
    unknown_closed: 'Проверка завершена. Повторной отправки не было.',
    copy_pending: 'Письмо отправлено. Копия в «Отправленных» пока не подтверждена.',
    sent: 'Письмо отправлено.',
  };
  const records = new Map(), openings = new Map(), discarded = new Set();
  const dialog = document.getElementById('newMailDialog'), content = document.getElementById('newMailContent');
  let newMailView = 0, currentNewId = null;
  let timeline, order, assist, reveal, sources = new Map(), visibleCopies = [], signature, lookupSequence = 0, ownerGeneration = 0;
  const keyOf = source => JSON.stringify(source);

  function rememberReceipt(id, keep) {
    if (receiptIds.includes(id) === keep) return;
    receiptIds = receiptIds.filter(other => other !== id);
    if (keep) receiptIds = [...receiptIds, id].slice(-24);
    try {
      if (receiptIds.length) sessionStorage.setItem(receiptsKey, JSON.stringify(receiptIds));
      else sessionStorage.removeItem(receiptsKey);
    } catch { /* Active operations remain available by source lookup. */ }
  }

  function node(tag, className, value) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (value) el.textContent = value;
    return el;
  }
  function button(label, fn) {
    const el = node('button', 'button', label);
    el.type = 'button';
    el.addEventListener('click', fn);
    return el;
  }
  async function api(path, method = 'GET', body, file) {
    const response = await fetch('/api/workspace/compose/' + path, {method, cache: 'no-store',
      headers: file ? {'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(file.name)}
        : body ? {'Content-Type': 'application/json'} : {}, body: file ?? (body && JSON.stringify(body))});
    if (response.status === 401 || response.status === 403) {
      clear();
      throw new Error('Войдите в почтовую панель.');
    }
    if (!response.ok) {
      const {detail} = await response.json().catch(() => ({}));
      const message = response.status === 409 ? 'Черновик изменился. Скопируйте нужные правки и загрузите серверную версию.' :
        response.status === 413 ? 'Файл превышает допустимый размер для загрузки.' :
        response.status === 422 ? 'Проверьте адреса, тему и содержимое письма.' :
        response.status === 404 ? 'Черновик или исходное письмо недоступны.' :
        'Сервер не подтвердил операцию. Проверьте подключение.';
      throw Object.assign(new Error(typeof detail === 'string' ? detail : message), {status: response.status});
    }
    return response.status === 204 ? null : response.json();
  }
  function notice(message, retry) {
    if (!timeline) return;
    let box = timeline.querySelector('[data-compose-notice]');
    if (!box) {
      box = node('div', 'compose-notice');
      box.dataset.composeNotice = '';
      box.setAttribute('role', 'status');
      timeline.prepend(box);
    }
    box.replaceChildren(message);
    if (retry) box.append(' ', button('Повторить', retry));
  }
  // The IMAP copy is confirmed before the archive scanner imports it. Some
  // views (notably a deep link) don't reload their reader on mailbox events.
  const copyRefreshDelays = [0, 3000, 10000, 30000, 60000];
  function awaitArchiveCopy(rec) {
    const attempt = rec.copyRefreshAttempt || 0;
    if (rec.copyRefreshTimer || attempt >= copyRefreshDelays.length) return;
    rec.copyRefreshTimer = setTimeout(() => {
      rec.copyRefreshTimer = undefined;
      if (rec.generation !== ownerGeneration || records.get(rec.dto.id) !== rec || !sources.has(rec.key)) return;
      rec.copyRefreshAttempt = attempt + 1;
      window.dispatchEvent(new CustomEvent('mail-outgoing-sent', {detail: {source: rec.key}}));
      awaitArchiveCopy(rec);
    }, copyRefreshDelays[attempt]);
  }
  function place(rec) {
    if (rec.dto.mode === 'new') {
      if (dialog?.open && currentNewId === rec.dto.id && rec.el.parentElement !== content) content.replaceChildren(rec.el);
      return;
    }
    if (!timeline || !sources.has(rec.key)) { rec.el.remove(); return; }
    if (rec.dto.status === 'sent' && rec.dto.message_id && rec.dto.sent_folder &&
        visibleCopies.some(copy => copy.messageId === rec.dto.message_id && copy.folders.includes(rec.dto.sent_folder))) {
      rec.el.remove();
      clearTimeout(rec.copyRefreshTimer);
      rememberReceipt(rec.dto.id, false);
      records.delete(rec.dto.id);
      return;
    }
    if (rec.dto.status === 'sent' && rec.dto.message_id && rec.dto.sent_folder) awaitArchiveCopy(rec);
    rec.origin.textContent = 'Исходное письмо · ' + (sources.get(rec.key) || 'Открыть');
    const newest = order === 'newest';
    const siblings = [...timeline.children].filter(child => !child.matches('.compose-card, [data-compose-notice]'));
    const edge = newest ? siblings[0] : siblings.at(-1);
    if (rec.el.parentElement === timeline) {
      if (!edge || rec.el.compareDocumentPosition(edge) &
          (newest ? Node.DOCUMENT_POSITION_FOLLOWING : Node.DOCUMENT_POSITION_PRECEDING)) return;
      if (timeline.moveBefore && timeline.isConnected) {
        timeline.moveBefore(rec.el, newest ? edge : null);
        return;
      }
    }
    const active = rec.el.contains(document.activeElement) && document.activeElement;
    const selection = active && typeof active.selectionStart === 'number' && [active.selectionStart, active.selectionEnd];
    timeline.insertBefore(rec.el, newest ? edge || null : null);
    if (active) {
      active.focus({preventScroll: true});
      if (selection) active.setSelectionRange(...selection);
    }
  }
  function mount(dto, key) {
    let rec = records.get(dto.id);
    if (rec) {
      rec.key = key;
      if (!rec.dirty && !rec.saving && !rec.busy && dto.version > rec.dto.version) hydrate(rec, dto);
      place(rec);
      return rec;
    }
    rec = {dto, key, generation: ownerGeneration, dirty: false, el: node('section', 'compose-card hermes-draft'),
      addresses: {}, selected: new Set(), values: {}, tick: 0};
    records.set(dto.id, rec);
    build(rec);
    hydrate(rec, dto);
    place(rec);
    return rec;
  }
  function trackable(rec) {
    return rec.checkSend || rec.dto.status === 'sending' ||
      rec.dto.status === 'copy_pending' && (!rec.dto.error || rec.dto.error === 'copy_in_progress');
  }
  function pollDelivery(rec, delay = 1000) {
    if (rec.pollTimer || rec.polling || !trackable(rec) || records.get(rec.dto.id) !== rec) return;
    rec.pollTimer = setTimeout(async () => {
      rec.pollTimer = undefined;
      if (!trackable(rec) || records.get(rec.dto.id) !== rec) return;
      if (rec.busy) return pollDelivery(rec);
      rec.polling = true;
      const observed = rec.dto;
      const path = encodeURIComponent(observed.id);
      const stillCurrent = () => records.get(observed.id) === rec && rec.dto === observed && !rec.busy;
      try {
        const status = await api(path + '/status');
        if (!stillCurrent() || status.id !== observed.id || status.version < observed.version) return;
        if (rec.checkSend || status.version !== observed.version || status.status !== observed.status ||
            (status.error ?? null) !== (observed.error ?? null)) {
          const dto = await api(path);
          if (stillCurrent() && dto.id === observed.id && dto.version >= status.version) hydrate(rec, dto);
        } else if (rec.error) {
          rec.error = '';
          paint(rec);
        }
        delay = 1000;
      } catch (error) {
        if (!stillCurrent()) return;
        rec.error = 'Не удалось проверить отправку. ' + error.message;
        delay = Math.min(delay * 2, 15000);
        paint(rec);
      } finally {
        rec.polling = false;
        pollDelivery(rec, delay);
      }
    }, delay);
  }
  function paint(rec) {
    const status = rec.dto.status;
    const preparing = rec.submitting && status === 'draft';
    const receipt = Boolean(preparing || rec.checkSend || status !== 'draft');
    if (receipt) rec.el.dataset.outgoing = preparing ? 'submitting' : rec.checkSend ? 'checking' : status;
    else delete rec.el.dataset.outgoing;
    rec.preview.hidden = !receipt;
    rec.fields.hidden = receipt;
    if (receipt) {
      rec.previewSubject.textContent = rec.subject.value || 'Без темы';
      const to = rec.addresses.to.get();
      rec.previewTo.textContent = to.length ? 'Кому: ' + to.join(', ') : '';
      rec.previewBody.textContent = rec.plainText || '';
    }
    rec.el.dataset.delivery = status;
    rec.title.textContent = (receipt ? 'Исходящее письмо' : 'Черновик') + (rec.dto.mode === 'new' ? '' : ' · ' + titles[rec.dto.mode]);
    const locked = Boolean(rec.busy || rec.unconfirmed) || status !== 'draft';
    rec.fields.disabled = locked;
    rec.body.contentEditable = locked ? 'false' : rec.dto.plain_text ? 'plaintext-only' : 'true';
    rec.body.setAttribute('aria-readonly', String(locked));
    rec.pickButton.hidden = status !== 'draft';
    rec.send.disabled = locked || Boolean(rec.conflict || rec.unconfirmed);
    rec.send.hidden = receipt;
    rec.discard.hidden = receipt;
    rec.discard.disabled = Boolean(rec.busy || rec.conflict || rec.unconfirmed);
    rec.undo.hidden = rec.previous === undefined || locked;
    rec.retrySave.hidden = !rec.dirty || !rec.error || rec.conflict || locked;
    rec.reload.hidden = !(rec.conflict || rec.unconfirmed || status === 'sending' || status === 'unknown' || rec.dto.error === 'copy_in_progress');
    rec.reload.disabled = Boolean(rec.busy);
    rec.ack.hidden = status !== 'unknown';
    rec.ack.disabled = Boolean(rec.busy || rec.unconfirmed);
    rec.retryCopy.hidden = status !== 'copy_pending' || rec.dto.error === 'copy_in_progress';
    rec.retryCopy.textContent = rec.dto.error === 'copy_unconfirmed' ? 'Проверить копию' : 'Сохранить копию ещё раз';
    rec.retryCopy.disabled = Boolean(rec.busy || rec.unconfirmed);
    rec.release.hidden = rec.dto.mode === 'new' || status !== 'copy_pending' || Boolean(rec.dto.detached) || rec.dto.error === 'copy_in_progress';
    rec.release.disabled = Boolean(rec.busy || rec.unconfirmed);
    rec.help.hidden = !assist || !rec.el.dataset.anchor || locked;
    rec.status.classList.toggle('is-sending', Boolean(preparing || trackable(rec)) && !rec.error);
    rec.status.textContent = rec.error || rec.fileProgress || (preparing ? 'Отправляется…' :
      rec.checkSend ? 'Проверяем результат отправки…' :
      status === 'copy_pending' && rec.dto.error === 'copy_in_progress' ? 'Письмо отправлено. Сохраняем копию в «Отправленных»…' :
      delivery[status]) || (rec.dirty || rec.saving ? 'Сохраняем изменения…' : 'Сохранено на VPS');
  }
  function changed(rec) {
    rec.tick++;
    rec.dirty = true;
    rec.error = '';
    clearTimeout(rec.timer);
    if (!rec.conflict) rec.timer = setTimeout(() => save(rec), 450);
    paint(rec);
  }
  function payload(rec) {
    const addresses = {};
    for (const [field, control] of Object.entries(rec.addresses)) addresses[field] = control.get();
    return {...addresses, subject: rec.subject.value, body: rec.plainText,
      body_html: rec.dto.plain_text ? null : rec.body.innerHTML, attachment_ids: [...rec.selected]};
  }
  function save(rec) {
    clearTimeout(rec.timer);
    if (rec.saving) return rec.saving;
    if (!rec.dirty || rec.conflict || rec.dto.status !== 'draft') return Promise.resolve(!rec.dirty);
    rec.saving = (async () => {
      try {
        while (rec.dirty && records.get(rec.dto.id) === rec) {
          const tick = rec.tick;
          const dto = await api(encodeURIComponent(rec.dto.id), 'PUT', {version: rec.dto.version, ...payload(rec)});
          if (rec.generation !== ownerGeneration) return false;
          rec.dto = dto;
          rec.dirty = rec.tick !== tick;
          rec.error = '';
        }
        return true;
      } catch (error) {
        rec.conflict = error.status === 409;
        rec.error = error.message || 'Не удалось сохранить черновик.';
        return false;
      } finally { rec.saving = null; paint(rec); }
    })();
    return rec.saving;
  }
  function recipientSuggestions(container, input, rec, choose) {
    const list = node('div', 'compose-suggestions');
    list.id = input.id + '-suggestions'; list.hidden = true;
    list.setAttribute('role', 'listbox');
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', list.id);
    input.setAttribute('aria-expanded', 'false');
    container.append(list);
    let timer, controller, items = [], selected = -1;
    function hide() {
      clearTimeout(timer); controller?.abort();
      list.replaceChildren(); list.hidden = true;
      input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant');
      items = []; selected = -1;
    }
    function pick(item) {
      hide(); choose(item.email); input.focus({preventScroll: true});
    }
    async function query(value) {
      const request = new AbortController(); controller = request;
      try {
        const response = await fetch('/api/workspace/recipient-suggestions?' + new URLSearchParams({q: value}),
          {signal: request.signal, cache: 'no-store'});
        if (!response.ok) return;
        const result = await response.json();
        if (request.signal.aborted || input.value.trim() !== value || document.activeElement !== input || rec.generation !== ownerGeneration) return;
        items = (result.items || []).filter(item => item.email);
        for (const [index, item] of items.entries()) {
          const option = node('div');
          option.id = list.id + '-' + index;
          option.setAttribute('role', 'option'); option.setAttribute('aria-selected', 'false');
          if (item.name) option.append(node('strong', '', item.name), node('small', '', item.email));
          else option.append(item.email);
          option.addEventListener('pointerdown', event => event.preventDefault());
          option.addEventListener('click', () => pick(item));
          list.append(option);
        }
        list.hidden = !items.length;
        input.setAttribute('aria-expanded', String(Boolean(items.length)));
      } catch { /* The entered address remains usable while suggestions are offline. */ }
    }
    input.addEventListener('input', () => {
      hide();
      const value = input.value.trim();
      if (value.length >= 2 && value.length <= 320) timer = setTimeout(() => query(value), 200);
    });
    input.addEventListener('blur', hide);
    input.addEventListener('keydown', event => {
      if (list.hidden || event.isComposing) return;
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); hide(); return; }
      if (event.key === 'Enter' && selected >= 0) { event.preventDefault(); pick(items[selected]); return; }
      if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      const step = event.key === 'ArrowDown' ? 1 : -1;
      selected = selected < 0 && step < 0 ? items.length - 1 : (selected + step + items.length) % items.length;
      Array.from(list.children).forEach((option, index) => option.setAttribute('aria-selected', String(index === selected)));
      const current = list.children[selected];
      input.setAttribute('aria-activedescendant', current.id);
      current.scrollIntoView({block: 'nearest'});
    });
    return hide;
  }
  function addressRow(rec, field, label) {
    const row = node('div', 'compose-address-row');
    const container = node('div', 'compose-addresses'), chips = node('div', 'compose-chips');
    const entry = node('span', 'compose-address-entry'), input = node('input');
    input.autocomplete = 'off';
    input.id = 'compose-' + rec.dto.id + '-' + field;
    input.type = 'text';
    input.inputMode = 'email';
    input.placeholder = 'Добавить email';
    const caption = node('label', '', label);
    caption.htmlFor = input.id;
    let values = [];
    function render() {
      chips.replaceChildren();
      for (const [index, address] of values.entries()) {
        const chip = node('span', 'compose-chip', address);
        const remove = button('×', () => { values.splice(index, 1); render(); changed(rec); input.focus(); });
        remove.setAttribute('aria-label', 'Убрать ' + address);
        chip.append(remove); chips.append(chip);
      }
    }
    function commit(address = input.value.trim()) {
      if (!address) return;
      if (!values.includes(address)) values.push(address);
      input.value = '';
      hideSuggestions?.();
      render(); changed(rec);
    }
    const hideSuggestions = field !== 'bcc' ? recipientSuggestions(container, input, rec, commit) : null;
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.isComposing && !event.defaultPrevented) { event.preventDefault(); commit(); }
    });
    input.addEventListener('input', () => changed(rec));
    input.addEventListener('blur', () => commit());
    const add = button('+', () => { commit(); input.focus(); });
    add.setAttribute('aria-label', 'Добавить адрес в поле «' + label + '»');
    entry.append(input, add);
    container.append(chips, entry);
    row.append(caption, container);
    rec.addresses[field] = {
      input,
      get: () => input.value.trim() ? [...values, input.value.trim()] : [...values],
      set: next => { values = [...next]; input.value = ''; render(); },
    };
    return row;
  }
  function showUploadedFiles(rec) {
    rec.uploaded.replaceChildren();
    for (const file of rec.dto.uploaded_files || []) {
      const row = node('div', 'compose-file-row');
      row.dataset.uploadedFile = file.id;
      const size = file.size < 1024 ? file.size + ' Б' : file.size < 1024 * 1024
        ? Math.ceil(file.size / 1024) + ' КБ' : (file.size / (1024 * 1024)).toLocaleString('ru', {maximumFractionDigits: 1}) + ' МБ';
      row.append(node('span', 'compose-file-name', file.name), node('small', 'compose-file-size', size));
      if (rec.dto.status === 'draft') {
        const remove = button('×', () => changeFiles(rec, [], file));
        remove.setAttribute('aria-label', 'Убрать вложение ' + file.name);
        row.append(remove);
      }
      rec.uploaded.append(row);
    }
  }
  function attachmentPicker(rec) {
    const box = node('div', 'compose-uploads');
    rec.uploaded = node('div', 'compose-uploaded-files');
    rec.picker = node('input');
    rec.picker.type = 'file'; rec.picker.multiple = true; rec.picker.hidden = true;
    rec.picker.setAttribute('aria-label', 'Выбрать файлы');
    rec.pickButton = button('Прикрепить файлы', () => rec.picker.click());
    rec.pickButton.classList.add('compose-file-action');
    rec.picker.addEventListener('change', () => {
      const files = Array.from(rec.picker.files);
      rec.picker.value = '';
      if (files.length) changeFiles(rec, files);
    });
    box.append(rec.uploaded, rec.picker, rec.pickButton);
    return box;
  }
  async function changeFiles(rec, files, removeFile) {
    if (rec.busy || rec.unconfirmed || rec.conflict || rec.dto.status !== 'draft') return;
    rec.busy = 'files'; rec.error = ''; paint(rec);
    let activeName = '';
    try {
      if (!await save(rec) || rec.generation !== ownerGeneration) return;
      const path = encodeURIComponent(rec.dto.id) + '/files';
      const update = result => {
        rec.dto = {...rec.dto, version: result.version, uploaded_files: result.uploaded_files};
        showUploadedFiles(rec);
      };
      if (removeFile) {
        activeName = removeFile.name;
        rec.fileProgress = 'Убираем вложение…'; paint(rec);
        update(await api(path + '/' + encodeURIComponent(removeFile.id) + '?version=' + rec.dto.version, 'DELETE'));
      } else {
        for (const [index, file] of files.entries()) {
          if (rec.generation !== ownerGeneration) return;
          activeName = file.name;
          rec.fileProgress = 'Загрузка ' + (index + 1) + ' из ' + files.length + ' · ' + file.name; paint(rec);
          update(await api(path + '?version=' + rec.dto.version, 'POST', undefined, file));
        }
      }
    } catch (error) {
      rec.conflict = error.status === 409;
      rec.unconfirmed = !error.status || error.status >= 500;
      rec.error = (activeName ? activeName + ' · ' : '') + error.message +
        (rec.unconfirmed ? ' Загрузите состояние черновика, чтобы проверить список файлов.' : '');
    } finally { rec.busy = false; rec.fileProgress = ''; paint(rec); }
  }
  function setBody(rec, text, html = null) {
    rec.plainText = text;
    if (!rec.dto.plain_text && html !== null) rec.body.innerHTML = html; // Sanitized draft or editor snapshot.
    else rec.body.innerText = text;
  }
  function toolbarState(rec) {
    for (const control of rec.toolbar.querySelectorAll('[data-command]')) {
      control.setAttribute('aria-pressed', String(document.queryCommandState(control.dataset.command)));
    }
  }
  function format(rec, command) {
    const selection = window.getSelection();
    if (document.activeElement !== rec.body) {
      rec.body.focus({preventScroll: true});
      if (rec.range && rec.body.contains(rec.range.commonAncestorContainer) &&
          !rec.body.contains(selection.anchorNode)) {
        selection.removeAllRanges();
        selection.addRange(rec.range);
      }
    }
    if (command === 'link') {
      const url = window.prompt('Адрес ссылки (https://)')?.trim();
      if (!/^https?:\/\/[^\s]+$/i.test(url || '')) return;
      if (selection.isCollapsed) {
        const link = node('a', '', url);
        link.href = url;
        document.execCommand('insertHTML', false, link.outerHTML);
      } else document.execCommand('createLink', false, url);
    } else document.execCommand(command);
    toolbarState(rec);
  }
  document.addEventListener('selectionchange', () => {
    const selection = window.getSelection();
    const editor = document.activeElement?.closest('.compose-editor');
    const rec = editor && records.get(editor.closest('.compose-card').dataset.draftId);
    if (rec && selection.rangeCount && editor.contains(selection.getRangeAt(0).commonAncestorContainer)) {
      rec.range = selection.getRangeAt(0).cloneRange();
      toolbarState(rec);
    }
  });
  function build(rec) {
    const {el, dto} = rec;
    el.dataset.draftId = dto.id;
    const source = JSON.parse(rec.key);
    if (source?.archive_id) el.dataset.anchor = String(source.archive_id);
    const header = node('header');
    rec.title = node('strong');
    rec.discard = button('×', () => discard(rec));
    rec.discard.setAttribute('aria-label', 'Удалить черновик');
    rec.origin = button('Исходное письмо', () => reveal?.(rec.key));
    rec.origin.classList.add('compose-origin');
    rec.origin.hidden = dto.mode === 'new';
    header.append(rec.title);
    if (dto.mode !== 'new') header.append(rec.discard);
    rec.fields = node('fieldset');
    rec.fields.setAttribute('aria-label', 'Редактор письма');
    for (const [field, label] of [['to', 'Кому'], ['cc', 'Копия'], ['bcc', 'Скрытая копия']]) {
      rec.fields.append(addressRow(rec, field, label));
    }
    const subjectLabel = node('label', 'compose-subject', 'Тема');
    rec.subject = node('input');
    rec.subject.addEventListener('input', () => changed(rec));
    subjectLabel.append(rec.subject);
    const toolbar = rec.toolbar = node('div', 'compose-format');
    for (const [mode, title, label] of [['bold', 'Полужирный', 'Ж'], ['italic', 'Курсив', 'К'], ['insertUnorderedList', 'Список', '• Список'], ['link', 'Ссылка', 'Ссылка']]) {
      const control = button(label, () => format(rec, mode));
      control.addEventListener('mousedown', event => event.preventDefault());
      if (mode !== 'link') { control.dataset.command = mode; control.setAttribute('aria-pressed', 'false'); }
      control.title = title; control.setAttribute('aria-label', title);
      toolbar.append(control);
    }
    rec.body = node('div', 'compose-editor');
    rec.body.contentEditable = dto.plain_text ? 'plaintext-only' : 'true';
    rec.body.setAttribute('role', 'textbox');
    rec.body.setAttribute('aria-multiline', 'true');
    rec.body.setAttribute('aria-label', 'Текст письма');
    rec.body.addEventListener('input', () => { rec.plainText = rec.body.innerText; changed(rec); });
    rec.body.addEventListener('paste', event => {
      event.preventDefault();
      document.execCommand('insertText', false, event.clipboardData.getData('text/plain'));
    });
    rec.body.addEventListener('drop', event => event.preventDefault());
    rec.files = node('div', 'compose-files');
    rec.fields.append(subjectLabel);
    if (!dto.plain_text) rec.fields.append(toolbar);
    rec.fields.append(rec.body, rec.files, attachmentPicker(rec));
    if (['reply', 'reply_all'].includes(dto.mode)) {
      rec.fields.append(node('small', 'compose-quote-note', dto.include_quote === false
        ? 'Ответ без цитаты исходного письма.'
        : 'Исходное письмо с историей будет процитировано под ответом.'));
    }
    rec.status = node('small', 'compose-status');
    rec.status.setAttribute('role', 'status');
    rec.preview = node('div', 'compose-outgoing');
    rec.previewSubject = node('strong');
    rec.previewTo = node('small');
    rec.previewBody = node('p');
    rec.preview.append(rec.previewSubject, rec.previewTo, rec.previewBody);
    const footer = node('footer');
    rec.send = button('Отправить', () => deliver(rec, false));
    rec.send.classList.add('primary');
    rec.send.dataset.composeSend = '';
    rec.undo = button('Отменить замену Hermes', () => {
      if (rec.body.innerHTML !== rec.previous.suggestion && !window.confirm('Вернуть текст до замены, включая последующие правки?')) return;
      setBody(rec, rec.previous.text, rec.previous.html);
      rec.previous = undefined;
      changed(rec);
    });
    rec.reload = button('Загрузить состояние', () => refresh(rec));
    rec.retryCopy = button('Сохранить копию ещё раз', () => deliver(rec, true));
    rec.retryCopy.dataset.composeRetryCopy = '';
    rec.release = button(dto.mode === 'forward' ? 'Начать отдельную пересылку' : 'Начать отдельный ответ', () => releaseCopy(rec));
    rec.release.dataset.composeRelease = '';
    rec.ack = button('Закрыть после проверки', () => acknowledge(rec));
    rec.retrySave = button('Повторить сохранение', () => save(rec));
    rec.help = button('Помощь с ответом', () => assist?.(Number(rec.el.dataset.anchor), dto.id));
    footer.append(rec.send, rec.help, rec.undo, rec.retrySave, rec.reload, rec.ack, rec.retryCopy, rec.release);
    if (dto.mode === 'new') {
      rec.discard.textContent = 'Удалить черновик';
      footer.append(rec.discard);
    }
    el.append(header, rec.origin, rec.fields, rec.preview, rec.status, footer);
  }
  function hydrate(rec, dto) {
    const previousStatus = rec.dto.status;
    const wasDraft = previousStatus === 'draft';
    const wasVisible = dto.mode === 'new' ? dialog?.open && currentNewId === dto.id : sources.has(rec.key);
    rec.dto = dto;
    rec.subject.value = dto.subject || '';
    setBody(rec, dto.body || '', dto.body_html ?? null);
    for (const field of Object.keys(rec.addresses)) rec.addresses[field].set(dto[field] || []);
    rec.selected = new Set(dto.attachment_ids || []);
    showUploadedFiles(rec);
    rec.files.replaceChildren();
    if (dto.mode === 'forward' && dto.attachments?.length) rec.files.append(node('strong', '', 'Вложения оригинала'));
    for (const file of dto.mode === 'forward' ? dto.attachments || [] : []) {
      const label = node('label'), check = node('input');
      check.type = 'checkbox'; check.checked = rec.selected.has(file.id);
      check.addEventListener('change', () => {
        if (check.checked) rec.selected.add(file.id); else rec.selected.delete(file.id);
        changed(rec);
      });
      label.append(check, ' ' + file.name); rec.files.append(label);
    }
    rec.dirty = rec.conflict = rec.unconfirmed = rec.checkSend = false;
    rec.error = dto.error && dto.status === 'draft' ? (dto.error === 'prepare_failed'
      ? 'Письмо не отправлено. Проверьте исходное письмо и вложения. Черновик сохранён.'
      : 'Письмо не отправлено. Проверьте адреса и настройки отправки. Черновик сохранён.') : '';
    if ((dto.status === 'draft' && !rec.submitting) || dto.status === 'unknown_closed') rememberReceipt(dto.id, false);
    paint(rec);
    pollDelivery(rec);
    if (dto.status === 'sent') place(rec);
    if (!wasVisible && dto.status !== previousStatus && (dto.status === 'sent' || dto.status === 'unknown' || rec.error)) {
      window.dispatchEvent(new CustomEvent('mail-outgoing-notice', {detail: {
        message: rec.error || delivery[dto.status], type: dto.status === 'sent' ? 'success' : 'warning',
      }}));
    }
    if (wasDraft !== (dto.status === 'draft') && sources.has(rec.key)) {
      window.dispatchEvent(new CustomEvent('mail-outgoing-drafts', {detail: {source: rec.key,
        hasDraft: [...records.values()].some(record => sources.has(record.key) && record.dto.status === 'draft')}}));
    }
  }
  async function refresh(rec) {
    if (rec.busy || (rec.dirty && !confirm('Заменить местные изменения серверной версией?'))) return;
    rec.busy = 'refresh'; paint(rec);
    try { hydrate(rec, await api(encodeURIComponent(rec.dto.id))); }
    catch (error) { rec.error = error.message; }
    finally { rec.busy = false; paint(rec); }
  }
  function notifyDraftChange(rec) {
    if (rec.generation === ownerGeneration) window.dispatchEvent(new Event('mail-draft-changed'));
  }
  async function deliver(rec, copyOnly) {
    if (rec.busy || rec.unconfirmed || rec.conflict || rec.dto.status !== (copyOnly ? 'copy_pending' : 'draft')) return;
    const id = rec.dto.id;
    const currentRecord = () => records.get(id) === rec && rec.generation === ownerGeneration;
    rec.busy = 'send'; rec.submitting = !copyOnly; rec.error = ''; paint(rec);
    try {
      if (!await save(rec) || rec.generation !== ownerGeneration) return;
      if (rec.dto.mode !== 'new') rememberReceipt(id, true);
      const dto = await api(encodeURIComponent(id) + (copyOnly ? '/retry-copy' : '/send?background=true'), 'POST', {version: rec.dto.version});
      if (!currentRecord()) return;
      rec.submitting = false;
      hydrate(rec, dto);
    } catch (error) {
      if (!currentRecord()) return;
      // Validation happens before SMTP on the server. An interrupted or conflicting
      // send needs a fresh delivery state before either editing or submitting again.
      rec.unconfirmed = rec.checkSend = error.status !== 422;
      if (!rec.unconfirmed) rememberReceipt(id, false);
      rec.error = error.message + (rec.unconfirmed ? ' Обновите состояние перед повторной попыткой.' : '');
    } finally { rec.busy = rec.submitting = false; paint(rec); pollDelivery(rec); }
  }
  async function discard(rec) {
    if (rec.busy || rec.dto.status !== 'draft' || !window.confirm('Удалить этот черновик с сервера?')) return;
    rec.busy = 'discard'; paint(rec);
    clearTimeout(rec.timer);
    try {
      if (rec.saving && !await rec.saving && rec.conflict) return;
      await api(encodeURIComponent(rec.dto.id) + '?version=' + rec.dto.version, 'DELETE');
      if (rec.generation !== ownerGeneration) return;
      discarded.add(rec.dto.id);
      records.delete(rec.dto.id);
      rec.el.remove();
      notifyDraftChange(rec);
      if (rec.dto.mode === 'new' && currentNewId === rec.dto.id) dialog.close();
    } catch (error) { rec.error = error.message; rec.conflict = error.status === 409; }
    finally { rec.busy = false; paint(rec); }
  }
  async function acknowledge(rec) {
    if (rec.busy || rec.dto.status !== 'unknown' || rec.unconfirmed) return;
    if (!window.confirm('Вы проверили «Отправленные» или уточнили у получателя, пришло ли письмо? Закрыть попытку без повторной отправки?')) return;
    rec.busy = 'ack'; paint(rec);
    try {
      hydrate(rec, await api(encodeURIComponent(rec.dto.id) + '/acknowledge-unknown', 'POST', {version: rec.dto.version}));
    } catch (error) { rec.unconfirmed = true; rec.error = error.message + ' Обновите состояние.'; }
    finally { rec.busy = false; paint(rec); }
  }
  async function releaseCopy(rec) {
    if (rec.busy || rec.unconfirmed || rec.dto.status !== 'copy_pending' || rec.dto.detached) return;
    if (!window.confirm('Письмо уже отправлено. Начать отдельный черновик? Сохранить копию предыдущего письма можно будет позже.')) return;
    rec.busy = 'release'; paint(rec);
    try {
      const dto = await api(encodeURIComponent(rec.dto.id) + '/release-copy', 'POST', {version: rec.dto.version});
      if (rec.generation !== ownerGeneration) return;
      hydrate(rec, dto);
      if (dto.detached) await open(JSON.parse(rec.key), dto.mode);
    } catch (error) { rec.unconfirmed = true; rec.error = error.message + ' Обновите состояние.'; }
    finally { rec.busy = false; paint(rec); }
  }
  async function lookup(items, seq) {
    try {
      for (let offset = 0; offset < items.length; offset += 40) {
        const batch = items.slice(offset, offset + 40);
        const keys = new Set(batch.map(keyOf));
        const known = [...records.values()].filter(rec => keys.has(rec.key)).map(rec => [rec, rec.dto.version, rec.tick]);
        const {drafts} = await api('lookup', 'POST', {sources: batch, ...(receiptIds.length && {receipt_ids: receiptIds})});
        if (seq !== lookupSequence) return;
        const returned = new Set(drafts.map(draft => draft.id));
        for (const [rec, version, tick] of known) {
          if (!returned.has(rec.dto.id) && rec.dto.version === version && rec.tick === tick && !rec.busy && !rec.dirty &&
              !receiptIds.includes(rec.dto.id) && !trackable(rec)) {
            records.delete(rec.dto.id);
            rec.el.remove();
          }
        }
        for (const dto of drafts) {
          const source = batch[dto.source_index];
          if (source && !discarded.has(dto.id)) mount(dto, keyOf(source));
        }
      }
    } catch (error) {
      if (seq === lookupSequence) notice(error.message, () => lookup(items, seq));
    }
  }
  function sync(container, items, nextOrder, help, revealOriginal, copies = []) {
    if (!enabled) return;
    timeline = container; order = nextOrder; assist = help; reveal = revealOriginal; visibleCopies = copies;
    const unique = new Map(items.map(item => [keyOf(item.source), item.source]));
    sources = new Map(items.map(item => [keyOf(item.source), item.label]));
    const next = JSON.stringify([...unique.keys()].sort());
    if (next !== signature) {
      signature = next;
      for (const rec of records.values()) if (rec.dirty && !sources.has(rec.key)) save(rec);
      const seq = ++lookupSequence;
      if (timeline && unique.size) lookup([...unique.values()], seq);
    }
    for (const rec of records.values()) place(rec);
  }
  async function open(source, mode) {
    const key = keyOf(source), requestKey = mode + key, generation = ownerGeneration;
    if (!enabled || !sources.has(key)) return;
    if (openings.has(requestKey)) return openings.get(requestKey);
    const job = (async () => {
      try {
        let rec = [...records.values()].find(record => record.key === key && !record.dto.detached && record.dto.mode === mode &&
          !['sent', 'unknown_closed'].includes(record.dto.status));
        if (!rec) {
          const dto = await api('open', 'POST', {source, mode, ...window.mailWritingPreferences?.(mode)});
          if (generation !== ownerGeneration) return;
          rec = mount(dto, key);
          notifyDraftChange(rec);
        }
        if (!sources.has(key)) return;
        timeline.querySelector('[data-compose-notice]')?.remove();
        place(rec);
        rec.el.scrollIntoView({block: 'nearest'});
        rec.body.focus({preventScroll: true});
        return rec;
      } catch (error) {
        if (generation === ownerGeneration && sources.has(key)) notice(error.message, () => open(source, mode));
      }
    })();
    openings.set(requestKey, job);
    try { return await job; }
    finally { if (openings.get(requestKey) === job) openings.delete(requestKey); }
  }
  async function apply(source, text, targetId) {
    const key = keyOf(source);
    const target = records.get(targetId);
    const existing = target?.key === key && target.dto.status === 'draft' ? target : null;
    if (targetId && !existing) {
      notice('Исходный черновик больше недоступен. Текст предложения остаётся в чате.');
      return;
    }
    const rec = existing || await open(source, 'reply');
    if (!rec || rec.dto.status !== 'draft' || rec.busy || rec.conflict) return;
    const suffix = rec.plainText.match(/\n\n-- ?\n[\s\S]*$/)?.[0] || '';
    if (rec.plainText.slice(0, rec.plainText.length - suffix.length) && !window.confirm('Заменить текст черновика предложением Hermes?')) return;
    rec.previous = {text: rec.plainText, html: rec.body.innerHTML};
    setBody(rec, text + suffix);
    rec.previous.suggestion = rec.body.innerHTML;
    changed(rec);
    rec.body.focus();
    return save(rec);
  }
  function displayNewMail(title) {
    currentNewId = null;
    document.getElementById('newMailTitle').textContent = title;
    document.querySelectorAll('details.list-menu[open]').forEach(menu => menu.open = false);
    if (!dialog.open) dialog.showModal();
    return ++newMailView;
  }
  function newMailNotice(message, retry) {
    const box = node('div', 'compose-notice', message);
    box.setAttribute('role', 'status');
    if (retry) box.append(' ', button('Повторить', retry));
    content.replaceChildren(box);
  }
  async function standalone(id, requestId) {
    const view = displayNewMail('Новое письмо');
    newMailNotice(id ? 'Открываем черновик…' : 'Создаём черновик…');
    try {
      const dto = id ? await api(encodeURIComponent(id)) : await api('new', 'POST', {
        request_id: requestId, ...window.mailWritingPreferences?.('new')
      });
      if (view !== newMailView || !dialog.open) return;
      currentNewId = dto.id;
      const rec = mount(dto, keyOf(null));
      (id ? rec.body : rec.addresses.to.input).focus({preventScroll: true});
    } catch (error) {
      if (view === newMailView && dialog.open) newMailNotice(error.message, () => standalone(id, requestId));
    }
  }
  async function listNewMail() {
    const view = displayNewMail('Черновики новых писем');
    newMailNotice('Загружаем черновики…');
    const list = node('div', 'new-mail-drafts'), shown = new Set();
    let offset = 0;
    async function page() {
      list.querySelector('[data-page-control]')?.remove();
      try {
        const {drafts, has_more: more} = await api('new?offset=' + offset + '&limit=50');
        if (view !== newMailView || !dialog.open) return;
        if (offset === 0) content.replaceChildren(list);
        for (const draft of drafts) {
          if (shown.has(draft.id)) continue;
          shown.add(draft.id);
          const row = button('', () => standalone(draft.id));
          row.classList.add('new-mail-row'); row.dataset.resumeDraft = draft.id;
          row.append(node('strong', '', draft.subject || 'Без темы'));
          const metadata = [draft.to?.join(', ')];
          if (delivery[draft.status]) metadata.push(delivery[draft.status]);
          if (draft.updated_at) metadata.push(new Date(draft.updated_at).toLocaleString('ru', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'}));
          row.append(node('small', '', metadata.filter(Boolean).join(' · ')));
          list.append(row);
        }
        offset += drafts.length;
        if (!offset) {
          list.append(node('p', '', 'Сохранённых новых писем пока нет.'), button('Написать письмо', () => standalone(null, crypto.randomUUID())));
        } else if (more) {
          const next = button('Ещё черновики', page); next.dataset.pageControl = ''; list.append(next);
        }
      } catch (error) {
        if (view !== newMailView || !dialog.open) return;
        if (!offset) newMailNotice(error.message, page);
        else {
          const retry = node('div', 'compose-notice', error.message); retry.dataset.pageControl = '';
          retry.append(' ', button('Повторить', page)); list.append(retry);
        }
      }
    }
    await page();
  }
  async function closeNewMail() {
    const id = currentNewId, rec = records.get(id);
    if (rec?.busy === 'send') { dialog.close(); return; }
    if (rec?.busy) return;
    if (rec?.dirty && !await save(rec)) return;
    if (id === currentNewId && dialog.open) dialog.close();
  }
  if (enabled && dialog) {
    for (const control of document.querySelectorAll('[data-new-mail-controls]')) control.hidden = false;
    for (const control of document.querySelectorAll('[data-new-mail]')) control.addEventListener('click', () => {
      if (!dialog.open) standalone(null, crypto.randomUUID());
    });
    for (const control of document.querySelectorAll('[data-new-mail-drafts]')) control.addEventListener('click', listNewMail);
    document.getElementById('newMailClose').addEventListener('click', closeNewMail);
    dialog.addEventListener('cancel', event => { event.preventDefault(); closeNewMail(); });
    dialog.addEventListener('close', () => { ++newMailView; currentNewId = null; content.replaceChildren(); });
  }
  function clear(erase = true) {
    ownerGeneration++; lookupSequence++;
    for (const rec of records.values()) {
      clearTimeout(rec.timer); clearTimeout(rec.pollTimer); clearTimeout(rec.copyRefreshTimer); rec.el.remove();
    }
    if (erase) {
      receiptIds = [];
      try { sessionStorage.removeItem(receiptsKey); } catch {}
    }
    records.clear(); openings.clear(); discarded.clear(); sources.clear(); signature = undefined; timeline = null;
    if (dialog?.open) {
      currentNewId = null; ++newMailView;
      newMailNotice('Войдите в почтовую панель.');
    }
  }
  window.addEventListener('beforeunload', event => {
    if ([...records.values()].some(rec => rec.dirty || rec.saving || rec.busy === 'files')) { event.preventDefault(); event.returnValue = true; }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) for (const rec of records.values()) if (rec.dirty) save(rec);
  });
  function generating(archiveId, targetId) {
    for (const rec of records.values()) rec.el.toggleAttribute('data-generating',
      Boolean(archiveId && rec.el.dataset.anchor === String(archiveId) && (!targetId || rec.dto.id === targetId)));
  }
  return {enabled, modes, sync, open, apply, clear, generating};
})();
