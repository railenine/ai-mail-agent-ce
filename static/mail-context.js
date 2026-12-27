'use strict';

// The chat remains mounted while reading a section, including its unsent question.
window.createMailContext = function(host) {
  const panel = document.getElementById('mailAssistant');
  const sections = {chat:'Чат', overview:'Обзор ветки', today:'Сегодня', search:'Поиск', selection:'Выделенный текст', glossary:'Словарь', review:'Проверка ответа'};
  const date = new Intl.DateTimeFormat('ru-RU',{day:'numeric', month:'short', hour:'2-digit', minute:'2-digit'});
  const stamp = value => {
    if (!value) return '';
    const instant = new Date(value);
    return Number.isNaN(+instant) ? '' : date.format(instant);
  };
  function element(tag, value, cls) {
    const node = document.createElement(tag);
    if (value) node.textContent = value;
    if (cls) node.className = cls;
    return node;
  }
  function button(key, label, action, cls) {
    const b = element('button',label,cls);
    b.type = 'button';
    b.dataset.hd = key;
    if (action) b.addEventListener('click',action);
    return b;
  }
  function notice(value) {
    const p = element('p',value,'hd-warning');
    p.setAttribute('role','status');
    return p;
  }
  const header = panel.querySelector('.assistant-header');
  const holder = element('div',null,'hd-anchor');
  const menu = element('nav');
  menu.id = 'mailContextSections';
  menu.setAttribute('aria-label','Разделы Hermes');
  menu.hidden = true;
  const toggle = button('menu','',event=>{
    if (!menu.hidden) return closeMenu();
    menu.hidden = false;
    toggle.setAttribute('aria-expanded','true');
    if (!event.detail) menu.querySelector('[aria-current]').focus();
  });
  toggle.id = 'mailContextMenu';
  toggle.title = 'Меню Hermes';
  toggle.setAttribute('aria-label',toggle.title);
  toggle.setAttribute('aria-controls',menu.id);
  toggle.setAttribute('aria-expanded','false');
  toggle.innerHTML = '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="12" cy="19" r="1.7"/></svg>';
  holder.append(toggle,menu);
  header.querySelector('#assistantClose').before(holder);
  function closeMenu() {
    menu.hidden = true;
    toggle.setAttribute('aria-expanded','false');
  }
  document.addEventListener('pointerdown',event=>{
    if (!menu.hidden && !holder.contains(event.target)) closeMenu();
  },true);
  holder.addEventListener('focusout',event=>{
    if (event.relatedTarget && !holder.contains(event.relatedTarget)) closeMenu();
  });
  panel.addEventListener('keydown',event=>{
    if (menu.hidden || event.isComposing) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopImmediatePropagation();
      closeMenu();
      toggle.focus();
    } else if (['ArrowDown','ArrowUp'].includes(event.key)) {
      event.preventDefault();
      const items = [...menu.children];
      const index = items.indexOf(document.activeElement);
      const next = index < 0 ? 0 : (index + (event.key==='ArrowDown' ? 1 : -1) + items.length) % items.length;
      items[next].focus();
    }
  },true);
  const page = element('section');
  page.id = 'mailContextPage';
  page.setAttribute('aria-labelledby','mailContextTitle');
  page.hidden = true;
  header.after(page);
  for (const [key,label] of Object.entries(sections)) menu.append(button(key,label,()=>show(key)));

  let info, section, request, visit, summary;
  function cancel() {
    request?.abort();
    request = null;
  }
  function start() {
    cancel();
    request = new AbortController();
    return request.signal;
  }
  function navigate(key) {
    cancel();
    closeMenu();
    section = key;
    for (const b of menu.children) {
      if (b.dataset.hd === section) b.setAttribute('aria-current','page');
      else b.removeAttribute('aria-current');
    }
    page.hidden = key === 'chat';
    page.replaceChildren();
    panel.classList.toggle('hd-active',!page.hidden);
    document.getElementById('assistantPresets').open = false;
    if (!page.hidden) {
      const title = element('h2',sections[key]);
      title.id = 'mailContextTitle';
      title.tabIndex = -1;
      page.append(title);
      page.scrollTop = 0;
    }
  }
  function show(key,focus = true) {
    if (!info || !Object.hasOwn(sections,key)) return;
    navigate(key);
    if (key === 'chat') {
      if (focus) host.chat();
      return;
    }
    if (focus) page.firstChild.focus({preventScroll:true});
    if (key === 'overview') void overview();
    else if (key === 'selection') selection();
    else if (key === 'today') window.mailToday.open(page,host,start());
    else if (key === 'review') window.mailDraftReview.openList(page,host,start());
    else if (key === 'search') search();
    else void glossary();
  }
  function clear() {
    info = visit = summary = null;
    navigate('chat');
  }
  function sync(next) {
    if (!next) return clear();
    const old = info;
    if (old?.key !== next.key) clear();
    info = next;
    if (section==='selection' && (old?.selection?.text !== next.selection?.text ||
        old?.selection?.id !== next.selection?.id)) show('selection',false);
  }

  function source(item) {
    const label = [item.sender, stamp(item.date)].filter(Boolean).join(' · ') || 'Открыть письмо';
    const link = host.source(item.id,label+' ↗');
    link.dataset.contextSource = item.id;
    return link;
  }
  function errorText(error) {
    if (error.status === 401 || error.status === 403) return 'Для доступа снова войдите в почту.';
    // Job errors are owner-facing Russian messages from the workspace. Do not
    // show internal exceptions or transport details from browser APIs.
    if (error.constructor === Error && /^[А-ЯЁ]/u.test(error.message) && error.message.length<=300) return error.message;
    if (error.status === 409) return 'Данные изменились. Откройте раздел заново.';
    if (error.status === 429) return 'Hermes занят. Повторите через минуту.';
    return 'Не удалось получить ответ. Повторите попытку.';
  }
  function loading(container, label, retry) {
    const signal = start();
    const status = element('p',label,'hd-progress');
    status.setAttribute('role','status');
    const fail = text => container.replaceChildren(notice(text),button('retry','Повторить',retry));
    const stop = button('stop','Остановить',()=>{
      cancel();
      fail('Запрос остановлен.');
    });
    container.replaceChildren(status,stop);
    return {signal,fail,progress:text=>{ if (!signal.aborted && text) status.textContent=text; }};
  }

  function search() {
    // Interpret only the typed question. The editable fields, not the model,
    // decide which criteria reach the existing archive search endpoint.
    const prior=host.currentSearch();
    const timezone=prior?.conditions.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    function field(name,title,control) {
      const label=element('label',title);
      control.name=name;
      label.append(control);
      return label;
    }
    const phrase=element('textarea');
    phrase.maxLength=1000;
    phrase.placeholder='Например, письма от Анны за неделю с вложениями';
    const sender=element('input'), words=element('input'), period=element('select'), clip=element('input');
    sender.maxLength=256;
    words.maxLength=200;
    sender.placeholder='Имя или адрес';
    words.placeholder='Слово или точная фраза';
    clip.type='checkbox';
    for (const [value,title] of [['','Любой'],['today','Сегодня'],['week','За неделю']]) {
      period.add(new Option(title,value));
    }
    const mark=element('select');
    for (const [value,title] of [['all','Все письма'],['unread','Непрочитанные'],['important','Важно'],['favorite','Избранное']]) {
      mark.add(new Option(title,value));
    }
    mark.value=prior?.filter||'all';
    function fill(data) {
      sender.value=data.sender;
      words.value=data.text;
      period.value=data.period;
      clip.checked=data.clip;
    }
    if (prior) fill({...prior.conditions,text:prior.q});
    const progress=element('div'), warning=element('div');
    warning.setAttribute('role','status');
    const parse=button('parse','Разобрать запрос',interpret);
    const form=element('form');
    form.autocomplete='off';
    const withFile=field('clip','С вложениями',clip);
    withFile.className='hd-clip';
    withFile.prepend(clip);
    const submit=button('results','Показать результаты',null,'hd-primary');
    submit.type='submit';
    form.append(element('h3','Условия поиска'),field('sender','Отправитель',sender),
      field('words','Слова в письме',words),field('period','Период',period),
      fieldTime(),field('mark','Показывать',mark),withFile,warning,submit);
    function fieldTime() {
      const hint=element('small','Весь архив · '+timezone);
      hint.title='За неделю — сегодня и шесть предыдущих дней';
      return hint;
    }
    function inputs() {
      return {sender:sender.value.trim(),text:words.value.trim(),clip:clip.checked,period:period.value};
    }
    function ready() {
      const data=inputs();
      submit.disabled=!(data.text || data.sender || data.clip || data.period);
      parse.disabled=!phrase.value.trim();
    }
    function edited() {
      if (request) {
        cancel();
        progress.replaceChildren();
      }
      ready();
    }
    phrase.addEventListener('input',edited);
    form.addEventListener('input',edited);
    async function interpret() {
      if (window.mailSetup?.needsHermes()) return;
      const value=phrase.value.trim();
      if (!value) return phrase.focus();
      const job=loading(progress,'Hermes разбирает запрос…',interpret);
      submit.disabled=parse.disabled=true;
      job.signal.addEventListener('abort',ready,{once:true});
      warning.replaceChildren();
      try {
        const data=await host.request('/api/workspace/search/interpret',{
          method:'POST',headers:{'Content-Type':'application/json'},signal:job.signal,
          body:JSON.stringify({phrase:value,timezone})
        });
        if (job.signal.aborted) return;
        progress.replaceChildren();
        fill(data);
        mark.value='all';
        ready();
        if (data.warning) warning.append(notice(data.warning));
        if (submit.disabled && !data.warning) warning.append(notice('Уточните запрос или заполните условия вручную.'));
        else if (data.text.length>words.maxLength) warning.append(notice('Сократите текст поиска до 200 символов.'));
        sender.focus({preventScroll:true});
        form.scrollIntoView({block:'nearest'});
      } catch (error) {
        if (!job.signal.aborted) {
          ready();
          job.fail(errorText(error));
        }
      }
    }
    form.addEventListener('submit',event=>{
      event.preventDefault();
      const data=inputs();
      if (submit.disabled) return;
      if (data.text.length>words.maxLength) {
        words.focus();
        return;
      }
      host.results({scope:'archive',q:data.text,filter:mark.value,
        conditions:{sender:data.sender,clip:data.clip,period:data.period,timezone}});
    });
    page.append(field('phrase','Что найти',phrase),parse,progress,form);
    ready();
  }

  function changes(root) {
    const {previous,total,partial,fresh} = visit;
    root.append(element('h3',previous ? 'После последнего визита' : 'Первый обзор'),
      element('p',previous ? 'С '+stamp(previous)+' · новых писем '+fresh.length :
        'Предыдущего обзора ещё нет. Доступно писем '+total+'. Следующий обзор покажет изменения с этого момента.'));
    if (partial) root.append(notice('История может быть неполной. Изменения показаны только для доступных писем.'));
    const history = element('div',null,'hd-mail');
    root.append(history);
    let at = 0;
    const more = button('more','Показать ещё',()=>{
      more.remove();
      append();
    });
    function append() {
      for (const m of fresh.slice(at,at+12)) {
        const d = element('details');
        d.append(element('summary',[m.sender,stamp(m.date)].filter(Boolean).join(' · ') || 'Письмо'));
        if (m.quote) d.append(element('blockquote',m.quote));
        d.append(source(m));
        history.append(d);
      }
      at += 12;
      if (at < fresh.length) history.append(more);
    }
    append();
  }
  function findings(root) {
    const {partial,total,analysed,unverified} = summary;
    root.replaceChildren();
    if (unverified) root.append(notice('Скрыто выводов без подтверждающих цитат · '+unverified+'.'));
    const groups = [
      ['changes','Что изменилось',''],
      ['agreements','Договорённости','Явные договорённости не найдены.'],
      ['questions','Открытые вопросы','Открытые вопросы не найдены.'],
      ['conflicts','Требует уточнения','']
    ];
    for (const [key,title,empty] of groups) {
      const rows = summary[key] || [];
      if (!rows.length && !empty) continue;
      root.append(element('h3',title,key==='conflicts' ? 'hd-warning' : ''));
      if (!rows.length) root.append(element('p',partial || unverified ? 'Нет подтверждённых выводов в доступном фрагменте.' : empty));
      for (const row of rows) {
        const article = element('article');
        article.append(element('strong',row.text));
        for (const m of row.sources) {
          if (m.quote) article.append(element('blockquote',m.quote));
          article.append(source(m));
        }
        root.append(article);
      }
    }
    root.append(element('h3','Полнота истории'));
    const count = total ?? visit.total;
    if (analysed != null) root.append(element('p','Проверено '+analysed+' из '+count+' писем.'));
    if (partial || visit.partial || analysed < count || count !== visit.total) {
      root.append(notice('Часть переписки могла не попасть в обзор. Сверьте выводы с оригиналами.'));
    } else root.append(element('p','В обзоре учтены доступные письма этой ветки. Ответы вне ветки могут отсутствовать.'));
  }
  async function overview() {
    if (info.mailbox || !info.id) {
      page.append(element('p','Откройте архивную переписку и выберите обзор в меню Hermes.'));
      return;
    }
    const updates = element('div');
    const results = element('div');
    page.append(element('small',info.subject),updates,results);
    if (visit) changes(updates);
    if (summary) return findings(results);
    const job = loading(results,'Проверяю изменения в переписке…',()=>show('overview'));
    try {
      if (!visit) {
        const data = await host.overview(job.signal);
        if (job.signal.aborted) return;
        visit = data;
        changes(updates);
      }
      job.progress('Hermes проверяет договорённости…');
      const report = await host.analyze('overview',null,job.signal,job.progress,visit);
      if (job.signal.aborted) return;
      summary = report;
      findings(results);
    } catch (error) {
      if (!job.signal.aborted) {
        summary = null;
        job.fail(errorText(error));
      }
    }
  }

  function selection() {
    const capture = info.selection;
    if (!capture?.text) {
      page.append(element('p','Выделите фразу в письме мышью, клавиатурой или долгим нажатием. Затем откройте «Выделенный текст» в меню Hermes.'));
      return;
    }
    page.append(element('small',capture.subject),element('blockquote',capture.text));
    if (capture.text.length > 6000) {
      page.append(notice('Выделите не более 6 000 знаков.'));
      return;
    }
    const result = element('div');
    const actions = element('div',null,'hd-actions');
    async function run(preset) {
      const job = loading(result,'Hermes готовит ответ…',()=>run(preset));
      try {
        const answer = await host.analyze(preset,capture,job.signal,job.progress);
        if (job.signal.aborted) return;
        result.replaceChildren(element('h3',preset==='translate_selection' ? 'Перевод' : 'Объяснение'),
          element('p',answer.text,'hd-answer'),source({id:capture.id}));
        result.scrollIntoView({block:'nearest'});
      } catch (error) {
        if (!job.signal.aborted) {
          const stale = capture.job && (error.status===409 || /ист[её]к|недоступен|устарел/iu.test(error.message));
          job.fail(stale ? 'Перевод устарел. Переведите письмо заново и снова выделите фрагмент.' : errorText(error));
        }
      }
    }
    actions.append(button('explain','Объяснить выделенное',()=>run('explain_selection')),
      button('translate','Перевести',()=>run('translate_selection')),
      button('addTerm','Добавить в словарь',()=>{
        navigate('glossary');
        void glossary(capture.text);
      }));
    page.append(actions,result);
  }

  const canonical = value => value.normalize('NFKC').trim().replace(/\s+/gu,' ').toLowerCase();
  async function glossary(seed) {
    const list = element('div');
    page.append(element('p','Hermes учитывает ваши значения при разборе переписки и выделенного текста.'),list);
    const signal = start();
    list.append(element('p','Загружаю словарь…'));
    let store;
    try {
      store = await host.glossary(null,signal);
      if (signal.aborted) return;
    } catch (error) {
      if (!signal.aborted) list.replaceChildren(notice(errorText(error)),button('retry','Повторить',()=>{
        navigate('glossary');
        void glossary(seed);
      }));
      return;
    }
    const {items,revision} = store;
    function draw() {
      list.replaceChildren(button('newTerm','Добавить термин',()=>edit(-1)));
      if (!items.length) list.append(element('p','В словаре пока нет терминов.'));
      items.forEach((item,index)=>{
        const row = button('editTerm','',()=>edit(index),'hd-row');
        row.append(element('strong',item.term),element('small',item.meaning));
        list.append(row);
      });
    }
    function edit(index,initial='') {
      const current = items[index];
      const form = element('form');
      const term = element('input');
      term.name = 'term';
      term.maxLength = 160;
      term.required = true;
      term.autocomplete = 'off';
      term.value = current?.term || initial.replace(/\s+/gu,' ').trim();
      const meaning = element('textarea');
      meaning.name = 'meaning';
      meaning.required = true;
      meaning.maxLength = 1600;
      meaning.value = current?.meaning || '';
      const word = element('label','Термин');
      word.append(term);
      const note = element('label','Значение');
      note.append(meaning);
      const status = notice('');
      const controls = element('div',null,'hd-actions');
      const submit = button('saveTerm','Сохранить',null,'hd-primary');
      submit.type = 'submit';
      const back = button('cancel','Отмена',draw);
      controls.append(submit,back);
      const ask = element('div');
      if (current) controls.append(button('deleteTerm','Удалить',()=>{
        controls.hidden = true;
        term.readOnly = meaning.readOnly = true;
        const abort = button('cancelDelete','Отмена',()=>{
          ask.replaceChildren();
          controls.hidden = false;
          term.readOnly = meaning.readOnly = false;
          submit.focus();
        });
        ask.replaceChildren(element('p','Удалить термин «'+current.term+'» из словаря?'),
          button('confirmDelete','Удалить термин',()=>save(items.filter((_,i)=>i!==index)),'hd-danger'),abort);
        abort.focus();
      },'hd-danger'));
      form.append(word,note,status,controls,ask);
      list.replaceChildren(form);
      if (term.value.length > 160) status.textContent='Сократите выделенный текст до 160 знаков.';
      (term.value && term.value.length<=160 ? meaning : term).focus();
      async function save(next) {
        const buttons = [...form.querySelectorAll('button')];
        buttons.forEach(b=>b.disabled=true);
        term.readOnly = meaning.readOnly = true;
        status.textContent = '';
        try {
          await host.glossary({revision,items:next},signal);
          if (!signal.aborted) {
            summary = null; // Reanalyse against changes to the glossary, retaining this visit's baseline.
            host.toast(next.length < items.length ? 'Термин удалён' : 'Термин сохранён','success');
            show('glossary');
          }
        } catch (error) {
          if (signal.aborted) return;
          if (error.status===409) {
            status.textContent='Словарь изменён в другой вкладке. Скопируйте нужные правки и обновите список.';
            ask.replaceChildren(button('reload','Обновить список',()=>show('glossary')));
            return;
          }
          status.textContent = error.status===422 ? 'Проверьте длину полей и уникальность термина.' : errorText(error);
          buttons.forEach(b=>b.disabled=false);
          term.readOnly = meaning.readOnly = controls.hidden;
        }
      }
      form.addEventListener('submit',event=>{
        event.preventDefault();
        if (submit.disabled || controls.hidden) return;
        const next = {term:term.value.trim(),meaning:meaning.value.trim()};
        if (!next.term || !next.meaning || next.term.length>160 || next.meaning.length>1600) {
          status.textContent = 'Заполните термин до 160 знаков и значение до 1 600 знаков.';
        } else if (items.some((item,i)=>index!==i && canonical(item.term)===canonical(next.term))) {
          status.textContent = 'Этот термин уже есть в словаре. Выберите его для изменения.';
        } else if (!current && items.length>=1024) {
          status.textContent = 'Словарь заполнен. Чтобы добавить термин, удалите одну из записей.';
        } else {
          const updated = items.slice();
          updated[current ? index : items.length] = next;
          void save(updated);
        }
      });
    }
    draw();
    if (seed) {
      const i = items.findIndex(item=>canonical(item.term)===canonical(seed));
      edit(i,seed);
    }
  }

  clear();
  return {sync,show,clear,active:()=>section!=='chat'};
};
