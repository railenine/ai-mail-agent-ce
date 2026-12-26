// D8. All text from messages, signatures and the model is rendered as text.
const node=(tag,text,cls)=>{
  const el=document.createElement(tag);
  if(text!=null) el.textContent=text;
  if(cls) el.className=cls;
  return el;
};
const button=(text,action,cls='cd-link')=>{
  const b=node('button',text,cls);
  b.type='button';
  b.addEventListener('click',action);
  return b;
};
const input=(name,placeholder,length=160)=>{
  const field=node('input');
  field.name=name;
  field.ariaLabel=field.placeholder=placeholder;
  field.maxLength=length;
  return field;
};
const date=new Intl.DateTimeFormat('ru',{dateStyle:'medium',timeStyle:'short'});
const stamp=v=>v?date.format(new Date(v)):'';
const folder=name=>name==='INBOX'?'Входящие':name;
const taskNames={todo:'К исполнению',in_progress:'В процессе',done:'Завершено'};
const status=text=>{
  const el=node('div',text,'cd-status');
  el.setAttribute('role','status');
  return el;
};
const small=text=>node('small',text);
const errors={404:'Источник больше не доступен.',409:'Данные изменились. Обновите раздел.',
  422:'Проверьте значения полей.',429:'Hermes занят. Повторите позже.',503:'Сервис временно недоступен.'};
const problem=e=>errors[e.status] || 'Не удалось загрузить данные. Попробуйте ещё раз.';

function batch(box,items,render,empty) {
  if(!items.length) {box.append(status(empty));return;}
  let offset=0;
  const more=button('Показать ещё',append,'button');
  function append() {
    more.remove();
    for(const item of items.slice(offset,offset+30)) box.append(render(item));
    offset+=30;
    if(items.length>offset) box.append(more);
  }
  append();
}

