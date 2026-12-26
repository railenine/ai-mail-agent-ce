'use strict';

// The browser previews wall times. Only the server starts and cancels deliveries.
window.createMailDelivery = function ({api, node, button, resume, reconcile, folders}) {
  const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  const day = 86400000;
  const waiting = dto => ['grace', 'scheduled'].includes(dto.status);
  const attention = dto => ['unknown', 'copy_pending', 'draft'].includes(dto.status);
  let rows = [], skew = 0, request = 0, timer, tick, stopped = false, loading = true, offline = false;
  const now = () => Date.now() + skew;
  const due = dto => Date.parse(dto.scheduled_at);
  const remaining = dto => Math.max(0, Math.ceil((due(dto) - now()) / 1000));
  const pending = new Set();

  function wallTime(ms, timeZone) {
    const parts = new Intl.DateTimeFormat('en-CA', {timeZone, year:'numeric', month:'2-digit',
      day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'}).formatToParts(ms);
    const p = Object.fromEntries(parts.map(part => [part.type, part.value]));
    return p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute;
  }
  function instant(wall, zone) {
    const utc = Date.parse(wall + ':00Z');
    if (!Number.isFinite(utc)) return NaN;
    // Look on both sides of any daylight-saving transition. Never silently pick
    // a different local time or one of two indistinguishable instants.
    const offsets = new Set([utc - day, utc + day].map(ms => Date.parse(wallTime(ms, zone) + ':00Z') - ms));
    const valid = [...offsets].map(offset => utc - offset).filter(ms => wallTime(ms, zone) === wall);
    return valid.length === 1 ? valid[0] : NaN;
  }
  function stamp(ms, zone = localZone) {
    try {
      return new Date(ms).toLocaleString('ru', {timeZone: zone || localZone, dateStyle:'medium', timeStyle:'short'}) +
        ' · ' + (zone || localZone);
    } catch { return new Date(ms).toUTCString(); }
  }
  function summary(dto) {
    if (dto.status === 'grace' && remaining(dto)) return 'Отправим через ' + remaining(dto) + ' с';
    if (dto.status === 'scheduled' && remaining(dto)) return 'Отправка ' + stamp(due(dto), dto.timezone);
    if (waiting(dto)) return 'Проверяем отправку…';
    return {
      sending: 'Отправляется…',
      draft: 'Письмо не отправлено. Проверьте черновик.',
      copy_pending: 'Письмо отправлено. Копия в «Отправленных» пока не подтверждена.',
      unknown: 'Результат не подтверждён. Перед повторной отправкой проверьте «Отправленные».',
    }[dto.status];
  }

  // The live countdown belongs to the floating bar. A receipt can stay
  // mounted in a background tab while that countdown changes.
  function receipt(dto) {
    return dto.status === 'grace' && remaining(dto) ? 'Письмо в очереди. Отправку ещё можно отменить.' : summary(dto);
  }
  function action(key, label, fn, dto) {
    const control = button(label, fn);
    control.dataset.delivery = key;
    if (dto) control.dataset.ref = dto.id;
    return control;
  }
  const box = node('dialog'), title = node('h2'), form = node('div', 'form');
  const header = node('header', 'dialog-heading'), body = node('div', 'dl-content');
  const footer = node('footer'), feedback = node('p', 'dl-warning');
  const close = () => box.close();
  const dismiss = action('close', '', close);
  dismiss.className = 'dialog-close';
  dismiss.title = 'Закрыть';
  dismiss.setAttribute('aria-label', dismiss.title);
  title.id = 'deliveryTitle';
  box.id = 'deliveryDialog';
  box.setAttribute('aria-labelledby', title.id);
  feedback.setAttribute('role', 'status');
  header.append(title, dismiss);
  form.append(header, body, feedback, footer);
  box.append(form);
  const bar = node('aside', 'dl-delivery');
  bar.hidden = true;
  bar.setAttribute('aria-label', 'Отправка писем');
  document.body.append(box, bar);
  function panel(mode, label, ...actions) {
    box.dataset.mode = mode;
    title.textContent = label;
    feedback.textContent = '';
    body.replaceChildren();
    footer.replaceChildren(...actions);
    footer.hidden = !actions.length;
    box.scrollTop = 0;
    if (!box.open) box.showModal();
    dismiss.focus({preventScroll: true});
  }
  function review(dto, later, confirm) {
    // Keep the delay shown here even if a different tab changes its settings.
    const seconds = window.mailSendDelay?.() ?? 10;
    const sendLabel = seconds === 0 ? 'Отправить сейчас' : 'Отправить через ' + seconds + ' секунд';
    const proceed = action('confirmReview', later ? 'Выбрать время' : sendLabel, () => {
      if (later) schedule(dto, confirm);
      else { close(); confirm({delay_seconds:seconds}); }
    });
    proceed.classList.add('primary');
    panel('review', 'Проверка перед отправкой', action('back', 'Вернуться к письму', close), proceed);
    body.append(node('h3', '', dto.subject || 'Без темы'));
    const manual = (dto.body || '').split(/^(?:--[ \t\u00a0]*|---------- Пересылаемое письмо ----------)$/m,1)[0].trim();
    const issues = dto.recipient_issues || [];
    const warnings = [];
    if (!later && seconds === 0) warnings.push('После подтверждения отменить отправку будет нельзя.');
    if (!dto.to.length && !dto.cc.length && !dto.bcc.length) {
      warnings.push('Добавьте хотя бы одного адресата.');
      proceed.disabled = true;
    }
    if (issues.some(x => x.problem === 'invalid')) {
      warnings.push('Исправьте отмеченные адреса.');
      proceed.disabled = true;
    }
    if (issues.some(x => x.problem === 'visible')) {
      warnings.push('Адрес из скрытой копии виден в другом поле. Уберите его из одного из полей.');
      proceed.disabled = true;
    }
    if (issues.some(x => x.problem === 'duplicate')) warnings.push('Повторяющийся адрес получит одно письмо.');
    if (!dto.subject.trim()) warnings.push('Тема не заполнена.');
    if (!manual && dto.mode !== 'forward') warnings.push('В письме нет вашего текста.');
    if (/\{\{[^{}\n]+\}\}/.test(manual)) warnings.push('В письме могли остаться незаполненные поля шаблона.');
    const files = [...(dto.uploaded_files || []),
      ...(dto.attachments || []).filter(file => dto.attachment_ids?.includes(file.id))];
    if (!files.length && /вложен|прикреп|прилага|прикладыва|во влож|attach(?:ed|ment|ing)?\b|附件/i.test(manual)) {
      warnings.push('В тексте упомянуто вложение. Проверьте, все ли файлы прикреплены.');
    }
    if (warnings.length) {
      const group = node('section','dl-warning');
      group.setAttribute('role','status');
      for (const warning of warnings) group.append(node('p','',warning));
      body.append(group);
    }
    const labels = {invalid:'Проверьте адрес', visible:'Адрес виден', duplicate:'Повтор'};
    for (const [field, label] of [['to', 'Кому'], ['cc', 'Копия'], ['bcc', 'Скрытая копия']]) {
      if (!dto[field]?.length) continue;
      const group = node('section');
      group.append(node('h3', '', label));
      dto[field].forEach((address,index) => {
        const problem = issues.find(x=>x.field === field && x.index === index)?.problem;
        group.append(node('div', problem ? 'dl-warning' : '', address + (problem ? ' · ' + labels[problem] : '')));
      });
      body.append(group);
    }
    const section = node('section');
    section.append(node('h3', '', 'Вложения · ' + files.length));
    for (const file of files) section.append(node('div', '', file.name));
    if (!files.length) section.append('Файлы не прикреплены');
    body.append(section);
    if (dto.wait_email) body.append(node('small', '', 'Ожидаю ответа от ' + dto.wait_email + ' · ' + dto.wait_date + ' · ' + dto.wait_timezone));
  }
  function schedule(dto, confirm) {
    const proceed = action('confirmTime', 'Запланировать', () => {
      const ms = update();
      if (proceed.disabled) return;
      close();
      confirm({scheduled_at: new Date(ms).toISOString(), timezone: zone.value});
    });
    proceed.classList.add('primary');
    panel('schedule', 'Запланировать отправку', action('back', 'Назад', () => review(dto, true, confirm)), proceed);
    function field(parent, type, text) {
      const label = node('label', '', text);
      const input = node(type === 'zone' ? 'select' : 'input');
      input.id = 'dl-' + type;
      if (type !== 'zone') input.type = type;
      label.append(input);
      parent.append(label);
      input.addEventListener('input', update);
      input.addEventListener('change', update);
      return input;
    }
    const pair = node('div', 'dl-pair');
    body.append(pair);
    const date = field(pair, 'date', 'Дата'), time = field(pair, 'time', 'Время');
    [date.value, time.value] = wallTime(now() + day, localZone).split('T');
    const zone = field(body, 'zone', 'Часовой пояс');
    const cities = {'Europe/Moscow':'Москва', 'Asia/Yekaterinburg':'Екатеринбург', 'Asia/Shanghai':'Шанхай'};
    for (const key of new Set([localZone, 'UTC', ...Object.keys(cities), ...(Intl.supportedValuesOf?.('timeZone') || [])])) {
      zone.add(new Option((cities[key] ? cities[key] + ' · ' : '') + key, key));
    }
    const preview = node('p');
    preview.id = 'dl-when';
    preview.setAttribute('role', 'status');
    body.append(preview, node('small', '', 'Сервер отправит письмо даже при закрытой почте. До назначенного времени отправку можно отменить.'));
    function update() {
      date.min = wallTime(now(), zone.value).slice(0, 10);
      const ms = instant(date.value + 'T' + time.value, zone.value);
      let error = '';
      if (!date.value || !time.value) error = 'Укажите дату и время.';
      else if (!Number.isFinite(ms)) error = 'Время недоступно или неоднозначно при смене часового пояса. Выберите другое время.';
      else if (ms <= now()) error = 'Выберите время в будущем.';
      else if (dto.wait_date && dto.wait_date < wallTime(ms, dto.wait_timezone).slice(0, 10)) {
        error = 'Напоминание об ответе раньше отправки. Измените время или дату напоминания в письме.';
      }
      preview.textContent = error || 'Отправка ' + stamp(ms, zone.value);
      preview.classList.toggle('dl-warning', Boolean(error));
      proceed.disabled = Boolean(error);
      return ms;
    }
    update();
    date.focus();
  }
  function alert(message) {
    window.dispatchEvent(new CustomEvent('mail-outgoing-notice', {detail: {message, type:'warning'}}));
  }
  async function restore(dto, cancel) {
    if (pending.has(dto.id) || stopped) return;
    pending.add(dto.id);
    render();
    try {
      const result = cancel ? await api(encodeURIComponent(dto.id) + '/cancel', 'POST', {version: dto.version}) : null;
      if (stopped) return;
      if (result) {
        ++request;
        rows = rows.filter(row => row.id !== dto.id);
        window.dispatchEvent(new CustomEvent('mail-outgoing-notice', {
          detail:{message:'Отправка отменена. Письмо в «Черновиках архива».',type:'success'}
        }));
      }
      await resume(dto.id, result);
    } catch (error) {
      if (!stopped) alert(error.status === 409
        ? 'Отмена недоступна. Состояние письма изменилось. Проверьте очередь и «Отправленные».'
        : 'Не удалось подтвердить отмену. Проверьте состояние письма в очереди.');
    } finally {
      pending.delete(dto.id);
      if (!stopped) { render(); refresh(); }
    }
  }
  function controls(item) {
    const actions = node('div','dl-actions');
    if (waiting(item) && remaining(item)) {
      if (item.status === 'scheduled') {
        actions.append(action('edit','Редактировать',()=>restore(item,true),item));
      }
      actions.append(action('undo','Отменить отправку',()=>restore(item,true),item));
      actions.append(node('small','','Письмо вернётся в черновики. При редактировании отправка отменяется.'));
    } else if (attention(item)) {
      actions.append(action('inspect',item.status === 'draft' ? 'Открыть черновик' : 'Проверить',()=>restore(item,false),item));
    }
    for (const control of actions.querySelectorAll('button')) control.disabled = pending.has(item.id);
    return actions;
  }
  function render() {
    clearTimeout(tick);
    bar.replaceChildren();
    folders.queueChanged(rows,offline,loading);
    const counters = [];
    for (const item of rows) {
      const cancellable = waiting(item) && remaining(item);
      const subject = item.subject || 'Без темы';
      const undo = () => {
        const control = action('undo', 'Отменить', () => restore(item, true), item);
        control.disabled = pending.has(item.id);
        return control;
      };
      if (item.status === 'grace' || item.status === 'sending' || (waiting(item) && !cancellable)) {
        const row = node('article','notification-card');
        row.dataset.type = 'progress';
        const glyph = node('span','notification-icon');
        glyph.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-send"></use></svg>';
        const label = node('div','notification-content');
        const text = node('span','notification-text',summary(item));
        label.append(node('strong','notification-title',subject),text);
        row.append(glyph,label);
        if (cancellable) row.append(undo());
        bar.append(row);
        if (item.status === 'grace' && cancellable) counters.push([item, text]);
      }
    }
    bar.hidden = !bar.childElementCount;
    if (counters.length) {
      const countdown = () => {
        if (counters.some(([item]) => !remaining(item))) { render(); refresh(); return; }
        for (const [item, label] of counters) label.textContent = summary(item);
        tick = setTimeout(countdown, 500);
      };
      tick = setTimeout(countdown, 500);
    }
  }

  function poll() {
    clearTimeout(timer);
    if (stopped || document.hidden) return;
    let delay = 15000;
    for (const row of rows) {
      if (waiting(row)) delay = Math.min(delay, Math.max(1000, due(row) - now() + 50));
      else if (row.status === 'sending' || row.error === 'copy_in_progress') delay = Math.min(delay, 1500);
    }
    timer = setTimeout(refresh, offline ? 10000 : delay);
  }
  function synchronize(serverNow) {
    if (Number.isFinite(Date.parse(serverNow))) skew = Date.parse(serverNow) - Date.now();
  }
  async function refresh() {
    if (stopped) return;
    clearTimeout(timer);
    const seq = ++request;
    try {
      const result = await api('queue');
      if (seq !== request || stopped) return;
      synchronize(result.server_now);
      const changed = offline || loading || JSON.stringify(rows) !== JSON.stringify(result.items);
      rows = result.items;
      loading = offline = false;
      if (changed || rows.some(row => waiting(row) && !remaining(row))) render();
      reconcile(rows);
    } catch {
      if (seq !== request || stopped) return;
      offline = true;
      render();
    } finally {
      if (seq === request) poll();
    }
  }
  function accepted(dto) {
    ++request;
    synchronize(dto.server_now);
    const {id, version, status, subject, to, scheduled_at, timezone} = dto;
    rows = [{id, version, status, subject, to, scheduled_at, timezone}, ...rows.filter(row => row.id !== id)];
    loading = offline = false;
    render();
    if (dto.status === 'scheduled') window.dispatchEvent(new CustomEvent('mail-outgoing-notice', {
      detail:{message:summary(dto),type:'success'}
    }));
    poll();
  }
  const visible = () => { if (!document.hidden) refresh(); };
  document.addEventListener('visibilitychange', visible);
  refresh();
  function clear() {
    stopped = true;
    ++request;
    clearTimeout(timer);
    clearTimeout(tick);
    rows = [];
    document.removeEventListener('visibilitychange', visible);
    if (box.open) close();
    box.remove();
    bar.remove();
  }
  return {review, controls, receipt, waiting, accepted, clear, refresh};
};
