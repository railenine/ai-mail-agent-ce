// node scripts/smoke_workspace_settings.mjs /path/to/chromium
// Only the local fixture below is reachable. Browser preferences must not write mail.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const api = '/api/workspace';
const unexpected = [];
let settings, reads, writes;
const server = createServer(async (req, res) => {
  const {pathname} = new URL(req.url, 'http://fixture.invalid');
  const json = (object, status = 200) => {
    res.writeHead(status, {'Content-Type': 'application/json; charset=utf-8'});
    res.end(JSON.stringify(object));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw = await readFile(new URL('..' + file, import.meta.url)).catch(error => {
      if (error.code !== 'ENOENT') throw error;
      unexpected.push(file);
    });
    if (!raw) return json({}, 404);
    res.writeHead(200, {'Content-Type': type + '; charset=utf-8'});
    return res.end(pathname === '/' ? raw.toString().replace('</head>',
      '<meta name="mail-draft-scope" content="' + 'a'.repeat(64) + '"></head>') : raw);
  }
  if (pathname === api + '/compose/lookup' && req.method === 'POST') return json({drafts:[]});
  const section = pathname.match(/^\/api\/workspace\/settings\/(sync|profile|learning)$/)?.[1];
  if (section) {
    if (req.method === 'GET') {
      reads.push(section);
      return json(settings[section]);
    }
    if (req.method === 'PUT') {
      let raw = '';
      req.setEncoding('utf8');
      for await (const chunk of req) raw += chunk;
      const payload = JSON.parse(raw);
      writes.push({section, payload});
      if (payload.revision !== settings[section].revision) return json({}, 409);
      settings[section] = {...settings[section], ...payload, revision:String(+payload.revision + 1)};
      if (section === 'learning') settings.learning.since = payload.mode === 'new' ? '2026-12-12T12:00:00Z' : null;
      return json(settings[section]);
    }
  }
  if (req.method === 'GET') {
    if (req.url === api + '/folder-threading?path=Orders') return json({mode:'normal',rules:[],revision:0});
    if (pathname === api + '/filing-filters') return json({rules:[],revision:0});
    if (pathname === api + '/filing-filters/destinations') return json({destinations:['Orders']});
    if (pathname.endsWith('/events')) {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      return res.write(': synthetic stream\n\n');
    }
    if (pathname === '/api/tasks/') return json([]);
    if (pathname === api + '/agent-folders') return json([{id:33,name:'Projects',parent_id:null,unread:0}]);
    if (pathname === api + '/folders') return json({enabled:true, archive:{state:'ready',messages_archived:1},
      folders:['INBOX','Orders'].map(path => ({path,kind:path==='INBOX'?'inbox':'folder',
        selectable:true,archive_ready:true,move_target:true,delimiter:'/'}))});
    if (pathname === api + '/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,has_more:false,
      threads:[{archive_id:700,uids:[100],message_count:1,sender:'Author 700',
        subject:'Test',received_at:'2026-04-04T10:00:00Z',unread:false}]});
  }
  if (pathname.startsWith('/api/')) unexpected.push(req.method + ' ' + req.url);
  return json({}, 404);
});

