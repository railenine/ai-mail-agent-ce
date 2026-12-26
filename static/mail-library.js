// D8. Query metadata only. Read and verify the originals on explicit action.
import {readBook,compareSheets} from './mail-compare.js?v=ce-070';

const key=f=>f.id+':'+f.part_id;
const statuses={changed:'Изменено',added:'Добавлено',removed:'Удалено',currency:'Валюта',
  duplicate:'Дубли',ambiguous:'Неоднозначно',same:'Без изменений'};
const date=new Intl.DateTimeFormat('ru',{dateStyle:'medium',timeStyle:'short'});
const label=f=>f.filename+' · №'+(f.part_id+1)+' · '+date.format(new Date(f.date));
const digest=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
function node(tag,text,cls) {
  const n=document.createElement(tag);
  if(text!=null) n.textContent=text;
  if(cls) n.className=cls;
  return n;
}
function button(text,run,cls='lib-link') {
  const b=node('button',text,cls);
  b.type='button';
  b.addEventListener('click',run);
  return b;
}
function select(title,items) {
  const field=node('select');
  field.ariaLabel=title;
  for(const [k,v] of items) field.add(new Option(v,k));
  return field;
}
function control(title,input) {
  const l=node('label',title);
  l.append(input);
  return l;
}
function feedback() {
  const n=node('div','','lib-status');
  n.setAttribute('role','status');
  return n;
}
export function createLibrary(host) {
  const dlg=node('dialog');
  dlg.id='mailLibrary';
  dlg.setAttribute('aria-labelledby','libTitle');
  const head=node('header',null,'dialog-heading'), title=node('h2','Библиотека вложений');
  title.id='libTitle';
  function dismiss() {
    const restore=instance?.restore;
    reset();
    restore?.();
  }
  const close=button('',dismiss,'dialog-close');
  close.ariaLabel='Закрыть библиотеку';
  close.innerHTML=host.icon('dismiss');
  head.append(title,close);
  const body=node('div',null,'lib-content');
  dlg.append(head,body);
  document.body.append(dlg);
  let instance;
  function reset() {
    instance?.dispose();
    instance=null;
    dlg.close();
    body.replaceChildren();
  }
  dlg.addEventListener('cancel',e=>{e.preventDefault();dismiss();});
  window.addEventListener('pagehide',reset);
  function open(scope) {
    reset();
    const owner=host.owner();
    let timer,query,action,explanation,offset=0;
    const controller=new AbortController();
    const current=()=>instance===session && owner===host.owner();
    const session=instance={restore:scope?.returnTo,dispose() {
      clearTimeout(timer);
      controller.abort();
      query?.abort();
      action?.abort();
      explanation?.abort();
      back.remove();
      toolsBar.remove();
    }};
    const back=node('div',null,'lib-back');
    const exit=button('',dismiss,'dialog-close');
    exit.innerHTML=host.icon('dismiss');
    exit.ariaLabel='Закрыть возврат к вложениям';
    back.append(button('← Вернуться к вложениям',()=>{
      if (!current()) return reset();
      back.remove();
      dlg.showModal();
      body.scrollTop=originScroll;
      originButton?.focus({preventScroll:true});
    },'lib-return button'),exit);
    let originScroll=0,originButton;
    function source(f) {
      return button('К письму ↗',e=>{
        if (!current()) return reset();
        originScroll=body.scrollTop;
        originButton=e.currentTarget;
        dlg.close();
        document.body.append(back);
        host.openMessage(f);
      },'lib-link lib-source');
    }
    const post=(path,payload,signal)=>host.json('/api/workspace/'+path,{
      method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',signal,
      body:JSON.stringify(payload)
    });
    const main=node('section'), tools=node('form',null,'lib-tools');
    const folders=[...new Set(host.folders())].sort((a,b)=>a.localeCompare(b,'ru'));
    const controls={};
    function add(name,text,type) {
      const field=Array.isArray(type)?select(text,type):node('input');
      if(!Array.isArray(type)) {field.type=type;field.maxLength=160;}
      field.name=name;
      controls[name]=field;
      tools.append(control(text,field));
      return field;
    }
    const search=add('q','Имя файла','search');
    search.placeholder='Найти файл';
    add('kind','Тип',[['','Все типы'],['spreadsheet','Таблицы'],['document','Документы'],['image','Изображения'],['other','Другие']]);
    add('sender','Отправитель','search').placeholder='Имя или адрес';
    add('folder','Папка',[['','Все папки'],...folders.map(p=>[p,p])]);
    add('start','Дата письма с','date');
    add('end','По','date');
    const summary=node('div',null,'lib-summary'), status=feedback();
    const list=node('div',null,'lib-list'), seen=new Set(), chosen=new Map();
    const more=button('Ещё файлы',()=>load(true),'button');
    const scoped=button('Эта переписка · показать все папки',()=>{
      scope=null;
      scoped.remove();
      load();
    });
    const compare=button('Сравнить XLSX',compareBooks,'button primary lib-compare');
    const selected=node('div',null,'lib-picked'), toolsBar=node('div',null,'lib-bar');
    const clear=button('Сбросить фильтры',()=>{tools.reset();load();});
    summary.append(status,clear);
    toolsBar.append(selected,compare);
    if(scope?.returnTo) main.append(button('← '+scope.label,dismiss));
    else if(scope) main.append(scoped);
    main.append(tools,summary,list,more);
    const showList=()=>{
      title.textContent='Библиотека вложений';
      body.replaceChildren(main);
      dlg.append(toolsBar);
    };
    const sync=()=>{
      compare.disabled=chosen.size!==2 || !!action;
      selected.replaceChildren();
      if(!chosen.size) selected.textContent='Выберите два файла XLSX для сравнения';
      let i=0;
      for (const [k,f] of chosen) {
        const remove=button('',()=>{chosen.delete(k);sync();},'lib-chip');
        remove.append(node('span',(++i)+'. '+label(f)),' ×');
        remove.ariaLabel=remove.title='Убрать из сравнения · '+label(f);
        selected.append(remove);
      }
      for(const check of list.querySelectorAll('input')) {
        check.checked=chosen.has(check.value);
        check.disabled=!!action || !check.checked && chosen.size===2;
      }
    };
    async function resolve(f,signal) {
      const {originals}=await post('thread-files',{archive_ids:[f.id]},signal);
      const original=originals[f.id];
      const part=original?.files.find(p=>p.part_id===f.part_id);
      if(!part || !digest(f.source_ref) || original.source_ref!==f.source_ref ||
          part.filename!==f.filename || !digest(part.digest) || !digest(original.original_sha256) ||
          f.size!=null && part.size!==f.size) throw Error('Файл недоступен или изменился. Обновите список.');
      return {url:'/api/workspace/archive/'+f.id+'/attachments/'+f.part_id+'?original_sha256='+original.original_sha256,
        size:part.size,digest:part.digest};
    }
    function entry(f) {
      const row=node('article'), detail=node('div',null,'lib-file');
      const name=node('strong',f.filename);
      const check=node('input');
      check.type='checkbox';check.value=key(f);
      check.ariaLabel='Для сравнения · '+label(f);
      check.addEventListener('change',()=>{
        if (check.checked) chosen.set(key(f),f); else chosen.delete(key(f));
        sync();
      });
      const xlsx=/\.xlsx$/i.test(f.filename);
      if(xlsx) row.append(check);
      else {
        const icon=node('span');
        icon.innerHTML=host.icon('clip');
        row.append(icon);
      }
      const download=button('Скачать',async()=>{
        download.disabled=true;
        try {
          const {url}=await resolve(f,controller.signal);
          if(!current() || !download.isConnected) return;
          const link=node('a');
          link.href=url;link.download=f.filename;link.click();
        } catch {download.textContent='Недоступен · повторить';}
        finally {download.disabled=false;}
      },'lib-link lib-download');
      const kb=f.size==null?'':Math.max(1,Math.ceil(f.size/1024)).toLocaleString('ru')+' КБ';
      detail.append(name,node('small',['№'+(f.part_id+1),kb,f.folder==='INBOX'?'Входящие':f.folder,date.format(new Date(f.date))].filter(Boolean).join(' · ')),
        !scope?.returnTo && host.contactEmail(f.sender)
          ? button(f.sender,()=>host.contact(host.contactEmail(f.sender)),'lib-link lib-person')
          : node('span',f.sender),node('small',f.subject));
      const links=node('div',null,'lib-links');
      links.append(download,source(f));
      row.append(detail,links);
      list.append(row);
    }
    async function load(next=false) {
      clearTimeout(timer);
      query?.abort();
      const request=query=new AbortController();
      const filters=Object.fromEntries(Object.entries(controls).map(([k,v])=>[k,v.value.trim()]));
      more.hidden=true;
      if(!next) {offset=0;seen.clear();list.replaceChildren();}
      if(filters.end && filters.start>filters.end) {status.textContent='Проверьте даты периода.';return;}
      if(scope && (!scope.ids.length || scope.ids.length>5000)) {
        status.textContent=scope.ids.length?'Слишком длинная переписка. Используйте фильтры всего архива.':'В этой переписке пока нет доступных архивных писем.';
        return;
      }
      status.textContent='Ищем в архиве…';
      try {
        const result=await post('file-library',{...filters,offset,archive_ids:scope?.ids,
          timezone:Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'},request.signal);
        if (!current() || request.signal.aborted) return;
        for(const f of result.items) {
          if(seen.has(key(f))) continue;
          seen.add(key(f));entry(f);
        }
        offset+=result.items.length;
        more.hidden=!result.more || !result.items.length;
        status.textContent=(seen.size?'Показано файлов · '+seen.size:'Вложений не найдено')+
          (scope?.partial?' · Только загруженная часть архива':'');
        sync();
      } catch {
        if(request.signal.aborted || !current()) return;
        status.replaceChildren('Не удалось загрузить файлы. ',button('Повторить',()=>load(next)));
      }
    }
    tools.addEventListener('submit',e=>{e.preventDefault();load();});
    tools.addEventListener('input',()=>{
      clearTimeout(timer);
      query?.abort();
      more.hidden=true;
      timer=setTimeout(()=>load(),260);
    });
    showList();
    sync();
    dlg.showModal();
    if(innerWidth>700) search.focus();
    load();

    async function compareBooks() {
      const pair=[...chosen.values()];
      if(pair.length!==2 || action) return;
      const run=action=new AbortController();
      const alive=()=>current() && !run.signal.aborted;
      const initial=body.scrollTop;
      sync();
      title.textContent='Сравнение версий';
      const goBack=button('← К библиотеке',()=>{
        run.abort();
        explanation?.abort();
        action=null;
        showList();
        sync();
        body.scrollTop=initial;
        compare.focus({preventScroll:true});
      });
      const versions=node('div',null,'lib-versions');
      const books=[], selectors=[], output=node('div');
      const note=feedback();
      const intro=node('details');
      intro.append(node('summary','Сохранённые значения · условия сравнения'),
        node('small','Без форматирования и пересчёта формул. Даты Excel могут быть числами. До 8 МиБ на файл, 4 МиБ на часть XML, 5 000 строк, 100 столбцов и 30 000 ячеек на лист.'));
      const swap=button('Поменять местами',()=>{
        pair.reverse();
        books.reverse();
        selectors.reverse();
        versions.prepend(versions.lastElementChild);
        chosen.clear();
        pair.forEach((f,i)=>{
          const name='Версия '+(i+1);
          versions.children[i].firstChild.textContent=name;
          selectors[i].ariaLabel='Лист версии '+(i+1);
          chosen.set(key(f),f);
        });
        calculate();
      });
      swap.disabled=true;
      toolsBar.remove();
      const menu=node('div',null,'lib-summary');
      menu.append(goBack,swap);
      body.replaceChildren(menu,versions,intro,note,output);
      body.scrollTop=0;goBack.focus();
      for(const [i,f] of pair.entries()) {
        const card=node('div',null,'lib-version');
        card.append(node('small','Версия '+(i+1)),node('strong',f.filename),
          node('small','№'+(f.part_id+1)+' · '+date.format(new Date(f.date))+' · '+f.sender),source(f));
        versions.append(card);
      }
      try {
        for(const [i,f] of pair.entries()) {
          note.textContent='Проверяем файл '+(i+1)+' из 2…';
          const file=await resolve(f,run.signal);
          if(!alive()) return;
          if(file.size>8388608) throw Error('Для сравнения нужен XLSX до 8 МиБ.');
          const data=await host.previewBytes(file.url,8,run.signal);
          if(!alive()) return;
          if(!data || data.length!==file.size) throw Error('Не удалось получить таблицу целиком.');
          const book=await readBook(data.buffer);
          if(!alive()) return;
          books.push(book);
          const picker=select('Лист версии '+(i+1),book.sheets.map((v,k)=>[k,v]));
          selectors.push(picker);
          versions.children[i].append(control('Лист',picker));
        }
      } catch(error) {
        if(alive()) note.textContent='Версия '+(books.length+1)+' · '+failure(error);
        return;
      }
      let generation=0;
      async function calculate() {
        const revision=++generation;
        const valid=()=>alive() && generation===revision;
        explanation?.abort();
        output.replaceChildren();
        note.textContent='Сверяем артикулы…';
        const indexes=selectors.map(s=>Number(s.value));
        try {
          const matrices=await Promise.all(books.map((b,i)=>b.read(indexes[i])));
          if(!valid()) return;
          const {rows,warnings}=compareSheets(...matrices);
          note.textContent=warnings.join(' ');
          const jump=(i,cell,b)=>{
            const sheet=books[i].sheets[indexes[i]];
            const pane=node('div',null,'lib-context');
            const returnTo=button('← К сравнению',()=>{
              pane.remove();menu.hidden=output.hidden=versions.hidden=intro.hidden=note.hidden=false;
              body.scrollTop=top;
              b.focus({preventScroll:true});
            });
            const top=body.scrollTop;
            pane.append(returnTo,node('h3',pair[i].filename),node('p',sheet+' · '+cell.ref),
              node('strong',cell.value || 'Пустая ячейка'),cellContext(matrices[i],cell.ref),source(pair[i]));
            menu.hidden=output.hidden=versions.hidden=intro.hidden=note.hidden=true;
            body.append(pane);body.scrollTop=0;
            returnTo.focus();
          };
          const grid=node('div'), info=node('div'), counts=new Map();
          for(const row of rows) counts.set(row.status,(counts.get(row.status)||0)+1);
          const filters=select('Показать строки',[['','Все строки · '+rows.length],
            ...Object.entries(statuses).filter(([k])=>counts.has(k)).map(([k,v])=>[k,v+' · '+counts.get(k)])]);
          const diff=rows.length-(counts.get('same')||0);
          if(diff) {
            filters.add(new Option('Различия и вопросы · '+diff,'diff'),0);
            filters.value='diff';
          }
          output.append(control('Результат',filters),grid,info);
          function render() {
            explanation?.abort();
            info.replaceChildren();
            const shown=rows.filter(r=>!filters.value || (filters.value==='diff'?r.status!=='same':r.status===filters.value));
            const table=node('table',null,'lib-diff');
            const tr=table.createTHead().insertRow();
            for(const h of ['Артикул','Версия 1','Версия 2','Изменение']) tr.append(node('th',h));
            const tbody=table.createTBody();
            const moreRows=button('Ещё строки',append,'button');
            grid.replaceChildren(table,moreRows);
            let start=0;
            function append() {
              for(const r of shown.slice(start,start+75)) {
                const line=tbody.insertRow();
                const name=node('th',r.sku);
                name.append(node('small',r.field));
                line.append(name);
                [r.before,r.after].forEach((cell,i)=>{
                  const td=line.insertCell();
                  if(!cell) {td.textContent='—';return;}
                  const link=button(cell.value || 'Пусто',()=>jump(i,cell,link),'lib-link lib-cell');
                  link.append(node('small',cell.ref+' ↗'));
                  td.append(link);
                });
                const mark=node('span',statuses[r.status],'lib-mark');
                mark.dataset.status=r.status;
                line.insertCell().append(mark);
              }
              start+=75;
              moreRows.hidden=start>=shown.length;
            }
            append();
            if(!shown.length) grid.replaceChildren(node('p','На выбранных листах нет позиций.'));
            const explainable=shown.filter(r=>['changed','added','removed','currency'].includes(r.status));
            const changes=explainable.slice(0,25).map(r=>({sku:r.sku,field:r.field,status:r.status,
              before:r.before?.value??null,after:r.after?.value??null}));
            if(!changes.length) return;
            if(changes.some(r=>Object.values(r).some(v=>v?.length>180))) {
              info.append(node('small','Значения длиннее 180 знаков нельзя передать Hermes.'));return;
            }
            const help=node('div',null,'lib-help'), answer=feedback();
            const ask=button('Объяснить с Hermes',async()=>{
              const task=explanation=new AbortController();
              ask.disabled=true;
              stop.hidden=false;
              answer.textContent='Hermes изучает различия…';
              try {
                const result=await post('file-library/explain',{changes},task.signal);
                if(!task.signal.aborted && valid()) answer.textContent=result.text;
              } catch(error) {
                if(valid() && !task.signal.aborted) answer.textContent=error.status===503?'Hermes не подключён.':'Не удалось получить объяснение. Сравнение сохранено на экране.';
              } finally {
                if(explanation===task) {ask.disabled=false;stop.hidden=true;}
              }
            },'button');
            const stop=button('Остановить',()=>{
              explanation.abort();
              answer.textContent='';ask.disabled=false;stop.hidden=true;
            });
            stop.hidden=true;
            help.append(ask,stop,node('small','По нажатию Hermes получит артикулы, поля и значения '+
              (explainable.length>25?'первых 25 из '+explainable.length:'из '+changes.length)+
              ' различий по фильтру. Дубли и неоднозначные строки исключены.'),answer);
            info.append(help);
            output.insertBefore(info,grid);
          }
          filters.onchange=render;
          render();
        } catch(error) {
          if(valid()) note.textContent=failure(error);
        }
      }
      swap.disabled=false;
      for(const s of selectors) s.onchange=calculate;
      calculate();
    }
  }
  return {open,reset};
}

function failure(error) {
  return /^[А-ЯЁ]/.test(error.message)?error.message:'Не удалось прочитать XLSX. Проверьте файл и повторите попытку.';
}

// Keep original spreadsheet coordinates. Only paint a small window at the source.
function cellContext(matrix,ref) {
  const [,letters,n]=/^([A-Z]+)(\d+)$/.exec(ref);
  const x=[...letters].reduce((i,c)=>i*26+c.charCodeAt(0)-64,0)-1;
  const y=Number(n)-1;
  const col=i=>(i<26?'':col(Math.floor(i/26)-1))+String.fromCharCode(65+i%26);
  const table=node('table',null,'lib-sheet');
  const positions=[-1];
  for(let j=Math.max(0,y-2);j<=Math.min(matrix.length-1,y+2);j++) positions.push(j);
  for(const j of positions) {
    const line=table.insertRow();
    const header=j===-1;
    line.append(node('th',header?'':String(j+1)));
    for(let i=Math.max(0,x-1);i<=x+1;i++) {
      const cell=node(header?'th':'td',header?col(i):matrix[j]?.[i]??'');
      if(!header && j===y && i===x) cell.className='lib-active';
      line.append(cell);
    }
  }
  return table;
}
