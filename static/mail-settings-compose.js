'use strict';

(() => {
  const section = document.getElementById('settingsCompose');
  const owner = document.querySelector('meta[name="mail-draft-scope"]')?.content;
  if (!section || !owner) return;
  const key = 'mail-writing-v1:' + owner;
  const delayKey = 'mail.composeSendDelay.v1';
  const deliveryEnabled = Boolean(document.querySelector('meta[name="mail-delivery"]'));
  section.innerHTML = `
    <label class="settings-row" ${deliveryEnabled ? '' : 'hidden'}>
      <span>Задержка перед отправкой
        <small class="settings-help" id="composeDelayHelp">Пока идёт отсчёт, отправку можно отменить. Без задержки письмо уйдёт сразу после подтверждения.</small>
      </span>
      <select id="composeSendDelay" aria-describedby="composeDelayHelp">
        <option value="0">Без задержки</option>
        <option value="5">5 секунд</option>
        <option value="10" selected>10 секунд</option>
        <option value="15">15 секунд</option>
        <option value="30">30 секунд</option>
        <option value="60">60 секунд</option>
      </select>
    </label>
    <label class="settings-row">Формат текста
      <select id="composePlainText"><option value="rich">Форматированный</option><option value="plain">Простой</option></select>
    </label>
    <label class="settings-row">
      <span>Цитировать исходное письмо
        <small class="settings-help">Добавлять историю под ответом и ответом всем. При пересылке исходное письмо включается всегда.</small>
      </span>
      <input type="checkbox" id="composeIncludeQuote" checked>
    </label>
    <p class="settings-help">Настройки действуют в этом браузере. Формат и цитирование применяются к новым черновикам.${deliveryEnabled ? ' Задержка не меняет время уже поставленных в очередь и запланированных писем.' : ''}</p>
    <p class="settings-status" role="status"></p>`;
  const quote = section.querySelector('#composeIncludeQuote');
  const plain = section.querySelector('#composePlainText');
  const delay = section.querySelector('#composeSendDelay');
  const status = section.querySelector('[role="status"]');

  function restore() {
    try {
      const data = JSON.parse(localStorage.getItem(key) || '{}');
      quote.checked = data?.quote !== false;
      plain.value = data?.plain === true ? 'plain' : 'rich';
      status.textContent = '';
    } catch {
      status.textContent = 'Не удалось прочитать настройки написания в этом браузере.';
    }
  }
  function restoreDelay() {
    let value;
    try { value = localStorage.getItem(delayKey); } catch {}
    delay.value = Array.from(delay.options).some(option => option.value === value) ? value : '10';
  }
  restore();
  restoreDelay();
  window.addEventListener('storage', event => {
    if (event.key === key || event.key === null) restore();
    if (event.key === delayKey || event.key === null) restoreDelay();
  });
  section.addEventListener('change', event => {
    try {
      if (event.target === delay) localStorage.setItem(delayKey, delay.value);
      else localStorage.setItem(key, JSON.stringify({quote: quote.checked, plain: plain.value === 'plain'}));
      status.textContent = 'Сохранено в этом браузере.';
    } catch {
      status.textContent = 'Не удалось сохранить настройки. Они действуют до перезагрузки страницы.';
    }
  });
  window.mailSendDelay = () => delay.selectedIndex < 0 ? 10 : Number(delay.value);
  window.mailWritingPreferences = mode => {
    const options = {};
    if (plain.value === 'plain') options.plain_text = true;
    if (!quote.checked && (mode === 'reply' || mode === 'reply_all')) options.include_quote = false;
    return options;
  };
})();
