'use strict';

// Calendar deadlines stay in the zone where the user set them. A timed
// reminder is an instant, so show the local clock before saving back to UTC.
window.createTaskDates = function createTaskDates({make,button,icon,host,save,remount}) {
  const localZone=Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  const formatters=new Map();
  const short=new Intl.DateTimeFormat('ru-RU',{day:'numeric',month:'short',timeZone:'UTC'});
  const display=day=>short.format(new Date(day+'T12:00Z'));
  const two=n=>String(n).padStart(2,'0');
  function today(zone=localZone) {
    if (!formatters.has(zone)) {
      try {
        formatters.set(zone,new Intl.DateTimeFormat('sv-SE',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'}));
      } catch {
        return today();
      }
    }
    return formatters.get(zone).format(Date.now());
  }
  function inPeriod(day,zone,period) {
    if (!day) return false;
    const start=today(zone || localZone);
    if (period==='late') return day<start;
    if (period==='today') return day===start;
    const end=new Date(start+'T12:00Z');
    end.setUTCDate(end.getUTCDate()+6);
    return day>=start && day<=end.toISOString().slice(0,10);
  }
  function matches(row,{waiting,due}) {
    const w=row.wait;
    const active=w && !w.ended_at;
    if (waiting && !active) return false;
    if (!due) return true;
    return (row.follow_up!=='done' || due!=='late') && inPeriod(row.due_date,row.timezone,due) ||
      active && inPeriod(w.remind_on,w.timezone,due);
  }
  function relative(date,zone,done) {
    const day=today(zone || localZone);
    if (!done && date<day) return 'Просрочено';
    return date===day ? 'Сегодня' : '';
  }
  function append(item,footer,row,disabled) {
    const line=make('div','td-dates');
    const due=row.due_date, w=row.wait;
    if (due) {
      const prefix=relative(due,row.timezone,row.follow_up==='done');
      const badge=button('deadline',(prefix||'Срок')+' · '+display(due),'calendar');
      badge.dataset.late=String(prefix==='Просрочено');
      badge.disabled=disabled;
      if (row.remind_at) {
        const when=new Date(row.remind_at).toLocaleString('ru-RU',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
        badge.title+=' · Напомнить '+when;
        badge.setAttribute('aria-label',badge.title);
        const reminder=make('span','td-reminder');
        reminder.append(icon('bell'),when);
        badge.append(reminder);
      }
      line.append(badge);
    } else {
      const add=button('deadline','Назначить срок','calendar',true);
      add.disabled=disabled;
      footer.append(add);
    }
    if (w) {
      const prefix=relative(w.remind_on,w.timezone,w.ended_at);
      const text=w.ended_at ? 'Ожидание завершено' :
        'Ожидаю · '+w.recipient+' · '+(prefix || display(w.remind_on));
      const badge=button('wait',text,'in_progress');
      badge.dataset.late=String(prefix==='Просрочено' && !w.ended_at);
      badge.disabled=disabled;
      line.append(badge);
    }
    if (line.childElementCount) item.append(line);
  }

  const dialog=make('dialog');
  dialog.id='taskDates';
  dialog.setAttribute('aria-labelledby','tdDatesHeading');
  document.body.append(dialog);
  dialog.addEventListener('keydown',e=>e.stopPropagation());
  dialog.addEventListener('cancel',e=>{if (dialog.getAttribute('aria-busy')==='true') e.preventDefault();});
  dialog.addEventListener('close',()=>{if (!dialog.open) { dialog.replaceChildren(); remount(); }});
  function localInput(instant) {
    const d=new Date(instant);
    return [d.getFullYear(),two(d.getMonth()+1),two(d.getDate())].join('-')+'T'+two(d.getHours())+':'+two(d.getMinutes());
  }
  function edit(row,action) {
    if (!row || dialog.open) return;
    const wait=action==='wait' ? row.wait : null;
    if (action==='wait' && !wait) return;
    const zone=(wait ? wait.timezone : row.timezone) || localZone;
    const form=make('form','form');
    const head=make('header','dialog-heading');
    const title=make('h2','',wait ? wait.ended_at ? 'Ожидание завершено' : 'Ожидаю ответа' : 'Срок задачи');
    title.id='tdDatesHeading';
    const close=button('closeDate','Закрыть','close',true);
    close.className='dialog-close';
    close.addEventListener('click',()=>dialog.close());
    head.append(title,close);
    const error=make('div','td-date-error');
    error.setAttribute('role','status');
    const footer=make('footer');
    form.append(head,make('strong','',wait ? wait.recipient : row.title || row.subject || 'Без темы'));
    function field(name,label,value,type='date') {
      const wrap=make('label','',label);
      const input=make('input');
      input.name=name;
      input.type=type;
      input.required=type==='date';
      input.max=type==='date' ? '9999-12-31' : '9999-12-31T23:59';
      input.value=value || '';
      input.addEventListener('input',()=>input.setCustomValidity(''));
      wrap.append(input);
      form.append(wrap);
      return input;
    }
    function command(key,caption,primary=false) {
      const btn=button(key,caption);
      btn.type='submit';
      btn.className=primary?'button primary':'button';
      btn.formNoValidate=!primary;
      footer.append(btn);
      return btn;
    }
    if (wait?.ended_at) {
      form.append(make('div','',wait.reply_id ? 'Ответ получен. Напоминание отключено.' : 'Напоминание отключено.'));
    } else if (wait) {
      const prefix=relative(wait.remind_on,zone,false);
      form.append(make('div',prefix==='Просрочено'?'td-late':'',(prefix||'Напоминание')+' · '+display(wait.remind_on)));
      form.append(make('small','','Ответы других участников и автоответы не завершат ожидание.'));
      const date=field('remind_on','Дата напоминания',wait.remind_on);
      date.min=today(zone);
      form.append(make('small','','Часовой пояс · '+zone));
      command('saveWait','Перенести напоминание',true);
      command('endWait','Завершить ожидание');
      command('repeat','Подготовить повторное письмо');
    } else {
      field('due_date','Выполнить до',row.due_date||today(zone));
      const alarm=field('remind_at','Напомнить · необязательно',row.remind_at ? localInput(row.remind_at) : '','datetime-local');
      if (alarm.value) {
        const remove=button('clearReminder','Убрать напоминание');
        remove.className='button';
        remove.addEventListener('click',()=>{
          alarm.value='';
          alarm.setCustomValidity('');
          remove.remove();
          alarm.focus();
        });
        form.append(remove);
      }
      form.append(make('small','',zone===localZone ? 'Часовой пояс · '+zone : 'Срок · '+zone+' · Напоминание · '+localZone));
      command('saveDate','Сохранить',true);
      if (row.due_date) command('clearDate','Без срока');
    }
    form.append(error,footer);
    form.addEventListener('submit',async e=>{
      e.preventDefault();
      if (!e.submitter || dialog.getAttribute('aria-busy')==='true') return;
      const key=e.submitter.dataset.td;
      let payload;
      if (key==='saveDate') {
        const input=form.elements.remind_at;
        let instant=null;
        if (input.value) {
          const selected=new Date(input.value);
          // A clock change may skip the selected local hour.
          if (!Number.isFinite(+selected) || localInput(selected)!==input.value || +selected<=Date.now()) {
            input.setCustomValidity('Укажите будущее время в вашем часовом поясе или очистите поле.');
            input.reportValidity();
            return;
          }
          instant=selected.toISOString();
        }
        payload={due_date:form.elements.due_date.value,remind_at:instant,timezone:zone};
      } else if (key==='clearDate') payload={due_date:null,remind_at:null,timezone:zone};
      else if (key==='saveWait') payload={remind_on:form.elements.remind_on.value,timezone:zone};
      else if (key==='endWait') payload={end:true};
      const controls=[...form.querySelectorAll('input,button')];
      const busy=value=>{
        dialog.setAttribute('aria-busy',String(value));
        for (const control of controls) control.disabled=value;
      };
      error.textContent='';
      busy(true);
      try {
        if (key==='repeat') await host.repeat(row);
        else await save(row,wait?'saveWait':'saveDate',payload);
        if (form.isConnected) dialog.close();
      } catch {
        error.textContent=key==='repeat' ? 'Не удалось подготовить письмо. Повторите попытку.' :
          'Изменения не сохранены. Обновите задачи и попробуйте ещё раз.';
      } finally {
        if (form.isConnected) busy(false);
      }
    });
    dialog.setAttribute('aria-busy','false');
    dialog.replaceChildren(form);
    dialog.showModal();
    (form.querySelector('input') || close).focus();
  }
  function close() {
    if (dialog.open) dialog.close();
    dialog.replaceChildren();
  }
  const dayKey=()=>Array.from(formatters.keys(),zone=>today(zone)).join(',');
  return {append,edit,matches,close,dayKey,isOpen:()=>dialog.open};
};