async function exercise(page, port, width) {
  settings = {
    learning: {revision:'0',mode:'all',enabled:true,since:null},
    sync: {revision:'1',interval_seconds:30,reserve_gb:2,state:'idle',last_scan_at:null,connected:true},
    profile: {revision:'1',name:'Алексей',role:'Менеджер',duties:['Контроль поставок'],preferences:['Краткие ответы']},
  };
  reads = [];
  writes = [];
  const mobile = width === 390;
  await page.command('Emulation.setDeviceMetricsOverride', {width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  const {until,visible,click,set} = browserFormControls(page, mobile);
  const dialog = '#mailSettingsDialog[open]';
  const value = selector => page.inspect('document.querySelector(' + JSON.stringify(selector) + ').value');
  const checked = selector => page.inspect('document.querySelector(' + JSON.stringify(selector) + ').checked');
  async function checkTab(tab) {
    const section = dialog + ' [data-settings-section="' + tab + '"]';
    await until('Active settings section ' + tab, () => visible(section));
    assert(await visible(dialog + ' [data-settings-nav="' + tab + '"][aria-selected="true"]'));
    assert(await page.inspect(`(() => {
      const panel = document.querySelector(${JSON.stringify(section)});
      const box = panel.getBoundingClientRect();
      return box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight &&
        panel.scrollWidth <= panel.clientWidth + 1;
    })()`), 'Section must fit the viewport: ' + tab);
  }
  async function select(tab) {
    await click(dialog + ' [data-settings-nav="' + tab + '"]');
    await checkTab(tab);
  }
  const opening = 'input[name="searchOpening"][value="message-thread"]';
  const reading = ['#settingsAutoImages', '#settingsCollapseQuotes', '#settingsCollapseSignatures'];
  const widths = `['mail.reading.columns.v1', 'mail.assistant.width.v1'].map(key => localStorage.getItem(key))`;
  async function load() {
    const previous = await page.inspect('performance.timeOrigin');
    await page.navigate('http://127.0.0.1:' + port + '/');
    await until('New document loaded', () => page.inspect('performance.timeOrigin !== ' + previous));
    await until('Original folder loaded', () => visible('[data-thread="archive-700"]'));
  }
  async function open() {
    await click('#mailSettingsButton');
    await until('Settings open on search', () => visible(dialog + ' #defaultSearchScope'));
    await checkTab('search');
  }
  async function close() {
    await click('#mailSettingsClose');
    await until('Settings closed', async () => !await visible(dialog));
  }
  await load();
  await page.inspect(`localStorage.setItem('mail.reading.columns.v1', '[275,350]');
    localStorage.setItem('mail.assistant.width.v1', '420')`);
  await load();
  assert.deepEqual(await page.inspect(widths), ['[275,350]', '420']);
  await open();
  await click(opening);
  await set('#defaultSearchScope', 'archive');
  await select('appearance');
  await click('#themeToggle');
  await set('#settingsDensity', 'compact');
  await click('#settingsResetWidths');
  assert.deepEqual(await page.inspect(widths), [null, null]);
  if (!mobile) assert.notEqual(await page.inspect('document.querySelector("#treeDivider").getAttribute("aria-valuenow")'), '275');
  await select('reading');
  await set('#menuReaderOrder', 'oldest');
  for (const selector of reading) await click(selector);
  await select('compose');
  assert(await visible(dialog + ' #signatureSettings'));
  await select('folders');
  const orders = await page.inspect(`[...document.querySelector('#settingsRuleFolder').options]
    .find(option => option.textContent.includes('Orders'))?.value`);
  assert(orders, 'Server folder available for editing');
  await set('#settingsRuleFolder', orders);
  for (const selector of ['#settingsEditThreading', '#settingsEditFiling']) {
    assert(await visible(dialog + ' ' + selector + ':enabled'), selector);
  }
  await click('#settingsEditThreading');
  await until('Thread grouping loaded', () => visible('#threadingDialog[open] #threadingSave:enabled'));
  await click('#threadingCancel');
  await click('#settingsEditFiling');
  await checkTab('filing');
  await until('Filing rules loaded', () => visible(dialog + ' #filingForm #filingSave:enabled'));
  await select('folders');
  await set('#settingsRuleFolder', 'agent_folder_id=33');
  assert(await visible(dialog + ' #settingsEditThreading:enabled'));
  assert(await visible(dialog + ' #settingsEditFiling:enabled'), 'Mailbox-wide filters are available from any folder');
  await click('#settingsEditFiling');
  await checkTab('filing');
  await click('#filingAdd');
  assert.equal(await value('#filingRules [data-filing-destination]'), '');
  await click('#filingCancel');
  await until('Discard unsaved filter', async () => !await visible('#filingRules [data-filing-destination]'));
  await select('shortcuts');
  assert.match(await page.inspect('document.querySelector("#mailSettingsDialog").innerText'), /Ctrl\s*\+\s*Shift\s*\+\s*F/i);
  assert.deepEqual(reads, [], 'Opening local preferences does not fetch private server settings');
  assert.deepEqual(writes, [], 'Browser preferences must not change server settings');
  await select('sync');
  await until('Sync controls loaded', () => visible('#settingsSaveSync:enabled'));
  assert.equal(await value('#settingsInterval'), '30');
  assert.equal(await value('#settingsReserve'), '2');
  assert(await checked('#settingsIncrementalImap'));
  await click('#settingsIncrementalImap');
  assert(!await checked('#settingsIncrementalImap'));
  await set('#settingsInterval', '60');
  await set('#settingsReserve', '5');
  await click('#settingsSaveSync');
  await until('Sync saved', () => writes.length === 1);
  assert.deepEqual(writes[0], {section:'sync',payload:{revision:'1',interval_seconds:60,reserve_gb:5,incremental_imap:false}});
  await select('hermes');
  await until('Profile loaded', async () => await visible('#settingsProfileName:enabled') &&
    await value('#settingsProfileName') === 'Алексей');
  const changedProfile = {...settings.profile,name:'Мария',role:'Логист'};
  await set('#settingsProfileName', changedProfile.name);
  await set('#settingsProfileRole', changedProfile.role);
  await click('#settingsSaveProfile');
  await until('Profile saved', () => writes.length === 2);
  assert.deepEqual(writes[1], {section:'profile',payload:changedProfile});
  await until('Learning controls loaded', () => visible('#settingsLearningMode:enabled'));
  assert.equal(await value('#settingsLearningMode'), 'all');
  await set('#settingsLearningMode', 'new');
  assert.equal(writes.length, 2, 'Changing the selector alone must not change the learning scope');
  await click('#settingsSaveLearning');
  await until('Learning scope saved', () => writes.length === 3);
  assert.deepEqual(writes[2], {section:'learning',payload:{revision:'0',mode:'new'}});
  await close();

  await load();
  assert.deepEqual(await page.inspect('[document.documentElement.dataset.theme,document.documentElement.dataset.density]'),
    ['light', 'compact']);
  assert.equal(await value('#searchScope'), 'archive');
  await open();
  assert.equal(await checked(opening), true);
  assert.equal(await value('#defaultSearchScope'), 'archive');
  await select('appearance');
  assert.equal(await value('#settingsDensity'), 'compact');
  await select('reading');
  assert.equal(await value('#menuReaderOrder'), 'oldest');
  assert.deepEqual(await Promise.all(reading.map(checked)), [true, false, false]);
  await select('sync');
  await until('Sync restored', async () => await visible('#settingsInterval:enabled') &&
    await value('#settingsInterval') === '60');
  assert.equal(await value('#settingsReserve'), '5');
  assert(!await checked('#settingsIncrementalImap'));
  await select('hermes');
  await until('Profile restored', async () => await visible('#settingsProfileRole:enabled') &&
    await value('#settingsProfileRole') === changedProfile.role);
  assert.equal(await value('#settingsProfileName'), changedProfile.name);
  await until('Learning scope restored', async () => await visible('#settingsLearningMode:enabled') &&
    await value('#settingsLearningMode') === 'new');
  assert.match(await page.inspect('document.querySelector("#settingsLearningState").textContent'), /Только новые с .*2026/);
  await set('#settingsLearningMode', 'all');
  await click('#settingsSaveLearning');
  await until('Backlog restored', () => writes.length === 4);
  assert.deepEqual(writes[3], {section:'learning',payload:{revision:'1',mode:'all'}});
  await close();
  assert.equal(writes.length, 4);
  assert.deepEqual(unexpected, []);
  assert.deepEqual(page.counts, {runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS ' + width + 'px: settings navigation, persistence, width reset, folder actions, shortcuts, sync, profile and learning scope');
}

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440,height:844}, 7000);
  for (const width of [1440,390]) {
    const page = await browser.page();
    try { await exercise(page, port, width); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
