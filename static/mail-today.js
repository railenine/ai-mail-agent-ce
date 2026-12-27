'use strict';

// Opening Today reads counters only. Generating a digest is always explicit.
window.mailToday = (() => {
  const groups = {tasks:'Задачи на сегодня',mail:'Письма за сегодня',late:'Просроченные задачи',wait:'Ожидаю ответа'};
  const root = '/api/workspace/context/today';
  const date = new Intl.DateTimeFormat('ru-RU',{day:'numeric',month:'long',year:'numeric',timeZone:'UTC'});
  const el = (tag,text,cls) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  function button(key,label,click,cls) {
    const node = el('button',label,cls);
    node.type = 'button';
    node.dataset.today = key;
    node.addEventListener('click',click);
    return node;
  }
  function status(text,cls='hd-progress') {
    const line = el('p',text,cls);
    line.setAttribute('role','status');
    return line;
  }
  function open(page,host,signal) {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    const box = el('div',null,'hd-today');
    const dashboard = el('div');
    const report = el('div');
    page.append(box);
    let current, snapshot;
    signal.addEventListener('abort',()=>current?.abort(),{once:true});
    function show(node) {
      box.replaceChildren(node);
      page.scrollTop = 0;
    }
    function source(m,label,cls) {
      return button('source',label,()=>host.openMessage(m.id,m.subject,m.sender),cls);
    }
    function failure(error) {
      if (error.status === 401 || error.status === 403) return 'Для доступа снова войдите в почту.';
      if (error.status === 503) return 'Hermes не подключён или временно недоступен. Списки «Сегодня» можно открыть без него.';
      if (error.status === 429) return 'Hermes занят. Попробуйте позже.';
      if (error.status === 422) return 'В доступных письмах не найден текст для сводки.';
      if (error.status === 502) return 'Не удалось получить сводку с подтверждёнными цитатами.';
      if (error.status === 409 || error.status === 404) return 'Состав писем изменился. Обновите сводку.';
      return 'Не удалось загрузить данные. Повторите попытку.';
    }
    async function request(target,params,done,summary=false) {
      if (summary && window.mailSetup?.needsHermes()) return;
      if (signal.aborted) return;
      current?.abort();
      const controller = current = new AbortController();
      const active = () => !controller.signal.aborted && !signal.aborted;
      const retry = message => target.replaceChildren(status(message,'hd-warning'),
        button('retry','Повторить',()=>request(target,params,done,summary)));
      target.replaceChildren(status(summary ? 'Hermes сверяет изменения с письмами…' : 'Загружаем…'));
      if (summary) {
        target.append(button('stop','Остановить',()=>{
          controller.abort();
          retry('Запрос остановлен.');
        }));
      }
      const path = root+(summary ? '/summary' : '')+'?'+new URLSearchParams({zone,...params});
      try {
        const response = await host.request(path,{method:summary ? 'POST' : 'GET',signal:controller.signal});
        if (active()) done(response);
      } catch (error) {
        if (active()) retry(failure(error));
      }
    }
    function list(group) {
      current?.abort();
      if (report.querySelector('[data-today=stop]')) report.replaceChildren();
      const label = el('h3',groups[group]);
      const rows = el('div');
      const footer = el('div');
      const view = el('div');
      const back = button('back','← К сводке',()=>{
        current?.abort();
        show(dashboard);
        dashboard.querySelector('[data-today='+group+']').focus();
      });
      view.append(back,label,rows,footer);
      show(view);
      back.focus({preventScroll:true});
      const ids = new Set();
      function load(offset) {
        request(footer,{group,offset},data=>{
          if (snapshot.date!==data.date || snapshot.counts[group]!==data.counts[group]) {
            footer.replaceChildren(status('Список изменился.','hd-warning'),button('refresh','Обновить',refresh));
            return;
          }
          label.textContent = groups[group]+' · '+data.counts[group];
          const before = rows.children.length;
          for (const m of data.items) {
            if (m.id && ids.has(m.id)) continue;
            if (m.id) ids.add(m.id);
            const line = m.id ? source(m,'','hd-row') : el('div',null,'hd-row');
            line.append(el('strong',m.subject),el('small',m.detail));
            if (!m.id) line.append(el('small','Оригинал пока недоступен в архиве.'));
            rows.append(line);
          }
          footer.replaceChildren();
          if (!rows.children.length) footer.append(el('p','Список пуст.'));
          if (data.more) footer.append(button('more','Показать ещё',()=>load(offset+data.items.length)));
          if (offset) rows.children[before]?.focus({preventScroll:true});
        });
      }
      load(0);
    }
    function findings(data) {
      report.replaceChildren(el('h3','Ежедневная сводка'),
        el('small','Писем в разборе · '+data.analysed+' · '+new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'})));
      if (data.partial) report.append(status('Учтена только часть писем или текста. Сверьте выводы с оригиналами.','hd-warning'));
      if (data.unverified) report.append(status('Скрыто выводов без точных цитат · '+data.unverified,'hd-warning'));
      if (!data.analysed) {
        report.append(el('p','Нет доступных писем для сводки.'));
        return;
      }
      for (const [section,title] of [['facts','Факты и изменения'],['assumptions','Предположения Hermes']]) {
        report.append(el('h3',title));
        if (!data[section].length) report.append(el('p',section==='facts'?'Подтверждённых изменений не найдено.':'Нет предположений.'));
        for (const item of data[section]) {
          const article = el('article');
          article.append(el('strong',item.text));
          for (const m of item.sources) {
            article.append(el('blockquote',m.quote),source(m,(m.sender||'Открыть письмо')+' ↗','today-citation'));
          }
          report.append(article);
        }
      }
    }
    function render(data) {
      snapshot = data;
      const meta = el('div',null,'today-stamp');
      meta.append(el('small',date.format(new Date(data.date+'T12:00Z'))+' · '+data.zone),
        button('refresh','Обновить',refresh));
      dashboard.replaceChildren(meta,el('small','Архив без корзины · сроки по часовым поясам задач'));
      for (const [key,label] of Object.entries(groups)) {
        const line = button(key,'',()=>list(key),'hd-row today-count');
        line.append(el('span',label),el('b',data.counts[key]+' ›'));
        dashboard.append(line);
      }
      const intro = el('p',null,'today-intro');
      intro.append(el('small','По запросу Hermes разберёт выдержки из писем этих четырёх списков. До 12 писем из каждого.'));
      const start = button('summary',data.analysed!=null?'Обновить сводку':'Составить сводку',()=>{
        start.disabled = true;
        request(report,{},result=>{render(result);findings(result);},true)
          .finally(()=>{start.disabled=false;});
      },'hd-primary');
      report.replaceChildren();
      dashboard.append(intro,start,report);
    }
    function refresh() {
      show(dashboard);
      request(dashboard,{},render);
    }
    refresh();
  }
  return {open};
})();
