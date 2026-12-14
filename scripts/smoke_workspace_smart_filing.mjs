// node scripts/smoke_workspace_smart_filing.mjs [chromium-path] (Node 22+)
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/google-chrome', '/usr/bin/chromium',
].find(path => path && existsSync(path));
assert(chrome, 'Pass the Chromium executable path');

const folders = ['INBOX', 'Склад', 'Счета', 'Локальная'].map(path => ({
  path, delimiter:'/', selectable:true, kind:path === 'INBOX' ? 'inbox' : 'folder',
  archive_ready:true, move_target:path !== 'Локальная', archive_only:path === 'Локальная',
}));
function makeRule(name, destination, value) {
  return {name, destination, enabled:true, match:'all', filters:[{field:'subject', operator:'contains', value}]};
}
const rules = [
  {rule:makeRule('Складские заявки', 'Склад', 'заявка на приёмку'), reason:'Повторяющийся тип заявки.'},
  {rule:makeRule('Оплата счетов', 'Счета', 'счёт на оплату'), reason:'Типовые счета поставщиков.'},
];
const messages = [
  {archive_id:31, sender:'warehouse@example.test', subject:'Заявка на приёмку оборудования',
    received_at:'2025-02-01T10:00:00Z', source:'INBOX', destination:'Склад', rule_name:rules[0].rule.name},
  {archive_id:12, sender:'billing@example.test', subject:'Счёт на оплату доставки',
    received_at:'2024-06-07T10:30:00Z', source:'Склад', destination:'Счета', rule_name:rules[1].rule.name},
];
const streams = new Set();
let state;
const server = createServer(async (req, res) => {
  const {pathname} = new URL(req.url, 'http://fixture.invalid');
  res.setHeader('Cache-Control', 'no-store');
  const json = (body, status = 200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'}); res.write(': fixture\n\n');
    streams.add(res); res.on('close', () => streams.delete(res)); return;
  }
  if (pathname.endsWith('/folders')) return json({enabled:true, move_enabled:true,
    archive:{state:'ready',messages_archived:messages.length}, folders});
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders/threads')) return json({archived:true, uid_validity:7, scanned:0, total:0, threads:[]});
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (req.method === 'POST' && pathname.startsWith('/api/workspace/smart-filing/')) {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (pathname.endsWith('/propose')) {
      state.requests.push(body);
      if (state.empty) return json({reason:'Нет подходящих правил.', rules:[], messages:[], token:null});
      return json({reason:'Правила для выбранной папки.', rules, messages:messages.slice(0,1),
        total:messages.length, next_offset:1, token:'fixture-preview-'+state.requests.length});
    }
    if (pathname.endsWith('/page')) {
      state.pages.push(body);
      state.respondPage = status => json(status === 409 ? {detail:'Предпросмотр устарел.'} :
        {messages:messages.slice(1), total:messages.length, next_offset:null}, status);
      return;
    }
    if (pathname.endsWith('/confirm')) {
      state.confirms.push(body);
      if (state.stale) return json({detail:{code:'preview_changed'}},409);
      return json({saved:2, revision:4, queued:messages.length});
    }
  }
  if (req.method !== 'GET') state.unexpected.push(req.method+' '+pathname);
  return json({},404);
});

