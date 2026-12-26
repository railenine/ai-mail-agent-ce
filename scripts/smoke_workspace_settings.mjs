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
  if (pathname === api + '/signature' && req.method === 'GET') return json({version:1,enabled:true,text:'Team'});
  const section = pathname.match(/^\/api\/workspace\/settings\/(sync|profile|learning|memory)$/)?.[1];
  if (section) {
    if (req.method === 'GET') {
      if (section === 'memory' && settings.rejectMemory) return json({},503);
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
      if (section === 'memory') {
        const {items} = settings.memory;
        const index = items.findIndex(item => item.id === payload.id);
        if (payload.text === 'invalid') return json({},422);
        if (payload.action === 'add') items.unshift({id:'manual',source:'owner',text:payload.text});
        else if (index < 0) return json({},409);
        else if (payload.action === 'edit') {
          const current = items[index];
          items[index] = {...current,source:current.source === 'observed' ? 'corrected' : current.source,text:payload.text};
        }
        else if (payload.action === 'delete') items.splice(index,1);
        else return json({},422);
        settings.memory.revision = String(+payload.revision + 1);
        return json(settings.memory);
      }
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
  if (pathname==='/api/workspace/important/count' && req.method==='GET') return json({important_count:0});
  if (pathname.startsWith('/api/')) unexpected.push(req.method + ' ' + req.url);
  return json({}, 404);
});

