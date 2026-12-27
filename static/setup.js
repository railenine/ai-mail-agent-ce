(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const form = document.querySelector('form');
  const field = name => form.elements.namedItem(name);
  const value = name => field(name).value.trim();
  const checked = name => field(name).checked;
  const action = name => form.querySelector('[data-fr="' + name + '"]');
  const submit = form.querySelector('[type=submit]');
  const content = byId('content');
  const error = byId('error');
  const part = new URLSearchParams(location.search).get('part');
  const query = ['hermes', 'smtp'].includes(part) ? '?part=' + part : '';
  const mailSettings = ['imapHost', 'imapPort', 'imapLogin', 'smtpHost', 'smtpPort', 'smtpLogin', 'smtpTLS', 'smtpMethod'];
  const routes = {first: [1, 2, 3, 4, 5, 6], mail: [3, 4], smtp: [3], sync: [4], hermes: [5]};
  const section = n => byId('step-' + n);
  const heading = n => section(n).querySelector('h1');
  const nameOf = n => section(n).dataset.title || heading(n).textContent;
  const mobile = byId('progress');
  const mobileLogo = document.querySelector('aside header').cloneNode(true);
  mobile.prepend(mobileLogo);

  let mode, step, server, busy = false, unlocked = false, edit = null;
  let state = {
    imap: '', smtp: '', helper: '', confirmed: false, manual: new Set(), reconfirm: false,
    folders: [], selected: null, draftFolder: '', delimiter: '', skipped: new Set()
  };
  let theme = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  try {
    const saved = localStorage.getItem('mail.theme');
    if (['light', 'dark'].includes(saved)) theme = saved;
  } catch { /* The system theme also works when storage is disabled. */ }
  document.documentElement.dataset.theme = theme;

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function clearError() {
    error.textContent = '';
    content.append(error);
    for (const input of form.querySelectorAll('[aria-invalid]')) {
      input.removeAttribute('aria-invalid');
      input.removeAttribute('aria-errormessage');
    }
  }

  function fail(message, key) {
    clearError();
    const input = key && field(key);
    const target = input instanceof HTMLElement && !input.closest('[hidden]') ? input : null;
    if (target) {
      const details = target.closest('details');
      if (details) details.open = true;
      (target.closest('.field') || target.closest('label') || target).after(error);
      target.setAttribute('aria-invalid', 'true');
      target.setAttribute('aria-errormessage', error.id);
      target.focus();
    }
    error.textContent = message;
    error.scrollIntoView({block: 'nearest'});
    return false;
  }

  function resetSecrets() {
    for (const name of ['install', 'password', 'repeat', 'app', 'smtpPass', 'code', 'apiKey']) field(name).value = '';
    byId('qr').removeAttribute('src');
    byId('key').textContent = '';
    edit = null;
  }

  function restart(message) {
    resetSecrets();
    for (const n of routes[mode] || []) section(n).hidden = true;
    byId('loading').hidden = true;
    document.querySelector('main').hidden = false;
    document.querySelector('footer').hidden = true;
    mobile.hidden = true;
    byId('restart').hidden = false;
    byId('restart').href = '/setup' + query;
    fail(message);
    byId('restart').focus();
  }

  async function request(path, data, label) {
    busy = true;
    form.setAttribute('aria-busy', 'true');
    form.inert = true;
    submit.disabled = true;
    const previous = submit.textContent;
    submit.textContent = label;
    let response, body;
    try {
      response = await fetch('/api/setup/' + path + query, {
        method: data ? 'POST' : 'GET',
        headers: data ? {'Content-Type': 'application/json'} : {},
        body: data ? JSON.stringify(data) : undefined,
        credentials: 'same-origin', cache: 'no-store', redirect: 'error'
      });
      body = await response.json();
    } catch {
      throw new Error('Сервер не ответил. Проверьте соединение и повторите попытку.');
    } finally {
      submit.disabled = false;
      submit.textContent = previous;
      form.inert = false;
      form.removeAttribute('aria-busy');
      busy = false;
    }
    if (!response.ok) {
      const message = typeof body?.detail === 'string' ? body.detail : 'Не удалось сохранить параметры. Проверьте введённые данные.';
      throw Object.assign(new Error(message), {field: body?.field, status: response.status});
    }
    return body;
  }

  function showError(reason) {
    if (reason.status === 401 || reason.status === 410) {
      if (step === 1 && !unlocked) return fail(reason.message, 'install');
      return restart('Сеанс настройки истёк. Откройте настройки заново.');
    }
    if (!step) return restart(reason.message);
    const key = typeof reason.field === 'string' ? reason.field.split('.').pop() : '';
    const target = key && field(key);
    const panel = target instanceof HTMLElement && target.closest('section');
    if (panel && step === 6 && panel !== section(1)) beginEdit(Number(panel.id.slice(-1)));
    if (panel === section(3) && step === 4 && mode === 'mail') show(3);
    if (panel === section(3) && key === 'box') {
      state.imap = state.smtp = '';
      mailUI();
    }
    fail(reason.message, key);
  }

  function progress() {
    const list = document.querySelector('aside ol');
    list.replaceChildren();
    const steps = routes[mode];
    for (const n of steps) {
      const item = element('li');
      const later = state.skipped.has(n);
      const done = (n < step || edit) && n !== step && !later;
      item.classList.toggle('done', !!done);
      if (n === step) item.setAttribute('aria-current', 'step');
      item.append(element('span', done ? '✓' : steps.indexOf(n) + 1), nameOf(n));
      if (later && step !== n) item.append(element('small', 'Позже'));
      list.append(item);
    }
    mobileLogo.hidden = step !== 1 && steps.length > 1;
    const index = steps.indexOf(step) + 1;
    mobile.querySelector('span').textContent = 'Шаг ' + index + ' из ' + steps.length + (step === 1 ? ' · ' + nameOf(1) : '');
    mobile.querySelector('progress').max = steps.length;
    mobile.querySelector('progress').value = index;
  }

  function controls() {
    const back = action('back');
    back.hidden = step === 1;
    back.textContent = edit ? 'Отмена' : 'Назад';
    const later = action('later');
    later.hidden = !(mode === 'first' && [3, 4, 5].includes(step) && !(step === 4 && state.skipped.has(3))
      || mode === 'mail' && step === 4);
    later.textContent = step === 4 ? 'Отложить загрузку' : 'Настроить позже';
    const proceed = edit ? 'Сохранить' : mode !== 'first' && step === routes[mode].at(-1) ? 'Сохранить и открыть почту' : 'Продолжить';
    let label = proceed;
    if (step === 1 && !unlocked) label = 'Начать настройку';
    if (step === 3) {
      if (!readyMail()) label = 'Проверить подключение';
      else if (!checked('receiveOnly') && state.smtp === 'bad') label = 'Продолжить без отправки';
    }
    if (step === 5 && state.helper !== 'ok') label = state.helper === 'bad' ? 'Повторить проверку' : 'Проверить доступность';
    if (step === 6) label = 'Открыть почту';
    submit.textContent = label;
  }

  function mask() {
    for (const button of form.querySelectorAll('[data-fr=eye]')) {
      button.previousElementSibling.type = 'password';
      eyeLabel(button);
    }
  }

  function eyeLabel(button) {
    const input = button.previousElementSibling;
    button.textContent = input.type === 'password' ? 'Показать' : 'Скрыть';
    button.setAttribute('aria-label', button.textContent + ' · ' + input.labels[0].textContent);
  }

  function show(n) {
    clearError();
    mask();
    step = n;
    form.dataset.step = n;
    form.querySelectorAll('section').forEach(node => { node.hidden = node !== section(n); });
    if (n === 2) factor();
    if (n === 3) mailUI();
    if (n === 4) {
      byId('no-mail').hidden = !state.skipped.has(3);
      byId('sync').hidden = state.skipped.has(3);
      if (!state.skipped.has(3)) { folders(); space(); }
    }
    if (n === 5) helperUI();
    if (n === 6) review();
    controls();
    progress();
    content.scrollTop = 0;
    heading(n).focus({preventScroll: true});
  }

  // Keep the uncommitted copy in this page only. Discard it on back, Escape or completion.
  function beginEdit(n) {
    const values = new Map();
    for (const input of form.querySelectorAll('input:not([name=folder]),select')) {
      values.set(input, input.type === 'checkbox' ? input.checked : input.value);
    }
    edit = {n, values, state: structuredClone(state), external: byId('external').open};
    show(n);
  }

  function back() {
    if (busy) return;
    if (edit) {
      const {n, values} = edit;
      for (const [input, saved] of values) {
        if (input.type === 'checkbox') input.checked = saved;
        else input.value = saved;
      }
      byId('external').open = edit.external;
      state = edit.state;
      edit = null;
      show(6);
      action('edit-' + n).focus();
    } else if (mode !== 'first' && step === routes[mode][0]) {
      resetSecrets();
      location.replace('/');
    } else if (step > 1) show(step - 1);
  }

  async function advance(later = false) {
    if (later) state.skipped.add(step);
    else state.skipped.delete(step);
    if (step === 3 && later) state.skipped.add(4);
    if (step === 4 && state.skipped.has(3)) state.skipped.add(4);
    if (step === 5 && later) {
      field('archive').checked = field('newMail').checked = false;
      field('assistant').value = field('apiKey').value = field('bio').value = '';
      state.helper = '';
    }
    if (mode !== 'first' && step === routes[mode].at(-1)) return finish();
    if (step === 3 && edit && !later && (edit.state.skipped.has(3) ||
      ['box', 'imapHost', 'imapLogin', 'imapPort'].some(k => edit.values.get(field(k)) !== field(k).value))) {
      return show(4);
    }
    if (edit) { edit = null; show(6); }
    else show(step + 1);
  }

  async function unlock() {
    if (!unlocked) {
      if (!server.unlocked) {
        if (!value('install')) return fail('Введите код установки.', 'install');
        Object.assign(server, await request('unlock', {code: value('install')}, 'Проверяем…'));
      }
      unlocked = true;
      field('install').value = '';
      field('install').closest('.field').hidden = true;
      byId('unlocked').hidden = false;
    }
    show(2);
  }

  function factor() {
    byId('factor').hidden = !checked('two');
    const loaded = !!byId('key').textContent;
    byId('enrol').hidden = !loaded || state.confirmed;
    action('totp').hidden = loaded || state.confirmed;
    byId('verified').hidden = !state.confirmed;
  }

  async function enrol() {
    factor();
    if (!checked('two') || byId('key').textContent) return;
    const {secret, qr} = await request('totp', {}, 'Готовим QR-код…');
    if (!secret || !qr?.startsWith('data:image/svg+xml;base64,')) throw new Error('Не удалось получить QR-код.');
    byId('key').textContent = secret;
    byId('qr').src = qr;
    factor();
    field('code').focus();
  }

  async function verify() {
    if (!byId('key').textContent) { await enrol(); return false; }
    if (!/^\d{6}$/.test(value('code'))) return fail('Введите шесть цифр из приложения.', 'code');
    await request('verify', {code: value('code')}, 'Проверяем код…');
    field('code').value = '';
    state.confirmed = true;
    factor();
    submit.focus();
    return true;
  }

  function validEmail(email) {
    return /^[^\s@:]+@[^\s@:]+\.[^\s@:]+$/.test(email) && /^[\x21-\x7e]+$/.test(email);
  }

  async function account() {
    if (!value('name')) return fail('Введите имя.', 'name');
    if (!validEmail(value('email')) || field('email').validity.typeMismatch) {
      return fail('Введите почту для входа. Допустимы только символы ASCII без двоеточия.', 'email');
    }
    const password = field('password').value;
    if (!/^[\x20-\x7e]+$/.test(password) || password.trim().length < 16) {
      return fail('Введите не менее 16 символов ASCII без учёта пробелов по краям.', 'password');
    }
    if (password !== field('repeat').value) return fail('Пароли не совпадают.', 'repeat');
    if (checked('two') && !state.confirmed && !await verify()) return;
    return advance();
  }

  function validHost(host) {
    if (!host || /[\s\\/@?#%]/.test(host)) return false;
    if (host.includes(':')) {
      // The URL parser validates the IPv6 syntax. A host field never includes a port.
      try { return new URL('https://[' + host + ']').hostname.startsWith('['); }
      catch { return false; }
    }
    if (/^[0-9.]+$/.test(host)) {
      const blocks = host.split('.');
      return blocks.length === 4 && blocks.every(n => /^(0|[1-9]\d{0,2})$/.test(n) && Number(n) <= 255);
    }
    return host.length <= 253 && host.split('.').every(n => /^[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?$/i.test(n));
  }

  function boxOK() {
    return validEmail(value('box')) && !field('box').validity.typeMismatch && validHost(value('box').split('@')[1])
      || fail('Проверьте адрес ящика.', 'box');
  }

  function suggest() {
    if (!boxOK()) return;
    const domain = value('box').split('@')[1];
    for (const prefix of ['imap', 'smtp']) {
      if (prefix === 'imap' && mode === 'smtp') continue;
      field(prefix + 'Host').value = prefix + '.' + domain;
      field(prefix + 'Login').value = value('box');
      field(prefix + 'Port').value = prefix === 'imap' ? '993' : '465';
    }
    field('smtpTLS').value = 'TLS';
    field('smtpMethod').value = 'auto';
    state.manual.clear();
    state.reconfirm = false;
    state.imap = state.smtp = '';
    mailUI();
    byId('found').textContent = 'Предполагаемые параметры для ' + domain + '. Сверьте адреса с настройками почтового провайдера.';
  }

  function readyMail() {
    return state.imap === 'ok' && (checked('receiveOnly') || state.smtp === 'ok' || mode !== 'smtp' && state.smtp === 'bad');
  }

  function mailUI() {
    const receive = checked('receiveOnly');
    byId('smtp').hidden = receive;
    byId('receiveHelp').hidden = !receive;
    byId('extra').hidden = checked('same');
    field('approved').closest('label').hidden = !state.reconfirm;
    for (const key of ['imap', 'smtp']) {
      const status = byId(key + 'Result');
      status.className = state[key] === 'ok' ? 'success' : 'warn';
      status.textContent = state[key] === 'ok' ? '✓ Подключено' :
        state[key] === 'bad' ? (state[key + 'Error'] || 'Нет соединения. Проверьте параметры.') : '';
      action('retry-' + key).hidden = state[key] !== 'bad';
    }
    controls();
  }

  function changeMail(key) {
    byId('found').textContent = '';
    if (key === 'box') {
      field('app').value = field('smtpPass').value = '';
      for (const name of ['imapLogin', 'imapHost', 'smtpLogin', 'smtpHost']) {
        if (!state.manual.has(name)) field(name).value = '';
      }
      field('approved').checked = field('allowMove').checked = false;
      state.reconfirm = state.manual.size > 0;
      state.selected = null;
      state.folders = [];
    }
    if (key === 'smtpTLS') field('smtpPort').value = value('smtpTLS') === 'TLS' ? '465' : '587';
    if (key === 'smtpPort') field('smtpTLS').value = Number(value('smtpPort')) === 465 ? 'TLS' : 'STARTTLS';
    if (mailSettings.includes(key)) state.manual.add(key);
    if (key === 'approved' && checked(key) && validEmail(value('box'))) {
      for (const prefix of ['imap', 'smtp']) {
        const host = prefix + 'Host', login = prefix + 'Login';
        if (!state.manual.has(host)) field(host).value = prefix + '.' + value('box').split('@')[1];
        if (!state.manual.has(login)) field(login).value = value('box');
      }
    }
    if (key.startsWith('imap') || ['box', 'app', 'approved'].includes(key)) state.imap = '';
    if (key.startsWith('smtp') || ['box', 'same', 'approved', 'receiveOnly'].includes(key)
      || checked('same') && (key === 'app' || key === 'imapLogin')) state.smtp = '';
    mailUI();
  }

  function mailData() {
    const receiveOnly = checked('receiveOnly'), same = checked('same');
    return {
      box: value('box'), app: field('app').value, receiveOnly, same, allowMove: checked('allowMove'),
      imapHost: value('imapHost'), imapPort: Number(value('imapPort')), imapLogin: value('imapLogin'),
      smtpHost: receiveOnly ? '' : value('smtpHost'), smtpPort: receiveOnly ? 465 : Number(value('smtpPort')),
      smtpLogin: same || receiveOnly ? '' : value('smtpLogin'),
      smtpPass: same || receiveOnly ? '' : field('smtpPass').value,
      smtpMethod: value('smtpMethod'), smtpTLS: receiveOnly ? 'TLS' : value('smtpTLS')
    };
  }

  function hostOK(prefix) {
    const host = prefix + 'Host', port = prefix + 'Port', login = prefix + 'Login';
    if (!validHost(value(host))) return fail('Введите имя сервера, например ' + prefix + '.example.org, или IP-адрес.', host);
    if (!/^\d+$/.test(value(port)) || Number(value(port)) < 1 || Number(value(port)) > 65535) {
      return fail('Укажите порт от 1 до 65535.', port);
    }
    if (prefix === 'smtp' && (Number(value(port)) === 465) !== (value('smtpTLS') === 'TLS')) {
      return fail('Для порта 465 нужен TLS, для остальных портов — STARTTLS.', port);
    }
    if (!(prefix === 'smtp' && checked('same')) && !value(login)) return fail('Укажите логин.', login);
    return true;
  }

  async function checkMail(only) {
    if (!boxOK()) return;
    if (!field('app').value) return fail('Введите пароль приложения.', 'app');
    if (mode === 'first') {
      const secrets = checked('same') || checked('receiveOnly') ? ['app'] : ['app', 'smtpPass'];
      const match = secrets.find(name => field(name).value === field('password').value);
      if (match) return fail('Используйте разные пароли панели и почты.', match);
    }
    if (state.reconfirm && !checked('approved')) return fail('Подтвердите параметры или определите их заново.', 'approved');
    if (!state.manual.size && (!value('imapHost') || !checked('receiveOnly') && !value('smtpHost'))) return suggest();
    if (!hostOK('imap')) return;
    if (!checked('receiveOnly')) {
      if (!hostOK('smtp')) return;
      if (!checked('same') && !field('smtpPass').value) return fail('Введите отдельный пароль SMTP.', 'smtpPass');
    }
    if (!only) {
      if (readyMail()) {
        if (state.smtp === 'bad') field('receiveOnly').checked = true;
        return advance();
      }
      only = checked('receiveOnly') || state.smtp === 'ok' ? 'imap' : state.imap === 'ok' ? 'smtp' : 'both';
    }
    const result = await request('mail', {...mailData(), only}, 'Проверяем…');
    for (const key of ['imap', 'smtp']) {
      if (result[key] === 'skip') continue;
      state[key] = result[key] === 'ok' ? 'ok' : 'bad';
      state[key + 'Error'] = result[key + 'Error'];
    }
    if (result.imap === 'ok') setCatalog(result);
    mailUI();
    const retry = ['imap', 'smtp'].find(k => state[k] === 'bad' && !byId(k).hidden);
    if (retry) {
      action('retry-' + retry).focus();
      byId(retry + 'Result').scrollIntoView({block: 'center'});
    } else submit.focus();
  }

  function setCatalog(catalog) {
    state.draftFolder = catalog.draftFolder || '';
    state.delimiter = catalog.delimiter || '';
    state.folders = [...new Set(catalog.folders || [])].filter(path => path !== state.draftFolder);
    if (state.selected === null) {
      state.selected = state.folders.slice();
      field('drafts').checked = !!state.draftFolder;
    } else {
      const available = new Set(state.folders);
      state.selected = state.selected.filter(path => available.has(path));
    }
    if (!state.draftFolder) field('drafts').checked = false;
  }

  function folderBox(name, text, path, selected) {
    const label = element('label');
    label.className = 'check';
    const input = element('input');
    input.type = 'checkbox';
    input.name = name;
    input.value = path;
    input.checked = selected;
    label.append(input, document.createTextNode(text));
    return label;
  }

  function folders() {
    const host = byId('folders');
    const chosen = new Set(state.selected);
    host.replaceChildren();
    field('drafts').closest('label').hidden = !state.draftFolder;
    if (!state.folders.length) {
      if (!state.draftFolder) host.append(element('small', 'Нет доступных папок. Можно отложить загрузку.'));
      return;
    }
    const all = folderBox('allFolders', 'Все папки', '', false);
    const tree = element('ul');
    host.append(all, tree);
    const branches = new Map([['', tree]]);
    const children = path => {
      if (branches.has(path)) return branches.get(path);
      const li = element('li');
      const nested = element('ul');
      const parts = state.delimiter ? path.split(state.delimiter) : [path];
      const name = parts.pop();
      const parent = parts.join(state.delimiter);
      if (parts.length > 12) return tree;
      const branch = children(parent);
      li.append(element('small', name), nested);
      branch.append(li);
      branches.set(path, nested);
      return nested;
    };
    for (const path of state.folders) {
      const nested = children(path);
      const text = nested === tree ? path : nested.previousElementSibling.textContent;
      const label = folderBox('folder', text, path, chosen.has(path));
      label.title = path;
      if (nested === tree) {
        const item = element('li');
        item.append(label);
        tree.append(item);
      } else nested.previousElementSibling.replaceWith(label);
    }
    markAll();
  }

  function markAll() {
    const all = field('allFolders');
    if (!all) return;
    all.checked = state.selected.length === state.folders.length;
    all.indeterminate = state.selected.length > 0 && !all.checked;
  }

  function selection(key) {
    const nodes = [...byId('folders').querySelectorAll('[name=folder]')];
    if (key === 'allFolders') for (const node of nodes) node.checked = checked(key);
    state.selected = nodes.filter(node => node.checked).map(node => node.value);
    markAll();
  }

  function space() {
    const unavailable = Number(value('reserve')) >= server.freeGiB;
    const status = byId('space');
    const free = Number(server.freeGiB).toLocaleString('ru-RU', {maximumFractionDigits: 2});
    status.classList.toggle('warn', unavailable);
    status.textContent = unavailable ? 'Недостаточно места. Доступно ' + free + ' ГиБ. Уменьшите резерв или отложите загрузку.'
      : 'Свободно ' + free + ' ГиБ. Загрузка приостановится при достижении резерва.';
    return !unavailable;
  }

  function sync() {
    if (!state.skipped.has(3)) {
      if (!state.selected?.length && !checked('drafts')) {
        return fail('Выберите хотя бы одну папку, включите синхронизацию черновиков или отложите загрузку.');
      }
      if (!space()) {
        field('reserve').focus();
        byId('space').scrollIntoView({block: 'nearest'});
        return;
      }
    }
    return advance();
  }

  function helperUI() {
    byId('hermesStatus').textContent = server.hermesAvailable
      ? 'Использовать Hermes, настроенный на сервере Community.'
      : 'Hermes на сервере пока не настроен. Подключите отдельный экземпляр или вернитесь к этому шагу позже.';
    const status = byId('helper');
    status.className = state.helper === 'ok' ? 'success' : 'warn';
    status.textContent = state.helper === 'ok' ? '✓ Подключено' : '';
    controls();
  }

  function helperCredentials() {
    return {assistant: value('assistant'), apiKey: value('apiKey')};
  }

  async function checkHelper() {
    if (state.helper === 'ok') return advance();
    const {assistant, apiKey} = helperCredentials();
    if (assistant || apiKey) {
      let url;
      try { url = new URL(assistant); } catch { /* Show the same inline guidance below. */ }
      if (!url || url.protocol !== 'https:' || /[\s@?#]/.test(assistant) || url.username || url.password) {
        return fail('Укажите адрес отдельного Hermes с https:// без данных для входа.', 'assistant');
      }
      if (!apiKey) return fail('Введите ключ доступа к этому экземпляру Hermes.', 'apiKey');
    }
    try {
      await request('hermes', {assistant, apiKey}, 'Проверяем Hermes…');
      state.helper = 'ok';
    } catch (reason) {
      state.helper = 'bad';
      helperUI();
      throw reason;
    }
    helperUI();
    submit.focus();
  }

  function review() {
    const list = byId('review');
    list.replaceChildren();
    const analysis = checked('newMail')
      ? checked('archive') ? 'Новые письма и архив' : 'Только новые письма'
      : checked('archive') ? 'Только архив' : 'Фоновый анализ выключен';
    const descriptions = {
      2: value('name') + ' · ' + value('email') + (checked('two') && state.confirmed ? ' · Два фактора' : ''),
      3: value('box') + ' · ' + (checked('receiveOnly') ? 'Только получение' : 'Подключено'),
      4: field('period').selectedOptions[0].textContent + ' · ' + field('interval').selectedOptions[0].textContent
        + ' · ' + value('reserve') + ' ГиБ',
      5: 'Ручной чат доступен · ' + analysis
    };
    for (const n of [2, 3, 4, 5]) {
      const row = element('div');
      row.className = 'row';
      const text = element('div');
      const later = n === 5 ? 'Настроить позже · Фоновый анализ выключен' : 'Настроить позже';
      text.append(element('strong', nameOf(n)), element('small', state.skipped.has(n) ? later : descriptions[n]));
      const editButton = element('button', 'Изменить');
      editButton.setAttribute('aria-label', 'Изменить · ' + nameOf(n));
      editButton.type = 'button';
      editButton.dataset.fr = 'edit-' + n;
      editButton.className = 'link';
      row.append(text, editButton);
      list.append(row);
    }
    byId('server').textContent = server.server;
    if (!server.server.startsWith('https://')) {
      byId('serverLabel').textContent = 'Локальный адрес панели';
      byId('serverHelp').hidden = false;
    }
  }

  async function finish() {
    const owner = mode === 'first' ? {
      name: value('name'), email: value('email'), password: field('password').value,
      two: checked('two') && state.confirmed
    } : null;
    const mail = routes[mode].includes(3) && !state.skipped.has(3) ? mailData() : null;
    const sync = routes[mode].includes(4) && !state.skipped.has(4) ? {
      folders: state.selected, drafts: checked('drafts'), period: value('period'),
      interval: Number(value('interval')), reserve: Number(value('reserve'))
    } : null;
    const hermes = routes[mode].includes(5) && !state.skipped.has(5) ? {
      ...helperCredentials(), bio: value('bio'), newMail: checked('newMail'), archive: checked('archive')
    } : null;
    const result = await request('finish', {owner, mail, sync, hermes}, 'Сохраняем…');
    if (!result.ok) throw new Error('Проверьте параметры и повторите сохранение.');
    busy = true;
    form.inert = true;
    resetSecrets();
    location.replace(result.next === '/login' ? '/login' : '/');
  }

  async function copy(button) {
    const isKey = button.dataset.fr === 'key';
    const node = byId(isKey ? 'key' : 'server');
    try {
      await navigator.clipboard.writeText(node.textContent);
      button.textContent = 'Скопировано';
      setTimeout(() => { button.textContent = isKey ? 'Скопировать ключ' : 'Копировать'; }, 1800);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(node);
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      fail('Скопируйте выделенный текст вручную.');
    }
  }

  function onInput(event) {
    const {name} = event.target;
    if (busy || !name) return;
    clearError();
    if (name === 'code') field('code').value = field('code').value.replace(/\D/g, '').slice(0, 6);
    if (name === 'two') {
      state.confirmed = false;
      field('code').value = '';
      enrol().catch(showError);
    }
    if (step === 3) changeMail(name);
    if (name === 'reserve') space();
    if (name === 'folder' || name === 'allFolders') selection(name);
    if (name === 'assistant' || name === 'apiKey') {
      state.helper = '';
      helperUI();
    }
  }

  async function onClick(event) {
    const button = event.target.closest('button[data-fr]');
    if (!button || busy) return;
    clearError();
    const command = button.dataset.fr;
    switch (command) {
      case 'eye': {
        const input = button.previousElementSibling;
        input.type = input.type === 'password' ? 'text' : 'password';
        eyeLabel(button);
        return;
      }
      case 'totp': return enrol();
      case 'verify': return verify();
      case 'back': return back();
      case 'later': return advance(true);
      case 'detect': return suggest();
      case 'retry-imap': return checkMail('imap');
      case 'retry-smtp': return checkMail('smtp');
      case 'mail': return show(3);
      case 'copy':
      case 'key': return copy(button);
    }
    if (command.startsWith('edit-')) beginEdit(Number(command.slice(5)));
  }

  form.addEventListener('input', onInput);
  form.addEventListener('click', event => onClick(event).catch(showError));
  form.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.repeat) { event.preventDefault(); back(); }
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (busy || !step) return;
    clearError();
    const handlers = {1: unlock, 2: account, 3: checkMail, 4: sync, 5: checkHelper, 6: finish};
    Promise.resolve(handlers[step]()).catch(showError);
  });

  async function start() {
    server = await request('status', null, 'Загрузка…');
    mode = server.mode;
    if (mode === 'done') return location.replace('/');
    if (!Object.hasOwn(routes, mode)) throw new Error('Проверьте доступность сервера.');
    if (mode === 'smtp') {
      for (const name of ['box', 'imapHost', 'imapLogin', 'imapPort']) {
        field(name).value = server[name];
        field(name).readOnly = true;
      }
      field('receiveOnly').closest('label').hidden = true;
      field('allowMove').checked = server.allowMove;
      field('allowMove').closest('label').hidden = true;
    }
    if (mode === 'sync') setCatalog(server);
    byId('loading').hidden = true;
    document.querySelector('main').hidden = false;
    if (mode === 'first' && server.unlocked) return unlock();
    show(routes[mode][0]);
  }

  addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
  });
  start().catch(showError);
})();
