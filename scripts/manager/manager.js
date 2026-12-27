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
};
const prompts = {
  stop: ['Остановить сервер?', 'Почта станет недоступна до следующего запуска. Письма и настройки сохранятся.', 'Остановить'],
  restart: ['Перезапустить сервер?', 'Во время перезапуска почта будет временно недоступна.', 'Перезапустить'],
  close: ['Закрыть менеджер?', 'Почтовый сервер останется в текущем состоянии. Для управления снова откройте менеджер на компьютере.', 'Закрыть'],
  updates_on: ['Начать восстановление?', 'Компонент проверит прерванную операцию. Во время восстановления почта может быть недоступна.', 'Восстановить'],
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

function validPort() {
  return /^[1-9][0-9]{3,4}$/.test(port.value) && +port.value >= 1024 && +port.value <= 65535;
}
port.oninput = () => {
  $('output').textContent = validPort() ? address(+port.value) : '';
  $('#invalid').textContent = '';
  port.removeAttribute('aria-invalid');
};
port.oninput();
$('#install').noValidate = true;
$('#install').onsubmit = event => {
  event.preventDefault();
  if (!validPort()) {
    $('#invalid').textContent = 'Введите целое число от 1024 до 65535.';
    port.setAttribute('aria-invalid', 'true');
    port.focus();
    return;
  }
  request('install', +port.value);
};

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
  $('#waiting').textContent = busy === 'choose' ? 'Папка выбирается на компьютере с менеджером.' :
    busy === 'verify' ? 'Выберите архив ZIP на компьютере с менеджером.' :
    busy === 'install' ? 'Первая сборка может занять несколько минут. Оставьте менеджер открытым.' :
    busy === 'updates_off' ? 'Ждём завершения текущей операции.' : 'Дождитесь завершения операции.';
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
  if (last && changed) $('#heading').focus({preventScroll:true});
  last = data;
}

function finish(message) {
  token = '';
  try { sessionStorage.removeItem(storageKey); } catch { /* Storage is optional. */ }
  render({state:'closed', message});
}

async function request(action, portNumber) {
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
      body:JSON.stringify({action, port:portNumber}), signal:controller.signal,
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
    if (token && last.state !== 'lost') timer = setTimeout(() => request('status'), last.busy || checking ? 1200 : 20000);
  }
}

function confirmAction(action) {
  if (pending || dialog.open || last.busy) return;
  clearTimeout(timer);
  const [title, body, label] = prompts[action];
  $('#confirm-title').textContent = title;
  $('#confirm-body').textContent = action === 'close' && last.updates ?
    'Компонент обновлений завершит работу после текущей операции. Почтовый сервер останется в текущем состоянии.' : body;
  $('#confirm').textContent = label;
  dialog.returnValue = '';
  dialog.onclose = () => request(dialog.returnValue === 'confirm' ? action : 'status');
  dialog.showModal();
}

for (const button of buttons) {
  const action = button.dataset.action;
  if (action !== 'install') button.onclick = () => {
    if (prompts[action] && (action !== 'updates_on' || last.state === 'blocked')) confirmAction(action);
    else request(action);
  };
}
$('#refresh').onclick = () => request('status');
$('#close').onclick = () => confirmAction('close');
if (/^[\w-]{43}$/.test(token)) request('status');
else finish('Запустите менеджер из папки Community, чтобы открыть новый сеанс.');
