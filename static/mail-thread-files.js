'use strict';

// D2. This view observes the reader, but never expands a message until the
// owner follows its source. File indexes and selections stay inside one view.
window.createThreadFiles = function(host) {
  const reader=document.getElementById('reader');
  const livePath='/api/workspace/folders/attachments';
  const digest=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
  const number=value=>Number.isSafeInteger(value) && value>0;
  const bytes=n=>n==null?'Размер неизвестен':n<1024?n+' Б':
    new Intl.NumberFormat('ru',{maximumFractionDigits:1}).format(n<1048576?n/1024:n/1048576)+(n<1048576?' КБ':' МБ');
  const image=/\.(?:jpe?g|gif|webp|png|bmp|tiff?|heic|avif|svg)$/i;
  function node(tag,cls='',text) {
    const n=document.createElement(tag);
    if(cls) n.className=cls;
    if(text!=null) n.textContent=text;
    return n;
  }
  function button(label,run,cls='') {
    const el=node('button',cls,label);
    el.type='button';
    el.addEventListener('click',run);
    return el;
  }

  const panel=node('dialog');
  panel.id='thread-files';
  panel.setAttribute('aria-labelledby','tf-label');
  panel.innerHTML='<header class="dialog-heading">'+host.icon('clip')+
    '<h2 id="tf-label">Файлы переписки</h2><button class="dialog-close" aria-label="Вернуться к письму">'+host.icon('dismiss')+'</button></header>'+
    '<div class="tf-scroll"><h3></h3><div class="tf-filters">'+
    '<input type="search" aria-label="Поиск по имени файла" placeholder="Найти файл">'+
    '<select aria-label="Фильтр файлов"><option value="">Все файлы</option><option value="document">Документы</option>'+
    '<option value="image">Изображения</option><option value="versions">Версии</option><option value="copy">Повторные копии</option></select>'+
    '<label><input type="checkbox" checked> Скрыть картинки подписей</label></div>'+
    '<div class="tf-results"></div></div><footer hidden></footer><small class="tf-status" role="status"></small>';
  document.body.append(panel);
  const find=s=>panel.querySelector(s), dismiss=find('.dialog-close'), scroll=find('.tf-scroll');
  const filters=find('.tf-filters'), query=find('input'), filter=find('select'), hideSigns=find('[type=checkbox]');
  const results=find('.tf-results'), bar=find('footer'), status=find('.tf-status');
  const library=button('Библиотека вложений ↗',()=>{
    const t=currentThread;
    const ids=[...new Set(t.messages.filter(m=>!m.snapshotOnly).map(m=>m.attachmentEmailId).filter(number))];
    const partial=!!(host.historyState(t) || t.partial || t.groupPage?.cursor || t.messages.some(m=>!m.attachmentEmailId));
    close();
    host.openLibrary({ids,partial});
  },'tf-library');
  if (host.openLibrary) find('h3').after(library);
  const count=node('span');
  const counter=button('',()=>panel.open?close():open(),'personal-icon');
  counter.id='files-counter';
  counter.innerHTML=host.icon('clip');
  counter.append(count);
  counter.setAttribute('aria-controls',panel.id);
  counter.setAttribute('aria-expanded','false');
  let session, signature='', currentThread, knownCount;
  function layout() {
    if(!panel.open) return;
    const rect=reader.getBoundingClientRect();
    const side=innerWidth>=1024 && rect.width>0 && innerWidth-rect.left>=840;
    document.body.toggleAttribute('data-files-side',side);
    if(side===panel.matches(':modal')) {
      const focus=panel.contains(document.activeElement)?document.activeElement:dismiss;
      panel.close();
      if(side) panel.show(); else panel.showModal();
      focus.focus({preventScroll:true});
    }
    const top=side?Math.max(0,rect.top):0;
    panel.style.top=top+'px';
    panel.style.height=(innerHeight-top)+'px';
  }
  function close(focus=true) {
    if (!session) return;
    clearTimeout(session.timer);
    session.controller.abort();
    session=null;
    panel.close();
    document.body.removeAttribute('data-files-side');
    counter.setAttribute('aria-expanded','false');
    results.replaceChildren();
    bar.replaceChildren();
    bar.hidden=true;
    filters.hidden=false;
    find('h3').textContent=query.value=filter.value=status.textContent='';
    hideSigns.checked=true;
    if(focus && counter.isConnected) counter.focus({preventScroll:true});
  }
  const active=s=>session===s && !s.controller.signal.aborted && s.owner===host.owner() && s.thread===host.current();
  function open() {
    if(!currentThread || currentThread!==host.current()) return;
    for(const id of ['mailAssistant','note-panel']) {
      const other=document.getElementById(id);
      if(other?.open) other.querySelector('#assistantClose,.dialog-close')?.click();
    }
    counter.setAttribute('aria-expanded','true');
    panel.show();
    layout();
    dismiss.focus({preventScroll:true});
    load();
    if(host.historyState(currentThread)==='snapshot') void verify(session);
  }
  function sync() {
    const t=host.current(), line=reader.querySelector('.reader-title-line');
    if(session && !active(session)) close(false);
    if(!t?.messages?.length || !line) {
      close(false);
      counter.remove();
      currentThread=undefined;
      return;
    }
    if(!line.contains(counter)) line.insertBefore(counter,line.querySelector(':scope > .personal-tools,:scope > .assistant-launcher'));
    const history=host.historyState(t);
    const next=JSON.stringify([history,t.loadingHistory,t.partial,t.groupPage?.cursor,t.messages.map(m=>[
      m.attachmentEmailId,m.bodyLocation,m.hasAttachments,m.attachments,m.attachmentDownloads?.[0]?.original_sha256,
      m.attachmentContext,!!m.bodyBinding,m.snapshotOnly,m.truncated,
    ])]);
    if(t!==currentThread || signature!==next) {
      currentThread=t;
      signature=next;
      knownCount=undefined;
      if(session) load(true);
    }
    const n=knownCount??t.messages.reduce((n,m)=>n+(m.attachments?.length||0),0);
    const pending=knownCount==null && t.messages.some(m=>m.truncated || (m.hasAttachments && !m.attachments?.length));
    const label=(pending && !n?'…':String(n)+(pending||history||t.loadingHistory||t.groupPage?.cursor?'+':''));
    if(count.textContent!==label) count.textContent=label;
    counter.title=counter.ariaLabel='Файлы переписки · '+label;
  }
  new MutationObserver(records=>{
    // Avoid re-indexing the thread on every edit, streamed token or image.
    if(records.some(r=>r.target===reader || r.target.matches('.reader-inner,.messages,.reader-title-line,[data-mail-index],[data-history-progress]'))) sync();
  }).observe(reader,{childList:true,subtree:true});
  for(const id of ['mailAssistant','note-panel']) {
    const other=document.getElementById(id);
    if(other) new MutationObserver(()=>{if(other.open)close(false);}).observe(other,{attributes:true,attributeFilter:['open']});
  }
  addEventListener('resize',layout);
  new ResizeObserver(layout).observe(reader);
  addEventListener('pagehide',()=>{close(false); knownCount=undefined;});
  document.querySelector('.session-logout')?.addEventListener('submit',()=>close(false));
  dismiss.addEventListener('click',()=>close());
  panel.addEventListener('cancel',e=>{e.preventDefault();if(session?.preview) back();else close();});
  panel.addEventListener('keydown',e=>{
    if(e.key==='Escape'){e.stopPropagation();e.preventDefault();if(session?.preview) back();else close();}
  });
  sync();

  const needs=m=>m.hasAttachments || m.attachments?.length || m.attachmentManifestBinding;
  function archived(m,data) {
    if(!digest(data?.original_sha256) || !Array.isArray(data.files)) return null;
    // A changed original must not silently replace the preview the owner saw.
    if(m.attachmentDownloads?.some(part=>part.original_sha256!==data.original_sha256)) return null;
    return data.files.map(({filename:name,part_id:index,digest:hash,size,signature})=>({
      name,m,size,signature,hash,href:digest(hash)?
        '/api/workspace/archive/'+m.attachmentEmailId+'/attachments/'+index+'?original_sha256='+data.original_sha256:null,
    }));
  }
  async function live(s,m) {
    const loc=m.attachmentLocation || {folder:m.reportedFolder,uid_validity:m.bodyEpoch,uid:m.bodyUid};
    const identity=host.attachmentLocationKey(loc);
    if(!identity || m.snapshotOnly) throw Error();
    const get=async path=>{
      const data=await host.json(livePath+path,{signal:s.controller.signal,cache:'no-store'});
      if(!active(s) || identity!==host.attachmentLocationKey(data.attachment_location) ||
        !data.attachment_context || (m.attachmentContext && data.attachment_context!==m.attachmentContext)) throw Error();
      return data;
    };
    const q=new URLSearchParams({path:loc.folder, uid_validity:loc.uid_validity, uid:loc.uid});
    let data=await get('/refresh?'+q);
    if(host.validAttachmentBinding(data.manifest_binding)) {
      const manifest=await get('/manifest/'+data.manifest_binding);
      if(manifest.attachment_context!==data.attachment_context) throw Error();
      data=manifest;
    }
    const bindings=host.liveAttachmentBindings(data.attachments,data.live_attachments);
    return data.attachments.map((name,index)=>{
      const part=bindings.get(index);
      const allowed=part && !data.unavailable_attachments?.some(x=>x.display_index===index);
      return {name,m,href:allowed?livePath+'/'+part.binding:null,live:true,
        key:JSON.stringify([identity,part?.part_id,part?.original_sha256,part?.section_version,name])};
    });
  }
  async function load(keep=false) {
    const selected=keep?session?.selected:null;
    clearTimeout(session?.timer);
    session?.controller.abort();
    const t=currentThread;
    const s=session={thread:t,owner:host.owner(),selected:new Set(),controller:new AbortController(),rows:[]};
    find('h3').textContent=reader.querySelector('.reader-title-line h1')?.textContent || t.subject || 'Переписка';
    status.textContent='';
    filters.hidden=bar.hidden=true;
    const loading=node('p','','Загружаем файлы переписки…');
    loading.setAttribute('role','status');
    results.replaceChildren(loading,node('div','tf-skeleton'));
    const history=host.historyState(t);
    if(history==='loading') {
      // The fast IMAP reader clears its pending state after rendering.
      // Poll only that state until its request settles, never retry IMAP here.
      const wait=()=>{
        if(!active(s)) return;
        if(host.historyState(t)!=='loading') sync();
        else s.timer=setTimeout(wait,250);
      };
      s.timer=setTimeout(wait,250);
    }
    const messages=t.messages.filter(m=>needs(m)&&!m.snapshotOnly), ids=[...new Set(messages.map(m=>m.attachmentEmailId).filter(number))];
    const byId=new Map(), files=[];
    for(let i=0;i<ids.length;i+=8) {
      if(!active(s)) return;
      try {
        const part=await host.json('/api/workspace/thread-files',{method:'POST',signal:s.controller.signal,
          headers:{'Content-Type':'application/json'},cache:'no-store',body:JSON.stringify({archive_ids:ids.slice(i,i+8)})});
        for(const [id,meta] of Object.entries(part.originals)) byId.set(+id,meta);
      } catch(error) {
        if(error.status===401 || error.status===403) {if(session===s)close(false);return;}
        s.missing=true;
        break; // A transient archive outage is not a reason to flood the same route.
      }
    }
    for(const m of messages) {
      if(!active(s)) return;
      let rows=archived(m,byId.get(m.attachmentEmailId));
      if(!rows && !s.pauseImap && (m.attachmentLocation || (!number(m.attachmentEmailId) && m.bodyLocation))) {
        try { rows=await live(s,m); }
        catch(error) {
          if(error.status===401 || error.status===403) {if(session===s)close(false);return;}
          s.offline=true;
          if(!error.status || error.status>=500 || error.status===429) s.pauseImap=true;
        }
      }
      if(!rows) {
        s.missing=true;
        rows=(m.attachments||[]).map(name=>({m,name}));
      }
      for(const row of rows) files.push(row);
    }
    if(!active(s)) return;
    group(s,files);
    knownCount=s.missing||s.offline?undefined:files.length;
    sync();
    if(!active(s)) return;
    for(const f of s.rows) if(f.href && selected?.has(f.key)) s.selected.add(f.key);
    draw();
  }
  async function verify(s) {
    if(!active(s) || s.checking || s.busy) return;
    s.checking=true;
    try {
      await host.verifyHistory(s.thread);
    } catch { /* The reader exposes retry state, including IMAP timeouts. */ }
    if(!active(s)) return;
    s.checking=false;
    sync();
    if(active(s)) load(true);
  }

  function group(s,files) {
    const names=new Map(), same=new Map();
    const ordered=files.sort((a,b)=>(Date.parse(a.m.sortDate)||0)-(Date.parse(b.m.sortDate)||0));
    for(const f of ordered) {
      const name=f.name.normalize('NFC').toLowerCase();
      // Group only verified identical payloads with the same name. The SHA
      // of a whole EML and an IMAP section version are not payload digests.
      if(digest(f.hash)) {
        const key=JSON.stringify([name,f.hash]);
        const prior=same.get(key);
        if(prior) {
          prior.signature=prior.signature && f.signature;
          prior.origins.push(f.m);
          continue;
        }
        f.key=key;
        same.set(key,f);
        if(!names.has(name)) names.set(name,[]);
        names.get(name).push(f);
      }
      f.origins=[f.m];
      s.rows.push(f);
    }
    for(const versions of names.values()) if(versions.length>1) versions.forEach((f,i)=>f.version=i+1);
    s.rows.reverse();
    s.total=files.length;
  }

  function origin(m) {
    return button([m.sender,m.date].filter(Boolean).join(' · ')+' ↗',()=>{
      const cards=[...reader.querySelectorAll('details[data-mail-index]')];
      const same=cards.filter(el=>{
        const msg=host.message(el);
        return (m.attachmentEmailId && m.attachmentEmailId===msg?.attachmentEmailId) ||
          (m.bodyLocation && m.bodyLocation===msg?.bodyLocation);
      });
      const card=cards.find(el=>host.message(el)===m) || (same.length===1 && same[0]);
      if(!card) {status.textContent='Состав переписки изменился. Обновите список.';return;}
      close(false);
      if(!card.open) card.querySelector('summary').click();
      host.selectMailCard(card);
      card.querySelector('summary').focus({preventScroll:true});
      card.scrollIntoView({block:'start'});
    },'tf-origin');
  }
  function info(f,article) {
    article.append(node('small','',[
      /\.([a-z0-9]{1,8})$/i.exec(f.name)?.[1]?.toUpperCase(),bytes(f.size),
      f.version?'Версия '+f.version:null,f.signature?'Похоже на подпись':null,
      f.origins.length>1?'Одинаковое содержимое · '+f.origins.length:null,
      !f.href?'Загрузка недоступна':null,
    ].filter(Boolean).join(' · ')));
    for(const m of f.origins) article.append(origin(m));
  }
  function draw() {
    const s=session;
    if(!s || !active(s)) return;
    filters.hidden=false;
    for(const field of [query,filter,hideSigns]) field.disabled=!!s.busy;
    const search=query.value.trim().toLowerCase();
    const rows=s.rows.filter(f=>(!f.signature||!hideSigns.checked) && f.name.toLowerCase().includes(search) &&
      (!filter.value || ({image:image.test(f.name),document:!image.test(f.name),copy:f.origins.length>1,versions:f.version})[filter.value]));
    const out=document.createDocumentFragment(), t=s.thread;
    const visible=new Set(rows.map(f=>f.key));
    for(const key of s.selected) if(!visible.has(key)) s.selected.delete(key);
    const more=t.groupPage?.cursor, retry=t.loadingHistory==='retry';
    const history=host.historyState(t);
    if(history || t.partial || t.loadingHistory || more || s.missing || s.offline) {
      const note=node('div','tf-notice',s.offline?'IMAP недоступен. Показаны сохранённые файлы.':
        history==='loading' || (t.loadingHistory && !retry)?'Загружаем историю…':
        history==='snapshot'?'Показаны только проверенные файлы.':'Часть истории или вложений недоступна.');
      if(history==='retry'||history==='snapshot') note.append(button('Проверить историю',()=>verify(s)));
      if(!history && (s.missing || s.offline)) note.append(button('Обновить файлы',()=>load(true)));
      if(more || retry) note.append(button('Загрузить остальные',()=>{
        const b=reader.querySelector(more?'[data-load-group-page]':'[data-action=retry]');
        if(b && !b.disabled) b.click();
      }));
      out.append(note);
    }
    out.append(node('small','tf-summary','Вложений · '+s.total+'   Показано файлов · '+rows.length));
    for(const f of rows) {
      const article=node('article'), head=node('div','tf-file'), check=node('input');
      const name=button(f.name,()=>preview(f));
      f.button=name;
      check.type='checkbox';
      check.setAttribute('aria-label','Выбрать '+f.name+(f.version?', версия '+f.version:''));
      check.disabled=!f.href || !!s.busy;
      check.checked=s.selected.has(f.key);
      check.addEventListener('change',()=>{
        if(s.busy) return;
        status.textContent='';
        if(check.checked) s.selected.add(f.key); else s.selected.delete(f.key);
        toolbar(s);
      });
      head.append(check,name);
      article.append(head);
      info(f,article);
      out.append(article);
    }
    if(!rows.length) out.append(node('p','',s.rows.length?'По заданным фильтрам файлов нет.':
      s.missing||s.offline?'Нет доступных файлов.':'В этой переписке нет файлов.'));
    results.replaceChildren(out);
    toolbar(s);
  }
  function toolbar(s) {
    const chosen=s.rows.filter(f=>s.selected.has(f.key));
    bar.hidden=!chosen.length || !!s.preview;
    bar.replaceChildren();
    if(bar.hidden) return;
    bar.append(node('b','','Выбрано · '+chosen.length),
      button('Скачать',()=>transfer(s,chosen,false)),
      button('Копировать ссылки',()=>copy(s,chosen)));
    if(host.draft) bar.append(button('В новый черновик',()=>transfer(s,chosen,true)));
    bar.append(button('Снять выбор',()=>{status.textContent='';s.selected.clear();draw();filter.focus();}));
    bar.querySelectorAll('button').forEach(b=>b.disabled=!!s.busy);
  }
  for(const field of [query,filter,hideSigns]) {
    field.addEventListener(field===query?'input':'change',()=>{if(!session?.busy){scroll.scrollTop=0;status.textContent='';draw();}});
  }
  function back() {
    const f=session.preview;
    session.preview=null;
    status.textContent='';
    draw();
    scroll.scrollTop=session.scroll;
    (f.button?.isConnected?f.button:query).focus({preventScroll:true});
  }
  async function preview(f) {
    const s=session;
    if(!s || !active(s) || s.busy) return;
    s.preview=f;
    s.scroll=scroll.scrollTop;
    filters.hidden=bar.hidden=true;
    const article=node('article','tf-preview');
    article.append(node('h4','',f.name));
    info(f,article);
    const tools=node('div','tf-tools'), body=node('div','tf-content');
    if(f.href) {
      const save=node('a','','Скачать');
      save.href=f.href;save.download=safeName(f.name);
      tools.append(save);
      if(!f.live) tools.append(button('Копировать ссылку',()=>copy(s,[f])));
    }
    if(f.live) tools.append(button('Обновить IMAP',()=>load(true)));
    const prev=button('← К списку файлов',back);
    article.append(body,tools);
    results.replaceChildren(prev,article);
    status.textContent='';
    scroll.scrollTop=0;
    prev.focus({preventScroll:true});
    const workbook=/\.xlsx$/i.test(f.name), plain=/\.(txt|csv)$/i.test(f.name);
    if(!f.href || (!plain && !workbook && !/\.(png|jpe?g|gif|webp)$/i.test(f.name))) {
      body.textContent=f.href?'Для этого формата доступно скачивание.':'Откройте исходное письмо.';
      return;
    }
    body.textContent='Открываем файл…';
    const cap=workbook?8:plain?1:12;
    try {
      const data=await host.previewBytes(f.href,cap,s.controller.signal);
      if(!active(s) || s.preview!==f) return;
      if(!data) {body.textContent='Для просмотра доступно до '+cap+' МБ.';return;}
      const view=workbook?await (await import('/static/mail-workbook.js?v=1')).renderWorkbookPreview(data.buffer):
        plain?host.previewText(data):await host.previewRaster(data,f.name);
      if(active(s) && s.preview===f) body.replaceChildren(view);
    } catch {
      body.replaceChildren(node('p','','Не удалось открыть файл.'),button('Повторить',()=>preview(f)));
    }
  }
  async function copy(s,files) {
    // Never put temporary IMAP bindings onto the system clipboard.
    if(files.some(f=>f.live)) {
      status.textContent='Постоянные ссылки доступны только для файлов архива.';
      return;
    }
    const links=files.map(f=>new URL(f.href,location.origin).href).join('\n');
    try {
      await navigator.clipboard.writeText(links);
      if(active(s)) status.textContent='Ссылки скопированы. Для доступа нужен вход в почту.';
    } catch {
      if(!active(s)) return;
      const field=node('textarea');
      field.setAttribute('aria-label','Ссылки для копирования');
      field.value=links;
      status.replaceChildren(field);
      field.focus();field.select();
    }
  }

  // Keep the extension even if truncation lands just after an unrelated
  // suffix. Leave room for the archive prefix and avoid splitting UTF-8.
  function safeName(input) {
    const name=input.replace(/[\\/:*?"<>|\p{Cc}\p{Zl}\p{Zp}\u202a-\u202e\u2066-\u2069]/gu,'_')
      .replace(/^[ .]+|[ .]+$/g,'')||'Вложение';
    const encoder=new TextEncoder();
    if(encoder.encode(name).length<=235) return name;
    const extension=/\.[a-z0-9]{1,16}$/i.exec(name)?.[0]||'.bin';
    let remaining=235-extension.length, head='';
    for(const ch of name) {
      remaining-=encoder.encode(ch).length;
      if(remaining<0) break;
      head+=ch;
    }
    return head.replace(/[ .]+$/g,'')+extension;
  }

  async function transfer(s,chosen,draft) {
    if(!active(s)||s.busy || chosen.length!==s.selected.size || chosen.some(f=>!s.selected.has(f.key))) return;
    if(chosen.length===1 && !draft) {
      const link=node('a');
      link.href=chosen[0].href;link.download=safeName(chosen[0].name);
      link.click();return;
    }
    // One bounded archive avoids multiple-download permission prompts on mobile.
    const max=draft?20:64, limit=draft?10:24;
    if(chosen.length>(draft?30:512) || chosen.some(f=>f.size>limit*1048576) ||
      chosen.reduce((v,f)=>v+(f.size||0),0)>max*1048576) {
      status.textContent=draft?'До 30 файлов, до 10 МБ каждый и 20 МБ в сумме.':'Выберите до 512 файлов общим объёмом до 64 МБ.';
      return;
    }
    s.busy=true;
    draw();
    try {
      const files=[];
      let left=max*1048576;
      for(const f of chosen) {
        status.textContent='Подготовка · '+(files.length+1)+' из '+chosen.length;
        const data=await host.previewBytes(f.href,Math.min(limit,left/1048576),s.controller.signal);
        if(!active(s)) return;
        if(!data) {status.textContent='Превышен размер файла или всей подборки.';return;}
        left-=data.byteLength;
        const name=safeName(f.name);
        files.push({name,data});
      }
      if(draft) {
        close();
        host.draft(files.map(f=>new File([f.data],f.name,{type:'application/octet-stream'})));
      } else {
        const link=node('a');
        link.download='Вложения.zip';
        const url=link.href=URL.createObjectURL(zip(files));
        link.click();
        setTimeout(()=>URL.revokeObjectURL(url),60000);
        status.textContent='Архив подготовлен.';
      }
    } catch {
      if(active(s)) {
        status.textContent='Не удалось получить все файлы. ';
        status.append(button('Повторить',()=>transfer(s,chosen,draft)));
      }
    } finally {
      if(active(s)) {s.busy=false;draw();}
    }
  }

  // ZIP32, UTF-8, stored entries. Numbered flat names prevent collisions
  // between versions. No payloads are persisted in local browser storage.
  function zip(files) {
    const data=[], directory=[], table=new Uint32Array(256);
    for(let i=0;i<256;i++) {
      let n=i;
      for(let j=0;j<8;j++) n=(n>>>1)^((n&1)?0xedb88320:0);
      table[i]=n;
    }
    let offset=0, size=0;
    for(const [i,file] of files.entries()) {
      const name=new TextEncoder().encode((i+1)+'-'+file.name);
      let crc=0xffffffff;
      for(const byte of file.data) crc=table[(crc^byte)&255]^(crc>>>8);
      const local=new DataView(new ArrayBuffer(30)), central=new DataView(new ArrayBuffer(46));
      local.setUint32(0,0x04034b50,true);
      local.setUint16(4,20,true);
      local.setUint16(6,0x800,true);
      local.setUint16(12,33,true);
      local.setUint32(14,crc^0xffffffff,true);
      local.setUint32(18,file.data.length,true);
      local.setUint32(22,file.data.length,true);
      local.setUint16(26,name.length,true);
      central.setUint32(0,0x02014b50,true);
      central.setUint16(4,20,true);
      new Uint8Array(central.buffer).set(new Uint8Array(local.buffer,4),6);
      central.setUint32(42,offset,true);
      data.push(local.buffer,name,file.data);
      directory.push(central.buffer,name);
      offset+=30+name.length+file.data.length;
      size+=46+name.length;
    }
    const end=new DataView(new ArrayBuffer(22));
    end.setUint32(0,0x06054b50,true);
    end.setUint16(8,files.length,true);
    end.setUint16(10,files.length,true);
    end.setUint32(12,size,true);
    end.setUint32(16,offset,true);
    return new Blob([...data,...directory,end.buffer],{type:'application/zip'});
  }
};
