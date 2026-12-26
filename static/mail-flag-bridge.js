'use strict';

// The task index and the personal index stay separate. Only this authenticated
// browser combines private notes with a flagged message, never a search API.
(() => {
  if (!document.querySelector('meta[name="mail-personal"]')) return;
  const byId=id=>document.getElementById(id);
  const storageKey='mail.flagTasks.v1';
  const base='/api/workspace/flag-tasks';
  const tab=document.createElement('button');
  tab.type='button';
  tab.dataset.settingsNav='flagTasks';
  tab.setAttribute('role','tab');
  tab.innerHTML='<span data-icon="check"></span>Задачи';
  document.querySelector('[data-settings-nav="tabs"]').after(tab);
  const settings=document.createElement('section');
  settings.hidden=true;
  settings.dataset.settingsSection='flagTasks';
  settings.innerHTML=`
    <h3>Задачи по флагам</h3>
    <label class="settings-row">Представление
      <select name="mode"><option value="list">Список</option><option value="board">Доска</option></select>
    </label>
    <label class="settings-row">Сортировка
      <select name="sort">
        <option value="new">Сначала новые</option><option value="old">Сначала старые</option>
        <option value="sender">По отправителю</option><option value="activity">По активности переписки</option>
      </select>
    </label>
    <label class="settings-row">Группировать по перепискам<input name="group" type="checkbox"></label>
    <label class="settings-row">Предпросмотр заметок<input name="preview" type="checkbox"></label>
    <p class="settings-status" role="status"></p>`;
  document.querySelector('[data-settings-section="tabs"]').after(settings);
  const fields=settings.querySelectorAll('input,select');
  const status=settings.querySelector('[role=status]');
  function reflect(value) {
    for (const el of fields) {
      const v=value?.[el.name];
      if (el.type==='checkbox') el.checked=typeof v==='boolean' ? v : el.name==='preview';
      else el.value=[...el.options].some(o=>o.value===v) ? v : el.options[0].value;
    }
  }
  try {reflect(JSON.parse(localStorage.getItem(storageKey)));} catch {reflect(null);}
  window.addEventListener('flag-task-preferences',e=>reflect(e.detail));
  settings.addEventListener('change',()=>{
    const detail=Object.fromEntries([...fields].map(el=>[el.name,el.type==='checkbox' ? el.checked : el.value]));
    try {
      localStorage.setItem(storageKey,JSON.stringify(detail));
      status.textContent='Сохранено в этом браузере.';
    } catch { status.textContent='Изменения действуют до перезагрузки.'; }
    window.dispatchEvent(new CustomEvent('flag-task-settings',{detail}));
  });

  window.attachFlagTasks=host=>{
    const button=byId('flagTasksOpen');
    const counter=byId('flagTasksCount');
    const desktop=matchMedia('(min-width:1001px)');
    let epoch=0,seq=0,timer,personalTimer;
    const valid=(item,value)=>item && ['todo','in_progress','done',null].includes(value);
    function count(n) {
      if (!Number.isSafeInteger(n) || n<0) return;
      seq++;
      counter.hidden=!n;
      counter.textContent=String(n);
    }
    function refresh(now=false) {
      clearTimeout(timer);
      timer=setTimeout(async()=>{
        if (document.hidden) return;
        if (tasks.isOpen()) return tasks.refresh();
        const stamp=++seq;
        try {
          const data=await host.json(base+'/count',{cache:'no-store'});
          if (stamp===seq) count(data.active);
        } catch { if (stamp===seq) counter.hidden=true; }
      },now?0:450);
    }
    async function load() {
      const stamp=epoch;
      await host.planner?.refresh();
      const [data]=await Promise.all([host.json(base,{cache:'no-store'}),host.personal.ensure()]);
      if (stamp!==epoch) return [];
      const groups=new Map();
      return data.items.map(({thread_ids,...item})=>{
        const members=data.thread_members?.[item.thread_key]||thread_ids||[];
        return {...item,...host.planner?.fields(item),thread_count:members.length,...host.personal.taskInfo(item,groups,members)};
      });
    }
    async function change(item,follow_up) {
      const stamp=epoch;
      if (!valid(item,follow_up)) throw Error('Invalid flag');
      const {archive_id,folder,uid_validity,uid,key}=item;
      const path=archive_id ? '/api/emails/'+archive_id+'/follow-up' : base;
      const payload=archive_id ? {follow_up} : {key,folder,uid_validity,uid,follow_up};
      const saved=await host.json(path,{method:'PATCH',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(payload)});
      if (stamp!==epoch || saved.follow_up!==follow_up || (archive_id && saved.id!==archive_id)) throw Error('Invalid result');
      host.changed(item,follow_up);
      if (!tasks.isOpen()) refresh();
    }
    function close() {
      tasks.close();
      button.setAttribute('aria-pressed','false');
    }
    function open() {
      host.personal.closeNotes();
      button.setAttribute('aria-pressed','true');
      tasks.open();
    }
    // On phones the single task replaces the usual list destination. Keep
    // the original button for search, which activates it programmatically.
    const toList=document.querySelector('.pane-nav [data-pane-target=list]');
    const phoneBack=document.createElement('button');
    phoneBack.type='button';
    phoneBack.id='taskPhoneBack';
    phoneBack.className='tab';
    phoneBack.textContent='← К задачам';
    phoneBack.addEventListener('click',open);
    toList.after(phoneBack);
    const tasks=window.createFlagTasks({
      load,change,count,loadLetter:host.loadLetter,
      saveDate:(row,changes)=>host.planner.date(row,changes),
      saveWait:(row,changes)=>host.planner.wait(row.wait,changes),
      async repeat(row) {
        if (!await host.repeat(row.wait.message_id)) throw Error('Draft unavailable');
        close();
      },
      back(){
        close();
        if (phoneBack.getClientRects().length) toList.click();
        else button.focus({preventScroll:true});
      },
      async openMail(item,notes,fullThread) {
        const split=desktop.matches && desk.dataset.mode==='list';
        if (!split) close();
        try {await host.openMail(item,notes,fullThread);}
        catch (e) { if (!split) open(); throw e; }
      }
    });
    const desk=byId('flagTasks');
    byId('listDivider').before(desk);
    button.hidden=false;
    button.addEventListener('click',()=>tasks.isOpen()?close():open());
    document.addEventListener('click',event=>{
      if (!tasks.isOpen() || desk.contains(event.target) || button.contains(event.target)) return;
      if (event.target.closest('.sidebar [data-folder],.sidebar [data-server-folder],.sidebar [data-agent-folder],#search,#toggleFolderSearch,.workspace-source')) close();
    },true);
    document.addEventListener('visibilitychange',()=>{if (!document.hidden) refresh();});
    function render(t) {
      const line=byId('reader').querySelector('.reader-title-line');
      if (!line || !t?.taskEntry) return;
      line.toggleAttribute('data-task-preview',!!t.taskPreview);
      if (line.querySelector('[data-return-tasks]')) return;
      const back=document.createElement('button');
      back.type='button';
      back.className='tab';
      back.dataset.returnTasks='';
      back.textContent='← К задачам';
      back.addEventListener('click',open);
      line.prepend(back);
    }
    function reset() {
      epoch++;seq++;
      clearTimeout(timer);
      clearTimeout(personalTimer);
      counter.textContent='';
      counter.hidden=true;
      button.setAttribute('aria-pressed','false');
      tasks.reset();
    }
    function notesChanged() {
      clearTimeout(personalTimer);
      if (tasks.isOpen()) personalTimer=setTimeout(()=>{if(tasks.isOpen()) tasks.refresh();},300);
    }
    document.querySelector('.session-logout')?.addEventListener('submit',reset);
    refresh(true);
    return {refresh,render,reset,notesChanged};
  };
})();
