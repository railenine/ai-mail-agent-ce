(() => {
  const key = 'mail.theme';
  const root = document.documentElement;
  const densityKey = 'mail.density.v1';
  let button, density, status;
  function apply(preference) {
    const light = preference === 'light';
    root.dataset.theme = light ? 'light' : 'dark';
    if (button) {
      button.setAttribute('aria-pressed', String(light));
      button.title = light ? 'Включить тёмную тему' : 'Включить светлую тему';
    }
  }
  function setDensity(value) {
    root.dataset.density = value === 'compact' ? 'compact' : 'normal';
    if (density) density.value = root.dataset.density;
  }
  function save(name, value) {
    try {
      storage.setItem(name, value);
      status.textContent = 'Сохранено в этом браузере.';
    } catch {
      status.textContent = 'Браузер не сохранил выбор. Он действует до перезагрузки страницы.';
    }
  }
  let storage, saved, savedDensity;
  try {
    storage = window.localStorage;
    saved = storage.getItem(key);
    savedDensity = storage.getItem(densityKey);
  } catch {}
  apply(saved);
  setDensity(savedDensity);
  document.addEventListener('DOMContentLoaded', () => {
    button = document.getElementById('themeToggle');
    density = document.getElementById('settingsDensity');
    status = document.getElementById('settingsAppearanceStatus');
    apply(root.dataset.theme);
    setDensity(root.dataset.density);
    density.addEventListener('change', () => {
      setDensity(density.value);
      save(densityKey, root.dataset.density);
    });
    button.addEventListener('click', () => {
      apply(root.dataset.theme === 'light' ? 'dark' : 'light');
      save(key, root.dataset.theme);
    });
  });
  window.addEventListener('storage', event => {
    if (event.storageArea !== storage) return;
    if (event.key === key || event.key === null) apply(event.newValue);
    if (event.key === densityKey || event.key === null) setDensity(event.newValue);
  });
})();
