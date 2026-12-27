'use strict';

// Work on a snapshot. The editor remains the only writer of draft contents.
window.createEditorTools = ({node, button, save, update, current, clear}) => {
  let active;
  const collapse = value => value.replace(/\s/g, '');
  const marker = '\n\n-- \n';
  function parts(rec) {
    const text = rec.plainText;
    const at = text.search(/^---------- Пересылаемое письмо ----------$/m);
    const head = at < 0 ? text : text.slice(0, at);
    const sign = head.search(/^--[ \t\u00a0]*$/m);
    return {
      manual: (sign < 0 ? head : head.slice(0, sign)).trimEnd(),
      signature: sign < 0 ? '' : head.slice(sign).replace(/^--[ \t\u00a0]*\n?/, '').trimEnd(),
      forward: at < 0 ? '' : text.slice(at),
    };
  }
  // innerText includes layout-generated newlines. Split at actual text nodes
  // so replacing a signature leaves links, lists and bold text intact.
  function fragment(rec, before, segment) {
    const root = node('div');
    if (!segment || rec.plain) return root;
    const first = collapse(before).length, last = first + collapse(segment).length;
    const walker = document.createTreeWalker(rec.body, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    let seen = 0;
    for (let t; (t = walker.nextNode());) {
      for (let i = 0; i < t.length; i++) {
        if (/\s/.test(t.data[i])) continue;
        if (seen === first) range.setStart(t, i);
        if (++seen === last) {
          range.setEnd(t, i + 1);
          // cloneContents omits the common ancestor. Include its formatting.
          let chunk = range.cloneContents();
          let parent = range.commonAncestorContainer;
          if (parent.nodeType === Node.TEXT_NODE) parent = parent.parentNode;
          while (parent && parent !== rec.body) {
            const wrap = parent.cloneNode(false);
            wrap.append(chunk);
            chunk = wrap;
            parent = parent.parentNode;
          }
          root.append(chunk);
          if (collapse(root.textContent) === collapse(segment)) return root;
          break;
        }
      }
    }
    throw Error('Разметка изменилась. Откройте черновик заново, чтобы сохранить форматирование.');
  }
  function lines(text) {
    const el = node('div');
    el.textContent = text;
    return el.innerHTML.replace(/\r?\n/g, '<br>');
  }
  function withLinks(value, original) {
    const links = [...original.querySelectorAll('a[href]')];
    let html = '', start = 0;
    for (const a of links) {
      const label = a.textContent, index = label ? value.indexOf(label, start) : -1;
      if (index < 0 || value.split(label).length !== 2 || original.textContent.split(label).length !== 2) {
        throw Error('Неясно, где разместить ссылку «' + label + '». Её подпись должна встречаться ровно один раз в каждом тексте.');
      }
      html += lines(value.slice(start, index)) + a.outerHTML;
      start = index + label.length;
    }
    return html + lines(value.slice(start));
  }
  function compose(rec, kind, value) {
    const {manual, signature, forward} = parts(rec);
    const original = fragment(rec, '', manual);
    let text = manual, html = original.innerHTML;
    if (kind === 'template') {
      const addition = (manual ? '\n\n' : '') + value;
      text += addition;
      html += lines(addition);
    } else if (kind === 'translate' && value !== manual.trim()) {
      text = value;
      html = withLinks(value, original);
    }
    const next = kind === 'signature' ? value : signature;
    if (next) {
      text += marker + next;
      html += lines(marker) + (kind === 'signature' ? lines(next) : fragment(rec, manual + '--', next).innerHTML);
    }
    if (forward) {
      const offset = rec.plainText.indexOf(forward);
      text += '\n\n' + forward;
      html += '<br><br>' + fragment(rec, rec.plainText.slice(0, offset), forward).innerHTML;
    }
    if (text.length > 200000 || (!rec.plain && html.length > 600000)) throw Error('Результат слишком длинный для письма.');
    update(rec, text, html);
  }

  function tools(rec) {
    const bar = node('div', 'et-tools');
    for (const [kind,label] of [['template','Шаблон'],['signature','Подпись'],['translate','Перевод и тон']]) {
      const b = button(label, () => open(rec, kind));
      b.dataset.editorTool = kind;
      if (kind === 'translate') {
        const eye = node('img');
        eye.src = '/static/hermes-core.svg';
        eye.alt = '';
        b.prepend(eye);
      }
      bar.append(b);
    }
    return bar;
  }
  function open(rec, kind) {
    if (kind === 'translate' && window.mailSetup?.needsHermes()) return;
    if (active || !current(rec)) return;
    const controller = new AbortController();
    const box = node('dialog'), form = node('div','form'), title = node('h2');
    const header = node('header','dialog-heading'), body = node('div','et-content');
    const error = node('p','et-error'), footer = node('footer');
    const {tick} = rec, initial = rec.body.innerHTML;
    const valid = () => current(rec) && rec.tick === tick && rec.body.innerHTML === initial;
    const stale = 'Черновик изменился. Откройте инструмент заново, чтобы сохранить свои правки.';
    const stop = () => {
      controller.abort();
      if (active === box) active = null;
      box.remove();
    };
    const close = () => { box.close(); stop(); };
    box.addEventListener('cancel',e => { if (dismiss.disabled) e.preventDefault(); });
    box.id = 'editorToolsDialog';
    title.id = 'et-title';
    box.setAttribute('aria-labelledby',title.id);
    error.setAttribute('role','alert');
    box.addEventListener('close',stop,{once:true});
    const dismiss = button('',close);
    dismiss.className = 'dialog-close';
    dismiss.setAttribute('aria-label','Закрыть');
    header.append(title,dismiss);
    form.append(header,body,footer);
    box.append(form);
    document.body.append(box);
    active = box;
    box.showModal();
    const action = (id, label, fn, primary=false) => {
      const el = button(label,fn);
      el.dataset.editorAction = id;
      if (primary) el.classList.add('primary');
      return el;
    };
    function screen(name, ...buttons) {
      title.textContent = name;
      body.replaceChildren();
      error.textContent = '';
      footer.replaceChildren(...buttons,error);
      footer.hidden = false;
      form.scrollTop = body.scrollTop = 0;
    }
    function field(container, label, tag, id, options) {
      const row = node('label','',label);
      const el = node(tag);
      if (id) el.id = 'et-' + id;
      for (const [value,name] of options || []) el.add(new Option(name,value));
      row.append(el);
      container.append(row);
      return el;
    }
    function apply(value) {
      if (!valid()) { error.textContent = stale; return; }
      try {
        compose(rec, kind, value);
        close();
        rec.body.focus({preventScroll:true});
      } catch (e) { error.textContent = e.message; }
    }
    async function request(path, data, signal=controller.signal) {
      const response = await fetch('/api/workspace/' + path, {signal,cache:'no-store',
        ...(data && {method:path.startsWith('compose/') ? 'POST' : 'PUT',
          headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})});
      if ([401,403].includes(response.status)) { clear(); throw Error('Войдите заново.'); }
      const result = await response.json().catch(()=>({}));
      if (!response.ok) throw Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить действие. Проверьте данные и повторите.');
      return result;
    }
    const failure = e => { error.textContent = e instanceof TypeError ? 'Нет связи с сервером. Проверьте подключение.' : e.message; };
    let library, base;
    const isTemplate = kind === 'template', key = isTemplate ? 'templates' : 'signatures';
    async function load() {
      screen(isTemplate ? 'Шаблон письма' : 'Подпись письма');
      body.append(node('p','','Загружаем…'));
      try {
        [library,base] = await Promise.all([request('signature/library'),isTemplate ? null : request('signature')]);
        if (controller.signal.aborted) return;
        const match = parts(rec).signature;
        const index = library[key].findIndex(x => x.text === match);
        choose(isTemplate ? '0' : index >= 0 ? String(index) : match && base.text === match ? 'default' : '');
      } catch (e) { failure(e); body.replaceChildren(action('retry','Повторить',load)); }
    }
    const back = (index) => action('back','Назад',()=>choose(index));
    function manage(index, remove=false) {
      const list = library[key], entry = list[index];
      const store = action('store',remove ? 'Удалить' : 'Сохранить', async () => {
        if (store.disabled) return;
        const entries = list.slice();
        if (remove) entries.splice(Number(index),1);
        else {
          const item = {name:name.value.trim(),text:text.value.trim()};
          if (!item.name || !item.text) { error.textContent = 'Заполните название и текст.'; return; }
          if (list.some((e,i) => String(i) !== index && e.name.toLowerCase() === item.name.toLowerCase())) {
            error.textContent = 'Такое название уже есть.'; return;
          }
          entries[entry ? Number(index) : entries.length] = item;
        }
        store.disabled = true;
        name.disabled = text.disabled = true;
        dismiss.disabled = footer.firstChild.disabled = true;
        try {
          library = await request('signature/library',{...library,[key]:entries});
          dismiss.disabled = false;
          choose(remove ? '0' : entry ? index : String(entries.length - 1));
        } catch (e) {
          failure(e);
          name.disabled = text.disabled = store.disabled = dismiss.disabled = footer.firstChild.disabled = false;
        }
      },true);
      screen(remove ? 'Удалить «'+entry.name+'»?' : isTemplate ? 'Настроить шаблон' : 'Настроить подпись',back(index),store);
      const name = field(body,'Название','input','name');
      const text = field(body,isTemplate ? 'Текст шаблона' : 'Текст подписи','textarea','text');
      name.maxLength = 100;
      text.maxLength = isTemplate ? 20000 : 4000;
      name.value = entry?.name || '';
      text.value = entry?.text || '';
      if (remove) {
        body.replaceChildren(node('p','','Сохранённые письма и подпись по умолчанию не изменятся.'));
      } else {
        body.append(node('small','',isTemplate ? 'Переменные в двойных фигурных скобках, например {{Номер заказа}}, станут полями при вставке.' : 'Разделитель перед подписью добавится автоматически.'));
        name.focus();
      }
    }
    function choose(index) {
      const items = library[key];
      const options = items.map((item,i)=>[String(i),item.name]);
      if (!isTemplate) {
        options.unshift(['','Без подписи']);
        if (base.text) options.push(['default','Из настроек' + (base.enabled?' · основная':'')]);
      }
      const insert = action(isTemplate ? 'insert':'applySignature',isTemplate ? 'Вставить в письмо':'Применить',
        ()=>apply(isTemplate ? preview.textContent : selectedText()),true);
      screen(isTemplate ? 'Шаблон письма':'Подпись письма',action('cancel','Отмена',close),insert);
      const select = field(body,isTemplate ? 'Шаблон':'Подпись','select',kind,options);
      if (options.some(([k])=>k===index)) select.value = index;
      const selectedText = () => select.value === 'default' ? base.text : items[select.value]?.text || '';
      const tools = node('div','et-actions');
      tools.append(action('create',isTemplate ? 'Новый шаблон':'Новая подпись',()=>manage(null)));
      if (items[select.value]) {
        tools.append(action('edit','Изменить',()=>manage(select.value)),action('remove','Удалить',()=>manage(select.value,true)));
      }
      select.addEventListener('change', () => choose(select.value));
      body.append(tools);
      const template = selectedText();
      const preview = node('div','et-preview');
      if (isTemplate) {
        const variables = new Map(), pattern = /\{\{([^{}]+)\}\}/g;
        function render() {
          let incomplete = !template;
          preview.textContent = template.replace(pattern,(token,key)=>{
            const value = variables.get(key.trim()).value.trim();
            if (!value) incomplete = true;
            return value || token;
          }) || 'Создайте первый шаблон.';
          insert.disabled = incomplete;
        }
        for (const [,key] of template.matchAll(pattern)) {
          const label = key.trim();
          if (variables.has(label)) continue;
          const input = field(body,label,'input');
          input.dataset.variable = label;
          input.addEventListener('input',render);
          variables.set(label,input);
        }
        render();
        body.append(node('h3','','Текст для вставки'),preview);
      } else {
        preview.textContent = template || 'Без подписи';
        const info = node('small');
        const makeDefault = action('default','Для новых писем', async () => {
          const locked = [...box.querySelectorAll('button:enabled,select:enabled')];
          for (const control of locked) control.disabled = true;
          try {
            if (template && base.text && template !== base.text && !library.signatures.some(s=>s.text === base.text)) {
              let name = 'Предыдущая основная', n = 1;
              while (library.signatures.some(s=>s.name.toLowerCase() === name.toLowerCase())) name = 'Предыдущая основная ' + ++n;
              library = await request('signature/library',{...library,signatures:[...library.signatures,{name,text:base.text}]});
            }
            base = await request('signature',{text:template || base.text,enabled:Boolean(template),version:base.version});
            info.textContent = template ? 'Сохранено в настройках для новых черновиков.' : 'Автоматическая подпись выключена.';
          } catch (e) { failure(e); }
          finally {
            for (const control of locked) control.disabled = false;
            makeDefault.disabled = template === (base.enabled ? base.text : '');
          }
        });
        makeDefault.disabled = template === (base.enabled ? base.text : '');
        makeDefault.textContent = template ? 'Сделать основной' : 'Отключить для новых писем';
        body.append(preview,makeDefault,info,node('small','','«Применить» меняет только это письмо. Выбор основной подписи заменит текст в настройках для новых черновиков.'));
      }
      select.focus({preventScroll:true});
    }

    function rewrite() {
      const source = parts(rec).manual.trim();
      const applyButton = action('apply','Применить к письму',()=>apply(variant.value.trim()),true);
      applyButton.disabled = true;
      screen('Перевод и тон',action('cancel','Отмена',close),applyButton);
      if (!source) {
        error.textContent = 'Сначала напишите текст над подписью и цитатой.';
        return;
      }
      const mode = field(body,'Что изменить','select','action',[
        ['translate','Перевести'],['tone','Изменить тон'],['shorten','Сократить'],['proofread','Исправить ошибки']]);
      const row = node('div','et-pair');
      const language = field(row,'Язык варианта','select','language',[['en','Английский'],['ru','Русский'],['zh','Китайский']]);
      const tone = field(row,'Тон','select','tone',[['neutral','Нейтральный'],['business','Деловой'],['friendly','Дружелюбный']]);
      const generate = action('generate','Предложить вариант',run);
      const progress = node('span','et-progress','Hermes готовит вариант…');
      progress.setAttribute('role','status');
      progress.hidden = true;
      const actions = node('div','et-actions');
      actions.append(generate,progress);
      const pair = node('div','et-pair et-compare');
      const left = node('section');
      const original = node('div','et-preview',source);
      original.id = 'et-original';
      left.append(node('h3','','Ваш текст'),original);
      pair.append(left);
      const variant = field(pair,'Редактируемый вариант','textarea','variant');
      variant.placeholder = 'Здесь появится предложение Hermes';
      const difference = node('div','et-diff');
      const hint = node('small','','В Hermes попадёт только ваш текст. Подпись и история останутся без изменений.');
      if (!rec.plain && rec.body.querySelector('b,strong,i,em,ul,ol')) {
        hint.append(' Форматирование изменённого текста будет снято. Можно вернуть оригинал.');
      }
      body.append(row,actions,pair,difference,hint);
      let job;
      function inputs() {
        language.parentNode.hidden = mode.value !== 'translate';
        tone.parentNode.hidden = !['translate','tone'].includes(mode.value);
        row.hidden = tone.parentNode.hidden;
        error.textContent = '';
        if (variant.value) {
          progress.hidden = true;
          error.textContent = 'Выбраны другие параметры. Запросите новый вариант или отредактируйте текущий.';
        }
      }
      for (const el of [mode,language,tone]) el.addEventListener('change',inputs);
      inputs();
      function compare() {
        const value = variant.value.trim();
        applyButton.disabled = !value || !valid() || !!job;
        difference.replaceChildren();
        if (!valid()) { error.textContent = stale; return; }
        if (!value) return;
        if (value === source) { difference.append('Текст не изменился.'); return; }
        // Compare token counts, preserving repeated terms without quadratic diff costs.
        const tokens = s => s.match(/[\p{L}\p{N}_-]+|[^\s]/gu) || [];
        const before = tokens(source), after = tokens(value);
        for (const [label,tag,first,second] of [['Убрано','del',before,after],['Добавлено','ins',after,before]]) {
          const count = new Map();
          for (const part of second) count.set(part,(count.get(part)||0)+1);
          const changed = first.filter(part=>{
            const n = count.get(part);
            if (!n) return true;
            count.set(part,n-1);
            return false;
          });
          if (changed.length) {
            const line = node('div');
            line.append(label + ' · ',node(tag,'',changed.slice(0,40).join(' ') + (changed.length>40 ? ' …' : '')));
            difference.append(line);
          }
        }
        if (!difference.childElementCount) difference.append('Изменились порядок слов или интервалы.');
      }
      variant.addEventListener('input',compare);
      async function run() {
        if (job) { job.abort(); return; }
        if (!valid()) { error.textContent = stale; return; }
        job = new AbortController();
        const abort = () => job?.abort();
        controller.signal.addEventListener('abort',abort,{once:true});
        error.textContent = '';
        applyButton.disabled = variant.readOnly = mode.disabled = tone.disabled = language.disabled = true;
        generate.textContent = 'Остановить';
        progress.hidden = false;
        try {
          if (!await save(rec) || !valid() || job.signal.aborted) throw Error(rec.error || stale);
          const {version,id} = rec.dto;
          const result = await request('compose/'+encodeURIComponent(id)+'/rewrite',{
            version,action:mode.value,language:language.parentNode.hidden ? null : language.value,
            tone:tone.parentNode.hidden ? null : tone.value,
          },job.signal);
          if (!valid() || rec.dto.version !== version || result.version !== version) throw Error(stale);
          if (!job.signal.aborted) variant.value = result.text;
        } catch (e) {
          if (job.signal.aborted) error.textContent = 'Остановлено. Письмо не изменено.';
          else failure(e);
        } finally {
          controller.signal.removeEventListener('abort',abort);
          job = null;
          generate.textContent = 'Предложить ещё вариант';
          progress.hidden = true;
          variant.readOnly = mode.disabled = tone.disabled = language.disabled = false;
          compare();
        }
      }
    }
    if (kind === 'translate') rewrite();
    else load();
  }
  return {tools,reset:()=>active?.close()};
};