async function exercise(page, port, width) {
  settings = {
    memory: {revision:'0',limit:48,max_length:300,items:[
      'MOQ — заказ и объём партии', 'ETA — перевозка, сроки и поставка', 'SKU — ассортимент и товарная матрица',
      'FOB — цены и коммерческие условия', 'Партии указываем в штуках', 'Макеты согласуем до запуска производства',
      'Упаковка — упаковка и макеты', 'Q7 · <b>партия</b>',
    ].map((text,i)=>({id:'term'+i,source:i===4?'owner':i===5?'corrected':'observed',text}))},
    learning: {revision:'0',mode:'all',enabled:true,since:null},
    sync: {revision:'1',interval_seconds:30,reserve_gb:2,state:'idle',last_scan_at:null,connected:true},
    profile: {revision:'1',name:'Алексей',role:'Менеджер',duties:['Контроль поставок'],preferences:['Краткие ответы']},
  };
  reads = [];
  writes = [];
  const mobile = width <= 700;
  async function shot(label) {
    if (!process.env.MAIL_SETTINGS_SHOTS) return;
    const {writeFile} = await import('node:fs/promises');
    const {data} = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(process.env.MAIL_SETTINGS_SHOTS + '/prefs-' + width + '-' + label + '.png',Buffer.from(data,'base64'));
  }
  await page.command('Emulation.setDeviceMetricsOverride', {width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  const {until,visible,click,set} = browserFormControls(page, mobile);
  const dialog = '#mailSettingsDialog[open]';
  const value = selector => page.inspect('document.querySelector(' + JSON.stringify(selector) + ').value');
  const checked = selector => page.inspect('document.querySelector(' + JSON.stringify(selector) + ').checked');
  async function checkTab(tab) {
    const section = dialog + ' [data-settings-section="' + tab + '"]';
    await until('Active settings section ' + tab, () => visible(section));
    if (mobile) {
      assert(await visible('#mailSettingsBack'));
      assert(!await visible('.settings-tabs'));
    } else assert(await visible(dialog + ' [data-settings-nav="' + tab + '"][aria-selected="true"]'));
    assert(await page.inspect(`(() => {
      const panel = document.querySelector(${JSON.stringify(section)});
      const box = panel.getBoundingClientRect();
      return box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight &&
        panel.scrollWidth <= panel.clientWidth + 1;
    })()`), 'Section must fit the viewport: ' + tab);
  }
  async function select(tab) {
    if (mobile && await visible('#mailSettingsBack')) await click('#mailSettingsBack');
    await click(dialog + ' [data-settings-nav="' + tab + '"]');
    await checkTab(tab);
  }
  const opening = '#searchOpening';
  const reading = ['#settingsAutoImages', '#settingsCollapseQuotes', '#settingsCollapseSignatures'];
  const confirmations = ['#settingsConfirmDeleteMessage', '#settingsConfirmDeleteList'];
  const confirmationState = () => page.inspect("['Message','List'].map(s => localStorage.getItem('mail.settingsConfirmDelete'+s+'.v1') !== '0')");
  const widths = `['mail.reading.columns.v1', 'mail.assistant.width.v1'].map(key => localStorage.getItem(key))`;
  async function load() {
    const previous = await page.inspect('performance.timeOrigin');
    await page.navigate('http://127.0.0.1:' + port + '/');
    await until('New document loaded', () => page.inspect('performance.timeOrigin !== ' + previous));
    await until('Original folder loaded', () => visible('[data-thread="archive-700"]'));
  }
  async function open() {
    await click('#mailSettingsButton');
    await until('Settings open', () => visible(dialog + ' .settings-tabs'));
    if (mobile) assert(!await visible(dialog+' [data-settings-section=appearance]'));
    else await checkTab('appearance');
    await shot(writes.length ? 'home' : 'dark');
    await select('search');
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
  await set(opening, 'message-thread');
  await set('#defaultSearchScope', 'archive');
  await select('tabs');
  const tabOptions = () => page.inspect(`Object.fromEntries(
    [...document.querySelectorAll('#settingsTabs input, #settingsTabs select')].map(field =>
      [field.id, field.type === 'checkbox' ? field.checked : field.value]))`);
  const defaults = {tabsEnabled:true, tabsTarget:'current', tabsPreview:true, tabsRestore:true,
    tabsActivate:true, tabsUnread:true, tabsHideOne:true};
  assert.deepEqual(await tabOptions(), defaults);
  await shot('tabs');
  await page.inspect("window.addEventListener('mail-tab-settings', () => { document.documentElement.dataset.savedTabs = String(document.querySelector('#tabsEnabled').checked); })");
  for (const selector of ['#tabsPreview', '#tabsRestore', '#tabsUnread', '#tabsHideOne']) await click(selector);
  await set('#tabsTarget', 'new');
  await click('#tabsActivate');
  await click('#tabsEnabled');
  assert(await visible('#tabsTarget:disabled'));
  const changedTabs = {tabsEnabled:false, tabsTarget:'new', tabsPreview:false, tabsRestore:false,
    tabsActivate:false, tabsUnread:false, tabsHideOne:false};
  assert.equal(await page.inspect('document.documentElement.dataset.savedTabs'), 'false');
  assert.deepEqual(await tabOptions(), changedTabs);
  await select('appearance');
  const currentDesign = () => page.inspect('document.documentElement.dataset.design');
  assert.equal(await currentDesign(), 'next');
  await set('#settingsDesign', 'classic');
  assert.equal(await currentDesign(), 'classic');
  await set('#settingsTheme', 'light');
  await set('#settingsDensity', 'compact');
  await click('#settingsResetWidths');
  assert.deepEqual(await page.inspect(widths), [null, null]);
  if (!mobile) assert.notEqual(await page.inspect('document.querySelector("#treeDivider").getAttribute("aria-valuenow")'), '275');
  await select('reading');
  await set('#menuReaderOrder', 'oldest');
  assert.deepEqual(await Promise.all(confirmations.map(checked)), [true,true]);
  await click(confirmations[0]);
  assert.deepEqual(await confirmationState(), [false,true]);
  for (const selector of reading) await click(selector);
  await select('compose');
  await until('Signature loaded', () => visible('#signatureText:enabled'));
  await set('#signatureText','<b>test</b>');
  assert.equal(await page.inspect('document.querySelector("#signaturePreview").textContent'),'<b>test</b>');
  assert(!await visible('#signaturePreview b'));
  await click('#mailSettingsClose');
  await shot('exit');
  await click('#settingsStay');
  assert.equal(await value('#signatureText'),'<b>test</b>');
  await set('#signatureText','Team');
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
  await until('Sync controls loaded', () => visible('#settingsInterval:enabled'));
  settings.sync.connected = false;
  await click('#settingsCheckSync');
  await until('Live status refreshed', () => page.inspect('document.querySelector("#settingsConnection").textContent === "Нет подключения"'));
  assert.equal(writes.length,0);
  assert.equal(await value('#settingsInterval'), '30');
  assert.equal(await value('#settingsReserve'), '2');
  assert(await checked('#settingsIncrementalImap'), 'Default for existing settings');
  await shot('sync');
  await click('#settingsIncrementalImap');
  assert(await visible('#settingsSaveSync:enabled'));
  assert(!await checked('#settingsIncrementalImap'));
  await set('#settingsInterval', '60');
  await set('#settingsReserve', '5');
  assert(await visible('#settingsCheckSync:disabled'));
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
  assert.equal(await value(opening), 'message-thread');
  assert.equal(await value('#defaultSearchScope'), 'archive');
  await select('tabs');
  assert.deepEqual(await tabOptions(), changedTabs);
  assert(await visible('#tabsTarget:disabled'));
  await click('#tabsEnabled');
  assert(await visible('#tabsTarget:enabled'));
  await click('#tabsActivate');
  await set('#tabsTarget', 'current');
  for (const selector of ['#tabsPreview', '#tabsRestore', '#tabsUnread', '#tabsHideOne']) await click(selector);
  assert.deepEqual(await tabOptions(), defaults);
  await select('appearance');
  assert.equal(await value('#settingsDensity'), 'compact');
  assert.equal(await currentDesign(), 'classic');
  assert.equal(await value('#settingsDesign'), 'classic');
  await set('#settingsDesign', 'next');
  await shot('appearance');
  assert.equal(await currentDesign(), 'next');
  assert.equal(await value('#settingsDensity'), 'compact');
  await select('reading');
  assert.equal(await value('#menuReaderOrder'), 'oldest');
  assert.deepEqual(await Promise.all(confirmations.map(checked)), [false,true]);
  assert.deepEqual(await confirmationState(), [false,true]);
  await click(confirmations[1]);
  await click(confirmations[0]);
  assert.deepEqual(await confirmationState(), [true,false]);
  await click(confirmations[1]);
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
  await open();
  await select('compose');
  await until('Preview restored', () => visible('#signatureText:enabled'));
  await shot('write');
  await select('hermes');
  await until('Profile reloaded', () => visible('#settingsProfileName:enabled'));
  await until('Mode reloaded', () => visible('#settingsLearningMode:enabled'));
  assert.equal(await page.inspect('document.querySelector("#settingsPanel-hermes").scrollTop'),0);
  await shot('hermes');
  await set('#settingsDuties','x'.repeat(221));
  await select('reading');
  await click('#mailSettingsClose');
  await click('#settingsCommit');
  await until('Invalid field brought into view',()=>page.inspect('document.activeElement.id === "settingsDuties"'));
  assert.equal(writes.length,4,'Invalid settings must not be sent');
  await set('#settingsDuties','Контроль поставок');
  settings.profile.revision = '3';
  settings.profile.name = 'Updated';
  await set('#settingsProfileName', 'My draft');
  await click('#settingsSaveProfile');
  await click('#settingsReloadProfile');
  await click('#settingsKeepProfile');
  assert.equal(await value('#settingsProfileName'),'My draft');
  await click('#settingsReloadProfile');
  await click('#settingsDiscardProfile');
  await until('Conflict resolved',async()=>await value('#settingsProfileName') === 'Updated');
  await set('#settingsProfileName','Final');
  await select('sync');
  await until('Sync loaded again',()=>visible('#settingsInterval:enabled'));
  await click('#settingsIncrementalImap');
  await set('#settingsInterval','120');
  await click('#mailSettingsClose');
  await until('Unsaved sections',()=>page.inspect('document.querySelector("#settingsExitChanges").textContent.includes("Hermes") && document.querySelector("#settingsExitChanges").textContent.includes("Синхронизация")'));
  await click('#settingsCommit');
  await until('Batch save closed',async()=>!await visible(dialog));
  assert.equal(settings.profile.name,'Final');
  assert.equal(settings.sync.interval_seconds,120);
  assert.equal(settings.sync.incremental_imap,true);
  assert.equal(writes.length,7);
  settings.rejectMemory = true;
  await open();
  await select('hermes');
  await until('Unavailable memory can retry',()=>visible('#memoryReload'));
  settings.rejectMemory = false;
  await click('#memoryReload');
  const memoryList = () => page.inspect("document.querySelector('#memoryList').textContent");
  await until('Memory loaded',()=>visible('#memoryMore:enabled'));
  assert(!await visible('#memoryScope'));
  await checkTab('hermes');
  assert.match(await memoryList(), /Из писемMOQ/);
  await shot('memory');
  await click('#memoryMore');
  assert.match(await memoryList(),/Q7 · <b>партия<\/b>/);
  assert(!await visible('#memoryList b'));
  await set('#memorySearch','moq');
  assert(!/Q7/.test(await memoryList()));
  await click('[data-memory-edit]');
  assert.equal(await value('#memoryText'),settings.memory.items[0].text);
  await set('#memoryText','MOQ — объём партии');
  await click('#memorySave');
  await until('Correction saved',async()=>/Исправлено вамиMOQ — объём партии/.test(await memoryList()));
  assert.deepEqual(writes.at(-1),{section:'memory',payload:{action:'edit',id:'term0',revision:'0',text:'MOQ — объём партии'}});
  await click('#memoryAdd');
  await set('#memoryText','a\nb');
  await click('#memorySave');
  assert(await visible('#memoryText[aria-invalid=true]'));
  assert.equal(writes.length,8);
  await set('#memoryText','invalid');
  await click('#memorySave');
  await until('Input rejected',()=>visible('#memorySave:enabled'));
  assert.equal(await value('#memoryText'),'invalid');
  await set('#memoryText','Новые поставки по средам');
  await click('#mailSettingsClose');
  await click('#settingsCommit');
  await until('Memory persisted on close',async()=>!await visible(dialog));
  assert.deepEqual(writes.at(-1),{section:'memory',payload:{action:'add',revision:'1',text:'Новые поставки по средам'}});
  await until('Cleared local entries',async()=>!(await memoryList()) && !await value('#memoryText'));
  await load();
  await open();
  await select('hermes');
  await until('New entry restored',async()=>/Добавлено вамиНовые поставки по средам/.test(await memoryList()));
  await click('[data-memory-edit]');
  await set('#memoryText','Правка');
  settings.memory.revision = '3';
  await click('#memorySave');
  await until('Stale changes blocked',()=>visible('#memoryReload'));
  assert(await visible('#memorySave:disabled'));
  assert.equal(await value('#memoryText'),'Правка');
  await click('#memoryReload');
  await until('Memory refreshed',()=>visible('#memoryAdd:enabled'));
  await set('#memorySearch','MOQ');
  await click('[data-memory-delete]');
  await shot('memory-confirm');
  await click('#memoryCancel');
  assert.equal(writes.length,11);
  await click('[data-memory-delete]');
  await click('#memoryConfirm');
  await until('Memory deleted',async()=>await visible('#memoryAdd:enabled') && !await memoryList());
  assert.deepEqual(writes.at(-1),{section:'memory',payload:{action:'delete',id:'term0',revision:'3'}});
  await set('#memorySearch','');
  assert.match(await memoryList(),/Новые поставки/);
  await checkTab('hermes');
  await close();
  const examples = [
    {id:'translate1',scope:'translate',source:'correction',text:'В переводах оставлять коды моделей без изменений'},
    {id:'summary1',scope:'summary',source:'success',text:'Выносить ближайший срок в начало сводки'},
    {id:'draft1',scope:'draft',source:'success',text:'Запрашивать дату готовности партии'},
    {id:'chat1',scope:'chat',source:'correction',text:'Отдельно отмечать предположения о сроках'},
  ];
  settings.memory.items.unshift(...examples);
  settings.memory.lesson_limit = 12;
  await open();
  await select('hermes');
  await until('Scoped lessons',()=>visible('#memoryScope:enabled'));
  await checkTab('hermes');
  const info = id => page.inspect('document.getElementById('+JSON.stringify(id)+').textContent');
  assert.match(await info('memoryCount'),/Ваши записи 3 из 48/);
  assert.match(await info('memoryScope'),/Переводы · 1 из 12/);
  assert.match(await memoryList(),/Исправление · Переводы/);
  assert.match(await memoryList(),/Удачный приём · Черновики/);
  assert.match(await memoryList(),/Исправление · Ответы в чате/);
  await shot('rules');
  await set('#memorySearch','УДАЧНЫЙ');
  assert.match(await memoryList(), /Сводки/);
  assert(!/Исправление/.test(await memoryList()));
  await set('#memoryScope','draft');
  assert(!/Сводки/.test(await memoryList()));
  await set('#memorySearch','парти');
  await click('[data-memory-edit]');
  assert.match(await info('memoryOperation'), /Удачный приём · Черновики/);
  assert.equal(await value('#memoryText'), examples[2].text);
  const revised = 'Уточнять дату и объём первой партии';
  await set('#memoryText',revised);
  await shot('rule-edit');
  await click('#memorySave');
  await until('Scoped rule saved',async()=>await visible('#memoryScope:enabled') && (await memoryList()).includes(revised));
  assert.deepEqual(writes.at(-1),{section:'memory',payload:{action:'edit',id:'draft1',revision:'4',text:revised}});
  assert.equal(await value('#memoryScope'),'draft');
  assert.match(await memoryList(),/Удачный приём · Черновики/);
  await set('#memoryScope','translate');
  assert(!/Черновики/.test(await memoryList()));
  await click('[data-memory-delete]');
  assert.match(await info('memoryOperation'),/Исправление · Переводы/);
  assert.match(await info('memoryHint'),/История чатов и письма сохранятся/);
  assert(!/Исходную связь/.test(await info('memoryHint')));
  const before = writes.length;
  await click('#memoryCancel');
  assert.equal(writes.length,before);
  await click('[data-memory-delete]');
  await click('#memoryConfirm');
  await until('Translation rule removed',async()=>await visible('#memoryScope:enabled') && !await memoryList());
  assert.deepEqual(writes.at(-1),{section:'memory',payload:{action:'delete',id:'translate1',revision:'5'}});
  assert.match(await info('memoryScope'),/Переводы · 0 из 12/);
  await close();
  await until('Rule labels cleared',async()=>!await info('memoryScope'));
  settings.memory.items = [];
  await open();
  await select('hermes');
  await until('Empty memory',()=>visible('#memoryAdd:enabled'));
  assert(!await visible('#memoryScope') && !await visible('#memorySearch'));
  assert.match(await info('memoryCount'), /Память пока пуста/);
  await close();
  assert.deepEqual(unexpected, []);
  assert.deepEqual(page.counts, {runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS ' + width + 'px: settings navigation, persistence, width reset, folder actions, shortcuts, sync, profile, learning scope, memory CRUD, conflict and scoped feedback rules');
}

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440,height:844}, 7000);
  for (const width of [1440,768,390,320]) {
    const page = await browser.page();
    try { await exercise(page, port, width); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
