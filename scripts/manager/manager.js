'use strict';

// Keep the manager credential out of HTTP request URLs and the address bar.
const storageKey = 'community-manager';
let token = location.hash.slice(1);
history.replaceState(null, '', '/');
try {
  if (!token) token = sessionStorage.getItem(storageKey) || '';
  else sessionStorage.setItem(storageKey, token);
} catch { /* This session can run without browser storage. */ }

const $ = selector => document.querySelector(selector);
const buttons = [...document.querySelectorAll('[data-action]')];
const backupButtons = [...document.querySelectorAll('[data-backup]')];
const dialog = $('dialog');
const port = $('#port');
const titles = {
  fresh: ['Новая установка', 'Установка сервера'],
  running: ['Работает', 'Почтовый сервер'],
  stopped: ['Остановлен', 'Почтовый сервер'],
  partial: ['Нужна проверка', 'Восстановление запуска'],
  blocked: ['Недоступно', 'Проверьте установку'],
  offline: ['Нет подключения', 'Проверьте Docker'],
  busy: ['В работе', 'Почтовый сервер'],
  closed: ['Сеанс завершён', 'Менеджер закрыт'],
  lost: ['Нет связи', 'Менеджер недоступен'],
};
const work = {
  status: 'Проверяем сервер…', install: 'Устанавливаем сервер…',
  start: 'Запускаем сервер…', stop: 'Останавливаем сервер…', restart: 'Перезапускаем сервер…',
  choose: 'Выберите папку сервера', verify: 'Проверяем подпись…', updates_on: 'Запускаем компонент…',
  updates_off: 'Останавливаем компонент…', close: 'Закрываем менеджер…',
  backup_now: 'Создаём резервную копию…', backup_refresh: 'Обновляем список копий…',
  backup_pick: 'Выберите папку для копий', backup_default: 'Возвращаем папку по умолчанию…',
  backup_schedule: 'Сохраняем расписание…', backup_verify: 'Проверяем целостность копии…',
  backup_export: 'Сохраните ключ проверки', restore_pick: 'Выберите копию и ключ проверки',
  restore_confirm: 'Восстанавливаем сервер…', restore_cancel: 'Отменяем выбор…',
  start_restored: 'Запускаем восстановленный сервер…',
};
const prompts = {
  stop: ['Остановить сервер?', 'Почта станет недоступна до следующего запуска. Письма и настройки сохранятся.', 'Остановить'],
  restart: ['Перезапустить сервер?', 'Во время перезапуска почта будет временно недоступна.', 'Перезапустить'],
  close: ['Закрыть менеджер?', 'Почтовый сервер останется в текущем состоянии. Для управления снова откройте менеджер на компьютере.', 'Закрыть'],
  updates_on: ['Начать восстановление?', 'Компонент проверит прерванную операцию. Во время восстановления почта может быть недоступна.', 'Восстановить'],
  backup_now: ['Создать резервную копию?', 'Сохраните черновики и дождитесь завершения отправок. Почта временно остановится. Копия содержит пароли и хранится без шифрования.', 'Создать копию'],
  backup_default: ['Вернуть папку по умолчанию?', 'Новые копии будут храниться в папке сервера. Старые останутся на прежнем месте.', 'Вернуть'],
  start_restored: ['Прежний сервер выключен?', 'Убедитесь, что прежний сервер остановлен. Два сервера могут одновременно обратиться к одному ящику. После запуска войдите заново и проверьте состояние исходящих писем.', 'Да, запустить'],
};
let timer, hideTimer, pending, last;

function hideCode() {
  clearTimeout(hideTimer);
  $('#secret').hidden = true;
  $('#code').value = '';
  $('#feedback').textContent = '';
  $('[data-action="code"]').hidden = $('#setup').hidden;
}

$('#hide').onclick = () => {
  hideCode();
  $('[data-action="code"]').focus();
};
$('#copy').onclick = async () => {
  const field = $('#code');
  try {
    await navigator.clipboard.writeText(field.value);
    $('#feedback').textContent = 'Код скопирован.';
  } catch {
    field.select();
    $('#feedback').textContent = 'Скопируйте выделенный код вручную.';
  }
};
window.addEventListener('pagehide', hideCode);

function address(number) {
  return Number.isInteger(number) && number > 0 && number <= 65535 ? 'http://127.0.0.1:' + number : '';
}

