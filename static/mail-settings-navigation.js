'use strict';

(() => {
  const byId = id => document.getElementById(id);
  const dialog = byId('mailSettingsDialog');
  const launcher = byId('mailSettingsButton');
  const back = byId('mailSettingsBack');
  const close = byId('mailSettingsClose');
  const phone = matchMedia('(max-width: 700px)');
  const nav = dialog.querySelector('.settings-tabs');
  const sections = [...nav.querySelectorAll('[data-settings-nav]')].map(tab => {
    const name = tab.dataset.settingsNav;
    const panel = dialog.querySelector('[data-settings-section="' + name + '"]');
    tab.id = 'settingsTab-' + name;
    panel.id = 'settingsPanel-' + name;
    tab.setAttribute('aria-controls', panel.id);
    panel.setAttribute('aria-labelledby', tab.id);
    panel.tabIndex = 0;
    tab.addEventListener('click', () => select(name));
    return {name, tab, panel};
  });
  let active = sections[0];
  const visited = new Set();

  function layout(list = false) {
    dialog.dataset.list = String(phone.matches && list);
    nav.setAttribute('role', phone.matches ? 'navigation' : 'tablist');
    if (phone.matches) nav.removeAttribute('aria-orientation');
    else nav.setAttribute('aria-orientation','vertical');
    for (const section of sections) {
      const current = section === active;
      section.panel.hidden = !current;
      section.panel.setAttribute('role', phone.matches ? 'region' : 'tabpanel');
      section.tab.tabIndex = phone.matches || current ? 0 : -1;
      if (phone.matches) {
        section.tab.removeAttribute('role');
        section.tab.removeAttribute('aria-selected');
        if (current) section.tab.setAttribute('aria-current', 'page');
        else section.tab.removeAttribute('aria-current');
      } else {
        section.tab.setAttribute('role', 'tab');
        section.tab.removeAttribute('aria-current');
        section.tab.setAttribute('aria-selected', String(current));
      }
    }
  }
  function select(name) {
    active = sections.find(item => item.name === name);
    layout();
    if (!visited.has(name)) active.panel.scrollTop = 0;
    visited.add(name);
    document.dispatchEvent(new CustomEvent('mail-settings-section', {detail:name}));
    (phone.matches ? active.panel : active.tab).focus({preventScroll:true});
    if (!phone.matches) active.tab.scrollIntoView({block:'nearest'});
  }
  phone.addEventListener('change', () => {
    if (!dialog.open) return;
    const onNav = nav.contains(document.activeElement);
    const onBack = document.activeElement === back;
    layout(onNav);
    if (onNav || onBack) active.tab.focus();
  });
  back.addEventListener('click', () => {
    layout(true);
    active.tab.focus();
  });
  nav.addEventListener('keydown', event => {
    const i = sections.findIndex(item => item.tab === event.target);
    if (i < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
    const n = sections.length;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? n - 1 :
      event.key === 'ArrowUp' ? (i + n - 1) % n : event.key === 'ArrowDown' ? (i + 1) % n : -1;
    if (next < 0) return;
    event.preventDefault();
    if (phone.matches) sections[next].tab.focus();
    else select(sections[next].name);
  });
  launcher.addEventListener('click', () => {
    active = sections[0];
    layout(phone.matches);
    dialog.showModal();
    nav.scrollTop = 0;
    visited.clear();
    active.panel.scrollTop = 0;
    active.tab.focus();
  });

  // Browser preferences apply immediately. Only editors with an explicit save participate.
  const exit = byId('settingsExit');
  const commit = byId('settingsCommit');
  const forms = [];
  let saving = false;
  function refresh() {
    close.disabled = saving || forms.some(form => form.busy());
    const changed = new Set(forms.filter(form => form.dirty()).map(form => form.section));
    for (const {name, tab} of sections) {
      tab.dataset.dirty = String(changed.has(name));
      if (changed.has(name)) tab.setAttribute('aria-description', 'Есть несохранённые изменения');
      else tab.removeAttribute('aria-description');
    }
  }
  window.mailSettingsGuard = {
    register(element, callbacks) {
      forms.push({element, section:element.closest('[data-settings-section]').dataset.settingsSection, ...callbacks});
    },
    refresh,
  };
  function requestClose() {
    refresh();
    if (close.disabled || exit.open) return;
    const dirty = sections.filter(s => s.tab.dataset.dirty === 'true');
    if (!dirty.length) { dialog.close(); return; }
    const filing = dirty.some(s => s.name === 'filing');
    const backlog = ['archive', 'all'].includes(byId('settingsLearningMode')?.value) &&
      forms.some(f => f.element.contains(byId('settingsLearningMode')) && f.dirty());
    byId('settingsExitChanges').textContent = dirty.map(s => s.tab.textContent.trim()).join(' · ') +
      (backlog && !filing ? '. Hermes будет анализировать накопившуюся почту, если фоновый анализ включён на сервере.' : '') +
      (filing ? '. Подтвердите автоперенос отдельно в его разделе. Это действие перемещает письма.' : '');
    commit.textContent = filing ? 'Проверить фильтры' : 'Сохранить и закрыть';
    exit.showModal();
  }
  close.addEventListener('click', requestClose);
  dialog.addEventListener('cancel', event => { event.preventDefault(); requestClose(); });
  dialog.addEventListener('close', () => {
    if (exit.open) exit.close();
    if (!dialog.open && launcher.isConnected) launcher.focus({preventScroll:true});
  });
  byId('settingsStay').addEventListener('click', () => exit.close());
  byId('settingsDiscard').addEventListener('click', () => { exit.close(); dialog.close(); });
  commit.addEventListener('click', async () => {
    exit.close();
    const dirty = forms.filter(form => form.dirty());
    // Applying a filter can move existing mail. Only its explicit apply button may do that.
    if (dirty.some(form => form.section === 'filing')) { select('filing'); return; }
    saving = true;
    dialog.querySelector('.settings-body').inert = true;
    back.disabled = true;
    byId('mailSettingsTitle').textContent = 'Сохраняем настройки…';
    refresh();
    let failed;
    try {
      for (const form of dirty) {
        if (!dialog.open) return;
        failed = form;
        if (!await form.save()) break;
        failed = undefined;
      }
    } finally {
      dialog.querySelector('.settings-body').inert = false;
      back.disabled = false;
      byId('mailSettingsTitle').textContent = 'Настройки';
      saving = false;
      refresh();
      if (dialog.open && failed) {
        select(failed.section);
        const message = failed.element.querySelector('[role=status]');
        message.tabIndex = -1;
        const target = failed.element.querySelector('[aria-invalid=true]') || message;
        target.focus();
        target.scrollIntoView({block:'center'});
      } else if (dialog.open) dialog.close();
    }
  });
})();
