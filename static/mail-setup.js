'use strict';

// Only browser installations with deferred steps advertise this metadata.
// The server still owns the credentials, permission checks and delivery queue.
(() => {
  const marker = document.querySelector('meta[name="mail-setup"]');
  if (!marker) return;
  const pending = new Set(marker.content.split(/\s+/));
  const hermesOff = pending.has('hermes');
  const receiveOnly = pending.has('mail') || pending.has('smtp');
  const hint = 'После подключения обновите эту вкладку.';

  function link(part) {
    const anchor = document.createElement('a');
    anchor.href = part === 'mail' ? '/setup' : '/setup?part=' + part;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    anchor.textContent = {mail:'Подключить почту', smtp:'Настроить отправку', hermes:'Подключить Hermes'}[part];
    anchor.title = 'Открыть настройку в новой вкладке';
    return anchor;
  }

  function deliveryNote() {
    const note = document.createElement('small');
    note.className = 'compose-quote-note';
    note.dataset.setup = 'smtp';
    note.append('Отправка не настроена. Черновики сохраняются. ',
      link(pending.has('mail') ? 'mail' : 'smtp'), '. ', hint);
    return note;
  }

  function needsHermes() {
    if (!hermesOff) return false;
    if (document.getElementById('setupHermesPrompt')) return true;
    const dialog = document.createElement('dialog');
    dialog.id = 'setupHermesPrompt';
    dialog.setAttribute('aria-labelledby', 'setupHermesTitle');
    const body = document.createElement('div');
    body.className = 'form';
    const header = document.createElement('header');
    header.className = 'dialog-heading';
    const title = document.createElement('h2');
    title.id = 'setupHermesTitle';
    title.textContent = 'Hermes не подключён';
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'dialog-close';
    close.setAttribute('aria-label', 'Закрыть');
    close.addEventListener('click', () => dialog.close());
    header.append(title, close);
    const explanation = document.createElement('p');
    explanation.textContent = 'Почтой можно пользоваться без помощника. ' + hint;
    const footer = document.createElement('footer');
    const connect = link('hermes');
    connect.className = 'button primary';
    footer.append(connect);
    body.append(header, explanation, footer);
    dialog.append(body);
    dialog.addEventListener('close', () => dialog.remove(), {once:true});
    document.body.append(dialog);
    dialog.showModal();
    return true;
  }

  window.mailSetup = Object.freeze({hermesOff, receiveOnly, deliveryNote, needsHermes});
  if (hermesOff) {
    // Keep chat history, Today counters and the glossary accessible.
    const form = document.getElementById('assistantForm');
    const note = document.createElement('small');
    note.dataset.setup = 'hermes';
    note.append('Hermes не подключён. ', link('hermes'), '. ', hint);
    form.prepend(note);
    document.getElementById('assistantInstruction').disabled = true;
    document.getElementById('assistantRun').disabled = true;
    document.getElementById('assistantPresets').hidden = true;
  }
})();