async function exercise(browser, port, width) {
  state = {requests:[], confirms:[], pages:[], unexpected:[], stale:false, empty:false};
  const page = await browser.page(), mobile = width < 600;
  const {click, until, visible} = browserFormControls(page, mobile);
  const dialog = '#smartFilingDialog', confirm = '#smartFilingConfirm', result = '#smartFilingResult';
  const contents = s => page.inspect('document.querySelector('+JSON.stringify(s)+')?.innerText');
  const enabled = s => page.inspect('!!document.querySelector('+JSON.stringify(s)+')?.matches(":enabled")');
  async function tree(path) {
    if (mobile && !await visible('.tree-more[data-tree-path="'+path+'"]')) await click('[data-pane-target=folders]');
    await click('.tree-more[data-tree-path="'+path+'"]');
  }
  async function open(path) {
    await tree(path);
    await click('#treeSmartFiling');
    await until('Smart filing opens', () => visible(dialog));
  }
  async function preview({stalePage = false} = {}) {
    await until('Preview and explicit confirm available', async () => await visible(confirm) && await enabled(confirm));
    assert(!await visible('[data-smart-filing-message="12"]'));
    assert((await contents(result)).includes('2 письма'));
    const previousPages = state.pages.length;
    await click('[data-smart-filing-more]');
    await until('The page request is in flight', () => state.pages.length === previousPages+1);
    assert.deepEqual(state.pages.at(-1), {path:'INBOX', rules:rules.map(item => item.rule),
      token:'fixture-preview-'+state.requests.length, offset:1});
    assert(!await enabled(confirm), 'Confirmation is disabled while fetching more letters');
    state.respondPage(stalePage ? 409 : 200);
    if (stalePage) {
      await until('Changed page requires a fresh proposal', () => visible('#smartFilingRetry'));
      assert(!await visible(confirm));
      return;
    }
    await until('Other server page shown', () => visible('[data-smart-filing-message="12"]'));
    for (const item of messages) {
      const body = await contents('[data-smart-filing-message="'+item.archive_id+'"]');
      assert(body && body.includes(item.subject) && body.includes(item.source) && body.includes(item.destination));
    }
    const body = await contents(result);
    for (const item of rules) assert(body.includes(item.rule.name) && body.includes(item.rule.filters[0].value));
    assert(await page.inspect('document.querySelector("#smartFilingDialog").scrollWidth <= document.querySelector("#smartFilingDialog").clientWidth+1'));
  }
  try {
    await page.command('Emulation.setDeviceMetricsOverride', {width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await tree('Локальная');
    assert(!await visible('#treeSmartFiling'), 'A local-only folder cannot launch server filing');
    await page.inspect('document.querySelector("#treeFolderMenu").hidePopover()');
    await open('INBOX');
    await preview();
    assert.deepEqual(state.requests, [{path:'INBOX'}]);
    assert.equal(state.confirms.length, 0);
    await click('#smartFilingClose');
    assert.equal(state.confirms.length, 0);
    if (mobile) await click('[data-pane-target=list]');
    await click('.list-menu > summary');
    await click('#smartFilingSettings');
    await preview({stalePage:true});
    assert.equal(state.confirms.length, 0, 'Reading a stale page never saves rules');
    await click('#smartFilingRetry');
    await preview();
    assert.equal(state.requests.length, 3);
    state.stale = true;
    await click(confirm);
    await until('Stale result allows retry', () => visible('#smartFilingRetry'));
    assert(!await visible(confirm) || !await enabled(confirm));
    assert.deepEqual(state.confirms[0], {path:'INBOX', rules:rules.map(item => item.rule), token:'fixture-preview-3'});
    state.stale = false;
    await click('#smartFilingRetry');
    await preview();
    assert.equal(state.confirms.length, 1, 'A refreshed preview needs its own confirmation');
    await click(confirm);
    await until('Confirmation completes', async () => state.confirms.length === 2 &&
      /2/.test(await contents('#smartFilingStatus')) && (!await visible(confirm) || !await enabled(confirm)));
    assert.deepEqual(state.confirms[1], {path:'INBOX', rules:rules.map(item => item.rule), token:'fixture-preview-4'});
    await click('#smartFilingClose');
    state.empty = true;
    await open('Склад');
    await until('Empty response displayed', async () => (await contents(dialog)).includes('Нет подходящих правил.'));
    assert(!await visible(confirm) || !await enabled(confirm));
    assert.equal(state.confirms.length, 2);
    assert.deepEqual(state.unexpected, []);
    assert.deepEqual(page.counts, {runtimeExceptions:0, blockedHttpDestinations:0});
    console.log('PASS '+width+'px: rule previews, per-message destinations, cancel, stale review, explicit confirm and empty result');
  } finally { await page.close(); }
}

let browser;
try {
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440,height:900}, 8000);
  for (const width of [1440,390]) await exercise(browser, port, width);
} finally {
  await browser?.close();
  for (const res of streams) res.end();
  server.closeAllConnections(); server.close();
}