export function createDirectory(host) {
  const panel=node('dialog'), title=node('h2'), body=node('div',null,'cd-body');
  panel.id='mailDirectory';
  title.id='cd-title';
  panel.setAttribute('aria-labelledby',title.id);
  const header=node('header',null,'dialog-heading');
  const close=button('',reset,'dialog-close');
  close.ariaLabel='Закрыть';
  close.innerHTML=host.icon('dismiss');
  header.append(title,close);panel.append(header,body);
  document.body.append(panel);
  const back=node('div',null,'lib-back');
  const exit=button('',reset,'dialog-close');
  exit.innerHTML=host.icon('dismiss');
  exit.ariaLabel='Закрыть возврат';
  const restore=button('← Назад',()=>resume(),'lib-return button');
  back.append(restore,exit);
  let page,account,previous=[],scroll,focused;
  function reset() {
    page?.cancel.abort();
    page=null;
    previous=[];
    back.remove();
    panel.close();
    body.replaceChildren();
    title.textContent='';
    focused=null;
  }
  panel.addEventListener('cancel',e=>{e.preventDefault();reset();});
  window.addEventListener('pagehide',reset);
  function suspend() {
    scroll=body.scrollTop;focused=document.activeElement;panel.close();
  }
  function resume() {
    if(!page || account!==host.owner()) return reset();
    back.remove();
    if(!panel.open) panel.showModal();
    body.scrollTop=scroll;
    focused?.focus({preventScroll:true});
  }
  function source(item,label='К письму ↗') {
    return button(label,()=>{
      suspend();
      restore.textContent='← '+(page.route.project?'К проекту':'К контакту');
      document.body.append(back);
      host.openMessage(item);
    },'cd-link cd-source');
  }
  function row(m,task=false) {
    const article=node('article');
    const text=node('div');
    text.append(source(m,m.subject || 'Без темы'),small([m.sender,folder(m.folder),stamp(m.date)].filter(Boolean).join(' · ')));
    article.append(text);
    if(task && taskNames[m.status]) {
      const badge=node('span',taskNames[m.status],'cd-badge');
      badge.dataset.state=m.status;
      article.append(badge);
    }
    return article;
  }
  function person(c) {
    const b=button('',()=>navigate({email:c.email}),'cd-person');
    const avatar=node('span',(c.name||c.email).slice(0,1).toUpperCase(),'cd-avatar');
    const lines=node('span');
    lines.append(node('strong',c.name||c.email));
    if(c.name) lines.append(small(c.email));
    b.append(avatar,lines);
    return b;
  }
  function open(section,email) {
    reset();account=host.owner();
    panel.showModal();
    if(email) previous=[{section:'contacts'}];
    navigate(email?{email}:{section},true);
  }
  function navigate(route,replace=false) {
    if(account!==host.owner()) return reset();
    if(page && !replace) previous.push(page.route);
    page?.cancel.abort();
    const p=page={route,cancel:new AbortController()};
    const valid=()=>p===page && account===host.owner();
    const request=(path,data,signal=p.cancel.signal)=>host.json('/api/workspace/'+path,{
      signal,cache:'no-store',...(data===undefined?{}:{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
    });
    const main=node('section');
    title.textContent=route.project?'Проект':route.email?'Карточка контакта':route.section==='contacts'?'Контакты':'Проекты';
    const reload=()=>navigate(route,true);
    const bar=node('div',null,'cd-bar');
    if(previous.length) {
      const prev=previous.at(-1);
      const label=prev.email?'К контакту':prev.project?'К проекту':prev.section==='contacts'?'Контакты':'Все проекты';
      bar.append(button('← '+label,()=>navigate(previous.pop(),true)));
    } else {
      const contacts=route.section==='contacts';
      bar.append(button(contacts?'Проекты ↗':'Контакты ↗',()=>navigate({section:contacts?'projects':'contacts'},true)));
    }
    bar.append(button('Обновить',reload));
    body.replaceChildren(bar,main);
    body.scrollTop=0;
    title.tabIndex=-1;title.focus({preventScroll:true});
    const post=async(path,data,trigger,notice,done)=>{
      if(p.busy) return;
      p.busy=true;trigger.disabled=true;
      notice.textContent='Сохраняем…';
      try {
        const updated=await request(path,data);
        if(valid()) done(updated);
      } catch(e) {
        if(valid()) notice.textContent=problem(e);
      } finally {p.busy=false;trigger.disabled=false;}
    };
    function search(placeholder,endpoint,render) {
      const box=node('div','', 'cd-search'), field=input('q',placeholder,256);
      field.type='search';field.autocomplete='off';
      const results=node('div'), prompt=status(''), next=button('Ещё ветки',()=>run(true),'button');
      next.hidden=true;
      let timer,active,offset;
      async function run(more=false) {
        if(!valid()) return;
        active?.abort();
        const run=active=new AbortController();
        const signal=AbortSignal.any([run.signal,p.cancel.signal]);
        if(!more) {results.replaceChildren();offset=0;}
        next.hidden=true;
        prompt.textContent='Ищем…';
        try {
          const data=await request(endpoint,{q:field.value.trim(),...(endpoint==='projects/search'?{offset}:{})},signal);
          if(signal.aborted || !valid()) return;
          for(const item of data.items) results.append(render(item));
          offset+=data.items.length;
          next.hidden=!data.more || !data.items.length;
          prompt.textContent=!offset?'Ничего не найдено':endpoint==='contacts/search' && offset===30?'Первые 30 контактов. Уточните поиск.':'';
        } catch(e) {if(!signal.aborted) prompt.textContent=problem(e);}
      }
      field.oninput=()=>{
        clearTimeout(timer);active?.abort();results.replaceChildren();next.hidden=true;
        timer=setTimeout(()=>run(),300);
      };
      box.append(field,prompt,results,next);run();
      return box;
    }
    function projects(items) {
      const form=node('form',null,'cd-inline'), field=input('name','Название проекта');
      const create=node('button','Создать проект','button primary');
      field.required=true;
      const msg=status('');
      form.append(field,create);
      form.onsubmit=e=>{
        e.preventDefault();
        if(field.value.trim()) post('projects/save',{name:field.value.trim()},create,msg,item=>navigate({project:item.id}));
      };
      main.replaceChildren(form,msg);
      batch(main,items,item=>{
        const link=button(item.name,()=>navigate({project:item.id}),'cd-person');
        const icon=node('span',null,'cd-avatar');icon.innerHTML=host.icon('folder');
        link.prepend(icon);
        link.append(small('Веток · '+item.count));
        return link;
      },'Создайте первый проект, чтобы собрать переписки из разных папок.');
    }
    async function init() {
      main.append(status('Загружаем…'));
      try {
        if(route.section==='contacts') {
          main.replaceChildren(search('Имя или адрес','contacts/search',person));
          if(innerWidth>700) main.querySelector('input').focus();
        } else if(route.section==='projects') {
          const data=await request('projects');
          if(valid()) projects(data.items);
        } else if(route.email) {
          const card=await request('contacts/detail',{email:route.email});
          if(valid()) contact(card);
        } else {
          const project=await request('projects/detail',{id:route.project});
          if(valid()) showProject(project);
        }
      } catch(e) {if(valid()) main.replaceChildren(status(problem(e)),button('Повторить',reload));}
    }
    function contact(c) {
      const intro=node('div',null,'cd-intro');
      intro.append(node('h3',c.name||c.email),node('span',c.email),small('Последний контакт · '+stamp(c.last_contact)));
      const profile=node('details',null,'cd-profile');
      const names={company:'Компания',role:'Должность или роль',timezone:'Часовой пояс'};
      const saved=Object.keys(names).map(k=>c[k]).filter(Boolean);
      profile.open=!saved.length;
      profile.append(node('summary',saved.join(' · ') || 'Сведения о контакте'));
      const form=node('form'), fields={};
      const msg=status(''), submit=node('button','Сохранить','button primary');
      for(const [key,name] of Object.entries(names)) {
        const field=fields[key]=input(key,name,key==='timezone'?100:160);
        field.value=c[key];
        const label=node('label',name);label.append(field);form.append(label);
      }
      const s=c.suggestion;
      if(s && Object.keys(names).some(k=>s[k] && s[k]!==c[k])) {
        const suggestion=node('div',null,'cd-card');
        suggestion.append(node('strong','Из подписи · требуется подтверждение'),node('blockquote',s.quote),
          source(c.messages.find(m=>m.id===s.id) || {id:s.id},'Источник ↗'),
          button('Подставить в поля',()=>{
            for(const k of Object.keys(names)) if(s[k]) fields[k].value=s[k];
            msg.textContent='Проверьте значения и нажмите «Сохранить».';
          },'cd-link cd-fill'));
        profile.append(suggestion);
      }
      form.append(submit,msg);
      form.onsubmit=e=>{
        e.preventDefault();
        const data={email:c.email,version:c.version,...Object.fromEntries(new FormData(form))};
        post('contacts/save',data,submit,msg,updated=>contact(updated));
      };
      profile.append(form);
      main.replaceChildren(intro,profile);
      if(c.partial) main.append(status('Показана последняя часть переписки с контактом.'));
      const tasks=c.messages.filter(m=>taskNames[m.status]);
      sections(c.messages.map(m=>m.id),{
        'Переписка':box=>batch(box,c.messages,m=>row(m),'Нет писем'),
        'Задачи':box=>batch(box,tasks,m=>row(m,true),'Нет задач с флагами'),
        'Проекты':async(box,ids,signal)=>{
          const {items}=await request('projects/related',{ids},signal);
          batch(box,items,item=>button(item.name,()=>navigate({project:item.id}),'cd-person'),'В проектах нет переписки с этим контактом.');
        }
      },c.name||c.email,c.partial);
    }
    function showProject(project) {
      const {id,version,threads,tasks,participants,ids}=project;
      const msg=status(''), intro=node('div',null,'cd-intro');
      const heading=node('h3',project.name);
      const edit=node('form',null,'cd-inline'), field=input('name','Название проекта');
      field.required=true;field.value=project.name;
      const save=node('button','Сохранить','button primary');
      const rename=button('Переименовать',()=>{edit.hidden=false;rename.hidden=true;field.focus();});
      edit.append(field,save,button('Отмена',()=>{edit.hidden=true;rename.hidden=false;field.value=project.name;}));
      edit.hidden=true;
      intro.append(heading,rename,small('Веток · '+threads.length+'   /   Писем · '+ids.length+'   /   Задач · '+tasks.length));
      main.replaceChildren(intro,edit,msg);
      function update(change,trigger) {
        post('projects/save',{id,version,...change},trigger,msg,()=>{
          route.tab='Ветки';reload();
        });
      }
      edit.onsubmit=e=>{e.preventDefault();if(field.value.trim()) update({name:field.value.trim()},save);};
      if(project.partial) main.append(status('Часть писем недоступна или превышен лимит. Показаны доступные данные.'));
      const members=new Set(ids);
      function add(item,label) {
        const b=button(label,()=>update({add:item.id,folder_path:item.folder_path||undefined,agent_folder_id:item.agent_folder_id},b),'button cd-add');
        b.disabled=members.has(item.id);
        if(b.disabled) b.textContent='В проекте';
        return b;
      }
      function links(box) {
        box.append(small('Письма остаются в исходных папках. Новые ответы входят в проект вместе с веткой.'));
        const active=host.active();
        if(active && !members.has(active.id)) {
          const line=node('article');
          line.append(node('div',active.subject||'Открытая переписка'),add(active,'Добавить открытую'));
          box.append(line);
        }
        const picker=node('details',null,'cd-picker');
        picker.append(node('summary','Добавить переписку из архива'));
        picker.ontoggle=()=>{
          if(!picker.open || picker.children.length>1) return;
          picker.append(search('Тема или отправитель','projects/search',item=>{
            const line=row(item);
            line.append(add(item,'Добавить'));
            return line;
          }));
        };
        box.append(picker);
        batch(box,threads,item=>{
          const line=item.unavailable?node('article','Источник недоступен'):row(item);
          if(!item.unavailable) line.firstChild.append(small('Писем · '+item.ids.length));
          const remove=button('Исключить',()=>{
            const confirm=button('Убрать из проекта',()=>update({remove:item.id},confirm),'button cd-remove');
            const actions=node('div',null,'cd-actions');
            actions.append(confirm,button('Отмена',()=>actions.replaceWith(remove)));
            remove.replaceWith(actions);confirm.focus();
          },'cd-link cd-remove');
          line.append(remove);
          return line;
        },'Пока нет веток. Выберите переписку в архиве.');
      }
      const conversation={turns:[],draft:''};
      sections(ids,{
        'Ветки':links,
        'Задачи':box=>batch(box,tasks,m=>row(m,true),'В письмах проекта нет задач с флагами.'),
        'Участники':box=>batch(box,participants,person,'Нет доступных участников.')
      },project.name,project.partial,project,conversation);
    }
    function sections(ids,tabs,label,partial,project,conversation) {
      const nav=node('div',null,'cd-tabs'), content=node('div',null,'cd-content');
      nav.setAttribute('role','group');nav.ariaLabel='Разделы';
      let active;
      tabs['Файлы']=()=>{
        if(!ids.length) {content.append(status('Нет доступных писем.'));return;}
        suspend();
        host.openLibrary({ids,partial,label,returnTo:()=>{
          if(!valid()) return;
          resume();
          activate(route.tab);
        }});
      };
      tabs['Заметки']=async(box,ids,signal)=>{
        const data=await request('personal',undefined,signal);
        const members=new Set(ids);
        const notes=data.items.filter(n=>n.kind==='note' && n.ids.some(id=>members.has(id)));
        batch(box,notes,note=>{
          const card=node('div',null,'cd-card');
          const origin={id:note.ids.find(id=>members.has(id)),subject:note.subject};
          card.append(small(note.scope==='thread'?'К переписке':'К письму'),node('p',note.text),
            source(origin,note.subject||'Открыть источник ↗'));
          if(project) card.append(button('Передать в Hermes…',()=>{
            const confirm=node('div',null,'cd-share');
            confirm.append(node('p','Передать эту заметку с ближайшим вопросом по проекту «'+label+'»?'),
              node('blockquote',note.text),button('Подтвердить',()=>{
                conversation.note=note;activate('Hermes');
              },'button primary'),button('Отмена',()=>activate('Заметки')));
            box.replaceChildren(confirm);
          },'cd-link cd-send-note'));
          return card;
        },'Нет личных заметок к этим письмам или веткам.');
      };
      if(project) tabs.Hermes=(box,_,signal)=>chat(box,project,conversation,signal);
      const keys=Object.keys(tabs);
      for(const name of keys) {
        const b=button(name,()=>activate(name),'cd-tab');
        b.dataset.section=name;
        nav.append(b);
      }
      main.append(nav,content);
      async function activate(name) {
        if(!valid()) return;
        if(name==='Файлы') {
          if(ids.length) {tabs[name]();return;}
        }
        active?.abort();
        active=new AbortController();
        const signal=AbortSignal.any([p.cancel.signal,active.signal]);
        if(name!=='Файлы') route.tab=name;
        for(const b of nav.children) b.setAttribute('aria-pressed',String(b.dataset.section===name));
        const box=node('div');
        content.replaceChildren(box);
        if(name==='Заметки' || name==='Проекты') box.append(status('Загружаем…'));
        const pending=box.firstChild;
        try {await tabs[name](box,ids,signal);}
        catch(e) {if(!signal.aborted) box.replaceChildren(status(problem(e)));}
        finally {pending?.remove();}
      }
      activate(keys.includes(route.tab)?route.tab:keys[0]);
    }

    function chat(box,project,conversation,signal) {
      const bounds=node('details',null,'cd-scope');
      bounds.append(node('summary','Только проект «'+project.name+'» · веток '+project.threads.length));
      for(const t of project.threads) if(!t.unavailable) bounds.append(source(t,t.subject||'Без темы'));
      bounds.append(small('До 128 писем и трёх предыдущих вопросов этого чата. Вложения и личные заметки не передаются автоматически.'));
      box.append(bounds);
      if(!project.ids.length) {box.append(status('Сначала добавьте переписку.'));return;}
      const log=node('div'), shared=node('div'), form=node('form',null,'cd-ask'), msg=status('');
      const question=input('question','Вопрос по проекту',2000);
      question.required=true;
      question.value=conversation.draft;
      question.oninput=()=>{conversation.draft=question.value;};
      const submit=node('button','Спросить Hermes','button primary');
      const stop=button('Остановить',()=>{task?.abort();msg.textContent='Запрос остановлен.';},'button');
      stop.hidden=true;
      form.append(question,submit,stop);
      box.append(log,shared,form,msg);
      function draw(turn) {
        const answer=node('div',null,'cd-card');
        answer.append(small('Вы'),node('p',turn.question));
        if(turn.shared) answer.append(small('С подтверждённой заметкой'));
        answer.append(node('strong','Hermes'),small('Использовано писем · '+turn.count+(turn.partial?' · неполный контекст':'')));
        if(!turn.items.length) answer.append(node('p',turn.unverified?'Не удалось подтвердить выводы цитатами.':'В переданных письмах нет подтверждённого ответа.'));
        for(const item of turn.items) {
          answer.append(node('p',item.text));
          for(const s of item.sources) {
            answer.append(node('blockquote',s.quote),source(s,[s.sender,stamp(s.date),'↗'].join(' · ')));
          }
        }
        if(turn.unverified && turn.items.length) answer.append(small('Часть выводов скрыта из-за неподтверждённых источников.'));
        log.append(answer);
      }
      for(const turn of conversation.turns) draw(turn);
      if(conversation.note) shared.append(small('С ближайшим вопросом будет передана заметка'),
        node('blockquote',conversation.note.text),button('Не передавать',()=>{conversation.note=null;shared.replaceChildren();}));
      let task;
      form.onsubmit=async e=>{
        e.preventDefault();
        const value=question.value.trim();
        if(!value || task || !valid()) return;
        task=new AbortController();
        const abort=AbortSignal.any([signal,task.signal]);
        const note=conversation.note;
        const previous=conversation.turns.slice(-3).map(t=>t.question);
        const payload={id:project.id,revision:project.revision,question:value,previous,
          note:note?{id:note.id,version:note.version}:undefined};
        submit.hidden=true;stop.hidden=false;question.disabled=true;
        shared.replaceChildren();conversation.note=null;
        msg.textContent='Hermes проверяет письма проекта…';
        msg.classList.add('cd-busy');
        try {
          const data=await request('projects/ask',payload,abort);
          if(abort.aborted || !valid()) return;
          const turn={...data,question:value,shared:!!note};
          conversation.turns.push(turn);draw(turn);
          conversation.draft=question.value=msg.textContent='';
          log.lastChild.scrollIntoView({block:'nearest'});
        } catch(e) {
          if(!abort.aborted) msg.textContent=e.status===422?'В доступных письмах нет текста для разбора.':problem(e);
        } finally {
          submit.hidden=false;stop.hidden=true;question.disabled=false;task=null;
          msg.classList.remove('cd-busy');
        }
      };
    }
    init();
  }
  return {open,reset};
}
