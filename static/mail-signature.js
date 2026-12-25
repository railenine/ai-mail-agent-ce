'use strict';

(() => {
  const get = id => document.getElementById(id);
  const form = get('signatureForm');
  if (!form || !document.querySelector('meta[name="mail-draft-scope"]')) return;
  const dialog = get('mailSettingsDialog');
  const field = get('signatureText'), enabled = get('signatureEnabled'), save = get('signatureSave');
  const status = get('signatureStatus'), retry = get('signatureRetry');
  const guard = window.mailSettingsGuard;
  const controls = form.querySelector('fieldset');
  let original, pending, saving = false;
  form.hidden = false;
  const dirty = () => !!original && (original.text !== field.value || original.enabled !== enabled.checked);
  function refresh() {
    controls.disabled = !!pending || !original;
    save.disabled = !dirty() || !!pending;
    get('signaturePreview').textContent = enabled.checked && field.value.trim() ? field.value : 'Без подписи';
    guard.refresh();
  }
  async function request(write = false) {
    if (pending || (write && !dirty())) return false;
    if (write && enabled.checked && !field.value.trim()) {
      status.textContent = 'Введите текст подписи или отключите её добавление.';
      field.focus();
      return false;
    }
    const controller = pending = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    saving = write;
    retry.hidden = true;
    status.textContent = write ? 'Сохраняем…' : 'Загружаем подпись…';
    refresh();
    try {
      const result = await fetch('/api/workspace/signature', {signal:controller.signal, cache:'no-store',
        ...(write && {method:'PUT', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({version:original.version, text:field.value, enabled:enabled.checked})})});
      if (!result.ok) {
        if (result.status === 409) throw new Error('Подпись изменена в другом окне. Скопируйте свои правки и откройте настройки заново.');
        if (result.status === 422) throw new Error('Проверьте текст подписи.');
        throw new Error(write ? 'Не удалось сохранить подпись. Повторите попытку.' : 'Подпись недоступна.');
      }
      const data = await result.json();
      if (pending !== controller) return false;
      field.value = data.text;
      enabled.checked = data.version === 0 || data.enabled;
      original = {text:field.value, enabled:enabled.checked, version:data.version};
      status.textContent = write ? 'Подпись сохранена для новых черновиков.' : '';
      return true;
    } catch (error) {
      if (pending === controller) {
        status.textContent = controller.signal.aborted
          ? (write ? 'Сохранение не подтверждено. Проверьте подпись перед повтором.' : 'Сервер не ответил вовремя.')
          : error instanceof TypeError ? 'Нет связи с сервером.' : error.message;
        retry.hidden = write;
      }
      return false;
    } finally {
      clearTimeout(timeout);
      if (pending === controller) { pending = undefined; saving = false; refresh(); }
    }
  }
  document.addEventListener('mail-settings-section', event => {
    if (event.detail === 'compose' && !original) void request();
  });
  retry.addEventListener('click', () => void request());
  form.addEventListener('input', () => { status.textContent = ''; refresh(); });
  form.addEventListener('submit', event => { event.preventDefault(); void request(true); });
  guard.register(form, {dirty, busy:() => saving, save:() => request(true)});
  dialog.addEventListener('close', () => {
    pending?.abort();
    pending = original = undefined;
    saving = false;
    form.reset();
    status.textContent = '';
    retry.hidden = true;
    refresh();
  });
})();