function validPort(input) {
  return /^[1-9][0-9]{3,4}$/.test(input.value) && +input.value >= 1024 && +input.value <= 65535;
}

function portForm(form, input, error, submit) {
  input.oninput = () => {
    form.querySelector('output').textContent = validPort(input) ? address(+input.value) : '';
    error.textContent = '';
    input.removeAttribute('aria-invalid');
  };
  input.oninput();
  form.noValidate = true;
  form.onsubmit = event => {
    event.preventDefault();
    if (!validPort(input)) {
      error.textContent = 'Введите целое число от 1024 до 65535.';
      input.setAttribute('aria-invalid', 'true');
      input.focus();
      return;
    }
    submit(+input.value);
  };
}
portForm($('#install'), port, $('#invalid'), number => request('install', {port:number}));
portForm($('#restore'), $('#restorePort'), $('#restoreInvalid'), number => {
  const preview = last.backups?.preview;
  if (!preview) return;
  confirmAction('restore_confirm', {token:preview.token, port:number}, [
    'Восстановить отдельный сервер?',
    'Копия от ' + dateText(preview.created) + ' будет восстановлена на порту ' + number +
      '. Текущая установка сохранится. Старые сеансы будут завершены. Перед запуском выключите прежний сервер.',
    'Восстановить',
  ]);
});

const frequency = $('#frequency');
const weekday = $('#weekday');
const scheduleTime = $('#scheduleTime');
let backupMode, savedSchedule, expandedCount = 5, historyKey, selectedPreview;

function dateText(epoch) {
  return new Date(epoch * 1000).toLocaleString('ru-RU', {
    day:'numeric', month:'short', year:'numeric', hour:'2-digit', minute:'2-digit',
  });
}

