// node scripts/smoke_workspace_assistant.mjs [chromium-path] (Node 22+)
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';

const chrome = process.argv[2] ?? [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  process.env['ProgramFiles(x86)'] && join(process.env['ProgramFiles(x86)'], 'Microsoft/Edge/Application/msedge.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chrome, 'Pass a Chromium executable as the first argument');

const css = 'text/css', js = 'text/javascript', svg = 'image/svg+xml';
const files = new Map([
  ['mail-hermes-design.css', css], ['hermes-core-thinking.svg', svg],
  ['mail-assistant.css', css], ['mail-assistant.js', js], ['mail-chat-layout.js', js],
  ['mail-outgoing.js', js],
  ['mail-outgoing.css', css],
  ['mail-panel-alignment.js', js],
  ['mail-panel-alignment.css', css],
  ['mail-draft-review.js', js],
  ['mail-today.js', js],
  ['mail-context.js', js],
  ['mail-draft-review.css', css],
  ['mail-today.css', css],
  ['mail-context.css', css],
  ['mail-fragment.css', css],
  ['mail-commands.js', js],
  ['mail-commands.css', css],
  ['mail-saved-search.js', js],
  ['mail-saved-search.css', css],
  ['mail-compose.js', js], ['mail-composer-design.css', css],
  ['mail-folder-settings.js', js],
  ['mail-filing-filters.js', js],
  ['mail-settings-navigation.js', js],
  ['mail-reading.css', css], ['mail-reader-loading.css', css], ['mail-reading-layout.js', js],
  ['mail-tabs.css', css], ['mail-tabs-view.js', js], ['mail-tabs.js', js],
  ['mail-settings.css', css], ['mail-settings.js', js], ['mail-settings-compose.js', js], ['mail-settings-server.js', js],
  ['mail-theme.js', js], ['mail-theme.css', css], ['mail-workspace.js', js],
  ['mail-redesign.css', css], ['mail-bird.svg', svg], ['hermes-core.svg', svg],
  ['mail-logo.svg', svg], ['ai-mark.svg', svg], ['ai-thinking.svg', svg],
]);
const html = (await readFile(new URL('../design/mail-workspace.html', import.meta.url), 'utf8'))
  .replace('</head>', '<meta name="mail-draft-scope" content="' + 'a'.repeat(64) + '"></head>');
const calls = [], writes = [], streams = new Set();
const outgoing = new Map(), opens = [], sendCalls = [], copyCalls = [];
const searches=[], interpretations=[];
let digests=0;
let smtpConfigured = true;
let deliveryScenario, visits, terms;
const filed = {path:'Filed', kind:'folder', selectable:true, archive_ready:true, delimiter:'/'};
const receivedAt = '2026-01-02T08:00:00Z';
const epoch = 41;
const folder = {path: 'INBOX', kind: 'inbox', selectable: true, archive_ready: true, delimiter: '/'};
const threadName = id => 'Fixture thread ' + id;
const textOf = id => 'Fixture original ' + id;
const revision = id => deliveryScenario?.anchor === id && deliveryScenario.indexed ? 'v2' : 'v1';
const jobs = new Map();
const history = new Map(), clearRequests = [];
let historyOffline = false, holdHistory, releaseHistory, historyConflict;
const historyPath = '/api/workspace/mail-chat/history';
const feedbackCalls = [];
let feedbackConflict=false, slowFeedback=false, finishFeedback;
const historyKey = data => data.scope==='mailbox' ? 'mailbox' : data.thread_anchor;
const jobPath = '/api/workspace/mail-chat/jobs';
function message(id, anchor) {
  const path = id === anchor ? 'INBOX' : 'Filed';
  return {id, archive_id: id, folder: path, uid: id, mailbox_locations: [{folder: path, uid_validity: epoch, uid: id}],
    sender: 'Fixture sender ' + id, received_at: receivedAt, subject: threadName(anchor), to: [], cc: [], unread: false,
    body_text: textOf(id), formatted: null, attachments: [], follow_up: null};
}
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const json = (data, status = 200) => { res.writeHead(status, {'Content-Type': 'application/json'}); res.end(JSON.stringify(data)); };
  if (req.method === 'GET') {
    if (pathname === '/') {
      res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8',
        'Content-Security-Policy': "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;"});
      return res.end(html);
    }
    const asset = pathname.slice('/static/'.length);
    if (pathname.startsWith('/static/') && files.has(asset)) {
      res.writeHead(200, {'Content-Type': files.get(asset)});
      return res.end(await readFile(new URL('../static/' + asset, import.meta.url)));
    }
    if (pathname.endsWith('/events')) {
      res.writeHead(200, {'Content-Type': 'text/event-stream'}); res.write(': synthetic stream\n\n');
      streams.add(res); res.on('close', () => streams.delete(res)); return;
    }
    if (pathname === '/api/workspace/agent-folders') return json([]);
    if (pathname === '/api/workspace/folders') return json({enabled: true, archive: {state: 'ready', messages_archived: 4}, folders: [folder, filed]});
    if (pathname === '/api/workspace/folders/threads') {
      if (searchParams.get('live_only') === 'true') {
        const liveThread = {uids: [9], subject: 'Live singleton', sender: 'Live fixture', search_text: 'live singleton',
          received_at: receivedAt, unread: false, message_count: 1};
        return json({archived: false, uid_validity: epoch, scanned: 1, total: 1, has_more: false, threads: [liveThread]});
      }
      const anchors = searchParams.get('path') === 'Filed' ? [6] : [2, 4];
      return json({archived: true, uid_validity: epoch, scanned: anchors.length, total: anchors.length, has_more: false, threads: anchors.map(id =>
        ({uids: [id], archive_id: id, archive_revision: revision(id), subject: threadName(id), sender: 'Fixture sender ' + id,
          received_at: receivedAt, message_count: 2, message_count_partial: false, unread: false}))});
    }
    if (pathname === '/api/workspace/folders/messages') {
      const liveMessage = {uid: 9, folder: 'INBOX', read_binding: 'fixture-live-selector', sender: 'Live fixture', subject: 'Live singleton',
        received_at: receivedAt, unread: false, attachments: [], body_text: 'Live only body',
        mailbox_locations: [{folder: 'INBOX', uid: 9, uid_validity: epoch}]};
      return json({messages: [liveMessage]});
    }
    if (pathname === '/api/workspace/archive/thread') {
      const anchor = Number(searchParams.get('email_id'));
      const messages = [message(anchor - 1, anchor), message(anchor, anchor)];
      if (deliveryScenario?.anchor === anchor) {
        deliveryScenario.readerRequests++;
        if (deliveryScenario.copy) messages.push(deliveryScenario.copy);
      }
      return json({messages, thread_subject: threadName(anchor),
        archive_revision: revision(anchor), partial: false});
    }
  }
  if (pathname.startsWith('/api/workspace/context/today')) {
    assert(searchParams.get('zone'));
    const snapshot={date:'2026-01-02',zone:searchParams.get('zone'),counts:{mail:1,tasks:1,late:1,wait:1}};
    if (pathname.endsWith('/summary')) {
      assert.equal(req.method,'POST');
      digests++;
      const sources=[{id:4,subject:threadName(4),sender:'Склад',quote:textOf(4)}];
      return json({...snapshot,analysed:1,partial:true,facts:[{text:'Дата подтверждена',sources}],
        assumptions:[{text:'Может понадобиться пропуск',sources}]});
    }
    return json({...snapshot,items:[{id:4,subject:threadName(4),detail:'Склад'}],more:false});
  }
  if (pathname==='/api/workspace/search/interpret' || pathname==='/api/workspace/search') {
    let source='';
    for await (const chunk of req) source+=chunk;
    const params=JSON.parse(source);
    if (pathname.endsWith('/interpret')) {
      interpretations.push(params);
      return json({sender:'Склад',clip:true,text:'TEST-7',period:'week',warning:'Проверьте отправителя.'});
    }
    searches.push(params);
    return json({results:[{archive_id:6,folder:'Filed',sender:'Анна',subject:'Поиск TEST-7',received_at:receivedAt,
      preview:'Поставка',has_attachments:true,unread:false}],partial:false,next_cursor:null});
  }
  if (pathname==='/api/workspace/flag-tasks/thread' || pathname==='/api/workspace/archive/linked-thread') {
    const id=Number(searchParams.get('email_id'));
    return json({messages:[message(id,id)],thread_subject:threadName(id),partial:false});
  }
  if (pathname === '/api/workspace/context/overview' && req.method==='POST') {
    let source='';
    for await (const chunk of req) source+=chunk;
    const {email_id,thread_anchor,folder_path}=JSON.parse(source);
    assert([1,2].includes(email_id) && thread_anchor===2 && folder_path==='INBOX');
    const fresh=visits++ ? [] : [{id:1,quote:textOf(1),date:receivedAt,sender:'Author 1'}];
    return json({previous:fresh.length ? null : receivedAt,visited:receivedAt,total:2,fresh,partial:true});
  }
  if (pathname==='/api/workspace/context/glossary') {
    if (req.method==='PUT') {
      let source='';
      for await (const chunk of req) source+=chunk;
      terms=JSON.parse(source).items;
    }
    return json({revision:'test',items:terms});
  }
  const compose = '/api/workspace/compose/';
  if (pathname.startsWith(compose)) {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const data = raw && JSON.parse(raw);
    const [id, action] = pathname.slice(compose.length).split('/');
    if (id === 'new' && req.method === 'GET') {
      assert.equal(searchParams.get('all_modes'), 'true');
      return json({drafts:[...outgoing.values()].filter(d => d.status === 'draft'), has_more:false});
    }
    if (id === 'lookup') {
      return json({drafts: [...outgoing.values()].flatMap(draft => {
        const index = data.sources.findIndex(src => JSON.stringify(src) === JSON.stringify(draft.source));
        const visible = draft.status !== 'unknown_closed' && (draft.status !== 'sent' || data.receipt_ids?.includes(draft.id));
        return index >= 0 && visible ? [{...draft, source_index: index}] : [];
      })});
    }
    if (id === 'open') {
      opens.push(data);
      let key = data.mode + '-' + (data.source.archive_id ?? data.source.read_binding);
      if (outgoing.get(key)?.detached) key += '-next';
      if (!outgoing.has(key)) outgoing.set(key, {id: key, source: data.source, mode: data.mode, status: 'draft', error:null,
        version: 1, subject: 'Fixture subject', body: data.mode === 'forward' ? '\n\n---------- Пересылаемое письмо ----------\nForward original' : '',
        to: data.mode === 'forward' ? [] : ['sender@example.test'], cc: data.mode === 'reply_all' ? ['cc@example.test'] : [],
        bcc: [], attachments: data.mode === 'forward' ? [{id: 4, name: 'sample.txt', size: 12}] : [],
        attachment_ids: data.mode === 'forward' ? [4] : []});
      return json(outgoing.get(key));
    }
    const draft = outgoing.get(id);
    if (!draft) return json({}, 404);
    if (req.method === 'GET') {
      if (action === 'status') {
        if (deliveryScenario?.id === id) deliveryScenario.polls++;
        const {id: draftId, version, status, error} = draft;
        return json({id:draftId, version, status, error:error ?? null});
      }
      if (action) return json({}, 404);
      if (deliveryScenario?.id === id) deliveryScenario.fullReads++;
      return json(draft);
    }
    if (draft.version !== (data?.version || Number(searchParams.get('version')))) return json({}, 409);
    if (req.method === 'PUT') Object.assign(draft, data, {version: draft.version + 1});
    if (req.method === 'DELETE') { outgoing.delete(id); res.writeHead(204); return res.end(); }
    if (action === 'send' || action === 'retry-copy') {
      if (action === 'send' && !smtpConfigured) return json({detail: 'Проверьте настройки SMTP.'}, 503);
      (action === 'send' ? sendCalls : copyCalls).push(id);
      if (action === 'send' && deliveryScenario?.id === id) {
        assert.equal(searchParams.get('background'), 'true');
        Object.assign(draft, {status:'sending', error:null, version:draft.version + 1,
          sent_folder:'Sent', message_id:'<fixture-' + id + '@example.test>', updated_at:new Date().toISOString()});
        await deliveryScenario.acceptance;
        if (deliveryScenario.loseResponse) { deliveryScenario.loseResponse = false; return res.destroy(); }
        return json(draft, 202);
      }
      await delay(150);
      draft.status = action === 'retry-copy' ? 'sent' : draft.mode === 'reply' ? 'unknown' : 'copy_pending';
      draft.version++;
    }
    if (action === 'acknowledge-unknown') { assert.equal(draft.status, 'unknown'); draft.status = 'unknown_closed'; draft.version++; }
    if (action === 'release-copy') { assert.equal(draft.status, 'copy_pending'); draft.detached = true; draft.version++; }
    return json(draft);
  }
  if (req.method === 'POST' && [historyPath,historyPath+'/clear'].includes(pathname)) {
    let source = '';
    for await (const chunk of req) source += chunk;
    const body = JSON.parse(source), key = historyKey(body);
    assert(!body.instruction && !body.selection && !body.note);
    if (historyOffline) return json({},503);
    const entries = history.get(key) || [];
    if (pathname.endsWith('/clear')) {
      if (historyConflict) return json({},409);
      clearRequests.push(key);
      history.delete(key);
      return json({deleted:entries.length});
    }
    const end = body.before ?? entries.length;
    const start = Math.max(0,end-24);
    const snapshot = {items:entries.slice(start,end),before:start || null};
    if (holdHistory === key) {
      holdHistory = null;
      await new Promise(resolve=>{ releaseHistory=resolve; });
    }
    return json(snapshot);
  }
  if (req.method === 'POST' && pathname.startsWith('/api/workspace/mail-chat/feedback/')) {
    let source='';
    for await (const chunk of req) source+=chunk;
    const body=JSON.parse(source);
    feedbackCalls.push(body);
    if (pathname.endsWith('/suggest')) {
      if (slowFeedback) await new Promise(resolve=>{finishFeedback=resolve;});
      return json({text:'В начале ответа указывай ближайший срок.'});
    }
    if (feedbackConflict) return json({},409);
    assert(pathname.endsWith('/save'));
    return json({id:crypto.randomUUID(),scope:'chat'});
  }
  if (req.method === 'POST' && pathname === jobPath) {
    let source = '';
    for await (const chunk of req) source += chunk;
    const body = JSON.parse(source), id = crypto.randomUUID();
    const job = {id, context:body, progress:'Обрабатываем запрос', status:'running'};
    jobs.set(id,job);
    calls.push({id:body.email_id, job, body, respond(data,status=200,kind='chat') {
      if (job.status === 'cancelled') return;
      if (status !== 200) Object.assign(job,{status:'error',error:data.detail});
      else {
        Object.assign(job,{status:'done',result:{...data,kind}});
        if (!body.preset || ['summary','translate','draft'].includes(body.preset)) {
          job.saved=true;
          const key=historyKey(body);
          if (!history.has(key)) history.set(key,[]);
          const {history:ignored,...context}=body;
          history.get(key).push({...job,context});
        }
      }
    }});
    return json(job);
  }
  if (pathname.startsWith(jobPath+'/')) {
    const job = jobs.get(pathname.slice(jobPath.length+1));
    if (!job) return json({},404);
    if (req.method === 'DELETE') job.status = 'cancelled';
    return json(job);
  }
  if (req.method !== 'GET') writes.push([req.method, pathname]);
  json({detail: 'Unknown synthetic route'}, 404);
});

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width: 1440, height: 900}, 6000);
  const page = await browser.page();
  const evaluate = page.inspect;
  const q = value => 'document.querySelector(' + JSON.stringify(value) + ')';
  const visible = selector => evaluate(q(selector) + '?.checkVisibility() || false');
  async function until(description, test) {
    const end = Date.now() + 6000;
    while (Date.now() < end) { if (await test()) return; await delay(20); }
    throw Error('Timed out: ' + description + '\n' + await evaluate('document.body.innerText.slice(0,1600)') + '\n' + JSON.stringify(page.counts));
  }
  async function click(selector) {
    await until(selector, () => visible(selector));
    const point = await evaluate(`(() => {
      const element = ${q(selector)};
      element.scrollIntoView({block:'nearest', inline:'nearest'});
      const box = element.getBoundingClientRect();
      const x = box.x + box.width / 2, y = box.y + box.height / 2;
      return {x, y, reachable: element.contains(document.elementFromPoint(x, y))};
    })()`);
    assert(point.reachable, 'Pointer should reach ' + selector);
    for (const type of ['mousePressed', 'mouseReleased']) {
      await page.command('Input.dispatchMouseEvent', {type, x: point.x, y: point.y, button: 'left', clickCount: 1});
    }
  }
  async function key(key, code, windowsVirtualKeyCode) {
    const params = {key, code, windowsVirtualKeyCode};
    await page.command('Input.dispatchKeyEvent', {type: 'rawKeyDown', ...params});
    await page.command('Input.dispatchKeyEvent', {type: 'keyUp', ...params});
  }
  const text = sel => evaluate(q(sel) + '?.textContent || ""');
  const root = '#mailAssistant', turns = '#assistantMessages';
  const actionButton = action => '[data-assistant-action="' + action + '"]';
  const selection = () => evaluate('document.querySelector("#assistantQuickActions [aria-pressed=true]")?.dataset.assistantAction || ""');
  const reader = '#reader';
  const launcher = reader + ' .reader-title-line [data-action="hermes"]';
  async function openThread(id) {
    await click('[data-thread="archive-' + id + '"]');
    await until('archive ' + id, async () => (await text(reader)).includes(textOf(id)));
  }
  async function shot(name) {
    if (!process.env.MAIL_CHAT_SCREENSHOTS) return;
    const {writeFile} = await import('node:fs/promises');
    await evaluate("Promise.all(document.getAnimations().filter(a=>a instanceof CSSTransition).map(a=>a.finished.catch(()=>{}))).then(()=>true)");
    const frame = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(join(process.env.MAIL_CHAT_SCREENSHOTS, 'chat-'+name+'.png'), Buffer.from(frame.data,'base64'));
  }
  async function choose(action) {
    if (!await visible(actionButton(action))) await click('#assistantPresetLabel');
    await click(actionButton(action));
    assert(!await visible('#assistantQuickActions'));
  }
  async function submit(action, instruction, byKeyboard = false) {
    const preset = action === 'chat' ? undefined : action;
    if (preset && !await selection()) await choose(preset);
    assert.equal(await selection(),preset || '');
    await evaluate('(() => {const e=' + q('#assistantInstruction') + ';e.value=' + JSON.stringify(instruction) +
      ';e.dispatchEvent(new Event("input",{bubbles:true}));e.focus()})()');
    const before = calls.length;
    await until('Ready for query',()=>visible('#assistantRun:enabled'));
    if (byKeyboard) await key('Enter', 'Enter', 13); else await click('#assistantRun');
    await until('request for ' + action, () => calls.length === before + 1);
    const call = calls.at(-1);
    assert.equal(call.body.preset,preset);
    assert.equal(await selection(),'','A preset only applies to one request');
    assert.equal(call.body.instruction,instruction);
    if (call.body.scope === 'thread') {
      assert.equal(call.body.folder_path,'INBOX');
      assert.equal(call.body.thread_anchor,2);
    } else assert.equal(call.body.email_id,undefined);
    assert(Array.isArray(call.body.history));
    return call;
  }
  const answer = (value, partial = false) => ({text: value, partial, sources: [
    {id: 1, subject: 'From Filed'}, {id: 2, subject: 'From INBOX'},
  ]});
  await page.navigate('http://127.0.0.1:' + port + '/');
  // Start without opening a thread. Leave this mailbox job running while
  // creating a separate conversation in the selected thread.
  await click('#mailboxHermes');
  assert.equal(await evaluate(q('#assistantScope')+'.value'),'mailbox');
  assert(!await visible('#assistantQuickActions'));
  assert(await evaluate(q('#assistantScope option[value=thread]')+'.disabled'));
  await click('#assistantPresetLabel');
  await click('[data-mailbox-prompt]');
  assert.match(await evaluate(q('#assistantInstruction')+'.value'),/Найди письма/);
  assert.equal(calls.length, 0);
  const mailboxJob = await submit('chat','Когда придёт отгрузка?');
  assert.deepEqual(mailboxJob.body,{scope:'mailbox',instruction:'Когда придёт отгрузка?',history:[]});
  await click('#assistantClose');
  await openThread(2);
  await click(launcher);
  assert.equal(await selection(),'');
  assert(await evaluate(q('#assistantRun')+'.disabled'));
  await choose('translate');
  assert.match(await evaluate(q('#assistantInstruction')+'.placeholder'), /на русский.*язык/);
  await until('Preset ready after history load',()=>visible('#assistantRun:enabled'));
  await evaluate(q('#assistantInstruction')+'.value="English";'+q('#assistantInstruction')+'.dispatchEvent(new Event("input"))');
  await choose('draft');
  assert.equal(await selection(),'draft');
  await choose('draft');
  assert.equal(await selection(),'');
  assert.equal(await evaluate(q('#assistantInstruction')+'.value'),'English');
  await choose('summary');
  await key('Escape','Escape',27);
  assert(await visible(root));
  assert.equal(await selection(),'');
  assert.equal(calls.length,1,'Choosing a preset does not send anything');
  await click('#assistantPresetLabel');
  await shot('desktop-menu');
  await key('Escape','Escape',27);
  assert(!await visible('#assistantQuickActions') && await visible(root));
  const summary = await submit('summary', 'Highlight the booking');
  assert(await visible('#assistantStop') && !await visible('#assistantRun'));
  const wave = selector => evaluate('getComputedStyle(' + q(selector) + ').animationName');
  const movePointer = (x, y) => page.command('Input.dispatchMouseEvent', {type:'mouseMoved', x, y});
  await movePointer(1,1);
  assert.equal(await wave('#assistantStatus'), 'hermes-wave');
  await shot('desktop-wait');
  const stopCenter = await evaluate(`(() => {
    const rect = document.querySelector('#assistantStop').getBoundingClientRect();
    return {x:rect.x + rect.width/2, y:rect.y + rect.height/2};
  })()`);
  await movePointer(stopCenter.x,stopCenter.y);
  await until('hover shows blue square inside the original shell', () => evaluate(`(() => {
    const square = document.querySelector('#assistantStop .stop-square');
    const core = getComputedStyle(square, '::before');
    return getComputedStyle(square).opacity === '1' && core.borderRadius === '12%' &&
      core.backgroundImage.includes('rgb(131, 207, 255)');
  })()`));
  await shot('desktop-stop');
  await movePointer(1,1);
  if (await evaluate('matchMedia("(hover: hover)").matches')) {
    await until('pointer leaves and animated eye returns', () => evaluate(
      "getComputedStyle(document.querySelector('#assistantStop .stop-square')).opacity === '0'"));
  }
  assert.equal(summary.body.history.length,0);
  mailboxJob.respond(answer('Отгрузка согласована [#1].'));
  assert.equal(summary.id, 2);
  summary.respond(answer('Confirmed [#1] [#987].', true));
  await until('summary details', async () => (await text(turns)).includes('Confirmed'));
  assert(await visible('.assistant-partial'));
  await click('[data-feedback]');
  assert.match(await text('.assistant-feedback strong'),/сводок/);
  await click('[data-feedback-cancel]');
  assert.equal(feedbackCalls.length,0);
  assert(await evaluate(q(turns + ' a[href="/mail/thread/1"]') + ' !== null'));
  assert(!await evaluate(q(turns + ' a[href="/mail/thread/987"]') + ' !== null'));
  await shot('desktop');
  const dimensions = () => evaluate(`(() => {
    const card = document.querySelector('#reader details[open]').getBoundingClientRect();
    const chat = document.querySelector('#mailAssistant').getBoundingClientRect();
    return {reader: document.querySelector('#reader').getBoundingClientRect().width, chat: chat.width, overlaps: card.right > chat.left + 1};
  })()`);
  const first = await dimensions();
  assert(first.chat >= 320 && !first.overlaps);
  await until('resizable chat', () => visible('#assistantDivider'));
  await evaluate(q('#assistantDivider') + '.focus()');
  await key('ArrowLeft', 'ArrowLeft', 37);
  await until('changed divider width', async () => (await dimensions()).chat !== first.chat);
  const adjusted = await dimensions();
  assert(adjusted.reader >= 480 && !adjusted.overlaps);
  await key('End', 'End', 35);
  await until('reader minimum width', async () => {
    const current = await dimensions();
    return current.reader >= 480 && current.reader < 482 && !current.overlaps;
  });
  async function changeScope(value) {
    await evaluate(q('#assistantScope')+'.focus();'+q('#assistantScope')+'.value='+JSON.stringify(value)+';'+q('#assistantScope')+'.dispatchEvent(new Event("change"))');
  }
  await evaluate(q('#assistantInstruction') + '.value="Unsent question"');
  await changeScope('mailbox');
  assert.equal(await evaluate(q('#assistantInstruction') + '.value'), '');
  await until('separate completed mailbox answer',async () => (await text(turns)).includes('Отгрузка согласована'));
  assert(!(await text(turns)).includes('Confirmed'));
  const followup = await submit('chat','А что согласовано?');
  assert.deepEqual(followup.body.history,[{role:'user',content:'Когда придёт отгрузка?'},
    {role:'assistant',content:'Отгрузка согласована [#1].'}]);
  followup.respond(answer('Срок доставки.'));
  await changeScope('thread');
  assert.equal(await evaluate(q('#assistantInstruction') + '.value'), 'Unsent question');
  const stopped = await submit('summary', '');
  assert.equal(stopped.body.history[0].content,'Сводка ветки\nHighlight the booking');
  await click('#assistantStop');
  await until('server cancel received', () => stopped.job.status === 'cancelled');
  await click('[data-assistant-retry]');
  await until('retry request', () => calls.at(-1) !== stopped);
  assert.deepEqual(calls.at(-1).body, stopped.body);
  calls.at(-1).respond(answer('Retried successfully.'));
  await until('retry answer', async () => (await text(turns)).includes('Retried successfully.'));
  const duringSwitch = await submit('chat', 'late fixture during navigation');
  assert.equal(duringSwitch.body.history.at(-2).content,'Сводка ветки');
  await openThread(4);
  assert(!await visible(root), 'Switching the owning thread closes the panel');
  assert.equal(duringSwitch.job.status,'running');
  await click(launcher);
  duringSwitch.respond(answer('Late old-thread translation.'));
  stopped.respond(answer('Late obsolete response.'));
  await delay(1100);
  assert(!(await text(turns)).includes('Confirmed'));
  assert(!(await text(turns)).includes('Late obsolete'));
  await click('#assistantClose');
  await openThread(2);
  await click(launcher);
  await until('thread history restored', async () => (await text(turns)).includes('Retried successfully.'));
  assert(!(await text(turns)).includes('Late obsolete'));
  assert((await text(turns)).includes('Late old-thread translation'));
  await click(turns + ' .assistant-answer-text [data-assistant-source="1"]');
  await until('source opens the cross-folder original', async () => !await visible(root) &&
    (await text('#reader [data-active-mail][open] .letter')).includes(textOf(1)));
  assert(await visible(launcher + '[data-return-answer]'));
  await click(launcher);
  await choose('translate');
  await evaluate(q('#assistantInstruction') + '.value="Only message one"');
  await click('#reader details.message:not([data-active-mail]) > .letter');
  await until('different letter clears targeted input', () => evaluate(q('#assistantInstruction') + '.value===""'));
  assert.equal(await selection(), '');
  await click('#reader details.message:not([data-active-mail]) > .letter');
  await until('first letter restores its own input', () => evaluate(q('#assistantInstruction') + '.value==="Only message one"'));
  assert.equal(await selection(),'translate');
  const failed = await submit('translate', 'Use English');
  assert.equal(failed.id, 1);
  const translation = '.hermes-translation[data-anchor="1"]';
  await until('pending translation in the correct card', () => visible(translation+'[data-state="pending"]'));
  assert.equal(await wave(translation+' [role=status]'), 'hermes-wave');
  failed.respond({detail: 'Synthetic service offline'}, 503);
  await until('service error', async () => (await text(turns)).includes('Synthetic service offline'));
  const beforeRetry = calls.length;
  await until('retry available on the original', () => visible(translation+' [data-retry-translation]'));
  assert.equal(await wave(translation+' [role=status]'), 'none');
  await click(translation+' [data-retry-translation]');
  await until('retry after service restoration', () => calls.length === beforeRetry + 1);
  const translated = calls.at(-1);
  assert.deepEqual(translated.body, failed.body);
  assert.equal(translated.id, 1, 'Translate the selected sibling from the other folder');
  translated.respond(answer('Translated fixture text.'),200,'translate');
  await until('translation action', () => visible('[data-assistant-translation]'));
  await click('[data-assistant-translation]');
  await until('Translation shown in selected message', () => visible(translation));
  assert((await text(translation)).includes('Translated fixture text.'));
  async function checkTranslationLayout(mobile) {
    await until('Full-width translation below original', () => evaluate(`(() => {
      const note = ${q(translation)};
      if (!note?.checkVisibility()) return false;
      const letter = note.parentElement.querySelector(':scope > .letter');
      const original = letter.getBoundingClientRect();
      const box = note.getBoundingClientRect();
      const style = getComputedStyle(letter);
      return (${mobile} ? original.width <= 390 : original.width >= 680) &&
        box.top >= original.bottom - 1 &&
        Math.abs(box.left - original.left - parseFloat(style.paddingLeft)) <= 1 &&
        Math.abs(original.right - box.right - parseFloat(style.paddingRight)) <= 1;
    })()`));
  }
  await checkTranslationLayout(false);
  const fold = translation+' [data-fold-translation]';
  assert(await visible(translation+' [data-copy-translation]'));
  // The fixture clipboard must run in the page world, not the isolated inspector.
  const clipboard = await page.command('Runtime.evaluate', {expression:
    'Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async value=>{window.lastCopy=value}}});true'});
  assert.equal(clipboard.result.value,true);
  await click(translation+' [data-copy-translation]');
  const copied = await page.command('Runtime.evaluate', {expression:'window.lastCopy'});
  assert.equal(copied.result.value,'Translated fixture text.');
  async function checkTranslationToggle(mobile) {
    await click(fold);
    assert(!await visible(translation+' p'));
    await checkTranslationLayout(mobile);
    await click(fold);
    assert(await visible(translation+' p'));
    await checkTranslationLayout(mobile);
    assert(await evaluate('document.documentElement.scrollWidth <= innerWidth'));
  }
  await checkTranslationToggle(false);
  if (!await visible(root)) await click(launcher);
  const draft = await submit('draft', 'Confirm shipment');
  assert.equal(draft.id, 1);
  draft.respond(answer('Proposed fixture reply.'),200,'draft');
  await until('draft offer', () => visible('[data-assistant-apply]'));
  await click('.assistant-turn:last-child [data-feedback]');
  assert.match(await text('.assistant-feedback strong'),/черновиков/);
  await click('[data-feedback-cancel]');
  assert(!await visible('.hermes-draft'));
  await click('[data-assistant-apply]');
  const editor = '.hermes-draft[data-anchor="1"] .compose-editor';
  await until('accepted editor', () => visible(editor));
  assert.equal(await evaluate(q(editor) + '.innerText'), 'Proposed fixture reply.');
  await evaluate(q(editor) + '.innerText="Owner edit";' + q(editor) + '.dispatchEvent(new Event("input",{bubbles:true}))');
  await until('first author edit saved on VPS', () => [...outgoing.values()].some(d => d.body === 'Owner edit'));
  await click('.compose-card .compose-help');
  assert.equal(await selection(),'draft');
  const secondSuggestion = await submit('draft', 'Make it shorter');
  secondSuggestion.respond(answer('Shorter proposal.'),200,'draft');
  await until('second proposal', async () => (await text(turns)).includes('Shorter proposal.'));
  await evaluate('[...document.querySelectorAll("[data-assistant-apply]")].at(-1).click()');
  await until('compare before replacing', () => visible('.compose-compare textarea'));
  assert.equal(await evaluate(q(editor) + '.innerText'), 'Owner edit');
  if (process.env.MAIL_COMPOSE_SCREENSHOTS) {
    await evaluate(q('.compose-compare') + ".scrollIntoView({block:'center'})");
    const {writeFile} = await import('node:fs/promises');
    await writeFile(join(process.env.MAIL_COMPOSE_SCREENSHOTS,'composer-compare.png'),
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  }
  await click('.compose-compare button.primary');
  await until('changed body', async () => await evaluate(q(editor) + '.innerText') === 'Shorter proposal.');
  await click('.compose-card [data-compose-undo]');
  assert.equal(await evaluate(q(editor) + '.innerText'), 'Owner edit', 'Undo restores the author’s text');
  if (await visible(root)) await click('#assistantClose');
  await openThread(4);
  await openThread(2);
  await click('#reader details.message:not([open]) > summary');
  assert.equal(await evaluate(q(editor) + '.innerText'), 'Owner edit');
  await page.command('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, mobile: false, deviceScaleFactor: 1});
  if (!await visible(reader)) await click('[data-pane-target="reader"]');
  await checkTranslationLayout(true);
  await checkTranslationToggle(true);
  const phoneModes = await evaluate(`[...document.querySelector('#reader details.message[open] [data-message-actions]').children]
    .filter(node => node.getClientRects().length).slice(0,3).map(node => node.dataset.composeMode)`);
  assert.deepEqual(phoneModes, ['reply', 'reply_all', 'forward']);
  const editorBounds = await evaluate(`(() => {const e=document.querySelector('.compose-card').getBoundingClientRect();
    return [e.width,e.left,e.right,innerWidth]})()`);
  assert(editorBounds[0] > 250 && editorBounds[1] >= 0 && editorBounds[2] <= editorBounds[3]);
  await click(launcher);
  assert(await visible(root));
  const rect = () => evaluate(`(() => {const box = document.querySelector('#mailAssistant').getBoundingClientRect();
     const entry = document.querySelector('#assistantInstruction').getBoundingClientRect();return [box.width,innerWidth,entry.bottom,innerHeight]})()`);
  assert(await evaluate(q('#assistantClose') + ' === document.activeElement'));
  const mobile = await rect();
  assert(mobile[0] >= mobile[1] - 2);
  // A reduced visual workspace exposes composer clipping under a software keyboard.
  await page.command('Emulation.setDeviceMetricsOverride', {width: 390, height: 450, mobile: false, deviceScaleFactor: 1});
  await until('composer stays on screen', async () => {const r = await rect(); return r[2] > 0 && r[2] <= r[3] + 1;});
  await click('#assistantPresetLabel');
  await shot('mobile-menu');
  assert(await evaluate('[...document.querySelectorAll("#assistantQuickActions button:not([hidden])")].every(e=>e.getBoundingClientRect().right<=innerWidth && e.getBoundingClientRect().bottom<=innerHeight && e.scrollWidth<=e.clientWidth)'));
  await choose('translate');
  await choose('translate');
  assert.equal(await selection(),'');
  const longCall = await submit('chat', 'Long answer', true);
  const longText = 'Согласована **поставка**.\n- **Упаковка [#1]**\n- Доставка [#987]\n' + 'Срок поставки на склад. '.repeat(60) + 'Готово.';
  longCall.respond(answer(longText));
  await until('visible progressive answer', () => visible('#assistantImmediate'));
  assert(!(await text(turns)).includes('Готово.'));
  assert(!await visible('#assistantStop'));
  await evaluate(q('.assistant-scroll') + '.scrollTop=0');
  await until('new text does not pull the reader down', () => visible('#assistantJump'));
  assert.equal(await evaluate(q('.assistant-scroll') + '.scrollTop'),0);
  await shot('progress');
  await click('#assistantJump');
  await until('jump to current answer', async () => !await visible('#assistantJump'));
  await click('#assistantImmediate');
  await until('full answer without another job', async () => (await text(turns)).includes('Готово.'));
  assert.equal(calls.at(-1),longCall);
  assert(await visible('.assistant-turn:last-child .assistant-answer-text li strong a'));
  await page.command('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]});
  const noMotion = await submit('chat', 'Reduced motion', true);
  assert.equal(await wave('#assistantStatus'), 'none');
  noMotion.respond(answer('Full answer without animation. '.repeat(10)));
  await until('reduced motion', async () => (await text(turns)).includes('Full answer without animation.'));
  assert(!await visible('#assistantImmediate'));
  await page.command('Emulation.setEmulatedMedia',{features:[]});
  const mobileCall = await submit('summary', 'Mobile request', true);
  mobileCall.respond(answer('Mobile answer.'));
  await until('mobile answer', async () => (await text(turns)).includes('Mobile answer.'));
  for (const width of [320,390,768,390]) {
    await page.command('Emulation.setDeviceMetricsOverride', {width, height: 780, mobile: false, deviceScaleFactor: 1});
    await evaluate("document.documentElement.dataset.theme=" + JSON.stringify(width===390?'light':'dark'));
    await until('chat fits '+width, () => evaluate("['#mailAssistant','.assistant-scroll','#assistantForm','.hx-entry'].every(s=>{const e=document.querySelector(s);return e.scrollWidth<=e.clientWidth+1})"));
    await shot(String(width));
  }
  await choose('draft');
  await changeScope('mailbox');
  assert(!await visible('#assistantQuickActions'));
  assert((await text(turns)).includes('Срок доставки.'));
  const acrossReload = await submit('chat','Перепроверь дату доставки.');
  await changeScope('thread');
  assert.equal(await selection(),'draft');
  await key('Escape', 'Escape', 27);
  await key('Escape', 'Escape', 27);
  await until('mobile close', async () => !await visible(root));
  assert(await visible(reader + ' details[open]'));
  assert(await evaluate(q(launcher) + ' === document.activeElement'), 'Mobile close restores the chat launcher');
  await click('[data-pane-target="list"]');
  assert(await visible('[data-thread="archive-2"]'), 'Back to list returns to the owning thread');
  await page.command('Emulation.setDeviceMetricsOverride', {width: 1600, height: 900, mobile: false, deviceScaleFactor: 1});
  // The fixture sees POST before the browser receives its job ID. Reload
  // only once the tab has persisted that ID, while the job is still running.
  await until('pending job ID stored before reload', () => evaluate(`
    Object.keys(sessionStorage).some(key => key.startsWith('mail.assistant.jobs.v1.') &&
      JSON.parse(sessionStorage.getItem(key)).includes(${JSON.stringify(acrossReload.job.id)}))`));
  assert.equal(acrossReload.job.status, 'running');
  await page.navigate('http://127.0.0.1:' + port + '/');
  await openThread(2);
  await click('#reader details.message:not([open]) > summary');
  await until('server draft restored after reload', async () => await visible(editor) && await evaluate(q(editor) + '.innerText') === 'Owner edit');
  await click(launcher);
  await until('answers recovered from history after reload',async () => (await text(turns)).includes('Mobile answer.'));
  assert.equal(await text('.assistant-turn:last-child .assistant-question strong'),'Сводка ветки');
  await changeScope('mailbox');
  await until('pending operation recovered', () => visible('#assistantStop'));
  acrossReload.respond(answer('Ответ после перезагрузки.'));
  await until('later answer belongs to mailbox',async () => (await text(turns)).includes('Ответ после перезагрузки.'));
  await changeScope('thread');
  assert(!(await text(turns)).includes('Ответ после перезагрузки.'));
  const savedJobs = await evaluate('JSON.stringify(sessionStorage)');
  assert(!savedJobs.includes('Mobile request') && !savedJobs.includes('Mobile answer.'),'Persist only opaque job IDs');
  await click('#assistantClose');
  const actions = '#reader details.message[open] [data-compose-mode=';
  await click(actions + 'forward]');
  const forward = '.compose-card[data-draft-id^="forward-"]';
  await until('forward editor', () => visible(forward));
  assert.equal(await evaluate(q(forward + ' .compose-history textarea') + '.value'), 'Forward original');
  assert.equal(await evaluate(q(forward + ' .compose-editor') + '.innerText'), '');
  await click(forward + ' .compose-history summary');
  assert(!await visible(forward + ' .compose-history textarea'));
  await click(forward + ' input[type=checkbox]');
  const mailto = forward + ' .compose-address-entry input';
  await click(mailto);
  await evaluate(q(mailto) + '.value="recipient@example.test"');
  await key('Enter', 'Enter', 13);
  await until('server saved recipients and removed attachment', () => [...outgoing.values()].some(d =>
    d.mode === 'forward' && d.to.includes('recipient@example.test') && !d.attachment_ids.length));
  const forwarded = [...outgoing.values()].find(d=>d.mode==='forward');
  for (const part of [forwarded.body,forwarded.body_html]) {
    assert.equal(part.split('Forward original').length,2,'Preserve original exactly once while folded');
  }
  // Two DOM clicks in the same task exercise the client guard before the POST can complete.
  await evaluate('(() => {const button=' + q(forward + ' [data-compose-send]') + ';button.click();button.click()})()');
  await until('SMTP accepted and copy is pending', async () => (await text(forward + ' .compose-status')).includes('Копия'));
  assert.equal(sendCalls.length, 1);
  await click(forward + ' [data-compose-release]');
  await click('.compose-quick-dialog button.primary');
  await until('separate forward draft alongside pending receipt', () => evaluate('document.querySelectorAll(' + JSON.stringify(forward) + ').length === 2'));
  await click(forward + '[data-delivery=copy_pending] [data-compose-retry-copy]');
  await until('copy retry succeeds without another delivery', () => visible(forward + '[data-delivery=sent]'));
  assert.equal(sendCalls.length, 1); assert.equal(copyCalls.length, 1);
  await click(actions + 'reply_all]');
  const all = '.compose-card[data-draft-id^="reply_all-"]';
  await until('reply all contains copy', async () => (await text(all)).includes('cc@example.test'));
  await click(all + ' .compose-history summary');
  await until('original included in reply', async () => (await text(all + ' .compose-history')).includes('Fixture original'));
  await click('.sidebar [data-new-mail-drafts]');
  await until('all draft modes', () => visible('[data-resume-draft^="reply_all-"]'));
  assert(await visible('[data-resume-draft^="forward-"]'));
  if (process.env.MAIL_COMPOSE_SCREENSHOTS) {
    const {writeFile} = await import('node:fs/promises');
    await writeFile(join(process.env.MAIL_COMPOSE_SCREENSHOTS,'composer-drafts.png'),
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  }
  await click('[data-resume-draft^="reply_all-"]');
  await click('#reader [data-edit-draft]');
  await until('edit a reply in the drafts window', () => visible('#newMailContent ' + all));
  assert.equal(await evaluate('document.querySelectorAll(' + JSON.stringify(all) + ').length'), 1);
  await click('#newMailClose');
  await click('[data-server-folder][title="INBOX"]');
  await click('[data-thread="archive-2"]');
  await until('return inline when minimized', () => visible('.messages ' + all));
  assert(await visible('.messages ' + all + ' .compose-help'));
  await evaluate(q('.reader-order') + '.value="oldest";' + q('.reader-order') + '.dispatchEvent(new Event("change",{bubbles:true}))');
  assert(await evaluate(q(all) + '.compareDocumentPosition(document.querySelector(".messages details.message")) & Node.DOCUMENT_POSITION_PRECEDING'));
  const keptCaret = await evaluate(`(() => {
    const composer = document.querySelector(${JSON.stringify(all)}), field = composer.querySelector('input[type=text]');
    const selectOrder = value => {
      const select = document.querySelector('.reader-order');
      select.value = value; select.dispatchEvent(new Event('change', {bubbles:true}));
    };
    selectOrder('newest');
    field.focus(); field.value = 'recipient@example.test'; field.setSelectionRange(3, 5);
    const incremental = document.createElement('div');
    incremental.className = 'history-heading'; composer.parentElement.append(incremental);
    selectOrder('oldest');
    const afterHistory = Boolean(composer.compareDocumentPosition(incremental) & Node.DOCUMENT_POSITION_PRECEDING);
    incremental.remove();
    return [afterHistory, field === document.activeElement, field.selectionStart, field.selectionEnd];
  })()`);
  assert.deepEqual(keptCaret, [true, true, 3, 5], 'Late history stays above the oldest-first draft without moving the caret');
  await click(all + ' header button');
  await click('.compose-quick-dialog button:first-child');
  assert(await visible(all));
  await click(all + ' header button');
  await click('.compose-quick-dialog button.danger');
  await until('discarded after confirmation', async () => !await visible(all));
  await click('[data-read-source="server"]');
  await click('[data-thread="imap-9"]');
  await until('Live-only original opens', async () => (await text('#reader')).includes('Live only body'));
  assert(!await visible(launcher));
  assert(!await visible('#reader details[open] [data-action="hermes"]'), 'Live-only mail has no archive authorization');
  await click(actions + 'reply]');
  await until('live draft uses the signed message reference', () => opens.at(-1)?.source.read_binding === 'fixture-live-selector');
  const liveEditor = '.compose-card[data-draft-id="reply-fixture-live-selector"]';
  smtpConfigured = false;
  await click(liveEditor + ' [data-compose-send]');
  await until('unconfigured SMTP preserves draft and shows the server error', async () => (await text(liveEditor + ' .compose-status')).includes('Проверьте настройки SMTP.'));
  assert.equal(outgoing.get('reply-fixture-live-selector').status, 'draft');
  smtpConfigured = true;
  await evaluate('Array.from(' + q(liveEditor) + '.querySelectorAll("button")).find(b=>b.textContent === "Загрузить состояние").click()');
  await until('safe to submit after refreshed server state', () => evaluate('!' + q(liveEditor + ' [data-compose-send]') + '.disabled'));
  await click(liveEditor + ' [data-compose-send]');
  await until('uncertain SMTP outcome locks sending', async () => (await text(liveEditor + ' .compose-status')).includes('не подтвердил результат'));
  assert(!await visible(liveEditor + ' [data-compose-send]'));
  const ack = () => evaluate('Array.from(' + q(liveEditor) + '.querySelectorAll("button")).find(b=>b.textContent === "Закрыть после проверки").click()');
  await ack();
  await click('.compose-quick-dialog button:first-child');
  assert.equal(outgoing.get('reply-fixture-live-selector').status, 'unknown');
  await ack();
  await click('.compose-quick-dialog button.primary');
  await until('manual resolution never resends', () => outgoing.get('reply-fixture-live-selector').status === 'unknown_closed');
  assert.deepEqual(sendCalls.filter(id => id === 'reply-fixture-live-selector'), ['reply-fixture-live-selector']);
  await click('[data-read-source="archive"]');
  for (const [width, anchor] of [[1440, 4], [390, 2]]) {
    const mobile = width === 390;
    await page.command('Emulation.setDeviceMetricsOverride', {width, height: mobile ? 844 : 900, mobile:false, deviceScaleFactor:1});
    async function selectFolder(path) {
      if (mobile && !await visible('[data-server-folder][title="' + path + '"]')) {
        if (await visible('[data-pane-target="list"]')) await click('[data-pane-target="list"]');
        await click('[data-pane-target="folders"]');
      }
      await click('[data-server-folder][title="' + path + '"]');
    }
    await selectFolder('INBOX');
    await openThread(anchor);
    await click(actions + 'reply_all]');
    const note = 'Delivery navigation ' + width;
    await until('reply editor for delivery test', () => visible(all + ' .compose-editor'));
    await evaluate(q(all + ' .compose-editor') + '.innerText=' + JSON.stringify(note) + ';' +
      q(all + ' .compose-editor') + '.dispatchEvent(new Event("input",{bubbles:true}))');
    const id = await evaluate(q(all) + '.dataset.draftId'), draft = outgoing.get(id);
    await until('reply body persisted', () => draft.body === note);
    const card = '[data-draft-id="' + id + '"]';
    const before = sendCalls.length;
    let accept;
    deliveryScenario = {anchor, id, polls:0, fullReads:0, readerRequests:0, loseResponse:mobile,
      acceptance:new Promise(resolve => { accept = resolve; })};
    await evaluate('window.beforeSendFolder=document.querySelector(\'[data-server-folder][title="INBOX"]\');' +
      '(() => {const button=' + q(card + ' [data-compose-send]') + ';button.click();button.click()})()');
    await until('instant outgoing card before response', () => visible(card + ' .compose-outgoing'));
    assert((await text(card)).includes(note));
    assert(await evaluate('window.beforeSendFolder===' + q('[data-server-folder][title="INBOX"][aria-pressed=true]')));
    await until('one pending POST', () => sendCalls.length === before + 1);
    // Leave before the browser even knows if the POST succeeded.
    await selectFolder('Filed');
    await openThread(6);
    assert(!await visible(card));
    accept();
    await selectFolder('INBOX');
    await openThread(anchor);
    await until('sending receipt restored on return', () => visible(card + '[data-outgoing="sending"]'));
    await page.navigate('http://127.0.0.1:' + port + '/');
    // Page.navigate can resolve while the old mobile reader is still visible.
    // Wait for the new document's inbox before deciding which pane to leave.
    await until('fresh inbox after delivery reload', () =>
      evaluate('!window.beforeSendFolder && ' + q('[data-thread="archive-' + anchor + '"]') + '?.checkVisibility()'));
    await selectFolder('INBOX');
    await openThread(anchor);
    await until('reload recovers pending delivery', () => visible(card + '[data-outgoing="sending"]'));
    assert.equal(sendCalls.length, before + 1);
    const steadyReads = deliveryScenario.fullReads, steadyPolls = deliveryScenario.polls;
    await until('two lightweight polls during unchanged delivery', () => deliveryScenario.polls >= steadyPolls + 2);
    assert.equal(deliveryScenario.fullReads, steadyReads, 'Unchanged status polls must not download the full draft');
    let beforeChange = deliveryScenario.fullReads;
    if (mobile) {
      Object.assign(draft,{status:'draft',error:'delivery_rejected',message_id:null,version:draft.version + 1});
      await until('known SMTP rejection returns the original editable draft', () => visible(card + ' [data-compose-send]'));
      assert.equal(await evaluate(q(card + ' .compose-editor') + '.innerText'),note);
      assert.equal(deliveryScenario.fullReads, beforeChange + 1, 'Restore the full editable draft on confirmed rejection');
      assert((await text(card + ' .compose-status')).trim().length > 0);
      assert.equal(sendCalls.length, before + 1, 'Rejection must not automatically retry SMTP');
      await click(card + ' [data-compose-send]');
      await until('explicit retry starts one new attempt', () => sendCalls.length === before + 2);
      await until('retry receipt accepted before checking the next status', () => visible(card + '[data-outgoing="sending"]'));
    }
    beforeChange = deliveryScenario.fullReads;
    Object.assign(draft,{status:'copy_pending', error:'copy_in_progress', version:draft.version + 1});
    await until('SMTP accepted while sent copy is unfinished', () => visible(card + '[data-outgoing="copy_pending"]'));
    assert.equal(deliveryScenario.fullReads,beforeChange + 1, 'A changed delivery state fetches one full receipt');
    assert(!await visible(card + ' [data-compose-send]'));
    assert(!await visible(card + ' [data-compose-retry-copy]'));
    const copyId = 100 + anchor;
    const sentCopy = {...message(copyId, anchor), message_id:draft.message_id, folder:'Sent',
      mailbox_locations:[{folder:'Sent',uid:copyId,uid_validity:epoch}], body_text:note,
      sender:'Owner <owner@example.test>', received_at:new Date().toISOString()};
    // The same RFC message may also be delivered to ourselves. Only the
    // archive's confirmed Sent location can replace this receipt.
    deliveryScenario.copy = mobile ? null : {...sentCopy, folder:'INBOX',
      mailbox_locations:[{folder:'INBOX',uid:copyId,uid_validity:epoch}], body_text:'Self-addressed copy'};
    const readsBeforeCompletion = deliveryScenario.readerRequests;
    Object.assign(draft,{status:'sent',error:null,version:draft.version + 1});
    if (!mobile) {
      await until('wrong folder cannot consume receipt with the same Message-ID', async () =>
        await visible(card + '[data-outgoing="sent"]') && (await text(reader)).includes('Self-addressed copy'));
      deliveryScenario.copy = sentCopy;
      deliveryScenario.indexed = true;
      for (const stream of streams) stream.write('event: sync\ndata: {}\n\n');
    } else {
      await until('confirmed receipt remains visible before late archive indexing', () => visible(card + '[data-outgoing="sent"]'));
      // Allow the initial forced reader refresh to return without the Sent
      // copy. No SSE notification arrives for this mobile connection.
      await until('first post-delivery history read completed without the copy', () =>
        deliveryScenario.readerRequests > readsBeforeCompletion);
      deliveryScenario.copy = sentCopy;
      deliveryScenario.indexed = true;
    }
    await until('real copy replaces receipt', async () => !await visible(card) && (await text(reader)).includes(note));
    assert.equal(await evaluate('Array.from(document.querySelectorAll("#reader details.message")).filter(e=>e.textContent.includes(' +
      JSON.stringify(note) + ')).length'), 1);
    assert.equal(sendCalls.length, before + (mobile ? 2 : 1));
    assert(deliveryScenario.polls > 0);
    deliveryScenario = undefined;
  }
  // C1 uses the actual reader, job API, navigation, responsive chat and session
  // storage. No external model or messages participate in this exercise.
  for (const width of [1440,390]) {
    visits=0;
    terms=[];
    const mobile=width<700;
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await openThread(2);
    const desk='#mailContextPage';
    const action=name=>'[data-hd="'+name+'"]';
    async function section(name) {
      await click('#mailContextMenu');
      await click(action(name));
    }
    const before=calls.length;
    await click(launcher);
    assert.equal(visits,0);
    await section('overview');
    await until('First explicit visit',()=>visits===1 && calls.length===before+1);
    assert.equal(calls.at(-1).body.preset,'overview');
    assert.match(await text(desk),/Первый обзор/);
    const sources=[1,2].map(id=>({id,sender:'Author '+id,date:receivedAt,quote:textOf(id)}));
    calls.at(-1).respond({agreements:[{text:'Доставка во вторник',sources:[sources[0]]}],
      questions:[{text:'Нужен ли пропуск?',sources:[sources[1]]}],
      conflicts:[{text:'Время разгрузки различается',sources}],total:2,analysed:2,partial:true},200,'overview');
    const source=desk+' article [data-context-source="1"]';
    await until('Overview with original',()=>visible(source));
    assert.match(await text(desk),/Требует уточнения/);
    await shot('context-'+width);
    await click(source);
    await until('Source card',async()=> (await text('#reader details[open][data-active-mail] .letter')).includes(textOf(1)));
    if (mobile) await click(launcher);
    await until('Overview remains available',()=>visible(source));
    assert.equal(visits,1);
    await section('chat');
    await click('#assistantClose');
    await evaluate(`(() => {
      const body=document.querySelector('#reader details[open][data-active-mail] .letter-body');
      body.scrollIntoView({block:'center'});
      const range=document.createRange();
      range.selectNodeContents(body);
      const selection=getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    })()`);
    await until('Selection in reader',()=>visible('#fragmentHermes'));
    await shot('fragment-'+width);
    await click('#fragmentHermes');
    await until('Only the selected text',async()=>await text(desk+' blockquote')===textOf(1));
    assert.equal(calls.length,before+1);
    await click(action('explain'));
    await until('Explanation',()=>calls.length===before+2);
    assert.deepEqual(calls.at(-1).body,{scope:'thread',thread_anchor:2,folder_path:'INBOX',
      email_id:1,preset:'explain_selection',selection:textOf(1)});
    calls.at(-1).respond({text:'Подтверждена приёмка'},200,'explain_selection');
    await until('Explanation result',async()=>(await text(desk)).includes('Подтверждена приёмка'));
    await click(action('translate'));
    await until('Selection translation',()=>calls.length===before+3);
    await click(action('stop'));
    await until('Context job cancelled',()=>calls.at(-1).job.status==='cancelled');
    await click(action('addTerm'));
    await until('Term',()=>visible(desk+' [name=meaning]'));
    assert.equal(terms.length,0);
    assert.equal(await evaluate(q(desk+' [name=term]')+'.value'),textOf(1));
    await evaluate(q(desk+' [name=meaning]')+'.value="Согласование"');
    await click(action('saveTerm'));
    await until('Term confirmed',()=>terms.length===1 && visible(action('editTerm')));
    assert.deepEqual(terms,[{term:textOf(1),meaning:'Согласование'}]);
    assert(!await evaluate('JSON.stringify(sessionStorage).includes("Подтверждена приёмка")'));
    await section('overview');
    await until('Repeated visit',()=>visits===2 && calls.length===before+4);
    assert.match(await text(desk),/После последнего визита/);
    await click('#assistantClose');
    await until('Close cancels analysis',()=>calls.at(-1).job.status==='cancelled');
    const previous=digests;
    await click(launcher);
    await section('today');
    await until('Today counts',()=>visible('[data-today=summary]'));
    assert.equal(digests,previous);
    for (const group of ['tasks','late','wait','mail']) {
      await click('[data-today='+group+']');
      await until('Today opens group',()=>visible('[data-today=source]'));
      assert((await text(desk)).includes(threadName(4)));
      await click('[data-today=back]');
    }
    await click('[data-today=summary]');
    await until('Daily facts and assumptions',async()=>(await text(desk)).includes('Может понадобиться пропуск'));
    assert.equal(digests,previous+1);
    assert.match(await text(desk),/Факты и изменения/);
    await shot('today-'+width);
    await click('[data-today=source]');
    await until('Daily source opens correct letter',async()=>!await visible(root) && (await text(reader)).includes(textOf(4)));
    await click(launcher);
    await section('review');
    await until('Draft list',async()=>await visible('[data-review=draft]') || (await text(desk)).includes('Сохранённых черновиков пока нет'));
    await section('search');
    async function enter(name,value) {
      const field=q(desk+' [name='+name+']');
      await evaluate(field+'.value='+JSON.stringify(value)+';'+field+'.dispatchEvent(new Event("input",{bubbles:true}))');
    }
    const query='Найди TEST-7 от склада с вложениями за неделю';
    const count=searches.length;
    const parsed=interpretations.length;
    await enter('phrase',query);
    await click(action('parse'));
    await until('Editable filters',async()=>await evaluate(q(desk+' [name=words]')+'.value')==='TEST-7');
    assert.equal(interpretations.length,parsed+1);
    assert.deepEqual(Object.keys(interpretations.at(-1)).sort(),['phrase','timezone']);
    assert.equal(interpretations.at(-1).phrase,query);
    assert.equal(searches.length,count);
    await enter('sender','Анна');
    await enter('words','');
    await shot('query-'+width);
    await click(action('results'));
    await until('Filtered archive results',async()=>await visible('#hermesSearchFilters') && (await text('#rows')).includes('Поиск TEST-7'));
    assert.equal(searches.at(-1).q,'');
    assert.equal(searches.at(-1).scope,'archive');
    assert.deepEqual(searches.at(-1).conditions,{sender:'Анна',period:'week',clip:true,timezone:interpretations.at(-1).timezone});
    await shot('results-'+width);
    await click('#hermesSearchFilters');
    await until('Reopen last criteria',()=>visible(action('results')));
    assert.equal(await evaluate(q(desk+' [name=sender]')+'.value'),'Анна');
    await enter('words','TEST-7');
    await enter('mark','favorite');
    await click(action('results'));
    await until('Refine without second interpretation',async()=>searches.length===count+2 && (await text('#rows')).includes('Поиск TEST-7'));
    assert.equal(searches.at(-1).q,'TEST-7');
    assert.equal(searches.at(-1).filter,'favorite');
    assert.match(await text('#hermesSearchFilters'),/Избранное/);
    assert.equal(interpretations.length,parsed+1);
    await click('#rows [data-thread]');
    await until('Search opens original',async()=>(await text(reader)).includes(textOf(6)));
    console.log('C2 '+width+'px dashboard, sources, drafts, interpretation, editable criteria and results OK');
    console.log('C1 '+width+'px actual reader, visits, source, selection, stop, dictionary OK');
  }
  // H2. A restarted server has no live jobs and a new browser has no
  // session storage. The mailbox, a thread and its neighbour stay distinct.
  for (const width of [1440,390,320]) {
    const mobile=width<700;
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.command('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]});
    const saved = (scope,n) => ({
      id:crypto.randomUUID(),status:'done',saved:true,created_at:receivedAt,
      context:scope==='mailbox' ? {scope,instruction:'All mail'} :
        {scope:'thread',thread_anchor:1,folder_path:'Filed',email_id:1,instruction:'Prior question '+n},
      result:answer(scope==='mailbox' ? 'Mailbox only' : 'Prior reply '+n),
    });
    jobs.clear();
    history.clear();
    history.set(2,Array.from({length:26},(_,i)=>saved('thread',i+1)));
    history.set('mailbox',[saved('mailbox',1)]);
    const fresh = async()=>{
      await evaluate('sessionStorage.clear()');
      await page.navigate('http://127.0.0.1:'+port+'/');
      await openThread(2);
      await click(launcher);
    };
    await fresh();
    await until('Latest page of history',()=>visible('[data-history-older]:enabled'));
    assert.equal(await evaluate(q(turns)+'.children.length'),24);
    assert(!(await text(turns)).includes('Mailbox only'));
    await click('[data-history-older]');
    await until('Older exchanges',()=>evaluate(q(turns)+'.children.length===26'));
    assert.equal(await text('.assistant-turn:first-child .assistant-answer-text'),'Prior reply 1');
    const target = '.assistant-turn:last-child [data-feedback]';
    const job_id = history.get(2).at(-1).id;
    const field = '.assistant-feedback textarea';
    async function rule(value) {
      await evaluate(`(() => {const e=${q(field)};e.value=${JSON.stringify(value)};e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    }
    const count = feedbackCalls.length;
    await click(target);
    assert.match(await text('.assistant-feedback strong'),/чате/);
    assert(await visible('[data-feedback-save]:disabled'));
    assert(await visible('[data-feedback-suggest]:disabled'));
    await rule('Сначала срок');
    await click('[data-feedback-suggest]');
    await until('Editable suggestion',()=>visible('[data-feedback-undo]:enabled'));
    assert.equal(await evaluate(q(field)+'.value'),'В начале ответа указывай ближайший срок.');
    assert.deepEqual(feedbackCalls.at(-1),{kind:'correction',job_id,comment:'Сначала срок'});
    assert.equal(feedbackCalls.length,count+1);
    await shot('feedback-'+width);
    assert(await evaluate(q('.assistant-feedback')+'.scrollWidth <= '+q('.assistant-feedback')+'.clientWidth + 1'));
    await click('[data-feedback-undo]');
    assert.equal(await evaluate(q(field)+'.value'),'Сначала срок');
    await rule('Сначала срок, затем ответственный');
    feedbackConflict=true;
    await click('[data-feedback-save]');
    await until('Conflict with existing rule',async()=>(await text('.feedback-status')).includes('уже есть'));
    assert.equal(await evaluate(q(field)+'.value'),'Сначала срок, затем ответственный');
    feedbackConflict=false;
    await rule('Сначала сроки по каждому проекту');
    await click('[data-feedback-save]');
    await until('Explicit save',()=>visible('.feedback-receipt'));
    assert.deepEqual(feedbackCalls.at(-1),{job_id,kind:'correction',text:'Сначала сроки по каждому проекту'});
    await click(target);
    await click('[data-feedback-success]');
    assert(await visible('[data-feedback-suggest]:enabled'));
    await rule('Показывай результат списком');
    await click('[data-feedback-save]');
    await until('Manual success',async()=>!await visible(field));
    assert.deepEqual(feedbackCalls.at(-1),{job_id,kind:'success',text:'Показывай результат списком'});
    await click(target);
    await click('[data-feedback-success]');
    slowFeedback=true; finishFeedback=undefined;
    await click('[data-feedback-suggest]');
    await until('Delayed suggestion',()=>Boolean(finishFeedback));
    await changeScope('mailbox');
    slowFeedback=false; finishFeedback();
    await until('Feedback isolated by chat',async()=>await text('.assistant-answer-text')==='Mailbox only');
    assert(!await visible(field));
    await changeScope('thread');
    await until('Conversation still available',()=>visible('[data-history-older]:enabled'));
    assert(!await visible(field));
    assert.equal(feedbackCalls.length,count+5);
    console.log('H5 '+width+'px correction, suggestion, conflict, manual success and scope change OK');
    const continuation=await submit('chat','Repeat last item');
    assert.equal(continuation.body.history.length,12);
    assert.deepEqual(continuation.body.history.slice(-2),[
      {role:'user',content:'Prior question 26'},{role:'assistant',content:'Prior reply 26'}]);
    await changeScope('mailbox');
    await until('Mailbox separated from thread',async()=>await text('.assistant-answer-text')==='Mailbox only');
    holdHistory=2;
    await changeScope('thread');
    await until('Delayed history snapshot',()=>Boolean(releaseHistory));
    continuation.respond(answer('Newest reply'));
    await until('New answer before old snapshot',async()=>(await text(turns)).includes('Newest reply'));
    releaseHistory();
    releaseHistory=null;
    await until('History response received',()=>visible('[data-history-clear]:enabled'));
    assert.equal(await text('.assistant-turn:last-child .assistant-answer-text'),'Newest reply');
    await click('#assistantClose');
    historyOffline=true;
    await click(launcher);
    await until('Offline recovery',()=>visible('[data-history-retry]:enabled'));
    assert((await text(turns)).includes('Newest reply'));
    const isolated=await submit('chat','During sync failure');
    assert.deepEqual(isolated.body.history,[],'An unverified old answer must not be sent after an offline clear');
    isolated.respond(answer('Independent reply'));
    await until('Offline fresh answer',async()=>(await text(turns)).includes('Independent reply'));
    historyOffline=false;
    await click('[data-history-retry]');
    await until('Reconnected',()=>visible('[data-history-clear]:enabled'));
    assert.equal(await evaluate(q(turns)+'.children.length'),24);
    assert.equal((await text(turns)).split('Newest reply').length,2);
    const cleared=clearRequests.length;
    await click('[data-history-clear]');
    await click('[data-history-cancel]');
    assert.equal(clearRequests.length,cleared);
    historyConflict=true;
    await click('[data-history-clear]');
    await click('[data-history-confirm]');
    await until('Busy history',async()=>(await text('.assistant-history')).includes('Дождитесь ответа'));
    assert((await text(turns)).includes('Newest reply'));
    historyConflict=false;
    await click(target);
    await click('[data-feedback-success]');
    await click('[data-feedback-suggest]');
    await until('Proposal before clearing history',()=>visible('[data-feedback-save]:enabled'));
    const beforeClear=feedbackCalls.length;
    await evaluate("window.detachedSave=document.querySelector('[data-feedback-save]')");
    await click('[data-history-clear]');
    await click('[data-history-confirm]');
    await until('Clear only the thread',()=>evaluate(q(turns)+'.children.length===0'));
    assert(!await visible(field));
    await evaluate("window.detachedSave.click();delete window.detachedSave");
    assert.equal(feedbackCalls.length,beforeClear);
    assert.deepEqual(clearRequests.slice(cleared),[2]);
    await fresh();
    await until('No history after reload',()=>visible('.assistant-intro'));
    await changeScope('mailbox');
    await until('Mailbox unaffected by clear',async()=>await text('.assistant-answer-text')==='Mailbox only');
    await click('#assistantClose');
    const translation=saved('thread',27);
    translation.result.kind='translate';
    history.set(2,[translation]);
    await fresh();
    await click('[data-feedback]');
    assert.match(await text('.assistant-feedback strong'),/переводов/);
    await key('Escape','Escape',27);
    assert(!await visible(field));
    await click('[data-assistant-translation]');
    await until('Restored translation placed on original letter',()=>visible('.hermes-translation[data-anchor="1"]'));
    history.delete(2);
    await evaluate(`(() => {
      const updates=new BroadcastChannel('mail-panel-session');
      updates.postMessage({scope:document.querySelector('meta[name=mail-draft-scope]').content,
        action:'chat-cleared',jobs:[${JSON.stringify(translation.id)}]});
      updates.close();
    })()`);
    await until('A clear in a sibling tab removes the translation',()=>evaluate('!document.querySelector(".hermes-translation")'));
    await click(launcher);
    await until('Empty thread restored',()=>evaluate('!document.querySelector("#assistantMessages .assistant-turn")'));
    await click('#assistantClose');
    console.log('H2 '+width+'px persisted history, paging, follow-up, late result, reconnect, scoped clear OK');
  }
  assert.deepEqual(writes, [], 'The browser must only use the expected synthetic operations');
  assert.equal(page.counts.runtimeExceptions, 0);
  assert.equal(page.counts.blockedHttpDestinations, 0);
  console.log('Hermes assistant Chromium smoke passed.');
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections(); server.close();
}
