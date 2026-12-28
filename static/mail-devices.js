'use strict';

(() => {
  const panel = document.querySelector('[data-settings-section=devices]');
  if (!document.querySelector('meta[name=mail-devices][content=enabled]')) {
    document.querySelector('[data-settings-nav=devices]').remove();
    panel.remove();
    return;
  }
  const api = '/api/workspace/devices';
  const dialog = document.getElementById('mailSettingsDialog');
  const list = document.getElementById('deviceList');
  const notice = document.getElementById('deviceNotice');
  const refresh = document.getElementById('deviceRefresh');
  const format = new Intl.DateTimeFormat('ru-RU', {dateStyle:'medium',timeStyle:'medium'});
  let busy = false;

  function element(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text) el.textContent = text;
    return el;
  }

  function button(text, fn) {
    const b = element('button', 'button', text);
    b.type = 'button';
    b.addEventListener('click', fn);
    return b;
  }

  function row(device) {
    const item = element('div', 'settings-row');
    const label = device.client === 'aima' ? 'aima' : 'Браузер или другой клиент';
    const title = label + ' · ' + device.id.slice(0, 6);
    const info = element('span', 'device-info', title);
    info.append(element('small', 'settings-help', 'Вход ' + format.format(new Date(device.created_at))),
      element('small', 'settings-help', 'До ' + format.format(new Date(device.expires_at))));
    item.append(info);
    if (device.current) {
      item.append(element('span', 'device-current', 'Этот сеанс'));
    } else {
      const actions = element('div', 'device-actions');
      const ask = button('Завершить', () => {
        const cancel = button('Отмена', () => {
          actions.replaceChildren(ask);
          ask.focus();
        });
        actions.replaceChildren(element('span','device-question','Завершить сеанс «' + title + '»?'),
          cancel, button('Завершить сеанс', () => update(device.id)));
        cancel.focus();
      });
      ask.setAttribute('aria-label', 'Завершить сеанс ' + title);
      actions.append(ask);
      item.append(actions);
    }
    return item;
  }

  async function update(id) {
    if (busy) return;
    busy = true;
    refresh.disabled = true;
    list.inert = true;
    let message = '';
    notice.textContent = id ? 'Завершаем сеанс…' : 'Обновляем список…';
    const request = async (path, method) => {
      const result = await fetch(path, {method,cache:'no-store',redirect:'error'});
      if (result.status === 401) throw new Error('login');
      if (!result.ok && !(method === 'DELETE' && result.status === 404)) throw new Error('request');
      return result;
    };
    try {
      if (id) {
        const result = await request(api + '/' + id, 'DELETE');
        message = result.status === 404 ? 'Сеанс уже завершён. ' : 'Сеанс завершён. ';
      }
      const result = await request(api, 'GET');
      const {items} = await result.json();
      list.replaceChildren(...items.sort((a,b) => Number(b.current)-Number(a.current)).map(row));
      notice.textContent = message;
    } catch (e) {
      list.replaceChildren();
      notice.textContent = message + (e.message === 'login' ? 'Войдите в Community снова.' :
        id && !message ? 'Не удалось подтвердить завершение сеанса. Обновите список.' :
          'Не удалось получить список. Повторите попытку.');
    } finally {
      busy = false;
      refresh.disabled = false;
      list.inert = false;
      if (id && dialog.open && !panel.hidden) refresh.focus();
    }
  }

  document.addEventListener('mail-settings-section', event => {
    if (event.detail === 'devices') update();
  });
  refresh.addEventListener('click', () => update());
})();
