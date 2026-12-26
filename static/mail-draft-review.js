'use strict';

// D7 reviews are explicit, read-only suggestions until selected in this dialog.
window.mailDraftReview = (() => {
  const kinds = {price:'Цена',date:'Дата или время',sku:'Артикул',quantity:'Количество',
    question:'Возможно, вопрос остался без ответа',conflict:'Источники расходятся'};
  const noThread = 'Нет связанной переписки в архиве. Сверка доступна для ответов и пересылок.';
  const stale = 'Черновик изменился. Откройте проверку заново.';
  let active;
  function element(tag,text,cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(key,label,fn,cls='button') {
    const b = element('button',label,cls);
    b.type = 'button';
    b.dataset.review = key;
    b.addEventListener('click',fn);
    return b;
  }
  async function request(path,signal,data) {
    const response = await fetch('/api/workspace/'+path,{cache:'no-store',signal,
      ...(data && {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})});
    if (response.status===401 || response.status===403) {
      mailCompose.clear();
      throw Error('Войдите заново.');
    }
    const result = await response.json().catch(()=>({}));
    if (!response.ok) throw Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить проверку.');
    return result;
  }
  const message = err => err instanceof TypeError ? 'Проверьте соединение и повторите попытку.' : err.message;
  async function openList(page,host,signal) {
    const rows = element('div',null,'draft-review-list');
    const status = element('p');
    status.setAttribute('role','status');
    page.append(element('p','Выберите ответ или пересылку для сверки с архивной перепиской.'),rows,status);
    let offset = 0;
    async function load() {
      more.hidden = true;
      status.className = 'hd-progress';
      status.textContent = 'Загружаем черновики…';
      try {
        const {drafts,has_more} = await request('compose/new?all_modes=true&offset='+offset+'&limit=50',signal);
        if (signal.aborted) return;
        for (const draft of drafts) {
          if (draft.status !== 'draft') continue;
          const row = button('draft','',async () => {
            if (signal.aborted) return;
            host.close();
            await mailCompose.reviewSaved(draft.id);
          },'hd-row');
          row.append(element('strong',draft.subject || 'Без темы'),element('small',draft.mode === 'new'
            ? 'Новое письмо · без переписки' : (draft.mode === 'forward' ? 'Пересылка' : 'Ответ')+
              (draft.updated_at ? ' · '+new Date(draft.updated_at).toLocaleString('ru-RU') : '')));
          if (draft.mode === 'new') row.disabled = true;
          rows.append(row);
        }
        offset += drafts.length;
        more.hidden = !has_more;
        more.textContent = 'Показать ещё';
        status.className = '';
        status.textContent = !rows.children.length && !has_more ? 'Сохранённых черновиков пока нет.' : '';
      } catch (e) {
        if (signal.aborted) return;
        status.className = 'hd-warning';
        status.textContent = message(e);
        more.textContent = 'Повторить';
        more.hidden = false;
      }
    }
    const more = button('more','Показать ещё',load);
    page.append(more);
    await load();
  }

  // Match a single uninterrupted value. Do not rewrite HTML attributes, links,
  // styled fragments spanning nodes, repeated values or quoted history.
  function locate(body,text,token) {
    if (!token || text.indexOf(token)<0 || text.indexOf(token)!==text.lastIndexOf(token) ||
        body.textContent.indexOf(token)!==body.textContent.lastIndexOf(token)) return null;
    const walker = document.createTreeWalker(body,NodeFilter.SHOW_TEXT);
    for (let n=walker.nextNode(); n; n=walker.nextNode()) {
      if (n.data.includes(token) && !n.parentElement.closest('a,blockquote')) return n;
    }
    return null;
  }
  function replace(body,text,selected) {
    const clone = body.cloneNode(true);
    const changes = selected.map(({token,expected})=>{
      const n = locate(clone,text,token);
      if (!n) throw Error(stale);
      return {n,token,expected,offset:n.data.indexOf(token),at:text.indexOf(token)};
    });
    let edge = text.length;
    for (const {n,token,expected,offset,at} of changes.sort((a,b)=>b.at-a.at)) {
      if (at+token.length > edge || n.data.slice(offset,offset+token.length)!==token) throw Error(stale);
      edge = at;
      n.replaceData(offset,token.length,expected);
      text = text.slice(0,at)+expected+text.slice(at+token.length);
    }
    return [text,clone.innerHTML];
  }
  async function open(rec,{save,current,update,group}) {
    if (active || !current(rec)) return;
    const box = active = element('dialog');
    box.id = 'mailDraftReview';
    box.setAttribute('aria-labelledby','draft-review-title');
    const controller = new AbortController();
    const {signal} = controller;
    const close = () => box.close();
    box.addEventListener('close',()=>{
      controller.abort();
      box.remove();
      if (active===box) active=null;
    },{once:true});
    const form = element('div',null,'form'), heading = element('header',null,'dialog-heading');
    const title = element('h2','Проверка ответа');
    title.id = 'draft-review-title';
    const cross = button('dismiss','',close,'dialog-close');
    cross.setAttribute('aria-label','Закрыть');
    heading.append(title,cross);
    const content = element('div',null,'dr-content'), footer = element('footer');
    const status = element('p','Сверяю черновик с перепиской…','dr-progress');
    status.setAttribute('role','status');
    const cancel = button('close','Остановить',close);
    content.append(element('small',rec.subject.value || 'Без темы'),element('blockquote',rec.plainText));
    footer.append(status,cancel);
    form.append(heading,content,footer);
    box.append(form);
    document.body.append(box);
    box.showModal();
    const {tick,plainText} = rec, html = rec.body.innerHTML;
    const valid = () => box.open && current(rec) && rec.tick===tick && rec.plainText===plainText && rec.body.innerHTML===html;
    const fail = err => {
      status.className = 'dr-warning';
      status.textContent = message(err);
      cancel.textContent = 'Закрыть';
    };
    try {
      if (rec.dto.mode==='new') throw Error(noThread);
      if (!await save(rec)) throw Error(rec.error || stale);
      if (!valid()) throw Error(stale);
      const {id,version} = rec.dto;
      const report = await request('context/draft-review',signal,{draft_id:id,version,group});
      if (!valid() || rec.dto.version!==version) throw Error(stale);
      cancel.textContent = 'Закрыть';
      status.className = '';
      status.textContent = '';
      content.append(element('small','Архив · проверено писем '+report.analysed+' из '+report.total+
        '. Выводы Hermes стоит сверить с цитатами.'));
      if (report.partial) content.append(element('p','Проверка неполная. Часть истории или замечаний недоступна.','dr-warning'));
      if (!report.items.length) content.append(element('p','В проверенном тексте расхождений не найдено.'));
      const choices = [];
      for (const item of report.items) {
        const section = element('section');
        section.append(element('h3',kinds[item.kind]),element('p',item.text));
        if (item.replaceable) section.append(element('p','В ответе «'+item.token+'». В источнике «'+item.expected+'».'));
        for (const source of item.sources) {
          const details = element('details');
          details.append(element('summary',source.sender+' · '+new Date(source.date).toLocaleString('ru-RU')),
            element('blockquote',source.quote));
          section.append(details);
        }
        if (item.replaceable && locate(rec.body,plainText,item.token)) {
          const label = element('label');
          const input = element('input');
          input.type='checkbox';
          label.append(input,element('span','Заменить «'+item.token+'» на «'+item.expected+'»'));
          section.append(label);
          choices.push({input,item});
          input.addEventListener('change',()=>{apply.disabled=!choices.some(c=>c.input.checked);});
        } else if (item.token) section.append(element('small','Уточните значение вручную в редакторе.'));
        content.append(section);
      }
      const apply = button('apply','Применить выбранное',async ()=>{
        const selected = choices.filter(c=>c.input.checked).map(c=>c.item);
        if (!selected.length) return;
        apply.disabled=true;
        for (const c of choices) c.input.disabled=true;
        try {
          const remote = await request('compose/'+encodeURIComponent(id)+'/status',signal);
          if (!valid() || rec.dto.version!==version || remote.version!==version || remote.status!=='draft') throw Error(stale);
          update(rec,...replace(rec.body,plainText,selected));
          close();
          rec.body.focus({preventScroll:true});
        } catch (err) {
          fail(err);
        }
      },'button primary');
      apply.disabled = true;
      if (choices.length) footer.insertBefore(apply,cancel);
    } catch (err) {
      fail(err);
    }
  }
  return {openList,open,reset:()=>active?.close()};
})();
