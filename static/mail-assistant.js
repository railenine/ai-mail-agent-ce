'use strict';

// Only an authenticated owner session can restore this tab's drafts after a reload.
const mailAssistant = (() => {
  const byId = id => document.getElementById(id);
  const panel = byId('mailAssistant');
  const scopePicker = byId('assistantScope');
  const quickActions = byId('assistantQuickActions');
  const presets = new Map([...quickActions.querySelectorAll('[aria-pressed]')].map(button =>
    [button.dataset.assistantAction, button.textContent]));
  const log = byId('assistantMessages');
  const run = byId('assistantRun');
  const stop = byId('assistantStop');
  const status = byId('assistantStatus');
  const instruction = byId('assistantInstruction');
  const relatedLabel = quickActions.querySelector('[data-assistant-action="related"]').textContent;
  const hints = {
    summary: 'Что выделить в сводке? Необязательно',
    translate: 'По умолчанию на русский. Можно указать другой язык…',
    draft: 'Что написать в ответ? Необязательно',
  };
  const conversations = new Map();
  const translations = new Map();
  const drafts = new Map();
  const scope = document.querySelector('meta[name="mail-draft-scope"]')?.content;
  const scoped = /^[a-f0-9]{64}$/.test(scope || '');
  const storageKey = 'mail.assistant.tabDrafts.v1';
  let storageWorks = scoped;
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (scoped && saved?.scope === scope && Array.isArray(saved.drafts)) {
      for (const entry of saved.drafts) {
        if (Array.isArray(entry) && Number.isSafeInteger(entry[0]) && entry[0] > 0 && typeof entry[1] === 'string') {
          drafts.set(entry[0], entry[1]);
        }
      }
    } else sessionStorage.removeItem(storageKey);
  } catch { storageWorks = false; }

  function save() {
    if (!scoped) return;
    try {
      if (drafts.size) sessionStorage.setItem(storageKey, JSON.stringify({scope, drafts: [...drafts]}));
      else sessionStorage.removeItem(storageKey);
      storageWorks = true;
    } catch { storageWorks = false; }
  }
  const savedHint = () => storageWorks ? 'Сохранён в этой вкладке.' : 'Сохранён до перезагрузки страницы.';
  let context, threadAnchor, composerTarget, preset;
  const active = new Map();
  const mailbox = {threadKey:'mailbox', trigger:byId('mailboxHermes')};
  const jobsURL = '/api/workspace/mail-chat/jobs';
  const jobsKey = 'mail.assistant.jobs.v1.' + scope;
  let generation = 0;
  let loaded = false, restoring, restoreTimer;
  let jobIds = [];
  if (scoped) {
    try {
      const ids = JSON.parse(sessionStorage.getItem(jobsKey) || '[]');
      if (Array.isArray(ids)) jobIds = ids.filter(validJobId).slice(-24);
    } catch {}
  }
  function validJobId(id) { return typeof id === 'string' && /^[a-zA-Z0-9_-]{1,80}$/.test(id); }
  function keyFor(group) {
    return JSON.stringify([group.thread_anchor, group.folder_path ?? null, group.agent_folder_id ?? null]);
  }
  function remember(id, remove = false) {
    jobIds = jobIds.filter(saved => saved !== id);
    if (!remove) jobIds.push(id);
    jobIds = jobIds.slice(-24);
    if (scoped) {
      try { sessionStorage.setItem(jobsKey, JSON.stringify(jobIds)); } catch {}
    }
  }

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value) node.textContent = value;
    return node;
  }
  function button(label, attribute, handler) {
    const node = element('button', 'button', label);
    node.type = 'button';
    node.setAttribute(attribute, '');
    node.addEventListener('click', handler);
    return node;
  }
  function sourceLink(id, label, newTab = false) {
    const link = element('a', '', label);
    link.href = '/mail/thread/' + id;
    link.dataset.assistantSource = String(id);
    if (newTab) {
      link.target = '_blank';
      link.rel = 'noopener';
      return link;
    }
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.shiftKey || event.altKey || event.metaKey || event.button !== 0 || !context) return;
      const selected = context;
      close(false);
      if (selected.revealSource?.(id)) event.preventDefault();
    });
    return link;
  }
  function formatAnswer(node, turn) {
    if (turn.operation === 'translate' || turn.operation === 'draft') {
      node.textContent = turn.answer;
      return;
    }
    const ids = new Set(turn.sources.map(source => source.id));
    let start = 0;
    for (const match of turn.answer.matchAll(/\[#([1-9]\d{0,9})\]/g)) {
      const id = Number(match[1]);
      if (!ids.has(id)) continue;
      node.append(turn.answer.slice(start, match.index), sourceLink(id, match[0]));
      start = match.index + match[0].length;
    }
    node.append(turn.answer.slice(start));
  }

  function applyDraft(turn) {
    if (!context) return;
    const selected = context;
    close(false);
    selected.revealDraft(turn.id, turn.answer, turn.draftId);
  }
  function showTranslation(turn) {
    if (!context) return;
    const selected = context;
    translations.set(JSON.stringify([turn.threadKey, turn.id]), turn);
    selected.refreshMessage(turn.id);
    close(false);
    if (!selected.revealSource(turn.id)) location.assign('/mail/thread/' + turn.id);
  }

  function relatedPreview(turn) {
    const {path, rule, messages, current_ids, evidence_ids} = turn.proposal;
    const currentIds = new Set(current_ids);
    const evidence = new Set(evidence_ids);
    const preview = element('div', 'assistant-related-preview');
    preview.dataset.relatedPreview = '';
    const criteria = element('section', 'assistant-related-rule');
    criteria.append(element('h3', '', rule.name), element('p', '', 'Папка · ' + path),
      element('p', 'assistant-partial', 'Условия объединят связанные переписки целиком.'),
      element('strong', '', rule.match === 'any' ? 'Любое из условий' : 'Все условия'));
    const fields = {subject:'Тема', sender:'Отправитель', recipient:'Адресат', text:'Текст письма'};
    const conditions = element('ul');
    for (const filter of rule.filters) {
      const field = fields[filter.field] || filter.field;
      const op = filter.operator === 'equals' ? 'равно' : 'содержит';
      conditions.append(element('li', '', field + ' ' + op + ' «' + filter.value + '»'));
    }
    criteria.append(conditions);
    const list = element('ol', 'assistant-related-messages');
    function messageRow(message) {
      const id = message.archive_id;
      const item = element('li');
      item.dataset.relatedMessage = String(id);
      // Keep the preview available while the owner inspects another thread.
      const link = sourceLink(id, message.subject || 'Без темы', true);
      const rawDate = message.received_at || '';
      const timestamp = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(rawDate) ? rawDate : rawDate + 'Z');
      const date = message.received_at && !Number.isNaN(timestamp.getTime()) ? timestamp.toLocaleString('ru-RU', {
        day:'2-digit', month:'2-digit', year:'numeric', hour:'2-digit', minute:'2-digit',
      }) : '';
      item.append(link, element('small', '', [message.sender, message.folder, date].filter(Boolean).join(' · ')),
        element('small', 'assistant-related-member', [currentIds.has(id) ? 'В открытой ветке' : 'Добавится к ветке',
          evidence.has(id) ? 'Источник Hermes' : ''].filter(Boolean).join(' · ')));
      return item;
    }
    preview.append(criteria, element('h3', '', 'Письма в результате · ' + messages.length), list);
    const batchSize = 25;
    function appendBatch() {
      const start = list.childElementCount;
      list.append(...messages.slice(start, start + batchSize).map(messageRow));
      const remaining = messages.length - list.childElementCount;
      if (remaining) more.textContent = 'Ещё ' + Math.min(batchSize, remaining) + ' · осталось ' + remaining;
      else more.remove();
      if (start) list.children[start].querySelector('a').focus({preventScroll:true});
    }
    const more = button('', 'data-assistant-more-related', appendBatch);
    preview.append(more);
    appendBatch();
    return preview;
  }

  function renderRelated(turn, answer, actions) {
    if (turn.error || turn.reason) answer.append(element('p', '', turn.error || turn.reason));
    if (turn.state === 'applied') {
      answer.append(element('strong', '', 'Правило сохранено'));
      actions.append(button('Открыть объединённую ветку', 'data-assistant-open-related', () => {
        const selected = context;
        close(false);
        selected.openRelated(turn.result, turn.proposal);
      }));
    } else if (turn.state === 'dismissed') {
      answer.append(element('small', 'assistant-partial', 'Предложение отклонено.'));
    } else if ((turn.state === 'ready' && turn.proposal) || turn.state === 'confirming') {
      answer.append(relatedPreview(turn));
      if (turn.state === 'confirming') {
        actions.append(element('small', 'assistant-partial', 'Сохраняем правило…'));
      } else {
        actions.append(button('Применить правило', 'data-assistant-confirm-related', () => confirmRelated(turn)),
          button('Отклонить', 'data-assistant-dismiss-related', () => {
            turn.state = 'dismissed';
            updateTurn(turn);
          }));
      }
    } else if (turn.state !== 'ready') {
      actions.append(button('Найти заново', 'data-assistant-retry', () => submit(turn)));
    }
  }

  function renderTurn(turn) {
    const question = element('div', 'assistant-question');
    question.append(element('strong', '', turn.operation === 'related' ? relatedLabel : presets.get(turn.preset) || 'Вы'));
    if (turn.label) question.append(element('small', 'assistant-target', turn.label));
    if (turn.instruction) question.append(element('p', '', turn.instruction));
    const section = element('section', 'assistant-turn');
    section.append(question);
    if (turn.state === 'pending') return section;
    const answer = element('div', 'assistant-answer');
    const actions = element('div', 'assistant-turn-actions');
    if (turn.operation === 'related') {
      renderRelated(turn, answer, actions);
    } else if (turn.state === 'ready') {
      const answerText = element('div', 'assistant-answer-text');
      formatAnswer(answerText, turn);
      answer.append(answerText);
      if (turn.partial) answer.append(element('p', 'assistant-partial', 'Hermes использовал доступную часть переписки.'));
      if (turn.sources.length) {
        const sources = element('details', 'assistant-source-list');
        sources.append(element('summary', '', 'Письма в контексте · ' + turn.sources.length));
        const list = element('ul');
        for (const source of turn.sources) {
          const item = element('li');
          item.append(sourceLink(source.id, (source.subject || 'Письмо') + ' · #' + source.id));
          list.append(item);
        }
        sources.append(list);
        answer.append(sources);
      }
      if (turn.operation === 'draft') actions.append(button('Открыть в черновике', 'data-assistant-apply', () => applyDraft(turn)));
      if (turn.operation === 'translate') actions.append(button('К переводу в письме', 'data-assistant-translation', () => showTranslation(turn)));
    } else {
      answer.append(element('p', '', turn.error));
      actions.append(button('Повторить запрос', 'data-assistant-retry', () => submit(turn)));
    }
    if (actions.childElementCount) answer.append(actions);
    section.append(answer);
    return section;
  }

  function controls() {
    const current = active.get(context?.threadKey);
    const busy = Boolean(current);
    const drafting = [...active.values()].find(record => record.turn.draftId);
    mailCompose.generating(drafting?.turn.id ?? null, drafting?.turn.draftId);
    panel.dataset.busy = String(busy);
    run.disabled = busy || Boolean(restoring) || (!preset && !instruction.value.trim());
    stop.disabled = !busy || Boolean(current?.stopping);
    for (const action of log.querySelectorAll('[data-assistant-retry],[data-assistant-confirm-related]')) {
      action.disabled = busy || Boolean(restoring);
    }
    for (const button of quickActions.children) {
      button.disabled = busy || Boolean(restoring);
      if (button.dataset.assistantAction === 'related') continue;
      const selected = preset === button.dataset.assistantAction;
      button.setAttribute('aria-pressed', String(selected));
      button.title = selected ? 'Отменить выбор' : 'Выбрать и при желании уточнить запрос';
    }
    instruction.placeholder = hints[preset] || 'Написать Hermes…';
    run.setAttribute('aria-label', preset ? 'Отправить запрос «' + presets.get(preset) + '»' : 'Отправить запрос');
    status.textContent = current?.stopping ? 'Останавливаем…' : current?.turn.progress ||
      (busy ? 'Hermes готовит ответ…' : restoring ? 'Восстанавливаем чат…' : '');
  }
  function showConversation() {
    const turns = conversations.get(context.threadKey) || [];
    log.replaceChildren(...turns.map(renderTurn));
    log.lastElementChild?.scrollIntoView({block: 'nearest'});
    controls();
  }
  function showContext() {
    if (!context) return;
    const isMailbox = context === mailbox;
    scopePicker.value = isMailbox ? 'mailbox' : 'thread';
    scopePicker.options[0].disabled = !threadAnchor;
    quickActions.hidden = isMailbox;
    byId('assistantHint').textContent = isMailbox ? 'Задайте вопрос по всей почте.' :
      'Задайте вопрос или выберите действие и добавьте уточнение по желанию.';
    const heading = byId('assistantContext');
    heading.replaceChildren();
    if (!isMailbox) {
      heading.append(element('strong', 'assistant-thread-label', context.subject || 'Без темы'),
        element('span', 'assistant-target', 'Письмо · ' + context.label));
    }
  }
  function updateTurn(turn) {
    if (turn.threadKey !== context?.threadKey) return;
    const index = conversations.get(turn.threadKey)?.indexOf(turn) ?? -1;
    if (index < 0) return;
    const node = renderTurn(turn);
    if (log.children[index]) log.children[index].replaceWith(node);
    else log.append(node);
    node.scrollIntoView({block: 'nearest'});
    controls();
  }
  function close(restoreFocus = true) {
    const trigger = context?.trigger;
    trigger?.setAttribute('aria-expanded', 'false');
    context = undefined;
    preset = undefined;
    composerTarget = undefined;
    instruction.value = '';
    log.replaceChildren();
    byId('assistantContext').textContent = '';
    if (panel.open) panel.close();
    if (restoreFocus && trigger?.isConnected) trigger.focus({preventScroll:true});
  }
  byId('assistantClose').addEventListener('click', () => close());
  panel.addEventListener('cancel', event => { event.preventDefault(); close(); });
  panel.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
    event.preventDefault();
    if (preset) choosePreset();
    else close();
  });
  scopePicker.addEventListener('change', () => {
    const next = scopePicker.value === 'thread' ? threadAnchor : mailbox;
    if (next) display(next);
  });
  instruction.addEventListener('input', controls);
  function choosePreset(action) {
    preset = action;
    if (preset !== 'draft') composerTarget = undefined;
    controls();
    instruction.focus({preventScroll:true});
  }
  quickActions.addEventListener('click', event => {
    const action = event.target.closest('[data-assistant-action]')?.dataset.assistantAction;
    if (!context || context === mailbox) return;
    if (action === 'related') startTurn(true);
    else if (presets.has(action)) choosePreset(action === preset ? undefined : action);
  });
  stop.addEventListener('click', async () => {
    const record = active.get(context?.threadKey);
    if (!record || record.stopping) return;
    record.stopping = true;
    controls();
    if (record.turn.operation === 'related') {
      record.controller.abort();
      finish(record, 'stopped', 'Ожидание остановлено.');
    } else if (record.turn.jobId) await cancelJob(record);
  });
  byId('assistantForm').addEventListener('submit', event => { event.preventDefault(); startTurn(false); });
  instruction.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!run.disabled) byId('assistantForm').requestSubmit();
    }
  });
  function addTurn(turn) {
    if (!conversations.has(turn.threadKey)) conversations.set(turn.threadKey, []);
    conversations.get(turn.threadKey).push(turn);
  }
  function startTurn(related) {
    if (!context || active.has(context.threadKey) || restoring) return;
    const prompt = related ? '' : instruction.value.trim();
    if (!related && !preset && !prompt) return;
    const turn = {operation: related ? 'related' : 'chat', threadKey:context.threadKey, id:context.id,
      group:{...context.group}, label:related || preset === 'summary' ? context.subject : context.label,
      instruction:prompt, preset:related ? undefined : preset, draftId:related ? undefined : composerTarget};
    addTurn(turn);
    if (!related) {
      instruction.value = '';
      preset = composerTarget = undefined;
    }
    submit(turn);
  }
  function stillActive(record) {
    return active.get(record.turn.threadKey) === record;
  }
  function finish(record, state, error = '') {
    if (!stillActive(record)) return;
    const restoreInput = context?.threadKey === record.turn.threadKey && document.activeElement === stop;
    active.delete(record.turn.threadKey);
    Object.assign(record.turn,{state,error});
    updateTurn(record.turn);
    controls();
    if (restoreInput) instruction.focus({preventScroll:true});
  }
  async function jsonRequest(url, options = {}) {
    const response = await fetch(url,{cache:'no-store',...options});
    if (response.status === 401 || response.status === 403) { clear(); location.reload(); throw Error('Требуется вход.'); }
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const error = Error(typeof data?.detail === 'string' ? data.detail : 'Не удалось получить ответ от Hermes.');
      error.status = response.status;
      throw error;
    }
    return data;
  }
  function priorMessages(turn) {
    const turns = conversations.get(turn.threadKey);
    return turns.slice(0,turns.indexOf(turn)).filter(t => t.state === 'ready' && t.operation !== 'related')
      .slice(-6).flatMap(t => [{role:'user', content:[presets.get(t.preset), t.instruction].filter(Boolean).join('\n').slice(0,1600)},
        {role:'assistant', content:t.answer.slice(0,6000)}]);
  }
  async function cancelJob(record) {
    if (!stillActive(record)) return;
    try {
      const data = await jsonRequest(jobsURL + '/' + record.turn.jobId, {method:'DELETE',signal:record.controller.signal});
      applyJob(record, data);
    } catch (error) {
      if (!stillActive(record)) return;
      record.stopping = false;
      record.turn.progress = 'Не удалось подтвердить остановку. Проверяем состояние…';
      controls();
    }
  }
  function applyJob(record, data) {
    if (!stillActive(record)) return;
    const turn = record.turn;
    switch (data.status) {
      case 'queued':
      case 'running':
        turn.progress = data.progress || 'Hermes готовит ответ…';
        controls();
        return;
      case 'error':
        finish(record, 'error', data.error || 'Не удалось получить ответ от Hermes.');
        return;
      case 'cancelled':
        finish(record, 'stopped', 'Запрос остановлен.');
        return;
      case 'done': {
        const result = data.result;
        if (!result || typeof result.text !== 'string' || !result.text.trim()) throw Error('Hermes вернул пустой ответ.');
        turn.operation = ['translate','draft'].includes(result.kind) && turn.id ? result.kind : 'chat';
        turn.sources = (Array.isArray(result.sources) ? result.sources : []).filter(source =>
          Number.isSafeInteger(source?.id) && source.id > 0 && source.id <= 2147483647);
        turn.answer = result.text;
        turn.partial = Boolean(result.partial);
        if (turn.operation === 'translate') {
          translations.set(JSON.stringify([turn.threadKey, turn.id]),turn);
          if (threadAnchor?.threadKey === turn.threadKey) threadAnchor.refreshMessage(turn.id);
        }
        finish(record, 'ready');
        return;
      }
      default: throw Error('Неизвестное состояние запроса Hermes.');
    }
  }
  async function poll(record) {
    let delay = 750;
    while (stillActive(record)) {
      await new Promise(resolve => setTimeout(resolve,delay));
      if (!stillActive(record)) return;
      try {
        const data = await jsonRequest(jobsURL+'/'+record.turn.jobId, {signal:record.controller.signal});
        applyJob(record,data);
        delay = 1000;
      } catch (error) {
        if (!stillActive(record)) return;
        if (error instanceof TypeError || error.status >= 500) {
          delay = Math.min(delay * 2,10000);
          record.turn.progress = 'Нет связи. Проверяем состояние запроса…';
          controls();
          continue;
        }
        if (error.status === 404) remember(record.turn.jobId,true);
        finish(record,'error',error.message);
      }
    }
  }
  async function submit(turn) {
    if (context?.threadKey !== turn.threadKey || active.has(turn.threadKey) || restoring) return;
    const focusStop = document.activeElement === run || document.activeElement?.hasAttribute('data-assistant-retry');
    const record = {turn,controller:new AbortController()};
    active.set(turn.threadKey,record);
    turn.state = 'pending';
    turn.progress = turn.operation === 'related' ? 'Ищем связанные ветки по архиву…' : '';
    updateTurn(turn);
    if (focusStop) stop.focus({preventScroll:true});
    try {
      if (turn.operation === 'related') {
        const data = await jsonRequest('/api/workspace/archive/'+turn.id+'/related', {
          method:'POST', headers:{'Content-Type':'application/json'}, signal:record.controller.signal,
          body:JSON.stringify({thread_anchor:turn.group.thread_anchor,path:turn.group.folder_path,agent_folder_id:turn.group.agent_folder_id}),
        });
        if (!stillActive(record)) return;
        turn.proposal = data.proposal;
        turn.reason = data.reason || (data.proposal ? '' : 'Связанных веток не найдено.');
        finish(record, 'ready');
        return;
      }
      const payload = {scope:turn.threadKey === 'mailbox' ? 'mailbox' : 'thread',
        instruction:turn.instruction, preset:turn.preset, history:priorMessages(turn), email_id:turn.id, ...turn.group};
      if (turn.jobId) { remember(turn.jobId,true); turn.jobId = undefined; }
      const data = await jsonRequest(jobsURL, {method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(payload),signal:record.controller.signal});
      if (!stillActive(record)) return;
      if (!validJobId(data?.id)) throw Error('Сервер не подтвердил запрос.');
      turn.jobId = data.id;
      remember(data.id);
      applyJob(record,data);
      if (record.stopping) await cancelJob(record);
      if (stillActive(record)) void poll(record);
    } catch (error) {
      finish(record,'error',error instanceof TypeError ? 'Нет связи с почтовой панелью.' : error.message);
    }
  }
  async function restore() {
    const epoch = generation;
    // Keep creation order while fetching independent operations concurrently.
    const existing = new Set([...conversations.values()].flat().map(turn => turn.jobId));
    let interrupted = false;
    const saved = await Promise.all(jobIds.filter(id => !existing.has(id)).map(async id => {
      try { return await jsonRequest(jobsURL+'/'+id); }
      catch (error) {
        if (epoch === generation) {
          if (error.status === 404 || error.status === 422) remember(id,true);
          else interrupted = true;
        }
        return null;
      }
    }));
    if (epoch !== generation) return;
    if (interrupted) {
      // Fetch the complete set again before restoring any conversation.
      // This preserves the order of earlier questions across reconnects.
      restoreTimer = setTimeout(() => {
        if (generation === epoch) restoring = restore();
      },4000);
      if (context) status.textContent = 'Нет связи. Восстанавливаем чат…';
      return;
    }
    for (const job of saved) {
      const data = job?.context;
      if (!data || !validJobId(job.id)) continue;
      const group = {};
      for (const field of ['thread_anchor','folder_path','agent_folder_id']) if (data[field] != null) group[field] = data[field];
      const key = data.scope === 'mailbox' ? 'mailbox' : keyFor(group);
      const turn = {id:data.email_id, group, threadKey:key, instruction:data.instruction,
        preset:key !== 'mailbox' && presets.has(data.preset) ? data.preset : undefined,
        jobId:job.id, operation:'chat', state:'pending'};
      if (active.has(key)) continue;
      addTurn(turn);
      const record = {turn,controller:new AbortController()};
      active.set(key,record);
      applyJob(record,job);
      if (stillActive(record)) void poll(record);
    }
    restoring = undefined;
    if (context) showConversation();
  }

  async function confirmRelated(turn) {
    if (active.has(turn.threadKey) || turn.state !== 'ready' || !turn.proposal || turn.threadKey !== context?.threadKey) return;
    const {path, rule, token} = turn.proposal;
    turn.state = 'confirming';
    updateTurn(turn);
    try {
      const response = await fetch('/api/workspace/archive/' + turn.id + '/related/confirm', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({path, rule, token}), cache:'no-store',
      });
      if (response.status === 401 || response.status === 403) { clear(); location.reload(); return; }
      if (response.status === 409) throw new Error('Состав ветки или правила папки изменились. Обновите предпросмотр.');
      if (!response.ok) throw new Error('Не удалось подтвердить сохранение. Проверьте предложение ещё раз.');
      turn.result = await response.json();
      turn.state = 'applied';
    } catch (error) {
      turn.state = 'error';
      turn.error = error instanceof TypeError ? 'Связь прервалась. Проверьте результат новым поиском.' : error.message;
    }
    updateTurn(turn);
  }

  function syncTranslation(card, id, threadKey) {
    const turn = threadKey && translations.get(JSON.stringify([threadKey, id]));
    let note = card.querySelector('.hermes-translation');
    if (!turn) { note?.remove(); return; }
    if (!note || note.dataset.anchor !== String(id)) {
      note?.remove();
      note = element('section', 'hermes-translation');
      note.dataset.anchor = String(id);
      note.append(element('strong', '', 'Перевод письма'), element('p'), element('small', 'assistant-partial'));
      const original = card.querySelector('.letter');
      if (original) original.after(note);
      else card.append(note);
    }
    note.querySelector('p').textContent = turn.answer;
    note.querySelector('small').textContent = turn.partial ? 'Обработана только доступная часть переписки.' : '';
  }

  function syncDraft(card, id, threadKey) {
    syncTranslation(card, id, threadKey);
    let editor = card.querySelector('.hermes-draft');
    if (!drafts.has(id)) { editor?.remove(); return; }
    if (editor?.dataset.anchor === String(id)) {
      const field = editor.querySelector('textarea');
      if (field.value !== drafts.get(id)) field.value = drafts.get(id);
      return;
    }
    editor?.remove();
    editor = document.createElement('section');
    editor.className = 'hermes-draft';
    editor.dataset.anchor = String(id);
    editor.innerHTML = '<label>Черновик ответа<textarea rows="5"></textarea></label>' +
      '<small></small><footer>' +
      '<button class="button" type="button" data-copy>Скопировать</button>' +
      '<button class="button" type="button" data-discard>Удалить черновик</button></footer>';
    const field = editor.querySelector('textarea');
    const hint = editor.querySelector('small');
    field.value = drafts.get(id);
    hint.textContent = savedHint();
    field.addEventListener('input', () => {
      drafts.set(id, field.value);
      save();
      hint.textContent = savedHint();
    });
    editor.querySelector('[data-copy]').addEventListener('click', async event => {
      const button = event.currentTarget;
      try { await navigator.clipboard.writeText(field.value); button.textContent = 'Скопировано'; }
      catch { field.select(); }
    });
    editor.querySelector('[data-discard]').addEventListener('click', () => {
      if (window.confirm('Удалить черновик ответа?')) {
        drafts.delete(id);
        save();
        editor.remove();
        byId('reader').querySelector('.reader-title-line [data-action="hermes"]')?.focus();
      }
    });
    const migrate = button('Продолжить в серверном черновике', 'data-migrate-draft', async () => {
      if (await mailCompose.apply({archive_id: id}, field.value)) {
        drafts.delete(id);
        save();
        editor.remove();
      }
    });
    editor.querySelector('footer').prepend(migrate);
    card.append(editor);
  }
  function clear(erase = true) {
    generation++;
    clearTimeout(restoreTimer);
    restoring = undefined;
    for (const record of active.values()) record.controller.abort();
    active.clear();
    jobIds = [];
    if (erase && scoped) {
      try { sessionStorage.removeItem(jobsKey); } catch {}
    }
    mailCompose.clear(erase);
    close(false);
    threadAnchor = undefined;
    conversations.clear();
    translations.clear();
    drafts.clear();
    if (erase) {
      try { sessionStorage.removeItem(storageKey); } catch {}
    }
    document.querySelectorAll('.hermes-draft, .hermes-translation').forEach(node => node.remove());
  }
  let logoutUpdates;
  try {
    logoutUpdates = new BroadcastChannel('mail-panel-session');
    logoutUpdates.onmessage = event => {
      if (scoped && event.data === scope) clear();
    };
  } catch {}
  document.addEventListener('submit', event => {
    if (event.target.getAttribute('action') !== '/logout') return;
    clear();
    if (scoped) logoutUpdates?.postMessage(scope);
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && scoped) location.reload();
  });
  function display(next) {
    if (context !== next) {
      context?.trigger?.setAttribute('aria-expanded','false');
      instruction.value = '';
      preset = composerTarget = undefined;
    }
    context = next;
    if (!panel.open) window.mailChatLayout.open();
    next.trigger?.setAttribute('aria-expanded','true');
    showContext();
    showConversation();
  }
  // First authenticated interaction restores this tab's jobs. No question,
  // email or assistant answer is written to browser storage.
  function recover() {
    if (loaded) return;
    loaded = true;
    if (jobIds.length) restoring = restore();
  }
  return {
    keyFor,
    openMailbox(anchor) {
      if (panel.open && context === mailbox) { close(); return; }
      threadAnchor = anchor;
      recover();
      display(mailbox);
      byId('assistantClose').focus({preventScroll:true});
    },
    open(anchor, selectedAction, draftId) {
      if (!selectedAction && panel.open && context?.threadKey === anchor.threadKey) { close(); return; }
      threadAnchor = anchor;
      recover();
      display(anchor);
      if (selectedAction === 'draft') {
        composerTarget = draftId;
        choosePreset('draft');
      } else byId('assistantClose').focus({preventScroll:true});
    },
    syncThread(thread, threadKey) {
      if (threadAnchor && threadAnchor.threadKey !== threadKey) {
        threadAnchor = undefined;
        if (context && context !== mailbox) close(false);
        else showContext();
      }
    },
    syncSelection(anchor) {
      threadAnchor = anchor;
      if (anchor) recover();
      if (!context) return;
      if (context === mailbox) { showContext(); return; }
      if (!anchor || anchor.threadKey !== context.threadKey) { close(false); return; }
      if (context.id !== anchor.id) composerTarget = undefined;
      context = anchor;
      anchor.trigger.setAttribute('aria-expanded',String(panel.open));
      showContext();
    },
    syncDraft, clear,
  };
})();
