'use strict';

(() => {
  const section = document.getElementById('settingsCompose');
  const owner = document.querySelector('meta[name="mail-draft-scope"]')?.content;
  if (!section || !owner) return;
  const key = 'mail-writing-v1:' + owner;
  section.innerHTML = `
    <label class="settings-row">
      <span>Цитировать исходное письмо
        <small class="settings-help">Добавлять историю под ответом и ответом всем. При пересылке исходное письмо включается всегда.</small>
      </span>
      <input type="checkbox" id="composeIncludeQuote" checked>
    </label>
    <label class="settings-row">
      <span>Обычный текст
        <small class="settings-help">Скрыть панель форматирования и отправлять письма без HTML.</small>
      </span>
      <input type="checkbox" id="composePlainText">
    </label>
    <p class="settings-help">Эти настройки действуют в этом браузере для новых черновиков. Уже созданные сохраняют свой формат и цитирование.</p>
    <p class="settings-status" role="status"></p>`;
  const quote = section.querySelector('#composeIncludeQuote');
  const plain = section.querySelector('#composePlainText');
  const status = section.querySelector('[role="status"]');

  function restore() {
    try {
      const data = JSON.parse(localStorage.getItem(key) || '{}');
      quote.checked = data?.quote !== false;
      plain.checked = data?.plain === true;
      status.textContent = '';
    } catch {
      status.textContent = 'Не удалось прочитать настройки написания в этом браузере.';
    }
  }
  restore();
  window.addEventListener('storage', event => {
    if (event.key === key || event.key === null) restore();
  });
  section.addEventListener('change', () => {
    try {
      localStorage.setItem(key, JSON.stringify({quote: quote.checked, plain: plain.checked}));
      status.textContent = 'Сохранено в этом браузере.';
    } catch {
      status.textContent = 'Не удалось сохранить настройки. Они действуют до перезагрузки страницы.';
    }
  });
  window.mailWritingPreferences = mode => {
    const options = {};
    if (plain.checked) options.plain_text = true;
    if (!quote.checked && (mode === 'reply' || mode === 'reply_all')) options.include_quote = false;
    return options;
  };
})();
