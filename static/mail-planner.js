'use strict';

// Schedules belong to the authenticated workspace. Store no addresses, subjects
// or message bodies in browser storage, only opaque reminder acknowledgements.
window.createMailPlanner=function createMailPlanner(host) {
  if (!document.querySelector('meta[name="mail-planner"]')) return null;
  const api='/api/workspace/followup';
  const scope=document.querySelector('meta[name="mail-draft-scope"]')?.content;
  const el=(name,label,cls='')=>{
    const e=document.createElement(name);
    if (cls) e.className=cls;
    if (label) e.textContent=label;
    return e;
  };
  function button(label,click,cls='button') {
    const b=el('button',label,cls);
    b.type='button';
    b.addEventListener('click',click);
    return b;
  }
  const clock='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
  const bell='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 6-2 7-3 9h18c-1-2-3-3-3-9ZM10 21h4"/></svg>';
  const bellOff='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 3l18 18M9 3a6 6 0 0 1 9 5c0 2.7.4 4.5 1 6M6 7c-.2 6-2 8-3 10h14m-7 4h4"/></svg>';
  const opener=button('',()=>overview(),'folder');
  opener.id='mailReminders';
  opener.hidden=true;
  document.getElementById('flagTasksOpen').after(opener);
  const dialog=el('dialog',null,'planner-modal');
  dialog.setAttribute('aria-labelledby','planner-title');
  dialog.id='plannerDialog';
  document.body.append(dialog);
  dialog.addEventListener('keydown',e=>e.stopPropagation());
  const fmt=value=>new Date(value).toLocaleString('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  const displayDay=day=>new Date(day+'T12:00Z').toLocaleDateString('ru-RU',{timeZone:'UTC',day:'numeric',month:'short',year:'numeric'});
  const calendars=new Map();
  function day(zone) {
    if (!calendars.has(zone)) {
      const options={year:'numeric',month:'2-digit',day:'2-digit'};
      try {calendars.set(zone,new Intl.DateTimeFormat('sv-SE',{...options,timeZone:zone}));}
      catch {calendars.set(zone,new Intl.DateTimeFormat('sv-SE',options));}
    }
    return calendars.get(zone).format(Date.now());
  }
  const local=value=>{
    const d=new Date(value);
    return new Date(+d-d.getTimezoneOffset()*60000).toISOString().slice(0,16);
  };
  const id=ref=>ref.archive_id ? 'a'+ref.archive_id : JSON.stringify([ref.folder,ref.uid_validity,ref.uid]);
  const target=r=>r.archive_id ? {archive_id:r.archive_id} : {folder:r.folder,uid_validity:r.uid_validity,uid:r.uid};
  const source=r=>r.archive_id ? target(r) : r.live_keys[0];
  const byKey=new Map(), quiet=new Map(), seen=new Set(), delivered=new Set();
  let active=false,owner,seq=0,epoch=0,items=[],pending=[],inFlight,signature='',hiddenSet='';
  const get=ref=>byKey.get(id(ref));
  const fields=r=>{
    const p=get(r);
    return p ? {due_date:p.due_date,remind_at:p.remind_at,timezone:p.timezone,wait:p.wait} : {};
  };
  function reset() {
    active=false; owner=undefined; seq++; epoch++;
    byKey.clear(); quiet.clear(); delivered.clear(); items=[]; pending=[]; signature=hiddenSet=''; inFlight=null;
    dialog.close(); dialog.replaceChildren(); opener.hidden=true;
    document.querySelectorAll('[data-planner-action],[data-planner-wait]').forEach(n=>n.remove());
  }
  function account(value) {
    if (active && value===owner) return;
    reset(); active=true;owner=value;
    void refresh();
  }
  function refresh(force=false) {
    if (!active) return Promise.resolve();
    if (inFlight && !force) return inFlight;
    const token=++seq;
    inFlight=host.json(api,{cache:'no-store'}).then(data=>{
      if (token!==seq || !Array.isArray(data.items)) return;
      const next=JSON.stringify(data);
      if (signature!==next) {
        signature=next; items=data.items;pending=data.pending||[];
        byKey.clear(); quiet.clear();
        for (const p of items) {
          if (p.quiet_thread) {
            quiet.set(id(source(p)),p);
            for (const eid of p.quiet_ids||[]) quiet.set('a'+eid,p);
            for (const loc of p.quiet_keys||[]) quiet.set(id(loc),p);
          }
          if (p.archive_id) byKey.set(id(p),p);
          for (const loc of p.live_keys) byKey.set(id(loc),p);
        }
        render(host.current());
      }
      tick();
    }).catch(()=>{
      if (seq===token && !signature) {
        opener.hidden=false;
        opener.textContent='Напоминания · повторить';
      }
    }).finally(()=>{if (seq===token) inFlight=null;});
    return inFlight;
  }
  const post=(path,body,method='POST')=>host.json(api+path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  async function save(change) {
    const stamp=epoch;
    const result=await post('',change,'PATCH');
    if (stamp!==epoch) throw Error('Account changed');
    await refresh(true);
    return result;
  }
  const date=(r,change)=>save({action:'date',target:target(r),...change});
  const wait=(w,change)=>save({action:'wait',message_id:w.message_id,...change});
  function targets(row) {
    if (row.archived) return (row.localArchiveIds?.length?row.localArchiveIds:[row.archiveAnchor]).filter(Boolean).map(archive_id=>({archive_id}));
    if (!row.source?.uid_validity) return [];
    return row.source.uids?.split(',').map(Number).filter(Boolean).map(uid=>({
      folder:row.source.path,uid_validity:row.source.uid_validity,uid
    }))||[];
  }
  const sleeping=p=>p?.until && Date.parse(p.until)>Date.now();
  function visible(rows,filter) {
    if (!hiddenSet) return rows;
    return rows.filter(r=>{
      const refs=targets(r);
      if (!refs.length) return true;
      if (filter==='unread' && !r.archived && r.unreadUid)
        return !sleeping(get(refs.find(t=>t.uid===r.unreadUid)||refs[0]));
      const unread=filter==='unread' && r.unreadArchiveIds?.length ? new Set(r.unreadArchiveIds) : null;
      return refs.some(t=>(!unread || unread.has(t.archive_id)) && !sleeping(get(t)));
    });
  }
  const storage='mail.reminders.v1.'+scope;
  try { for (const key of JSON.parse(localStorage.getItem(storage)||'[]')) seen.add(key); } catch {}
  async function announce(p,event,label) {
    const stamp=epoch;
    const input=JSON.stringify([owner,event.startsWith('wait') ? p.wait.message_id : source(p),event]);
    if (delivered.has(input)) return;
    delivered.add(input);
    const key=crypto.subtle ? Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(input)))).join('.') : input;
    if (document.hidden || stamp!==epoch) {delivered.delete(input); return;}
    if (seen.has(key)) return;
    seen.add(key);
    if (crypto.subtle) try {localStorage.setItem(storage,JSON.stringify([...seen].slice(-256)));} catch {}
    if (!p.muted && !p.quiet && !p.quiet_thread) host.toast(label);
  }
  const activeWait=w=>w && !w.ended_at;
  const task=p=>p.follow_up && p.follow_up!=='done';
  const alertDue=p=>task(p) && (p.remind_at ? Date.parse(p.remind_at)<=Date.now() : p.due_date && p.due_date<=day(p.timezone));
  const waitDue=w=>activeWait(w) && w.remind_on<=day(w.timezone);
  function tick() {
    if (!active || document.hidden) return;
    const sleep=items.filter(sleeping).map(p=>id(source(p))).sort().join('|');
    if (sleep!==hiddenSet) {
      hiddenSet=sleep;
      host.renderList();
      host.reload();
      render(host.current());
    }
    const alerts=items.filter(p=>sleeping(p) || p.muted || p.quiet_thread || activeWait(p.wait) || task(p)&&p.due_date);
    opener.hidden=!alerts.length && !pending.length;
    const total=String(alerts.length+pending.length);
    if (opener.querySelector('.counter')?.textContent!==total) {
      opener.innerHTML=clock;
      opener.append('Напоминания',el('span',total,'counter'));
    }
    for (const p of items) {
      if (p.until && !sleeping(p) && Date.now()-Date.parse(p.until)<86400000)
        void announce(p,p.until,'Отложенное письмо вернулось в список');
      if (alertDue(p)) void announce(p,'due'+(p.remind_at||p.due_date),'Срок задачи · '+p.subject);
      if (waitDue(p.wait)) void announce(p,'wait'+p.wait.remind_on,'Ожидаю ответа от '+p.wait.recipient);
      if (p.wait?.reply_id && Date.now()-Date.parse(p.wait.ended_at)<86400000)
        void announce(p,'reply'+p.wait.ended_at,'Ответ получен · '+p.wait.recipient);
    }
    for (const w of pending) if (waitDue(w))
      void announce({wait:w},'wait'+w.remind_on,'Ожидаю ответа от '+w.recipient);
  }
  function show(title,...contents) {
    const h=el('h2',title);
    h.id='planner-title';
    const close=button('×',()=>dialog.close(),'dialog-close');
    close.setAttribute('aria-label','Закрыть');
    const header=el('header',null,'dialog-heading');
    header.append(h,close);
    const status=el('div',null,'planner-error');
    status.setAttribute('role','status');
    const form=el('div',null,'form');
    form.append(header,...contents,status);
    dialog.replaceChildren(form);
    if (!dialog.open) dialog.showModal();
  }
  async function change(payload,notice) {
    const stamp=epoch;
    try {
      await save(payload);
      if (stamp!==epoch) return;
      dialog.close();
      host.toast(notice);
      host.tasks();
    } catch {
      if (stamp!==epoch) return;
      const text='Не удалось сохранить. Обновите почту и повторите.';
      if (dialog.open) dialog.querySelector('.planner-error').textContent=text;
      else host.toast(text,'warning');
    }
  }
  function snooze(t) {
    const existing=get(t);
    const input=el('input');
    input.type='datetime-local'; input.required=true; input.name='until';
    input.value=local(sleeping(existing)?existing.until:Date.now()+3600000);
    input.addEventListener('input',()=>input.setCustomValidity(''));
    const label=el('label','Вернуть в список · '+Intl.DateTimeFormat().resolvedOptions().timeZone);
    label.append(input);
    const footer=el('footer');
    if (sleeping(existing)) footer.append(button('Вернуть сейчас',()=>change({action:'snooze',target:t,until:null},'Письмо возвращено')));
    footer.append(button('Отложить',()=>{
      const next=new Date(input.value);
      if (!(+next>Date.now()) || input.value!==local(next)) {
        input.setCustomValidity('Выберите существующее время в будущем.');
        input.reportValidity();
        return;
      }
      void change({action:'snooze',target:t,until:next.toISOString()},'Письмо отложено до '+fmt(next));
    },'button primary'));
    show('Отложить письмо',el('p','Письмо вернётся в список той же папки. Оно останется доступно в поиске и внутри переписки.'),label,footer);
    input.focus();
  }

  async function choose(list) {
    if (list.length===1) return snooze(list[0]);
    const choices=el('div',null,'planner-items');
    show('Какое письмо отложить?',choices);
    try {
      for (let i=0;i<list.length;i+=250) {
        const batch=list.slice(i,i+250);
        const info=await post('/choices',{targets:batch});
        if (!dialog.open || !choices.isConnected) return;
        batch.forEach((t,index)=>{
          const m=info.items[index];
          const label=m ? [m.sender,fmt(m.received_at),m.subject].join(' · ') :
            'Письмо №'+(t.uid||t.archive_id)+' · '+(t.folder||'Архив');
          choices.append(button(label,()=>snooze(t),'planner-row'));
        });
      }
    } catch {choices.append('Не удалось загрузить список. Можно отложить письмо из открытой переписки.');}
  }
  function mute(t) {
    const muted=!get(t)?.muted;
    void change({action:'mute',target:t,muted},muted?'Уведомления отключены':'Уведомления включены');
  }
  function options(row,add) {
    const list=targets(row);
    if (!list.length) return;
    const root=list.map(t=>quiet.get(id(t))).find(Boolean);
    const t=root ? source(root) : list.find(t=>t.archive_id ? t.archive_id===row.archiveAnchor : t.uid===row.shownUid)||list[0];
    add('snooze','Отложить до…',r=>choose(targets(r)));
    add('quiet',root?'Включить уведомления':'Отключить уведомления',()=>change({
      action:'quiet',target:t,origin_folder:row.source?.path,muted:!root
    },root?'Уведомления ветки включены':'Уведомления ветки отключены'));
  }
  function messageTarget(row,m) {
    if (!active || !m || m.trashed) return null;
    const archive_id=m.attachmentEmailId||m.archiveId;
    if (archive_id) return {archive_id};
    const folder=m.reportedFolder||row?.source?.path, uid=m.bodyUid, uid_validity=m.bodyEpoch||row?.source?.uid_validity;
    return folder && uid && uid_validity ? {folder,uid,uid_validity} : null;
  }

  const waitStates={
    waiting:['Ожидаю ответа','<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 3h14M5 21h14M7 3v4l10 10v4M17 3v4L7 17v4"/></svg>'],
    received:['Ответ получен','<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m4 12 5 5L20 6"/></svg>'],
    closed:['Ожидание завершено','<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12h8"/></svg>']
  };
  const waitState=w=>activeWait(w)?'waiting':w.reply_id?'received':'closed';
  function waitBadge(card,w) {
    const heading=card.querySelector(':scope > summary .msg-heading');
    if (!heading) return;
    let badge=heading.querySelector('[data-planner-wait]');
    if (!w) {badge?.remove();return;}
    if (!badge) {
      badge=button('',event=>{
        // Interacting with the badge must not expand the letter or mark it read.
        event.preventDefault();
        event.stopPropagation();
        const ref=messageTarget(host.current(),host.messageForCard(card));
        const latest=ref && get(ref);
        if (latest?.wait) overview(latest);
      },'mail-mark planner-wait');
      badge.setAttribute('aria-haspopup','dialog');
      heading.append(badge);
    }
    const state=waitState(w);
    const [label,icon]=waitStates[state];
    if (badge.dataset.plannerWait!==state) {
      badge.dataset.plannerWait=state;
      if (state==='received') badge.dataset.mark='done';
      else delete badge.dataset.mark;
      badge.innerHTML=icon;
      badge.append(el('span',label));
    }
    badge.title=[label,w.recipient,w.ended_at?fmt(w.ended_at):'Напомнить '+displayDay(w.remind_on)].join(' · ');
    badge.setAttribute('aria-label',badge.title);
  }

  function render(row) {
    if (!active || !row) return;
    for (const card of document.querySelectorAll('#reader [data-mail-index]')) {
      const bar=card.querySelector('[data-message-actions]');
      if (!bar) continue;
      const t=messageTarget(row,host.messageForCard(card));
      if (!t) {
        bar.querySelectorAll('[data-planner-action]').forEach(n=>n.remove());
        waitBadge(card,null);
        continue;
      }
      const p=get(t);
      const later=Boolean(sleeping(p)), muted=Boolean(p?.muted);
      const tool=(name,title,svg,on,callback)=>{
        let b=bar.querySelector('[data-planner-action="'+name+'"]');
        if (!b) {
          b=button('',()=>{
            const ref=messageTarget(host.current(),host.messageForCard(card));
            if (ref) callback(ref);
          },'message-tool');
          b.dataset.plannerAction=name;
          bar.insertBefore(b,bar.querySelector('[data-action="archive-move"]'));
        }
        b.title=title;
        b.setAttribute('aria-label',title);
        if (b.getAttribute('aria-pressed')!==String(on)) {
          b.setAttribute('aria-pressed',String(on));
          b.innerHTML=svg;
        }
        return b;
      };
      tool('snooze',later?'Отложено до '+fmt(p.until)+' · Изменить':'Отложить до…',clock,later,snooze)
        .setAttribute('aria-haspopup','dialog');
      tool('mute',muted?'Включить уведомления':'Отключить уведомления',muted?bellOff:bell,muted,mute);
      waitBadge(card,p?.wait);
    }
  }
  function overview(selected) {
    if (!signature) {void refresh(true);return;}
    const list=el('div',null,'planner-items');
    function append(p) {
      const w=p.wait;
      const lines=el('article');
      lines.append(el('strong',p.subject||'Ожидается копия отправленного письма'));
      if (task(p) && p.due_date) lines.append(el('div','Срок · '+displayDay(p.due_date)+(p.remind_at?' · Напомнить '+fmt(p.remind_at):'')));
      if (activeWait(w)) {
        lines.append(el('div','Ожидаю · '+w.recipient+' · '+displayDay(w.remind_on)));
        lines.append(button('Завершить ожидание',()=>change({action:'wait',message_id:w.message_id,end:true},'Ожидание завершено'),'planner-link'));
        if (p.subject) lines.append(button('Подготовить письмо',async()=>{
          if (await host.repeat(w.message_id)) dialog.close();
          else dialog.querySelector('.planner-error').textContent='Завершите редактирование предыдущего письма.';
        },'planner-link'));
      }
      if (sleeping(p)) lines.append(button('Отложено до '+fmt(p.until)+' · Изменить',()=>snooze(source(p)),'planner-link'));
      if (p.quiet_thread) lines.append(button('Включить уведомления ветки',()=>change({
        action:'quiet',target:source(p),muted:false
      },'Уведомления ветки включены'),'planner-link'));
      if (p.muted) lines.append(button('Включить уведомления',()=>mute(source(p)),'planner-link'));
      list.append(lines);
    }
    if (selected) {
      const w=selected.wait;
      append({subject:selected.subject,wait:w});
      if (w.ended_at) list.firstChild.append(el('div',w.recipient+' · '+fmt(w.ended_at)));
      show(waitStates[waitState(w)][0],list);
      return;
    }
    for (const p of items) if (sleeping(p)||p.muted||p.quiet_thread||activeWait(p.wait)||task(p)&&p.due_date) append(p);
    for (const wait of pending) append({wait});
    show('Напоминания',list);
  }
  document.querySelector('.session-logout')?.addEventListener('submit',reset);
  document.addEventListener('visibilitychange',()=>{if (!document.hidden) void refresh();});
  setInterval(()=>{if (!document.hidden && active) void refresh();},30000);
  setInterval(tick,5000);
  return {date,wait,fields,refresh,render,account,reset,visible,options,messageTarget};
};
