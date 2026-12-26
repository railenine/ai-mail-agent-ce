'use strict';

// These two folders use compose IDs. They never participate in IMAP selection,
// read receipts, filing, or permanent deletion of archived messages.
window.createOutgoingFolders = function ({api, node, button, titles, delivery, resume, queue}) {
  const list = document.getElementById('rows'), reader = document.getElementById('reader');
  let host, state, observer, scheduled = [], offline = false, loading = true;
  const active = s => s && state === s && host?.active() === s.folder;
  const entry = s => s.rows.find(item => item.id === s.id);
  const stamp = date => date ? new Date(date).toLocaleString('ru', {
    day:'numeric', month:'short', hour:'2-digit', minute:'2-digit'
  }) : '';
  function badges() {
    const link = document.getElementById('mailDeliveryOpen');
    if (!link) return;
    let count = link.querySelector('.counter');
    if (!count) { count = node('span','counter'); link.append(count); }
    count.hidden = !scheduled.length && !offline;
    count.textContent = offline ? '!' : String(scheduled.length);
    count.classList.toggle('dl-warning', offline || scheduled.some(row=>row.error || row.status === 'unknown'));
  }
  function queueChanged(items, failed, waiting) {
    scheduled = items;
    offline = failed;
    loading = waiting;
    badges();
    if (state?.queue && active(state)) {
      state.error = failed ? 'Очередь недоступна. Статусы могут быть устаревшими.' : '';
      state.loading = waiting;
      update(state, items);
    }
  }
  function leave() {
    observer?.disconnect();
    state = null;
  }
  function reset() {
    if (state || host?.active()) {
      list.replaceChildren();
      reader.replaceChildren();
      host.total(0,false);
    }
    leave();
    scheduled = [];
    loading = true;
    offline = false;
    badges();
  }
  function load(folder) {
    leave();
    const s = state = {folder, queue:folder === 'outbox', rows:[], loading:true, seq:0};
    if (s.queue) {
      queueChanged(scheduled, offline, loading);
      queue()?.refresh();
    } else drafts(s);
  }
  async function drafts(s, append = false) {
    if (!active(s)) return;
    const seq = ++s.seq;
    s.loading = true;
    s.error = '';
    if (!s.rows.length || append) renderList();
    const offset = append ? s.offset : 0;
    try {
      const rows = new Map(append ? s.rows.map(row=>[row.id,row]) : []);
      let next = offset, more;
      do {
        const page = await api('new?all_modes=true&offset=' + next + '&limit=50');
        if (!active(s) || s.seq !== seq) return;
        for (const draft of page.drafts) rows.set(draft.id, draft);
        next += page.drafts.length;
        more = page.has_more && page.drafts.length > 0;
      } while (!append && more && next < s.offset);
      s.offset = next;
      s.more = more;
      s.loading = false;
      update(s, [...rows.values()]);
    } catch (error) {
      if (!active(s) || s.seq !== seq) return;
      s.loading = false;
      s.error = error.message || 'Не удалось получить черновики.';
      renderList();
    }
  }
  function update(s, rows) {
    const old = entry(s);
    s.rows = rows;
    const current = entry(s);
    if (!current) {
      s.id = s.dto = s.previewError = s.request = null;
      if (old && document.body.dataset.pane === 'reader') host.showPane('list');
    }
    renderList();
    if (current && old?.version !== current.version) preview(s, current.id, false);
    else renderReader();
  }
  function renderList() {
    const s = state;
    if (!active(s)) return;
    observer?.disconnect();
    host.total(s.rows.length, s.more);
    const fragment = document.createDocumentFragment();
    for (const item of s.rows) {
      const row = button('', () => preview(s, item.id));
      row.className = 'thread outgoing-row';
      row.dataset[s.queue ? 'queuedMail' : 'resumeDraft'] = item.id;
      row.setAttribute('aria-pressed', String(s.id === item.id));
      const top = node('span','row-top');
      top.append(node('span','person',item.to?.join(', ') || 'Без получателя'),
        node('time','',stamp(s.queue ? item.scheduled_at : item.updated_at)));
      const title = node('span','thread-title-line');
      title.append(node('span','subject',item.subject || 'Без темы'));
      const label = s.queue ? queue()?.receipt(item) : delivery[item.status] ||
        (item.error ? 'Ошибка отправки' : titles[item.mode] || 'Черновик');
      row.append(top, title, node('span','snippet',label));
      fragment.append(row);
    }
    if (s.error) {
      const retry = node('div','list-more',s.error);
      retry.append(button('Повторить',()=>s.queue ? queue()?.refresh() : drafts(s)));
      fragment.append(retry);
    } else if (s.more || !s.rows.length) {
      const tail = node('div',s.rows.length ? 'list-more' : 'empty',
        s.loading || s.more ? 'Загружаем письма…' : s.queue ? 'Отложенных писем нет.' : 'Сохранённых черновиков пока нет.');
      tail.setAttribute('role','status');
      fragment.append(tail);
      if (s.more && !s.loading) {
        observer = new IntersectionObserver(items=>{
          if (active(s) && !s.loading && tail.isConnected && items.some(item=>item.isIntersecting)) drafts(s,true);
        }, {root:list,rootMargin:'140px'});
        observer.observe(tail);
      }
    }
    const focus = list.contains(document.activeElement) && document.activeElement.getAttribute('aria-pressed') === 'true';
    list.replaceChildren(fragment);
    if (focus) list.querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
  }
  async function preview(s, id, navigate = true) {
    if (!active(s)) return;
    const request = s.request = {};
    s.id = id;
    s.dto = s.previewError = null;
    for (const row of list.querySelectorAll('.outgoing-row')) {
      row.setAttribute('aria-pressed',String((row.dataset.queuedMail || row.dataset.resumeDraft) === id));
    }
    renderReader();
    if (navigate) { host.showPane('reader'); reader.scrollTop = 0; }
    try {
      const dto = await api(encodeURIComponent(id));
      if (!active(s) || request !== s.request) return;
      s.dto = dto;
    } catch (error) {
      if (!active(s) || request !== s.request) return;
      s.previewError = error.message || 'Не удалось загрузить письмо.';
    }
    renderReader();
  }
  function renderReader() {
    const s = state;
    if (!active(s)) return;
    const item = entry(s), dto = s.dto;
    reader.setAttribute('aria-label', s.queue ? 'Отложенное письмо' : 'Черновик');
    if (!item) {
      reader.replaceChildren(node('div','empty',s.queue ? 'Выберите отложенное письмо.' : 'Выберите черновик.'));
      return;
    }
    const section = node('section','outgoing-preview');
    section.append(node('h1','',item.subject || 'Без темы'));
    const card = node('article','outgoing-letter');
    if (s.queue) {
      card.append(node('strong','',queue().receipt(item)), queue().controls(item));
    } else {
      const edit = button(item.status === 'draft' ? 'Продолжить редактирование' : 'Проверить отправку',()=>resume(item.id));
      edit.dataset.editDraft = item.id;
      card.append(node('span','',delivery[item.status] || titles[item.mode] || 'Черновик'), edit);
    }
    if (dto) {
      for (const [key,label] of [['to','Кому'],['cc','Копия'],['bcc','Скрытая копия']]) {
        if (dto[key]?.length) card.append(node('div','',label + ' · ' + dto[key].join(', ')));
      }
      const files = [...(dto.uploaded_files || []), ...(dto.attachments || []).filter(file=>dto.attachment_ids?.includes(file.id))];
      if (files.length) card.append(node('div','', 'Вложения · ' + files.map(file=>file.name).join(', ')));
      card.append(node('div','outgoing-body',dto.body || 'Пока без текста'));
    } else if (s.previewError) {
      card.append(node('div','',s.previewError), button('Повторить',()=>preview(s,item.id)));
    } else card.append(node('div','','Открываем письмо…'));
    section.append(card);
    reader.replaceChildren(section);
  }
  function edited() {
    if (active(state) && !state.queue) drafts(state);
  }
  window.addEventListener('mail-draft-changed',edited);
  document.addEventListener('visibilitychange',()=>{ if (!document.hidden) edited(); });
  return {bind:callbacks=>host=callbacks, open:id=>host?.open(id), badges, queueChanged, reset, leave, load,
    is:id=>state?.folder === id, renderList, renderReader, edited};
};
