'use strict';

(() => {
  const get = id => document.getElementById(id);
  const button = get('signatureSettings');
  if (!button || !document.querySelector('meta[name="mail-draft-scope"]')) return;
  const dialog = get('signatureDialog'), form = get('signatureForm');
  const field = get('signatureText'), enabled = get('signatureEnabled'), save = get('signatureSave');
  const status = get('signatureStatus');
  let version = 0, generation = 0;
  button.hidden = false;

  function lock(value) {
    field.disabled = enabled.disabled = save.disabled = value;
  }
  async function request(method, value) {
    const result = await fetch('/api/workspace/signature', {method, cache:'no-store',
      headers:value ? {'Content-Type':'application/json'} : {}, body:value && JSON.stringify(value)});
    if (!result.ok) {
      const {detail} = await result.json().catch(() => ({}));
      throw new Error(typeof detail === 'string' ? detail : 'Не удалось загрузить или сохранить подпись.');
    }
    return result.json();
  }
  button.addEventListener('click', async () => {
    const view = ++generation;
    field.value = ''; enabled.checked = false; status.textContent = 'Загружаем подпись…';
    lock(true); dialog.showModal();
    try {
      const settings = await request('GET');
      if (view !== generation) return;
      version = settings.version; field.value = settings.text;
      enabled.checked = settings.version === 0 || settings.enabled;
      status.textContent = ''; lock(false); field.focus();
    } catch (error) {
      if (view === generation) status.textContent = error.message;
    }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled) return;
    const view = generation;
    lock(true); status.textContent = 'Сохраняем…';
    try {
      await request('PUT', {version, text:field.value, enabled:enabled.checked});
      if (view === generation) dialog.close();
    } catch (error) {
      if (view === generation) { status.textContent = error.message; lock(false); }
    }
  });
  get('signatureCancel').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    ++generation;
    if (get('mailSettingsDialog')?.open) button.focus();
  });
})();
