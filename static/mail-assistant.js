'use strict';

// Only an authenticated owner session can restore this tab's drafts after a reload.
const mailAssistant = (() => {
  const byId = id => document.getElementById(id);
  const panel = byId('mailAssistant');
  const scopePicker = byId('assistantScope');
  const quickActions = byId('assistantQuickActions');
  const presets = new Map([...quickActions.querySelectorAll('[aria-pressed]')].map(button =>
    [button.dataset.assistantAction, button.textContent]));
  // Keep the one-shot action out of the list of restorable chat presets.
  const research = element('button', '', 'Поиск с вложениями');
  research.type = 'button';
  research.dataset.assistantAction = 'research';
  research.hidden = true;
  quickActions.append(research);
  const researchNotice = element('div', 'assistant-research-notice');
  researchNotice.id = 'assistantResearchNotice';
  researchNotice.hidden = true;
  researchNotice.setAttribute('role','note');
  researchNotice.append(element('strong','','Только этот вопрос · без истории'),
    element('span','','При отправке провайдер Hermes получит вопрос, фрагменты до 16 писем, имена файлов и текст до 4 документов. До 3 проходов по архиву, без изображений и корзины.'));
  byId('assistantForm').prepend(researchNotice);
  const log = byId('assistantMessages');
  const scroller = panel.querySelector('.assistant-scroll');
  const menu = byId('assistantPresets'), menuLabel = byId('assistantPresetLabel');
  const jump = byId('assistantJump'), immediate = byId('assistantImmediate');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const positions = new Map(), pendingInputs = new Map();
  let reveal, returnTarget, following = true;
  const run = byId('assistantRun');
  const stop = byId('assistantStop');
  const status = byId('assistantStatus');
  const instruction = byId('assistantInstruction');
  const relatedLabel = quickActions.querySelector('[data-assistant-action="related"]').textContent;
  const hints = {
    research: 'Что найти в письмах и документах?',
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
  const historyURL = '/api/workspace/mail-chat/history';
  let historyView;
  const clearing = new Map();
  const unverified = new Set();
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
  // Keep history controls outside the log. Its direct children correspond
  // one-to-one to turns, including a running answer and its citations.
  const historyBar = element('div','assistant-history');
  const historyInfo = element('span','');
  historyInfo.setAttribute('role','status');
  const older = button('Предыдущие сообщения','data-history-older',()=>loadHistory(historyView,historyView.before));
  const retryHistory = button('Загрузить снова','data-history-retry',()=>loadHistory(historyView,historyView.errorBefore));
  const clearHistory = button('Очистить чат','data-history-clear',()=>{
    historyView.confirm = true;
    historyButtons();
    cancelClear.focus();
  });
  const cancelClear = button('Отмена','data-history-cancel',()=>{
    historyView.confirm = false;
    historyButtons();
    clearHistory.focus();
  });
  const confirmClear = button('Очистить','data-history-confirm',()=>eraseHistory(historyView));
  historyBar.append(historyInfo,older,retryHistory,clearHistory,cancelClear,confirmClear);
  log.before(historyBar);
  function historyButtons() {
    const view = historyView;
    historyBar.hidden = !view;
    if (!view) return;
    const removing = clearing.has(view.key);
    const busy = view.loading || removing || active.has(view.key) || Boolean(restoring || reveal);
    const prompt = view.key === 'mailbox' ? 'Очистить чат по всей почте?' : 'Очистить чат этой ветки?';
    historyInfo.textContent = removing ? 'Очищаем чат…' : view.confirm ? prompt + ' Письма останутся на месте.' :
      view.error || (view.loading ? 'Загружаем историю…' : '');
    older.hidden = !view.before || view.confirm || Boolean(view.error);
    retryHistory.hidden = !view.error || view.confirm;
    clearHistory.hidden = !log.childElementCount || view.confirm || removing;
    cancelClear.hidden = confirmClear.hidden = !view.confirm || removing;
    older.disabled = clearHistory.disabled = confirmClear.disabled = retryHistory.disabled = busy;
    historyBar.hidden = !historyInfo.textContent && !log.childElementCount;
  }
  function requestHistory(body, clear = false, signal) {
    return jsonRequest(historyURL + (clear ? '/clear' : ''), {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal,
    });
  }
  function historyTurn(owner,job) {
    const {id,context:data,result} = job;
    if (!validJobId(id) || job.status !== 'done' || data?.scope !== (owner === mailbox ? 'mailbox' : 'thread') ||
        (owner !== mailbox && !Number.isSafeInteger(data.email_id)) ||
        (data.preset != null && !presets.has(data.preset)) || typeof result?.text !== 'string') {
      throw Error('Invalid conversation');
    }
    return {threadKey:owner.threadKey, group:{...owner.group}, id:data.email_id, jobId:id, historical:true,
      saved:true, createdAt:job.created_at,
      instruction:data.instruction, preset:data.preset, state:'ready', ...answerFields(result,data.email_id)};
  }
  function removeTranslation(turn) {
    const key = JSON.stringify([turn.threadKey, turn.id]);
    if (translations.get(key) !== turn) return;
    translations.delete(key);
    if (threadAnchor?.threadKey === turn.threadKey) threadAnchor.refreshMessage(turn.id);
  }
  async function loadHistory(view,before) {
    if (!view || view.loading) return;
    const {key,owner} = view;
    view.loading = true;
    view.error = '';
    controls();
    try {
      if (restoring) await restoring;
      if (clearing.has(key)) await clearing.get(key);
      if (historyView !== view) return;
      // The response can predate an in-flight job's completion. It is
      // authoritative only for exchanges already saved before the fetch.
      const prior = new Set((conversations.get(key) || []).filter(turn=>turn.saved));
      const page = await requestHistory({...view.address,before},false,
        AbortSignal.any([view.abort.signal,AbortSignal.timeout(10000)]));
      if (historyView !== view) return;
      const previous = conversations.get(key) || [];
      const existing = new Map(previous.map(turn=>[turn.jobId,turn]));
      const saved = page.items.map(job=>existing.get(job.id) || historyTurn(owner,job));
      const ids = new Set(saved.map(turn=>turn.jobId));
      // Only the server may restore persisted turns. Keep in-flight, temporary
      // and failed exchanges local, even on an empty page after a remote clear.
      const keep = previous.filter(turn=>!ids.has(turn.jobId) && (before || !prior.has(turn) || !turn.saved));
      if (!before) for (const turn of prior) if (!ids.has(turn.jobId)) removeTranslation(turn);
      const turns = [...saved,...keep];
      if (!before) unverified.delete(key);
      view.before = page.before;
      if (turns.length === previous.length && turns.every((turn,i)=>turn === previous[i])) return;
      conversations.set(key,turns);
      const height = scroller.scrollHeight, top = scroller.scrollTop;
      showConversation();
      if (before) {
        following = false;
        scroller.scrollTop = top + scroller.scrollHeight - height;
      }
    } catch {
      if (historyView !== view) return;
      view.errorBefore = before;
      if (!before) unverified.add(key);
      view.error = before ? 'Не удалось загрузить предыдущие сообщения.' :
        'История временно недоступна. Hermes ответит без сохранённых сообщений.';
    } finally {
      view.loading = false;
      if (historyView === view) controls();
    }
  }
  async function eraseHistory(view) {
    if (!view?.confirm || clearing.has(view.key) || view.loading || active.has(view.key)) return;
    const epoch = generation;
    const request = requestHistory(view.address,true,AbortSignal.timeout(15000));
    clearing.set(view.key,request);
    view.confirm = false;
    controls();
    try {
      const result = await request;
      if (epoch !== generation) return;
      if (!Number.isSafeInteger(result?.deleted)) throw Error('Invalid result');
      const turns = conversations.get(view.key) || [];
      for (const turn of turns) {
        if (turn.jobId) remember(turn.jobId,true);
        removeTranslation(turn);
      }
      conversations.delete(view.key);
      unverified.delete(view.key);
      positions.delete(view.key);
      if (scoped) logoutUpdates?.postMessage({scope,action:'chat-cleared',
        jobs:turns.filter(turn=>turn.saved).map(turn=>turn.jobId)});
      if (historyView === view) {
        view.before = null;
        view.error = '';
        showConversation();
        instruction.focus({preventScroll:true});
      }
    } catch (error) {
      view.errorBefore = undefined;
      if (error.status !== 409 && epoch === generation) unverified.add(view.key);
      view.error = error.status === 409 ? 'Дождитесь ответа Hermes перед очисткой.' :
        'Не удалось подтвердить очистку. Загрузите чат снова для продолжения с историей.';
    } finally {
      clearing.delete(view.key);
      if (historyView === view) controls();
    }
  }
  function setReturnTarget(anchor, index) {
    if (returnTarget) {
      const {trigger, title, label} = returnTarget;
      trigger.removeAttribute('data-return-answer');
      trigger.title = title;
      trigger.setAttribute('aria-label', label);
      returnTarget = undefined;
    }
    const trigger = anchor?.trigger;
    if (!trigger?.isConnected || index < 0) return;
    returnTarget = {trigger, index, key:anchor.threadKey, title:trigger.title, label:trigger.getAttribute('aria-label')};
    trigger.setAttribute('data-return-answer', '');
    trigger.title = 'К ответу Hermes';
    trigger.setAttribute('aria-label', trigger.title);
  }
  function sourceLink(id, label, newTab = false) {
    const link = element('a', '', label);
    link.href = '/mail/thread/' + id;
    link.dataset.assistantSource = String(id);
    if (newTab || context === mailbox) {
      link.target = '_blank';
      link.rel = 'noopener';
      return link;
    }
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.shiftKey || event.altKey || event.metaKey || event.button !== 0 || !context) return;
      const selected = context;
      const index = [...log.children].indexOf(link.closest('.assistant-turn'));
      close(false);
      if (selected.revealSource?.(id)) {
        event.preventDefault();
        setReturnTarget(threadAnchor, index);
      }
    });
    return link;
  }
  function formatAnswer(node, turn) {
    if (turn.operation === 'translate' || turn.operation === 'draft') {
      node.textContent = turn.answer;
      return;
    }
    // Text nodes only. A citation can navigate only to an ID returned by this job.
    const ids = new Set(turn.sources.map(source => source.id));
    const citations = (parent, text) => {
      let start = 0;
      for (const match of text.matchAll(/\[#([1-9]\d{0,9})\]/g)) {
        const id = Number(match[1]);
        if (!ids.has(id)) continue;
        parent.append(text.slice(start, match.index), sourceLink(id, match[0]));
        start = match.index + match[0].length;
      }
      parent.append(text.slice(start));
    };
    const append = (parent, text) => {
      let start = 0;
      for (const match of text.matchAll(/\*\*([^*\n]{1,250})\*\*/g)) {
        citations(parent, text.slice(start, match.index));
        const strong = element('strong');
        citations(strong, match[1]);
        parent.append(strong);
        start = match.index + match[0].length;
      }
      citations(parent, text.slice(start));
    };
    let list;
    for (const line of turn.answer.split(/\r?\n/)) {
      const bullet = line.match(/^\s*[-*•]\s+(.+)/);
      if (bullet) {
        if (!list) { list = element('ul'); node.append(list); }
        const item = element('li');
        append(item, bullet[1]);
        list.append(item);
      } else {
        list = undefined;
        if (!line.trim()) continue;
        const paragraph = element('p');
        append(paragraph, line);
        node.append(paragraph);
      }
    }
  }

  function grow() {
    if (!panel.open) return;
    instruction.style.height = 'auto';
    instruction.style.height = instruction.scrollHeight + 'px';
  }
  function followEnd() {
    following = true;
    jump.hidden = true;
    scroller.scrollTop = scroller.scrollHeight;
  }
  function advance() {
    if (following) followEnd();
    else jump.hidden = false;
  }
  scroller.addEventListener('scroll', () => {
    if (!panel.open) return;
    following = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 48;
    if (following) jump.hidden = true;
  });
  jump.addEventListener('click', followEnd);
  new ResizeObserver(() => {
    if (following && panel.open) followEnd();
  }).observe(scroller);

  // The job API returns one complete result. Only the visible conversation
  // animates. Background jobs, drafts and translation cards always keep full text.
  function endReveal(show = true) {
    if (!reveal) return;
    const {turn, section, timer} = reveal;
    clearTimeout(timer);
    reveal = undefined;
    const focused = document.activeElement === immediate;
    immediate.hidden = true;
    if (show && section.isConnected && context?.threadKey === turn.threadKey) {
      section.replaceWith(renderTurn(turn));
      controls();
      advance();
      if (focused) instruction.focus({preventScroll: true});
    }
  }
  function revealAnswer(turn, section) {
    const output = element('div', 'assistant-answer-text');
    output.setAttribute('aria-hidden', 'true');
    const text = document.createTextNode('');
    output.append(text);
    const answer = element('div', 'assistant-answer');
    answer.append(output);
    section.append(answer);
    immediate.hidden = false;
    const state = reveal = {turn, section};
    const words = turn.answer.matchAll(/[\u3040-\u30ff\u3400-\u9fff]|[^\s\u3040-\u30ff\u3400-\u9fff]+|\s+/gu);
    const deadline = performance.now() + 8500;
    let count = 0;
    function tick() {
      if (state !== reveal) return;
      if (performance.now() >= deadline || document.hidden) { endReveal(); return; }
      let chunk = '', remaining = 1 + count++ % 3;
      while (remaining > 0) {
        const next = words.next();
        if (next.done) { endReveal(); return; }
        chunk += next.value[0];
        if (next.value[0].trim()) remaining--;
        if (/[.!?。！？]$/.test(chunk)) break;
      }
      text.appendData(chunk);
      advance();
      state.timer = setTimeout(tick, /[.!?。！？]$/.test(chunk) ? 250 : 85);
    }
    tick();
  }
  immediate.addEventListener('click', () => endReveal());
  reducedMotion.addEventListener('change', () => { if (reducedMotion.matches) endReveal(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) endReveal(); });

  // The selected email is part of the target even for a free-form question.
  // Never send text entered for one letter with another letter as its anchor.
  const inputKey = owner => JSON.stringify([owner.threadKey, owner.id]);
  function saveInput() {
    const key = inputKey(context);
    if (preset === 'research') pendingInputs.delete(key);
    else if (instruction.value || preset) pendingInputs.set(key, {value:instruction.value, preset, composerTarget});
    else pendingInputs.delete(key);
  }
  function loadInput(owner) {
    const saved = pendingInputs.get(inputKey(owner));
    instruction.value = saved?.value || '';
    preset = saved?.preset;
    composerTarget = saved?.composerTarget;
    menu.open = false;
  }
  function rememberView() {
    if (!context) return;
    const key = context.threadKey;
    saveInput();
    positions.set(key, {top: scroller.scrollTop, following, count: log.childElementCount});
    endReveal(false);
    if (context === mailbox) {
      const request = active.get(key);
      if (request?.turn.preset === 'research') {
        request.controller.abort();
        active.delete(key);
        window.dispatchEvent(new CustomEvent('mail-assistant-state',{detail:{key,state:''}}));
      }
      const turns = conversations.get(key);
      if (turns) conversations.set(key, turns.filter(t=>t.preset !== 'research'));
      researchNotice.hidden = true;
    }
    menu.open = false;
    jump.hidden = true;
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
    turn.folded = false;
    translations.set(JSON.stringify([turn.threadKey, turn.id]), turn);
    selected.refreshMessage(turn.id);
    close(false);
    if (!selected.revealSource(turn.id)) location.assign('/mail/thread/' + turn.id);
    else requestAnimationFrame(() => {
      if (threadAnchor?.threadKey !== turn.threadKey) return;
      const note = document.querySelector('.hermes-translation[data-anchor="' + turn.id + '"]');
      note?.focus({preventScroll:true});
      note?.scrollIntoView({block:'nearest'});
    });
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

  // Only a completed, durable exchange has an owner-verified source for feedback.
  // Keep the draft in this view alone. Neither suggestion nor dismissal commits it.
  let feedback;
  function feedbackAction(turn, answer) {
    const launch = button('Обратная связь','data-feedback',() => {
      if (feedback?.trigger === launch) return feedback.close();
      feedback?.close(false);
      openFeedback(launch,turn,answer);
    });
    launch.setAttribute('aria-expanded','false');
    return launch;
  }
  function openFeedback(trigger,turn,answer) {
    const card = element('div','assistant-feedback');
    const task = turn.operation === 'translate' ? 'переводов' : turn.operation === 'draft' ? 'черновиков' :
      turn.preset === 'summary' ? 'сводок' : 'ответов в чате';
    const heading = element('strong','','Правило для '+task);
    const modes = element('div','feedback-modes');
    const correction = button('Исправить','data-feedback-correction',()=>mode('correction'));
    const success = button('Удачный приём','data-feedback-success',()=>mode('success'));
    modes.append(correction, success);
    const input = element('textarea');
    input.autocomplete = 'off';
    input.rows = 3;
    input.maxLength = 300;
    input.setAttribute('aria-label',heading.textContent);
    const hint = element('small','','Одна строка до 300 знаков, без личных данных и секретов.');
    const suggest = button('Предложить правило','data-feedback-suggest',()=>send('suggest'));
    const restore = button('Вернуть мой текст','data-feedback-undo',()=>{
      input.value = original;
      original = undefined;
      status.textContent = '';
      update();
      input.focus();
    });
    const disclosure = element('small','','Для подсказки модель получит ваш вопрос, до 6 000 знаков ответа и текст выше.');
    const status = element('span','feedback-status');
    status.setAttribute('role','status');
    const confirm = button('Запомнить','data-feedback-save',()=>send('save'));
    const cancel = button('Отмена','data-feedback-cancel',()=>editor.close());
    const options = element('div','feedback-options');
    options.append(suggest,restore);
    const footer = element('div','feedback-actions');
    footer.append(cancel,confirm);
    const saved = element('small','','Сохранённые правила доступны в настройках Hermes → Рабочая память.');
    card.append(heading,modes,input,hint,options,disclosure,status,footer,saved);
    answer.append(card);
    trigger.setAttribute('aria-expanded','true');
    let kind, original, pending, expired = false;
    const drafts = new Map();
    const editor = feedback = {trigger,jobId:turn.jobId,close(focus=true) {
      pending?.abort();
      feedback = undefined;
      trigger.setAttribute('aria-expanded','false');
      card.remove();
      if (focus && trigger.isConnected) trigger.focus();
    }};
    function mode(next) {
      if (pending || kind === next) return;
      if (kind) drafts.set(kind,{value:input.value,original});
      kind = next;
      input.value = drafts.get(kind)?.value || '';
      original = drafts.get(kind)?.original;
      const fix = kind === 'correction';
      correction.setAttribute('aria-pressed',String(fix));
      success.setAttribute('aria-pressed',String(!fix));
      input.placeholder = fix ? 'Что изменить в следующий раз?' : 'Что получилось хорошо? Можно начать с предложения Hermes.';
      if (!expired) status.textContent = '';
      update();
    }
    function update() {
      const busy = Boolean(pending), empty = !input.value.trim();
      const invalid = /[\r\n]/.test(input.value);
      correction.disabled = success.disabled = restore.disabled = busy;
      restore.hidden = original === undefined;
      input.readOnly = busy;
      hint.textContent = invalid ? 'Уберите переносы строк.' : 'Одна строка до 300 знаков, без личных данных и секретов.';
      hint.classList.toggle('feedback-error',invalid);
      confirm.disabled = busy || expired || invalid || empty;
      suggest.disabled = busy || expired || invalid || (empty && kind === 'correction');
    }
    async function send(action) {
      const saving = action === 'save';
      if (!saving && window.mailSetup?.needsHermes()) return;
      if (pending || feedback !== editor || (saving ? confirm : suggest).disabled) return;
      const request = pending = new AbortController();
      cancel.textContent = saving ? 'Скрыть' : 'Отмена';
      const value = input.value.trim();
      update();
      status.textContent = saving ? 'Сохраняем правило…' : 'Hermes формулирует правило…';
      try {
        const data = await jsonRequest('/api/workspace/mail-chat/feedback/'+action,{
          method:'POST',headers:{'Content-Type':'application/json'},
          signal:AbortSignal.any([request.signal,AbortSignal.timeout(saving ? 15000 : 100000)]),
          body:JSON.stringify({job_id:turn.jobId,kind,[saving ? 'text' : 'comment']:value}),
        });
        if (feedback !== editor || !card.isConnected) return;
        if (saving) {
          if (!data?.id || !data.scope) throw Error();
          editor.close();
          answer.querySelector('.feedback-receipt')?.remove();
          const receipt = element('small','feedback-receipt','Правило сохранено в настройках Hermes → Рабочая память.');
          receipt.setAttribute('role','status');
          answer.append(receipt);
          receipt.scrollIntoView({block:'nearest'});
        } else {
          if (typeof data?.text !== 'string' || !data.text.trim() || [...data.text].length > 300) throw Error();
          original ??= input.value;
          input.value = data.text;
          status.textContent = 'Проверьте формулировку. Пока ничего не сохранено.';
          input.focus({preventScroll:true});
        }
      } catch (error) {
        if (feedback !== editor || !card.isConnected) return;
        expired = error.status === 404;
        status.textContent = expired ? 'Ответ уже удалён. Скопируйте правило в рабочую память вручную.' :
          error.status === 409 ? 'Такое правило уже есть или память заполнена. Проверьте настройки Hermes.' :
          error.status === 422 ? 'Проверьте текст правила. Не указывайте адреса, личные данные и секреты.' :
          saving ? 'Сервер не подтвердил сохранение. Проверьте рабочую память.' :
          'Не удалось получить предложение. Введите правило самостоятельно или повторите попытку.';
      } finally {
        pending = undefined;
        if (feedback === editor && card.isConnected) {
          cancel.textContent = 'Отмена';
          update();
          card.scrollIntoView({block:'nearest'});
        }
      }
    }
    input.addEventListener('input',()=>{if (!expired) status.textContent=''; update();});
    mode('correction');
    input.focus({preventScroll:true});
    card.scrollIntoView({block:'nearest'});
  }
  function renderTurn(turn, preview = false) {
    const question = element('div', 'assistant-question');
    const title = turn.preset === 'note' ? 'Личная заметка · только для этого ответа'
      : turn.preset === 'research' ? 'Поиск с вложениями · без истории'
      : turn.operation === 'related' ? relatedLabel : presets.get(turn.preset);
    if (title) question.append(element('strong', '', title));
    if (turn.label && ['translate','draft'].includes(turn.preset)) question.append(element('small', 'assistant-target', turn.label));
    if (turn.instruction) question.append(element('p', '', turn.instruction));
    if (turn.createdAt && Number.isFinite(Date.parse(turn.createdAt))) {
      const date = new Date(turn.createdAt);
      question.append(element('small','assistant-target',date.toLocaleString('ru-RU',{dateStyle:'medium',timeStyle:'short'})));
    }
    const section = element('section', 'assistant-turn');
    section.append(question);
    if (turn.state === 'pending' || preview) return section;
    const answer = element('div', 'assistant-answer');
    const actions = element('div', 'assistant-turn-actions');
    if (turn.operation === 'related') {
      renderRelated(turn, answer, actions);
    } else if (turn.state === 'ready') {
      const answerText = element('div', 'assistant-answer-text');
      formatAnswer(answerText, turn);
      answer.append(answerText);
      if (turn.saved === false) answer.append(element('p','assistant-partial','Не удалось сохранить в истории. Скопируйте ответ до перезагрузки.'));
      if (turn.preset === 'research') {
        for (const warning of turn.warnings) answer.append(element('p','assistant-partial',warning));
        if (turn.partial && !turn.warnings.length) answer.append(element('p','assistant-partial','Проверены не все письма и документы.'));
      } else if (turn.partial) answer.append(element('p', 'assistant-partial', turn.preset === 'note'
        ? 'Ответ Hermes был прерван.' : 'Hermes использовал доступную часть переписки.'));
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
      if (turn.partial && !['note','research'].includes(turn.preset)) actions.append(button('Повторить запрос', 'data-repeat-partial', () => {
        if (context?.threadKey !== turn.threadKey || active.has(turn.threadKey) || restoring || reveal) return;
        const {id, group, threadKey, label, instruction, preset, draftId} = turn;
        const retry = {id, group, threadKey, label, instruction, preset, draftId, operation:'chat'};
        addTurn(retry);
        following = true;
        submit(retry);
      }));
      if (navigator.clipboard?.writeText) {
        const copy = button('Копировать', 'data-copy-answer', async () => {
          try { await navigator.clipboard.writeText(turn.answer); copy.textContent = 'Скопировано'; }
          catch { copy.textContent = 'Не удалось скопировать'; }
          setTimeout(() => { copy.textContent = 'Копировать'; }, 1800);
        });
        actions.append(copy);
      }
      if (turn.operation === 'draft') actions.append(button('Открыть в черновике', 'data-assistant-apply', () => applyDraft(turn)));
      if (turn.operation === 'translate') actions.append(button('К переводу в письме', 'data-assistant-translation', () => showTranslation(turn)));
      if (turn.saved && turn.jobId && (!turn.preset || ['summary','translate','draft'].includes(turn.preset))) {
        actions.append(feedbackAction(turn,answer));
      }
    } else {
      answer.append(element('p', '', turn.error));
      if (turn.preset !== 'note' && turn.preset !== 'research') actions.append(button('Повторить запрос', 'data-assistant-retry', () => submit(turn)));
    }
    if (turn.preset === 'research' && (turn.partial || turn.state !== 'ready')) {
      actions.append(button('Уточнить поиск', 'data-assistant-retry', () => {
        if (context !== mailbox || active.has(turn.threadKey)) return;
        if (!instruction.value) instruction.value = turn.instruction;
        choosePreset('research');
        grow();
      }));
    }
    if (actions.childElementCount) answer.append(actions);
    section.append(answer);
    return section;
  }

  function controls() {
    const current = active.get(context?.threadKey);
    const busy = Boolean(current);
    const waiting = Boolean(restoring || reveal || historyView?.loading || clearing.has(context?.threadKey));
    historyButtons();
    const drafting = [...active.values()].find(record => record.turn.draftId);
    mailCompose.generating(drafting?.turn.id ?? null, drafting?.turn.draftId);
    panel.dataset.busy = String(busy);
    const researching = context === mailbox && preset === 'research';
    researchNotice.hidden = !researching;
    run.disabled = Boolean(window.mailSetup?.hermesOff) || busy || waiting || ((!preset || researching) && !instruction.value.trim());
    stop.disabled = !busy || Boolean(current?.stopping);
    for (const action of log.querySelectorAll('[data-assistant-retry],[data-repeat-partial],[data-assistant-confirm-related]')) {
      action.disabled = busy || waiting;
    }
    for (const button of quickActions.children) {
      button.disabled = busy || Boolean(restoring || reveal || clearing.has(context?.threadKey)) ||
        (button.dataset.assistantAction === 'related' && historyView?.loading);
      if (button.dataset.mailboxPrompt || button.dataset.assistantAction === 'related') continue;
      const selected = preset === button.dataset.assistantAction;
      button.setAttribute('aria-pressed', String(selected));
      button.title = selected ? 'Отменить выбор' : button === research ? 'Поиск на один вопрос' : 'Выбрать и при желании уточнить запрос';
    }
    instruction.placeholder = hints[preset] || 'Спросите Hermes…';
    menuLabel.textContent = researching ? research.textContent : presets.get(preset) || 'Быстрые действия';
    menuLabel.toggleAttribute('data-selected', Boolean(preset));
    run.setAttribute('aria-label', preset ? 'Отправить запрос «' + menuLabel.textContent + '»' : 'Отправить запрос');
    if (researching) run.setAttribute('aria-describedby', researchNotice.id);
    else run.removeAttribute('aria-describedby');
    status.textContent = current?.stopping ? 'Останавливаем…' : current?.turn.progress ||
      (busy ? 'Hermes готовит ответ…' : restoring ? 'Восстанавливаем чат…' : '');
  }
  function showConversation() {
    feedback?.close(false);
    const turns = conversations.get(context.threadKey) || [];
    endReveal(false);
    log.replaceChildren(...turns.map(turn => renderTurn(turn)));
    controls();
    grow();
    const saved = positions.get(context.threadKey);
    if (!saved || saved.following) followEnd();
    else {
      following = false;
      scroller.scrollTop = saved.top;
      jump.hidden = saved.count === turns.length && !turns.some(turn => turn.unseen);
    }
    for (const turn of turns) turn.unseen = false;
  }
  function showContext() {
    if (!context) return;
    const isMailbox = context === mailbox;
    syncDesk();
    scopePicker.value = isMailbox ? 'mailbox' : 'thread';
    scopePicker.options[0].disabled = !threadAnchor;
    for (const control of quickActions.children) control.hidden = (control === research || Boolean(control.dataset.mailboxPrompt)) !== isMailbox;
    byId('assistantHint').textContent = isMailbox ? 'Задайте вопрос о письмах или найдите связанную переписку.' :
      'Задайте вопрос или выберите действие и добавьте уточнение по желанию.';
    const heading = byId('assistantContext');
    heading.replaceChildren();
    if (!isMailbox) {
      heading.append(element('strong', 'assistant-thread-label', context.subject || 'Без темы'),
        element('span', 'assistant-target', 'Письмо · ' + (context.senderLabel || context.label)));
    }
  }
  function updateTurn(turn, animate = false) {
    if (turn.threadKey !== context?.threadKey) {
      turn.unseen = true;
      return;
    }
    const index = conversations.get(turn.threadKey)?.indexOf(turn) ?? -1;
    if (index < 0) return;
    const preview = animate && !reducedMotion.matches && !document.hidden && !restoring && panel.open &&
      turn.answer && turn.answer.length > 28 && index === log.children.length - 1;
    const node = renderTurn(turn, preview);
    if (log.children[index]) log.children[index].replaceWith(node);
    else log.append(node);
    if (preview) revealAnswer(turn, node);
    controls();
    if (turn.operation === 'related' || (turn.state === 'pending' && index < log.childElementCount - 1)) {
      node.scrollIntoView({block:'nearest'});
    } else advance();
  }
  function close(restoreFocus = true, returning = false) {
    feedback?.close(false);
    if (!returning) {
      suspendedKey=fragment=undefined;
      desk?.sync(null);
    }
    rememberView();
    historyView?.abort.abort();
    historyView = undefined;
    historyBar.hidden = true;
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
    if (feedback) feedback.close();
    else if (historyView?.confirm) cancelClear.click();
    else if (menu.open) { menu.open = false; menuLabel.focus(); }
    else if (desk?.active()) desk.show('chat');
    else if (preset) choosePreset();
    else close();
  });
  scopePicker.addEventListener('change', () => {
    const next = scopePicker.value === 'thread' ? threadAnchor : mailbox;
    if (next) display(next);
  });
  instruction.addEventListener('input', () => { grow(); controls(); });
  const resized = new ResizeObserver(() => grow());
  resized.observe(byId('assistantForm').querySelector('.hx-entrybar'));
  document.addEventListener('pointerdown', event => {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  menu.addEventListener('focusout', event => {
    if (event.relatedTarget && !menu.contains(event.relatedTarget)) menu.open = false;
  });
  function choosePreset(action) {
    preset = action;
    if (preset !== 'draft') composerTarget = undefined;
    controls();
    instruction.focus({preventScroll:true});
  }
  quickActions.addEventListener('click', event => {
    const action = event.target.closest('[data-assistant-action]')?.dataset.assistantAction;
    if (!context) return;
    menu.open = false;
    if (context === mailbox) {
      if (action === 'research') {
        choosePreset(preset === action ? undefined : action);
        return;
      }
      const prefix = event.target.closest('[data-mailbox-prompt]')?.dataset.mailboxPrompt;
      if (!prefix) return;
      preset = undefined;
      const previous = [...quickActions.querySelectorAll('[data-mailbox-prompt]')].find(
        item => instruction.value.startsWith(item.dataset.mailboxPrompt));
      const value = previous ? instruction.value.slice(previous.dataset.mailboxPrompt.length) : instruction.value;
      if (prefix.length + value.length <= instruction.maxLength) instruction.value = prefix + value;
      instruction.focus({preventScroll:true});
      grow();
      controls();
      return;
    }
    if (action === 'related') startTurn(true);
    else if (presets.has(action)) choosePreset(action === preset ? undefined : action);
  });
  stop.addEventListener('click', async () => {
    const record = active.get(context?.threadKey);
    if (!record || record.stopping) return;
    record.stopping = true;
    controls();
    if (record.turn.operation === 'related' || record.turn.preset === 'research') {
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
    if (window.mailSetup?.needsHermes()) return;
    if (!context || active.has(context.threadKey) || restoring || reveal) return;
    if (historyView?.loading || clearing.has(context.threadKey)) return;
    const prompt = related ? '' : instruction.value.trim();
    if (!related && !preset && !prompt) return;
    if (preset === 'research' && (!prompt || context !== mailbox)) return;
    const turn = {operation: related ? 'related' : 'chat', threadKey:context.threadKey, id:context.id,
      group:{...context.group}, label:related || preset === 'summary' ? context.subject : context.label,
      instruction:prompt, preset:related ? undefined : preset, draftId:related ? undefined : composerTarget};
    addTurn(turn);
    if (!related) {
      instruction.value = '';
      preset = composerTarget = undefined;
    }
    grow();
    menu.open = false;
    following = true;
    jump.hidden = true;
    submit(turn);
  }
  function stillActive(record) {
    return active.get(record.turn.threadKey) === record;
  }
  function finish(record, state, error = '') {
    if (!stillActive(record)) return;
    const restoreInput = context?.threadKey === record.turn.threadKey && document.activeElement === stop;
    active.delete(record.turn.threadKey);
    if (record.turn.jobId) remember(record.turn.jobId,true);
    window.dispatchEvent(new CustomEvent('mail-assistant-state',{detail:{key:record.turn.threadKey,
      state:error?'error':state==='ready' && context?.threadKey!==record.turn.threadKey?'ready':''}}));
    Object.assign(record.turn,{state,error});
    updateTranslation(record.turn);
    updateTurn(record.turn, state === 'ready' && record.turn.operation !== 'related');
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
    return turns.slice(0,turns.indexOf(turn)).filter(t => t.state === 'ready' && t.operation !== 'related' &&
      !['note','research'].includes(t.preset) && !(t.saved && unverified.has(turn.threadKey)))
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
  function answerFields(result,id) {
    return {operation:['translate','draft'].includes(result.kind) && id ? result.kind : 'chat',
      sources:(Array.isArray(result.sources) ? result.sources : []).filter(source =>
        Number.isSafeInteger(source?.id) && source.id > 0 && source.id <= 2147483647),
      answer:result.text,partial:Boolean(result.partial)};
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
        Object.assign(turn,answerFields(result,turn.id),{saved:data.saved,historical:false});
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
  async function submit(turn, owner = context) {
    if (window.mailSetup?.needsHermes()) return;
    if (owner?.threadKey !== turn.threadKey || active.has(turn.threadKey) || restoring) return;
    if (reveal?.turn.threadKey === turn.threadKey) endReveal();
    const focusStop = document.activeElement === run || document.activeElement?.hasAttribute('data-assistant-retry');
    const record = {turn,controller:new AbortController()};
    active.set(turn.threadKey,record);
    window.dispatchEvent(new CustomEvent('mail-assistant-state',{detail:{key:turn.threadKey,state:'thinking'}}));
    turn.state = 'pending';
    updateTranslation(turn);
    turn.progress = turn.operation === 'related' ? 'Ищем связанные ветки по архиву…' : '';
    updateTurn(turn);
    if (focusStop) stop.focus({preventScroll:true});
    try {
      if (turn.preset === 'research') {
        const result = await privateJob({scope:'mailbox',preset:'research',instruction:turn.instruction,consent:true},
          record.controller.signal, text => { turn.progress=text; controls(); }, 'chat', () => stillActive(record));
        if (!stillActive(record)) return;
        Object.assign(turn,answerFields(result),{
          warnings:Array.isArray(result.warnings) ? result.warnings.filter(text=>typeof text==='string') : []
        });
        finish(record,'ready');
        return;
      }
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
      if (turn.preset === 'note') {
        // This question and its response are a one-off exchange. Never send
        // earlier turns with it, or carry it into a later request or reload.
        payload.note = turn.instruction;
        payload.instruction = '';
        payload.history = [];
      }
      if (turn.jobId) { remember(turn.jobId,true); turn.jobId = undefined; }
      turn.saved = undefined;
      const data = await jsonRequest(jobsURL, {method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(payload),signal:record.controller.signal});
      if (!stillActive(record)) return;
      if (!validJobId(data?.id)) throw Error('Сервер не подтвердил запрос.');
      turn.jobId = data.id;
      if (turn.preset !== 'note') remember(data.id);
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
      try { return await jsonRequest(jobsURL+'/'+id,{signal:AbortSignal.timeout(8000)}); }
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
      // A stale task must not block opening durable conversations.
      restoreTimer = setTimeout(() => {
        if (generation === epoch) void restore();
      },4000);
    }
    for (const job of saved) {
      const data = job?.context;
      if (!data || !validJobId(job.id)) continue;
      if (['research','documents'].includes(data.preset) || job.status !== 'queued' && job.status !== 'running') {
        remember(job.id,true);
        continue;
      }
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
      updateTranslation(turn);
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

  function updateTranslation(turn) {
    if (!turn.id || (turn.preset !== 'translate' && turn.operation !== 'translate')) return;
    const key = JSON.stringify([turn.threadKey, turn.id]);
    if (turn.state === 'ready' && turn.operation !== 'translate') translations.delete(key);
    else translations.set(key, turn);
    if (threadAnchor?.threadKey === turn.threadKey) threadAnchor.refreshMessage(turn.id);
  }

  function syncTranslation(card, id, threadKey) {
    const turn = threadKey && translations.get(JSON.stringify([threadKey, id]));
    let note = card.querySelector('.hermes-translation');
    if (!turn) { note?.remove(); return; }
    if (!note || note.dataset.anchor !== String(id)) {
      note?.remove();
      note = element('section', 'hermes-translation');
      note.dataset.anchor = String(id);
      note.tabIndex = -1;
      note.setAttribute('aria-label','Перевод письма');
      const original = card.querySelector('.letter');
      if (original) original.after(note);
      else card.append(note);
    }
    const ready = turn.state === 'ready';
    const pending = turn.state === 'pending';
    const folded = ready && Boolean(turn.folded);
    if (note.dataset.state === turn.state && note.hasAttribute('data-folded') === folded &&
        (!ready || note.querySelector('p')?.textContent === turn.answer)) return;
    note.dataset.state = turn.state;
    const heading = element('header');
    heading.append(element('strong', '', 'Перевод'));
    const status = element('div');
    status.setAttribute('role','status');
    note.replaceChildren(heading, status);
    note.toggleAttribute('data-folded', folded);
    if (ready) {
      const body = element('p','',turn.answer);
      note.append(body);
      const syncFold = () => {
        body.hidden = Boolean(turn.folded);
        note.toggleAttribute('data-folded',body.hidden);
        toggle.textContent = body.hidden ? 'Развернуть' : 'Свернуть';
        toggle.setAttribute('aria-expanded',String(!body.hidden));
      };
      const toggle = button('', 'data-fold-translation', () => {
        turn.folded = !turn.folded;
        syncFold();
        toggle.scrollIntoView({block:'nearest'});
      });
      syncFold();
      const copy = button('Копировать', 'data-copy-translation', async () => {
        try {
          await navigator.clipboard.writeText(body.textContent);
          copy.textContent = 'Скопировано';
          setTimeout(() => { copy.textContent = 'Копировать'; }, 1800);
        } catch {
          if (!note.isConnected || !copy.isConnected) return;
          const range = document.createRange();
          turn.folded = false;
          syncFold();
          range.selectNodeContents(body);
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          copy.textContent = 'Выделено для копирования';
        }
      });
      heading.append(toggle, copy);
      if (turn.partial) status.textContent = 'Переведена только доступная часть письма.';
    } else {
      status.textContent = pending ? 'Переводим письмо…' : turn.error || 'Перевод не получен.';
    }
    if (!pending && (!ready || turn.partial)) {
      heading.append(button('Повторить', 'data-retry-translation', () => {
        if (threadAnchor?.threadKey !== threadKey || !card.isConnected) return;
        if (active.has(threadKey) || restoring) {
          status.textContent = (turn.partial ? 'Переведена только доступная часть письма. ' : '') +
            'Дождитесь завершения текущего запроса и повторите.';
          return;
        }
        void submit(turn, threadAnchor);
      }));
    }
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
    for (const controller of suggestions) controller.abort();
    clearTimeout(restoreTimer);
    restoring = undefined;
    for (const record of active.values()) record.controller.abort();
    active.clear();
    clearing.clear();
    unverified.clear();
    jobIds = [];
    if (erase && scoped) {
      try { sessionStorage.removeItem(jobsKey); } catch {}
    }
    const preview = byId('filePreviewDialog');
    if (preview) {
      preview.close();
      preview.replaceChildren();
      preview.remove();
    }
    mailCompose.clear(erase);
    close(false);
    threadAnchor = undefined;
    pendingInputs.clear(); positions.clear(); setReturnTarget();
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
      if (scoped && event.data?.scope === scope && event.data.action === 'chat-cleared') {
        const ids = new Set(event.data.jobs);
        if (feedback && ids.has(feedback.jobId)) feedback.close(false);
        for (const turn of translations.values()) if (ids.has(turn.jobId)) removeTranslation(turn);
        if (historyView) {
          historyView.abort.abort();
          historyView = {...historyView,loading:false,confirm:false,abort:new AbortController()};
          void loadHistory(historyView);
        }
      }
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
      rememberView();
      context?.trigger?.setAttribute('aria-expanded','false');
      loadInput(next);
    }
    if (fragment && fragment.key!==next.threadKey) fragment=undefined;
    suspendedKey=undefined;
    context = next;
    if (!panel.open) window.mailChatLayout.open();
    next.trigger?.setAttribute('aria-expanded','true');
    historyView?.abort.abort();
    historyView = {key:next.threadKey, owner:next, abort:new AbortController(),
      address:next === mailbox ? {scope:'mailbox'} : {scope:'thread',email_id:next.id,...next.group}};
    showContext();
    showConversation();
    void loadHistory(historyView);
  }
  // First authenticated interaction restores this tab's jobs. No question,
  // email or assistant answer is written to browser storage.
  function recover() {
    if (loaded) return;
    loaded = true;
    if (jobIds.length) restoring = restore();
  }
  // Personal titles are suggestions for a separate, cancellable dialog.
  // Never attach them to a conversation or overwrite a user's subject.
  const suggestions = new Set();
  function requireAnchor(anchor) {
    if (!anchor?.group || !Number.isSafeInteger(anchor.id) || anchor.id <= 0 ||
        !anchor.group.thread_anchor || keyFor(anchor.group) !== anchor.threadKey) {
      throw Error('Откройте переписку в архиве, чтобы обратиться к Hermes.');
    }
  }
  // Context pages are private, short-lived views. Their requests and answers
  // never go through the chat transcript, job restore list or draft storage.
  let desk, fragment, suspendedKey;
  function syncDesk() {
    if (!context || !desk) return;
    desk.sync({
      key:context.threadKey, id:context.id ?? null, mailbox:context===mailbox,
      subject:context.subject || 'Без темы',
      selection:fragment?.key===context.threadKey ? fragment : null
    });
  }

  function deskSource(id,label) {
    if (!Number.isSafeInteger(id) || id<1) return element('span','',label);
    const link=sourceLink(id,label,true);
    const key=context?.threadKey;
    link.addEventListener('click',event=>{
      if (event.ctrlKey || event.shiftKey || event.altKey || event.metaKey || event.button!==0 ||
          !context || context.threadKey!==key || !context.revealSource) return;
      // The exact card can still be on a later page. Leave the authenticated
      // deep link intact in that case, or when opening in a separate tab.
      if (!context.revealSource(id)) return;
      event.preventDefault();
      if (document.body.dataset.assistantLayout==='single') {
        suspendedKey=key;
        close(false,true);
        setReturnTarget(threadAnchor,0);
      }
    });
    return link;
  }

  async function analyzeContext(action,selection,signal,progress,visit) {
    requireAnchor(context);
    const owner=context;
    const payload={scope:'thread',preset:action,email_id:owner.id,...owner.group};
    if (action==='overview' && visit?.previous && visit.fresh.length) {
      payload.fresh_ids=visit.fresh.slice(-128).map(m=>m.id);
    }
    if (action!=='overview') {
      if (!fragment || fragment.key!==owner.threadKey || fragment.id!==selection?.id ||
          fragment.text!==selection.text || !['explain_selection','translate_selection'].includes(action)) {
        throw Error('Выделите фразу в одном письме ещё раз.');
      }
      payload.email_id=selection.id;
      payload.selection=selection.text;
      if (fragment.job) payload.selection_job_id=fragment.job;
    }
    return privateJob(payload,signal,progress,action,()=>owner.threadKey===(context?.threadKey ?? suspendedKey));
  }

  // These jobs never participate in draft saving, chat history or job restoration.
  async function privateJob(payload,signal,progress,kind,isCurrent=()=>true) {
    if (window.mailSetup?.needsHermes()) throw Error('Hermes не подключён.');
    const check=()=>{
      if (signal.aborted || !isCurrent()) throw new DOMException('Запрос остановлен.','AbortError');
    };
    check();
    let job, url;
    function cancel() {
      if (!url) return;
      const path=url;
      url=null;
      fetch(path,{method:'DELETE',cache:'no-store',keepalive:true}).catch(()=>{});
    }
    try {
      // Collect the receipt even if Stop was pressed during submission. A
      // cancelled fetch alone would leave the model running on the server.
      job=await jsonRequest(jobsURL,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(payload),signal:AbortSignal.timeout(30000)});
      if (!validJobId(job?.id)) throw Error('Сервер не подтвердил запрос.');
      url=jobsURL+'/'+job.id;
      signal.addEventListener('abort',cancel,{once:true});
      check();
      while (job.status==='queued' || job.status==='running') {
        if (job.progress) progress?.(job.progress);
        await new Promise(resolve=>setTimeout(resolve,900));
        check();
        job=await jsonRequest(url,{signal});
        check();
      }
      url=null;
      if (job.status!=='done' || job.result?.kind!==kind || kind==='chat' && !job.result?.text?.trim()) {
        throw Error(job.error || 'Не удалось получить ответ Hermes. Повторите запрос.');
      }
      return job.result;
    } finally {
      signal.removeEventListener('abort',cancel);
      cancel();
    }
  }

  function attachDesk(toast, workspace) {
    if (!scoped || !window.createMailContext) return false;
    const api='/api/workspace/context/';
    const send=(method,value,signal)=>({method,signal,headers:{'Content-Type':'application/json'},body:JSON.stringify(value)});
    desk=window.createMailContext({
      toast, source:deskSource, analyze:analyzeContext, request:jsonRequest, close:()=>close(false),
      currentSearch:workspace.currentSearch,
      results(params) {
        close(false);
        workspace.results(params);
      },
      openMessage(id,subject,sender) {
        if (!Number.isSafeInteger(id) || id<1) return;
        close(false);
        workspace.openMessage(id,subject,sender);
      },
      overview(signal) {
        requireAnchor(context);
        return jsonRequest(api+'overview',send('POST',{email_id:context.id,...context.group},signal));
      },
      glossary:(data,signal)=>jsonRequest(api+'glossary',data ? send('PUT',data,signal) : {signal}),
      chat:()=>{ grow(); instruction.focus({preventScroll:true}); }
    });
    return true;
  }
  window.mailPersonalHermes = {
    async suggest(anchor, signal) {
      if (window.mailSetup?.needsHermes()) throw Error('Hermes не подключён.');
      requireAnchor(anchor);
      if (signal?.aborted) throw new DOMException('Запрос остановлен.', 'AbortError');
      const controller = new AbortController();
      suggestions.add(controller);
      const abort = () => controller.abort();
      signal?.addEventListener('abort',abort,{once:true});
      let job;
      try {
        const payload = {scope:'thread', preset:'title', instruction:'', history:[], email_id:anchor.id, ...anchor.group};
        job = await jsonRequest(jobsURL, {method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify(payload), signal:controller.signal});
        if (!validJobId(job?.id)) throw Error('Сервер не подтвердил запрос.');
        const url = jobsURL+'/'+job.id;
        while (job?.status === 'queued' || job?.status === 'running') {
          await new Promise(resolve => setTimeout(resolve,900));
          job = await jsonRequest(url,{signal:controller.signal});
        }
        if (controller.signal.aborted) throw new DOMException('Запрос остановлен.', 'AbortError');
        const text = job?.result?.text;
        if (job?.status !== 'done' || typeof text !== 'string' || !text.trim() || Array.from(text).length > 160) {
          throw Error(job?.error || 'Hermes не предложил название. Повторите запрос.');
        }
        return text.trim();
      } finally {
        if (validJobId(job?.id) && (job.status === 'queued' || job.status === 'running')) {
          fetch(jobsURL+'/'+job.id,{method:'DELETE',cache:'no-store'}).catch(()=>{});
        }
        suggestions.delete(controller);
        signal?.removeEventListener('abort',abort);
      }
    },
    async share(anchor, text) {
      if (window.mailSetup?.needsHermes()) throw Error('Hermes не подключён.');
      requireAnchor(anchor);
      if (typeof text !== 'string' || !text.trim() || Array.from(text).length > 16000) {
        throw Error('Можно передать одну заметку длиной до 16 000 символов.');
      }
      if (anchor.threadKey !== threadAnchor?.threadKey) throw Error('Переписка изменилась. Выберите заметку ещё раз.');
      recover();
      if (restoring || active.has(anchor.threadKey)) throw Error('Дождитесь окончания текущего запроса Hermes.');
      display(anchor);
      if (desk?.active()) desk.show('chat');
      const turn = {operation:'chat', threadKey:anchor.threadKey, id:anchor.id, group:{...anchor.group},
        preset:'note', instruction:text};
      addTurn(turn);
      following = true;
      jump.hidden = true;
      await submit(turn,anchor);
    },
  };
  return {
    keyFor, attachDesk,
    askDocuments(files,instruction,signal,progress,preview_id) {
      return privateJob({scope:'mailbox',preset:'documents',files,instruction,consent:true,preview_id},signal,progress,'chat');
    },
    translationJob(anchor) {
      const turn=translations.get(JSON.stringify([anchor.threadKey,anchor.id]));
      return turn?.state==='ready' && !turn.historical && turn.jobId;
    },
    captureSelection(info) {
      fragment=info;
      if (context && context!==mailbox) syncDesk();
    },
    openSelection(anchor,info) {
      if (!desk || info.key!==anchor.threadKey || anchor.id!==info.id) return;
      fragment=info;
      threadAnchor=anchor;
      recover();
      display(anchor);
      setReturnTarget();
      desk.show('selection');
    },
    openMailbox(anchor,section) {
      if (!section && panel.open && context === mailbox) { close(); return; }
      threadAnchor = anchor;
      recover();
      display(mailbox);
      if (section && desk) return desk.show(section);
      byId('assistantClose').focus({preventScroll:true});
    },
    open(anchor, selectedAction, draftId) {
      if (!selectedAction && panel.open && context?.threadKey === anchor.threadKey) { close(); return; }
      threadAnchor = anchor;
      recover();
      display(anchor);
      if (returnTarget?.key === anchor.threadKey && !selectedAction) {
        const section = log.children[returnTarget.index];
        section?.scrollIntoView({block:'nearest'});
      }
      setReturnTarget();
      if (selectedAction === 'draft') {
        if (desk?.active()) desk.show('chat');
        composerTarget = draftId;
        choosePreset('draft');
      } else byId('assistantClose').focus({preventScroll:true});
    },
    syncThread(thread, threadKey) {
      if (fragment && fragment.key!==threadKey) fragment=undefined;
      if (suspendedKey && suspendedKey!==threadKey) {
        suspendedKey=undefined;
        desk?.clear();
      }
      if (returnTarget && returnTarget.key !== threadKey) setReturnTarget();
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
      if (context.id !== anchor.id) {
        saveInput();
        loadInput(anchor);
        grow();
        controls();
      }
      context = anchor;
      anchor.trigger.setAttribute('aria-expanded',String(panel.open));
      showContext();
    },
    syncDraft, clear,
  };
})();
