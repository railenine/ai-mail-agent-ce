'use strict';

// The browser reads the local service only. Release checks, verification and
// installation belong to the server. A lost POST receipt is never resubmitted.
(() => {
  const ui = name => document.getElementById('updates'+name);
  const settings = document.getElementById('mailSettingsDialog');
  const launcher = document.getElementById('mailSettingsButton');
  const tab = document.querySelector('[data-settings-nav=updates]');
  const fields = [ui('Channel'),ui('Background'),ui('Notify')];
  const phases = {
    queued:'В очереди', download:'Загрузка выпуска', verify:'Проверка подписи и файлов',
    build:'Подготовка приложения', backup:'Резервная копия', switch:'Переключение версии',
    rehearsal:'Проверка восстановления и перехода на копии', migrate:'Обновление базы данных',
    rollback_schema:'Возврат к предыдущей схеме базы', health:'Проверка работоспособности', restore:'Восстановление',
    completed:'Завершено', failed:'Не удалось завершить', recovered:'Рабочая версия восстановлена'
  };
  const running = job => job && !['completed','failed','recovered'].includes(job.phase);
  const title = job => (job.action==='rollback'?'Откат':'Установка')+' · '+job.version;
  const stamp = new Intl.DateTimeFormat('ru-RU',{dateStyle:'medium',timeStyle:'short'});
  const date = value => Number.isFinite(Date.parse(value)) ? stamp.format(new Date(value)) : '';
  let state, confirmation, request, timer, error='', denied=false, reconnecting=false;
  let dismissed, lastHistory;
  const onScreen = () => settings.open && settings.dataset.list!=='true' && !document.getElementById('settingsPanel-updates').hidden;
  const target = action => action==='install' ? state?.available?.version : state?.rollback;
  const planFor = action => state?.[action+'_migration'] ?? null;
  const databaseResult = job => {
    if (!job.migration || running(job)) return '';
    const tested = job.rehearsed===true ? 'Восстановление и переход на копии проверены.' : '';
    if (job.phase!=='completed') return tested;
    const result = job.migration.direction==='downgrade' ?
      'Возвращена предыдущая схема базы.' : 'База данных обновлена.';
    return [result,tested].filter(Boolean).join(' ');
  };
  const supported = action => {
    const plan = planFor(action);
    if (plan===null) return true;
    return state.migration_supported===true && ['upgrade','downgrade'].includes(plan.direction) &&
      [plan.from_revision,plan.to_revision].every(id=>typeof id==='string' && /^[a-f0-9]{12}$/.test(id)) &&
      plan.from_revision!==plan.to_revision;
  };
  const postponed = () => Date.parse(state?.deferred_until)>Date.now();
  const expired = () => !(Date.now()-Date.parse(state?.checked_at)<86400000);
  function notify() {
    const version = state?.notify && !running(state.job) && !postponed() && !error && !state.error
      ? state.available?.version : null;
    launcher.toggleAttribute('data-update',Boolean(version));
    launcher.title = version ? 'Настройки · доступна версия '+version : 'Настройки';
    launcher.setAttribute('aria-label',launcher.title);
    ui('Notice').hidden = !version || version===dismissed;
    ui('NoticeTitle').textContent = version ? 'Доступна версия '+version : '';
    window.mailSettingsWorkspace.syncNotifications();
  }

  function history(items) {
    const value = JSON.stringify(items);
    if (value===lastHistory) return;
    lastHistory = value;
    const entries = items.map(job => {
      const row = document.createElement('li');
      const heading = document.createElement('strong');
      const detail = document.createElement('span');
      heading.textContent = title(job)+' · '+(phases[job.phase] || 'Обновление');
      detail.textContent = [date(job.updated_at),job.message,databaseResult(job)].filter(Boolean).join(' · ');
      row.dataset.phase = job.phase;
      row.append(heading,detail);
      return row;
    });
    if (!entries.length) {
      const empty = document.createElement('li');
      empty.textContent = 'Установок и откатов пока не было.';
      entries.push(empty);
    }
    ui('History').replaceChildren(...entries);
  }

  function render() {
    const posting = Boolean(request?.action);
    const busy = running(state?.job);
    const blocked = posting || busy || confirmation || error || !state;
    const available = state?.available;
    const checking = request?.action==='check';
    ui('Data').hidden = !state;
    ui('Current').textContent = state ? 'Установлена версия '+state.current : denied ? 'Требуется вход' :
      request ? 'Загружаем версию…' : 'Версия недоступна';
    ui('Check').textContent = checking ? 'Проверяем…' : 'Проверить обновления';
    ui('Check').disabled = !!blocked;
    ui('Later').disabled = posting;
    ui('Recovery').hidden = !error;
    ui('Retry').disabled = !!request;
    ui('Login').hidden = !denied;
    const checked = date(state?.checked_at);
    ui('Status').toggleAttribute('data-error',!reconnecting && Boolean(error || state?.error));
    ui('Status').textContent = error || (checking ? 'Ищем выпуски в выбранном канале…' :
      posting ? 'Сохраняем…' : state?.error || (!state ? '' :
      available && !busy && expired() ? 'Прошло больше суток. Проверьте обновления перед установкой.' :
      !checked ? 'Проверок пока не было.' : (available || busy ? '' : 'Обновлений нет. ')+'Последняя проверка · '+checked));
    notify();
    if (!state) return;
    const {job} = state;
    ui('Job').hidden = !job;
    if (job) {
      ui('Job').dataset.phase = job.phase;
      ui('Phase').textContent = title(job)+' · '+(phases[job.phase] || 'Обновление');
      ui('Progress').hidden = !busy || reconnecting || !state.worker;
      ui('Message').textContent = job.message;
      ui('Result').textContent = databaseResult(job);
      ui('Result').hidden = !ui('Result').textContent;
      ui('Reconnect').textContent = busy && (reconnecting || !state.worker) ? 'Последние данные · '+date(job.updated_at) :
        busy ? 'Можно закрыть настройки. После перезапуска связь восстановится автоматически.' :
        job.phase==='completed' ? 'Чтобы загрузить новую версию интерфейса, сохраните изменения и обновите страницу.' : '';
    }
    ui('Release').hidden = !available || !!busy || !!confirmation;
    if (available) {
      ui('Version').textContent = 'Доступна версия '+available.version;
      ui('Published').textContent = date(available.published_at);
      if (ui('Notes').textContent!==available.notes) ui('Notes').textContent = available.notes;
      ui('Install').textContent = 'Установить '+available.version;
      ui('InstallPlan').hidden = planFor('install')===null;
      ui('Install').disabled = !!blocked || !state.worker || !supported('install') || !!state.error || expired();
      ui('Defer').hidden = !state.notify || postponed();
      ui('Defer').disabled = !!blocked;
      ui('Deferred').textContent = state.notify && postponed() ? 'Напомним '+date(state.deferred_until) : '';
      ui('Deferred').hidden = !ui('Deferred').textContent;
    }
    const needsUpgrade = !busy && (available && !supported('install') || state.rollback && !supported('rollback'));
    const resumeMigration = busy && (job.migration || planFor(job.action));
    ui('Worker').hidden = state.worker && !needsUpgrade;
    ui('WorkerCommand').hidden = !!(needsUpgrade || resumeMigration);
    ui('WorkerTitle').textContent = needsUpgrade ? 'Требуется компонент с поддержкой миграций' :
      busy ? 'Служба давно не отвечала' : 'Установка на сервере не подключена';
    ui('WorkerHelp').textContent = resumeMigration ?
      'Проверьте процесс обновления на сервере. Если он остановился, запустите тот же компонент с поддержкой миграций из прежнего каталога без повторного разрешения на установку.' :
      needsUpgrade ?
      'Подключите совместимую версию компонента обновления на сервере. Панель проверит подключение автоматически.' :
      busy ?
      'Сборка может занять несколько минут. Проверьте процесс обновления на сервере. Только если он остановился, запустите его снова из прежнего каталога.' :
      'Для стандартной установки с Docker запустите эту команду в каталоге приложения на сервере.';
    ui('Previous').hidden = !state.rollback || !!busy || !!confirmation;
    ui('Rollback').textContent = 'Вернуть '+(state.rollback || '');
    ui('RollbackHelp').textContent = planFor('rollback')!==null ?
      'Потребуется изменить структуру базы данных. Письма и статусы задач сохранятся.' :
      'Откат приложения с сохранением новых писем.';
    ui('Rollback').disabled = !!blocked || !state.worker || !supported('rollback');
    ui('Confirmation').hidden = !confirmation;
    ui('Channel').value = state.channel;
    ui('ChannelHelp').textContent = state.channel==='rc' ?
      'Версии RC проходят тестирование и могут содержать ошибки.' : 'Только стабильные выпуски Community.';
    ui('Background').checked = state.background;
    ui('Notify').checked = state.notify;
    for (const field of fields) field.disabled = !!blocked;
    history(state.history);
  }

  function schedule() {
    clearTimeout(timer);
    if (denied || document.hidden || request || confirmation) return;
    const active = running(state?.job) || reconnecting;
    const delay = active ? 2000 : onScreen() ? 30000 : 300000;
    timer = setTimeout(()=>refresh(),delay);
  }
  async function refresh(action='',payload={}) {
    if (request?.action || (!action && (request || confirmation))) return;
    if (action && (!state || error || running(state.job) || confirmation)) return;
    clearTimeout(timer);
    request?.controller.abort();
    const pending = request = {action,controller:new AbortController()};
    const write = action==='install' || action==='rollback';
    if (action || !state) render();
    try {
      const response = await fetch('/api/workspace/updates'+(action?'/'+action:''),{
        cache:'no-store',credentials:'same-origin',redirect:'error',
        signal:AbortSignal.any([pending.controller.signal,AbortSignal.timeout(action==='check'?90000:15000)]),
        ...(action?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}:{})
      });
      if (request!==pending) return;
      if (response.status===401 || response.status===403) {
        denied=true;
        state=undefined;
        error='Для управления обновлениями войдите как владелец, затем запросите состояние.';
        return;
      }
      if (!response.ok) throw Object.assign(Error(),{status:response.status});
      const data = await response.json();
      if (request!==pending) return;
      if (typeof data?.current!=='string' || !Array.isArray(data.history) || !['stable','rc'].includes(data.channel)) throw Error();
      state=data;
      error='';
      denied=false;
      reconnecting=false;
    } catch (reason) {
      if (pending.controller.signal.aborted) return;
      const conflict = reason.status===409 || reason.status===422;
      reconnecting = !conflict && (reconnecting || write || running(state?.job));
      error = reconnecting ? 'Восстанавливаем связь с сервером… Получим статус автоматически, когда панель снова будет доступна. Повторять действие не нужно.' :
        conflict ? 'Состояние изменилось. Запросите актуальные данные перед повторным подтверждением.' :
        'Не удалось получить состояние обновлений. Проверьте соединение и повторите запрос.';
      if (action==='defer' && !onScreen()) {
        window.dispatchEvent(new CustomEvent('mail-outgoing-notice',{detail:{type:'error',message:'Не удалось отложить уведомление об обновлении.'}}));
      }
    } finally {
      if (request===pending) {
        request=undefined;
        render();
        schedule();
      }
    }
  }

  function begin(action) {
    const version = target(action);
    if (!version || !state.worker || !supported(action) || request?.action || confirmation || error || running(state.job)) return;
    clearTimeout(timer);
    request?.controller.abort();
    request=undefined;
    const plan=planFor(action);
    confirmation={action,version,plan};
    const install=action==='install';
    ui('Question').textContent = (install?'Установить версию ':'Вернуть версию ')+version+'?';
    ui('Migration').checked = false;
    ui('Consent').hidden = ui('Plan').hidden = !plan;
    ui('Confirm').disabled = !!plan;
    if (plan) {
      const down = plan.direction==='downgrade';
      const dropSync = down && plan.from_revision==='f6b81d430014';
      ui('Confirmation').dataset.direction = plan.direction;
      ui('Plan').querySelector('details').open = false;
      ui('Revisions').textContent = plan.from_revision+' → '+plan.to_revision;
      ui('Explanation').textContent = dropSync ?
        'Письма, даты и статусы задач сохранятся. Индекс синхронизации будет удалён. После возврата на новую версию aima заново сверит архив.' :
        down ?
        'Письма и статусы задач сохранятся. Даты установки флагов и смены статусов, а также версии флагов останутся только в резервной копии.' :
        'Для новых функций потребуется обновить структуру базы данных. Письма и статусы задач сохранятся.';
      ui('PlanAction').textContent = down ? 'Вернёт предыдущую схему базы и проверит запуск приложения.' :
        'Обновит рабочую базу и проверит запуск приложения.';
      ui('Downtime').textContent = 'Сохраните изменения. На время копирования и перехода панель отключится. При сбое сервер попробует вернуть рабочую версию.';
      ui('ConsentLabel').textContent = dropSync ? 'Подтверждаю откат базы с удалением индекса синхронизации' :
        down ? 'Подтверждаю откат базы с удалением дат и версий флагов' :
        'Подтверждаю обновление базы данных';
    } else {
      delete ui('Confirmation').dataset.direction;
      ui('Explanation').textContent = install ?
        'Сервер проверит подпись, подготовит резервную копию и проверит запуск. При сбое он попробует восстановить рабочую версию.' :
        'Сервер вернёт предыдущую совместимую версию приложения. Новые письма сохранятся. При сбое запуска сервер попробует восстановить рабочую версию.';
      ui('Downtime').textContent = 'Сохраните изменения. Во время перезапуска почта будет ненадолго недоступна.';
    }
    ui('Confirm').textContent = (install?'Установить ':'Вернуть ')+version;
    render();
    ui(plan?'Migration':'Cancel').focus({preventScroll:true});
    ui('Confirmation').scrollIntoView({block:plan?'start':'nearest'});
  }
  function cancel(focus=false) {
    if (!confirmation) return;
    const {action}=confirmation;
    confirmation=undefined;
    render();
    schedule();
    if (focus) ui(action==='install'?'Install':'Rollback').focus();
  }
  ui('Install').addEventListener('click',()=>begin('install'));
  ui('Rollback').addEventListener('click',()=>begin('rollback'));
  ui('Cancel').addEventListener('click',()=>cancel(true));
  ui('Migration').addEventListener('change',()=>{
    if (confirmation?.plan) ui('Confirm').disabled = !ui('Migration').checked;
  });
  ui('Confirm').addEventListener('click',()=>{
    if (!confirmation || !onScreen()) return;
    const {action,version,plan}=confirmation;
    if (plan && !ui('Migration').checked) return;
    confirmation=undefined;
    if (target(action)!==version || !state?.worker || !supported(action) || planFor(action)!==plan) return refresh();
    void refresh(action,{version,confirm:true,...(plan?{migration:true}:{})});
    document.getElementById('settingsPanel-updates').scrollTop=0;
  });
  for (const field of fields) field.addEventListener('change',()=>{
    void refresh('preferences',{channel:ui('Channel').value,background:ui('Background').checked,notify:ui('Notify').checked});
  });
  ui('Check').addEventListener('click',()=>refresh('check'));
  ui('Retry').addEventListener('click',()=>refresh());
  function defer() {
    if (state?.available) void refresh('defer',{version:state.available.version});
  }
  ui('Later').addEventListener('click',defer);
  ui('Defer').addEventListener('click',defer);
  ui('Dismiss').addEventListener('click',()=>{
    dismissed=state?.available?.version;
    notify();
  });
  ui('Show').addEventListener('click',()=>{
    dismissed=state?.available?.version;
    notify();
    launcher.click();
    tab.click();
  });
  document.addEventListener('mail-settings-section',({detail})=>{
    if (detail==='updates') refresh();
    else cancel();
  });
  settings.addEventListener('close',()=>cancel());
  document.getElementById('mailSettingsBack').addEventListener('click',()=>cancel());
  const owner=document.querySelector('meta[name=mail-updates][content=enabled]');
  if (owner) {
    document.addEventListener('visibilitychange',()=>{
      if (document.hidden) clearTimeout(timer);
      else if (!denied) refresh();
    });
    void refresh();
  }
})();