function sizeText(bytes) {
  const units = ['Б', 'КиБ', 'МиБ', 'ГиБ', 'ТиБ'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return bytes.toLocaleString('ru-RU', {maximumFractionDigits:1}) + ' ' + units[unit];
}

function scheduleValues() {
  return {frequency:frequency.value, time:scheduleTime.value || '03:00', day:+weekday.value};
}

function showScheduleFields() {
  $('#weekdayField').hidden = frequency.value !== 'weekly';
  $('#timeField').hidden = scheduleTime.disabled = frequency.value === 'off';
  const saved = savedSchedule === JSON.stringify(scheduleValues());
  $('[data-backup=backup_schedule]').disabled = saved || $('#refresh').disabled;
  const state = $('#scheduleState');
  state.classList.toggle('unsaved', !saved);
  state.textContent = saved ? state.dataset.status : 'Не сохранено';
}

$('#schedule').oninput = showScheduleFields;
$('#schedule').onsubmit = event => {
  event.preventDefault();
  const plan = scheduleValues();
  if (savedSchedule === JSON.stringify(plan)) return;
  if (plan.frequency === 'off') request('backup_schedule', plan);
  else {
    const when = plan.frequency === 'daily' ? 'Каждый день' :
      ['По понедельникам','По вторникам','По средам','По четвергам','По пятницам','По субботам','По воскресеньям'][plan.day];
    confirmAction('backup_schedule', plan, [
      'Сохранить расписание?',
      when + ' в ' + plan.time + ' почта будет ненадолго останавливаться для создания копии. ' +
      'Файлы с письмами и паролями сохраняются без шифрования. Выберите закрытую папку.',
      'Сохранить',
    ]);
  }
};

function historyList(backup, allowed) {
  const list = $('#backupHistory');
  const items = backup.items || [];
  const shown = items.slice(0, expandedCount);
  const signature = JSON.stringify([allowed,shown]);
  // Keep the focused control and the owner's place across passive polls.
  if (signature !== historyKey) {
    historyKey = signature;
    list.replaceChildren();
    for (const item of shown) {
      const row = document.createElement('li');
      const info = document.createElement('div');
      const details = document.createElement('details');
      const label = document.createElement('summary');
      const origin = item.reason === 'scheduled' ? 'По расписанию' : 'Вручную';
      label.textContent = item.created ? dateText(item.created) : 'Неизвестная копия';
      const id = document.createElement('small');
      id.textContent = (item.version ? origin + ' · v' + item.version + ' · ' : '') + 'Папка ' + item.id;
      details.append(label,id);
      const state = document.createElement('small');
      state.dataset.valid = item.valid && !item.checked ? '' : String(item.valid);
      state.textContent = item.valid ? (item.checked ? 'Проверена ' + dateText(item.checked) : 'Ожидает проверки') :
        'Повреждена · не используйте для восстановления';
      info.append(details,state);
      const size = document.createElement('span');
      size.textContent = item.bytes ? sizeText(item.bytes) : '—';
      row.append(info,size);
      if (allowed) {
        const check = document.createElement('button');
        check.className = 'link';
        check.textContent = item.valid ? 'Проверить' : 'Проверить снова';
        check.setAttribute('aria-label', check.textContent + (item.created ? ' копию от ' + label.textContent : ' копию ' + item.id));
        check.onclick = () => request('backup_verify', {id:item.id});
        row.append(check);
      }
      list.append(row);
    }
  }
  $('#emptyHistory').hidden = !!items.length;
  $('#moreCopies').hidden = items.length <= expandedCount;
}

$('#moreCopies').onclick = () => {
  expandedCount += 10;
  historyList(last.backups, last.actions.includes('backup_verify'));
};

function showBackups(mode) {
  backupMode = mode;
  render(last);
  $('#heading').focus();
}

$('#backupOpen').onclick = () => showBackups(last.backups.mode);
$('#backupBack').onclick = () => showBackups(null);

function renderBackups(data, actions, busy) {
  const b = data.backups;
  const fresh = b?.mode === 'fresh';
  const interrupted = fresh && !b?.preview && !actions.includes('install') && actions.includes('restore_pick');
  if (!busy && (!b || b.mode !== backupMode)) {
    backupMode = null;
    selectedPreview = savedSchedule = historyKey = null;
    expandedCount = 5;
  }
  if (!busy && (interrupted || b?.preview)) backupMode = b.mode;
  const visible = !!backupMode && !busy && !!b;
  $('main').toggleAttribute('data-backup', visible);
  const restoreBlocked = fresh && b.picker && !actions.includes('restore_pick');
  $('#backupOpen').hidden = !b || visible || !!busy || restoreBlocked;
  $('#backupBack').hidden = !visible || interrupted || !!b?.preview;
  $('#backupPanel').hidden = !visible;
  $('#restoredNote').hidden = !data.restored || !!busy || visible;
  if (!b || busy) return;

  const title = fresh ? 'Восстановить из копии' : 'Резервные копии';
  if (!visible) {
    $('#backupOpen strong').textContent = title;
    $('#backupSummary').classList.toggle('failed', !!b.error || (!!b.last && !b.last.ok));
    $('#backupSummary').textContent = b.error && b.message ? b.message :
      fresh ? 'Перенести почту в новую установку' :
      b.last ? (b.last.ok ? 'Последняя копия · ' : 'Ошибка копирования · ') + dateText(b.last.at) :
      b.frequency === 'off' ? 'Создать копию или настроить расписание' : 'Расписание включено';
    return;
  }
  $('#backupBack span').textContent = titles[data.state][1];
  $('#heading').textContent = interrupted ? 'Завершить восстановление' : title;
  $('#message').textContent = interrupted ? 'Повторно выберите ту же копию и укажите прежний порт.' :
    fresh && !b.preview ? 'Менеджер проверит копию до создания нового сервера.' : '';
  $('#backupFresh').hidden = !fresh;
  $('#backupInstalled').hidden = fresh;
  $('#backupResult').textContent = b.message || '';
  $('#backupResult').classList.toggle('failed', !!b.error);
  for (const button of backupButtons) {
    button.hidden = !actions.includes(button.dataset.backup);
  }
  if (fresh) {
    $('#pickerMissing').hidden = b.picker;
    $('#restoreSource').hidden = !!b.preview;
    $('#restorePreview').hidden = !b.preview;
    if (b.preview) {
      const {created, bytes, version, token} = b.preview;
      $('#restoreInfo').textContent = dateText(created) + ' · ' + sizeText(bytes) + ' · v' + version;
      if (selectedPreview !== token) {
        const input = $('#restorePort');
        input.value = String(data.port || (validPort(port) ? +port.value : 8000));
        input.oninput();
      }
    }
    selectedPreview = b.preview?.token;
    return;
  }
  $('#backupStopped').hidden = data.state !== 'stopped';
  $('#backupLocation').textContent = b.location;
  $('#backupDestinationNote').textContent = b.picker ?
    'Для каждой установки создаётся своя папка. Старые копии останутся на прежнем месте.' :
    'Чтобы выбрать папку и сохранить ключ проверки, установите Python с поддержкой Tk.';
  $('[data-backup=backup_default]').hidden ||= !b.custom;
  const current = JSON.stringify({frequency:b.frequency, time:b.time, day:b.day});
  if (current !== savedSchedule) {
    frequency.value = b.frequency;
    weekday.value = String(b.day);
    scheduleTime.value = b.time;
    savedSchedule = current;
  }
  $('#scheduleState').dataset.status = b.frequency === 'off' ? 'Выключено' : !b.active ?
    'Ожидает запуска' : b.next ? 'Следующая · ' + dateText(b.next) : 'Включено';
  showScheduleFields();
  $('#lastBackup').textContent = b.last ? dateText(b.last.at) + ' · ' + b.last.message : '';
  $('#lastBackup').classList.toggle('failed', !!b.last && !b.last.ok);
  $('#exportNote').textContent = b.keySaved ?
    'Ключ проверки сохранён. Для переноса понадобится этот файл и папка копии.' :
    'Сохраните Community-Recovery.key отдельно от копий. Без ключа проверки перенести почту на другой сервер не получится.';
  $('[data-backup=backup_export]').textContent = b.keySaved ? 'Сохранить ключ ещё раз' : 'Сохранить ключ проверки';
  historyList(b, actions.includes('backup_verify'));
}

function render(data) {
  const {state, busy, setup, message, error, updates, version, folder} = data;
  const actions = busy ? [] : data.actions || [];
  const show = busy ? 'busy' : state;
  const [badge, title] = titles[show];
  const url = state === 'running' && !busy ? address(data.port) : '';
  const main = $('main');
  const changed = main.dataset.state !== show;
  main.dataset.state = show;
  if ($('#status').textContent !== badge) $('#status').textContent = badge;
  $('#version').textContent = version ? 'v' + version : '';
  $('#heading').textContent = busy ? work[busy] : title;
  const alert = typeof error === 'string' ? error : error ? message : '';
  const description = busy || error ? '' : message || '';
  if ($('#error').textContent !== alert) $('#error').textContent = alert;
  if ($('#message').textContent !== description) $('#message').textContent = description;
  $('#refresh').hidden = state === 'closed' || !!busy;
  $('#close').hidden = ['lost', 'closed'].includes(state) || !!busy;
  $('.location').hidden = !folder && !actions.includes('choose');
  $('#folder').textContent = folder || '';
  $('#progress').hidden = !busy;
  $('#waiting').textContent = data.progress || (busy === 'choose' ? 'Папка выбирается на компьютере с менеджером.' :
    busy === 'verify' ? 'Выберите архив ZIP на компьютере с менеджером.' :
    busy === 'install' ? 'Первая сборка может занять несколько минут. Оставьте менеджер открытым.' :
    busy === 'updates_off' ? 'Ждём завершения текущей операции.' : 'Дождитесь завершения операции.');
  $('#install').hidden = !actions.includes('install');
  $('#requirements').hidden = busy || !['fresh','offline'].includes(state);
  $('#signature').hidden = !actions.includes('verify') && !(state === 'fresh' && !busy && data.verified);
  $('#signature h2').textContent = data.verified ? 'Подпись проверена' : 'Подпись выпуска';
  $('#signature p').hidden = !!data.verified;
  $('#setup').hidden = !(url && setup && actions.includes('code'));
  if ($('#setup').hidden || data.folder !== last?.folder || data.port !== last?.port) hideCode();
  if (!$('#setup').hidden && data.code) {
    $('#code').value = data.code;
    delete data.code;
    $('#secret').hidden = false;
    hideTimer = setTimeout(hideCode, 120000);
    $('#copy').focus();
  }
  $('#updates').hidden = !actions.some(action => ['updates_on','updates_off'].includes(action));
  const recovery = state === 'blocked' && actions.includes('updates_on');
  $('[data-action="updates_on"]').textContent = recovery ? 'Восстановить после сбоя' : 'Запустить компонент обновлений';
  $('#updateHelp').textContent = updates ?
    'Компонент работает. В почте откройте «Настройки → О приложении и обновления». Оставьте менеджер открытым до завершения.' :
    recovery ? 'Запустите компонент обновлений, чтобы завершить восстановление прерванной установки.' :
    'Для установки подписанных выпусков из настроек почты запустите локальный компонент. Он работает, пока открыт менеджер.';
  $('#server').hidden = !url;
  $('#address').textContent = url;
  for (const button of buttons) {
    const key = button.dataset.action;
    button.hidden = !actions.includes(key) || (key === 'code' && !$('#secret').hidden) ||
      (key === 'verify' && !!data.verified);
  }
  $('#open').hidden = !url;
  $('#open').removeAttribute('href');
  if (url) $('#open').href = url + (setup ? '/setup' : '/');
  $('#open span').textContent = setup ? 'Открыть мастер' : 'Открыть почту';
  $('footer').hidden = !$('footer > :not([hidden])');
  renderBackups(data, actions, busy);
  if (last && changed) $('#heading').focus({preventScroll:true});
  last = data;
}

function finish(message) {
  token = '';
  try { sessionStorage.removeItem(storageKey); } catch { /* Storage is optional. */ }
  render({state:'closed', message});
}

async function request(action, fields = {}) {
  if (!token || pending || dialog.open || (action !== 'status' && $('#refresh').disabled) ||
      (action !== 'status' && action !== 'close' &&
      !last?.actions?.includes(action))) return;
  clearTimeout(timer);
  pending = true;
  let checking = false;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 90000);
  try {
    const response = await fetch('/api', {
      method:'POST', cache:'no-store', credentials:'omit', mode:'same-origin', redirect:'error',
      headers:{'Content-Type':'application/json', 'X-Manager-Token':token},
      body:JSON.stringify({action, ...fields}), signal:controller.signal,
    });
    if (response.status === 403) {
      finish('Сеанс истёк. Снова откройте менеджер из папки Community.');
      return;
    }
    const data = await response.json();
    if (data.closed) finish('Эту вкладку можно закрыть. Состояние почтового сервера не изменилось.');
    // Keep an in-progress form, focus and code intact during passive Docker checks.
    else if (data.busy === 'status' && last && !last.busy && last.state !== 'lost') checking = true;
    else if (data.state && Object.hasOwn(titles, data.state)) render(data);
    else throw Error();
  } catch {
    render({state:'lost', message:'Проверьте состояние ещё раз. Если менеджер завершил работу, снова откройте его из папки Community.'});
  } finally {
    clearTimeout(timeout);
    pending = false;
    for (const control of [...buttons, $('#refresh'), $('#close')]) control.disabled = checking;
    for (const control of [...backupButtons, ...document.querySelectorAll('#backupHistory button')]) {
      control.disabled = checking;
    }
    if (!checking && !$('#backupPanel').hidden && !$('#backupInstalled').hidden) showScheduleFields();
    if (token && last.state !== 'lost') timer = setTimeout(() => request('status'), last.busy || checking ? 1200 : 20000);
  }
}

function confirmAction(action, fields, prompt = prompts[action]) {
  if (pending || dialog.open || last.busy || $('#refresh').disabled) return;
  clearTimeout(timer);
  const [title, body, label] = prompt;
  $('#confirm-title').textContent = title;
  $('#confirm-body').textContent = action === 'close' && last.updates ?
    'Компонент обновлений завершит работу после текущей операции. Почтовый сервер останется в текущем состоянии.' : body;
  $('#confirm').textContent = label;
  dialog.returnValue = '';
  dialog.onclose = () => dialog.returnValue === 'confirm' ? request(action, fields) : request('status');
  dialog.showModal();
}

for (const button of [...buttons,...backupButtons]) {
  const action = button.dataset.action || button.dataset.backup;
  if (button.type !== 'submit' || !button.form) button.onclick = () => {
    if (prompts[action] && (action !== 'updates_on' || last.state === 'blocked')) confirmAction(action);
    else request(action);
  };
}
$('#refresh').onclick = () => request('status');
$('#close').onclick = () => confirmAction('close');
if (/^[\w-]{43}$/.test(token)) request('status');
else finish('Запустите менеджер из папки Community, чтобы открыть новый сеанс.');
