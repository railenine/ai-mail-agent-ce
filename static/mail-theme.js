(() => {
  const key = 'mail.theme';
  const root = document.documentElement;
  const densityKey = 'mail.density.v1';
  const designKey = 'mail.design.v1';
  let theme, density, design, status;

  function setDesign(value) {
    // Keep the existing DOM, selections, active requests and editor intact.
    root.dataset.design = value === 'classic' ? 'classic' : 'next';
    if (design) design.value = root.dataset.design;
  }

  function apply(preference) {
    const light = preference === 'light';
    root.dataset.theme = light ? 'light' : 'dark';
    if (theme) theme.value = root.dataset.theme;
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
  let storage, saved, savedDensity, savedDesign;
  try {
    storage = window.localStorage;
    saved = storage.getItem(key);
    savedDensity = storage.getItem(densityKey);
    savedDesign = storage.getItem(designKey);
  } catch {}
  setDesign(savedDesign);
  apply(saved);
  setDensity(savedDensity);
  document.addEventListener('DOMContentLoaded', () => {
    theme = document.getElementById('settingsTheme');
    density = document.getElementById('settingsDensity');
    status = document.getElementById('settingsAppearanceStatus');
    design = document.getElementById('settingsDesign');
    setDesign(root.dataset.design);
    design.addEventListener('change', () => {
      setDesign(design.value);
      save(designKey, root.dataset.design);
    });
    apply(root.dataset.theme);
    setDensity(root.dataset.density);
    density.addEventListener('change', () => {
      setDensity(density.value);
      save(densityKey, root.dataset.density);
    });
    theme.addEventListener('change', () => {
      apply(theme.value);
      save(key, root.dataset.theme);
    });
  });
  window.addEventListener('storage', event => {
    if (event.storageArea !== storage) return;
    if (event.key === designKey || event.key === null) setDesign(event.newValue);
    if (event.key === key || event.key === null) apply(event.newValue);
    if (event.key === densityKey || event.key === null) setDensity(event.newValue);
  });
})();
