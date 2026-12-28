// node scripts/smoke_server_manager.mjs /path/to/chromium [screenshots directory]
// Loopback fixture only. No Docker commands, external network or real installation.
import assert from 'node:assert/strict';
import {randomBytes} from 'node:crypto';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const [chrome, screenshots] = process.argv.slice(2);
const files = new Map([
  ['/', ['manager/index.html', 'text/html']],
  ['/manager.css', ['manager/manager.css', 'text/css']],
  ['/manager.js', ['manager/manager.js', 'text/javascript']],
  ['/logo.svg', ['../static/mail-logo.svg', 'image/svg+xml']],
  ['/app.svg', ['../static/mail-bird.svg', 'image/svg+xml']],
]);
const assets = new Map();
for (const [route, [file, type]] of files) {
  assets.set(route, {type, raw:await readFile(new URL(file, import.meta.url))});
}
const fresh = {
  state:'fresh', actions:['install','choose','verify'], folder:'community-0.15.0',
  message:'Выберите порт для панели. Данные останутся на этом компьютере.',
};
const running = {
  state:'running', actions:['stop','restart','updates_on'], folder:fresh.folder, version:'0.15.0',
  message:'Панель и база данных работают.', port:8181,
};
const code = '0000000000000-' + 'C'.repeat(24);
const example = {id:'a'.repeat(32), version:'0.15.0', created:1800000000, bytes:1812848,
  reason:'manual', valid:true, checked:null};
const defaultLocation = 'Community / резервные копии';
const externalLocation = 'Мои копии / Community-backups-mail-0123456789abcdef';
const unsafeLocation = 'Копии / <b>папка</b> / ' + 'x'.repeat(55);
const backupActions = ['backup_now', 'backup_refresh', 'backup_default', 'backup_pick',
  'backup_export', 'backup_schedule', 'backup_verify'];
const recovery = {...fresh, actions:[...fresh.actions,'restore_pick'],
  backups:{mode:'fresh',picker:true, preview:null}};
const preview = {created:example.created, version:example.version, bytes:example.bytes, token:'b'.repeat(32)};
const installed = {...running, version:'0.15.0', actions:[...running.actions,...backupActions],
  backups:{mode:'installed', location:defaultLocation, custom:false, picker:true, frequency:'off',
    time:'03:00', day:0, active:false, next:null, last:null, items:[], keySaved:false}};
let state, token, posts, deny, checking, dropped;
const unexpected = [];
const server = createServer(async (req, res) => {
  const asset = assets.get(req.url);
  if (asset && req.method === 'GET') {
    res.writeHead(200, {
      'Content-Type':asset.type + '; charset=utf-8',
      'Content-Security-Policy':"default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
      'Cache-Control':'no-store',
    });
    return res.end(asset.raw);
  }
  if (req.url !== '/api' || req.method !== 'POST' || req.headers['x-manager-token'] !== token ||
      req.headers.origin !== 'http://' + req.headers.host || req.headers['content-type'] !== 'application/json') {
    unexpected.push(req.url);
    res.writeHead(400);
    return res.end();
  }
  if (deny) {
    res.writeHead(403);
    return res.end();
  }
  let raw = '';
  for await (const chunk of req) raw += chunk;
  const body = JSON.parse(raw);
  const {action} = body;
  const send = data => {
    res.writeHead(200, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  };
  if (action === 'status') {
    if (checking) {
      checking = false;
      return send({...state, busy:'status'});
    }
    return send(state);
  }
  posts.push(body);
  const busy = {...state, busy:action};
  const updateCopies = updates => {
    state = {...state, backups:{...state.backups,...updates}};
    send(state);
  };
  if (!state.actions.includes(action) && action !== 'close') unexpected.push(action);
  switch (action) {
    case 'choose': state = {...running, folder:'community-0.11.0', version:'0.11.0'}; break;
    case 'verify': state = {...fresh, verified:true}; break;
    case 'backup_schedule': {
      const next = new Date(example.created * 1000);
      next.setDate(next.getDate() + (body.frequency === 'weekly' ? 7 : 1));
      next.setHours(...body.time.split(':').map(Number), 0, 0);
      return updateCopies({frequency:body.frequency, day:body.day, time:body.time,
        active:body.frequency !== 'off', next:body.frequency !== 'off' ? +next / 1000 : null});
    }
    case 'backup_pick':
      return updateCopies({location:unsafeLocation, custom:true});
    case 'backup_default':
      return updateCopies({location:defaultLocation, custom:false, items:[], error:false, message:''});
    case 'backup_export':
      return updateCopies({keySaved:true});
    case 'backup_now':
      state = {...state, backups:{...state.backups, items:[example],
        last:{ok:true,at:example.created,message:'Копия сохранена.'}}};
      return send({...busy,progress:'Сохраняем базу…'});
    case 'backup_verify':
      return updateCopies({items:[{...example, id:body.id, checked:1800001000}], error:false, message:'Копия проверена.'});
    case 'backup_refresh':
      return updateCopies({items:Array.from({length:6}, (_, i) => i ? {...example,
        id:String(i).repeat(32), reason:'scheduled', created:example.created - i * 86400} :
        {id:'c'.repeat(32), valid:false, version:'', bytes:0, created:0, checked:null}),
        error:true, message:'Не удалось подтвердить целостность одной из копий.'});
    case 'restore_pick':
      state = {...recovery, port:state.port, actions:['restore_cancel','restore_confirm'], backups:{...recovery.backups,preview}};
      return send(state);
    case 'restore_cancel':
      state = recovery;
      return send(state);
    case 'restore_confirm':
      state = {state:'stopped',restored:true,actions:['start_restored'],folder:fresh.folder,port:body.port,
        message:'Восстановление завершено.'};
      break;
    case 'start_restored': state = running; return send(state);
    case 'install': state = {...running, setup:true, actions:['code','stop','restart'],
      message:'Получите код и создайте владельца в мастере настройки.'}; break;
    case 'code': return send({...state, code});
    case 'updates_on': state = {...running, updates:true, actions:['updates_off']}; break;
    case 'updates_off': case 'restart': case 'start': state = running; break;
    case 'stop': state = {state:'stopped', folder:fresh.folder, actions:['start'],
      message:'Контейнеры остановлены. Письма и настройки сохранены.'};
      if (dropped) {
        dropped = false;
        // A truncated response must not automatically repeat an accepted operation.
        res.writeHead(200, {'Content-Type':'application/json','Content-Length':64});
        return res.write('{"state":', () => res.destroy());
      }
      break;
    case 'close': return send({closed:true});
    default: unexpected.push(action);
  }
  send(busy);
});

async function exercise(page, base, width) {
  token = randomBytes(32).toString('base64url');
  state = fresh;
  posts = [];
  deny = dropped = false;
  checking = true;
  const mobile = width < 700;
  const {click, set, visible, until} = browserFormControls(page, mobile);
  const read = expression => page.inspect(expression);
  const wait = selector => until(selector, () => visible(selector));
  const checkState = name => wait('main[data-state="' + name + '"]');
  const checkSchedule = async mode => {
    assert.equal(await read('document.querySelector("#frequency").value'), mode);
    const fits = await read(`(() => {
      const button = document.querySelector('#schedule button');
      const range = document.createRange();
      range.selectNodeContents(button);
      const text = range.getBoundingClientRect();
      const box = button.getBoundingClientRect();
      const heading = document.querySelector('#scheduleState').getBoundingClientRect();
      const help = document.querySelector('#scheduleHelp').getBoundingClientRect();
      return range.getClientRects().length === 1 && text.width > 0 &&
        text.top >= box.top && text.bottom <= box.bottom && text.left >= box.left && text.right <= box.right &&
        box.top > heading.bottom && box.bottom < help.top;
    })()`);
    assert(fits, 'Single-line Save button fits in ' + mode + ' at ' + width + 'px');
  };
  const shot = async name => {
    const spill = await read(`[document.documentElement, ...document.querySelectorAll('main,footer,button,a,dialog,.workspace,.address,.folder,#backupPanel,li,select,form,.backupRow')]
      .filter(el => el.checkVisibility() && el.scrollWidth > el.clientWidth + 1)
      .map(el => el.id || el.className || el.nodeName)`);
    assert.deepEqual(spill, [], name + ' fits ' + width);
    if (screenshots) {
      await read('window.scrollTo(0,0)');
      if (mobile) await delay(350); // Wait for the emulated tap highlight to fade.
      const {cssContentSize, cssVisualViewport} = await page.command('Page.getLayoutMetrics');
      if (await visible('dialog')) cssContentSize.height = cssVisualViewport.clientHeight;
      const {data} = await page.command('Page.captureScreenshot', {
        format:'png', captureBeyondViewport:true, clip:{...cssContentSize, scale:1},
      });
      await writeFile(screenshots + '/manager-' + width + '-' + name + '.png', Buffer.from(data, 'base64'));
    }
  };
  await page.command('Emulation.setDeviceMetricsOverride', {width, height:844, mobile, deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  await page.command('Emulation.setEmulatedMedia', {features:[
    {name:'prefers-color-scheme', value:width === 390 ? 'dark' : 'light'},
  ]});
  await page.command('Page.addScriptToEvaluateOnNewDocument', {source:`
    Object.defineProperty(navigator, 'clipboard', {value:{
      async writeText(value) {
        if (value !== document.getElementById('code').value) throw Error();
        document.documentElement.dataset.fixtureCopy = 'ok';
      }
    }});
  `});
  await page.navigate(base + '#' + token);
  await checkState('fresh');
  assert.equal(await read('location.href'), base);
  assert(await read('document.querySelector("header img").naturalWidth > 0'));
  await shot('install');
  await set('#port', '99999');
  await click('[data-action=install]');
  assert(await visible('#invalid'));
  assert.deepEqual(posts, []);
  await set('#port', '8181');
  checking = true;
  await click('#refresh');
  await wait('#refresh:disabled');
  assert(await visible('#port'));
  await wait('#refresh:enabled');
  assert.equal(await read('document.querySelector("#port").value'), '8181');
  state = {...fresh, actions:['choose','verify'], error:'Проверьте подписанный архив.'};
  await click('#refresh');
  await wait('#error');
  assert(!await visible('#install'));
  assert(!await visible('[data-action=install]'));
  await click('[data-action=verify]');
  await wait('#signature h2');
  await until('signature', () => read('document.querySelector("#signature p").hidden'));
  assert.deepEqual(posts, [{action:'verify'}]);
  await click('[data-action=install]');
  await checkState('busy');
  assert(!await visible('[data-action=install]'));
  await wait('[data-action=code]');
  assert.deepEqual(posts.at(-1), {action:'install', port:8181});
  assert.equal(await read('document.querySelector("#open").href'), 'http://127.0.0.1:8181/setup');
  assert.equal(await read('document.querySelector("#code").value'), '');
  await shot('setup');
  await click('[data-action=code]');
  await wait('#copy');
  assert.equal(await read('document.querySelector("#code").value'), code);
  assert(!await read('JSON.stringify(sessionStorage).includes(' + JSON.stringify(code) + ')'));
  await click('#copy');
  await until('copy', () => read('document.documentElement.dataset.fixtureCopy === "ok"'));
  await click('#hide');
  assert.equal(await read('document.querySelector("#code").value'), '');
  state = running;
  await click('#refresh');
  await wait('[data-action=updates_on]');
  assert.equal(await read('document.querySelector("#open").href'), 'http://127.0.0.1:8181/');
  await shot('running');
  state = installed;
  await click('#refresh');
  await wait('#backupOpen');
  await shot('backup-entry');
  await click('#backupOpen');
  await wait('#backupInstalled');
  assert(!await visible('#updates'));
  await wait('#emptyHistory');
  assert(!await visible('#scheduleTime'));
  await checkSchedule('off');
  await wait('[data-backup=backup_schedule]:disabled');
  await click('[data-backup=backup_pick]');
  await wait('[data-backup=backup_default]');
  assert.equal(await read('document.querySelector("#backupLocation").textContent'), unsafeLocation);
  assert(!await visible('#backupLocation b'));
  state = {...state,backups:{...state.backups,location:externalLocation}};
  await set('#frequency','weekly');
  await set('#weekday','4');
  await set('#scheduleTime','22:45');
  checking = true;
  await click('#refresh');
  await wait('#refresh:disabled');
  await wait('#refresh:enabled');
  assert.equal(await read('document.querySelector("#scheduleTime").value'),'22:45');
  assert.equal(await read('document.querySelector("#scheduleState").textContent'),'Не сохранено');
  await shot('backup-schedule');
  await click('[data-backup=backup_schedule]');
  await click('#confirm');
  await wait('[data-backup=backup_schedule]:disabled');
  assert.deepEqual(posts.at(-1), {action:'backup_schedule',frequency:'weekly',day:4,time:'22:45'});
  await checkSchedule('weekly');
  await set('#frequency','daily');
  assert(!await visible('#weekdayField'));
  await click('[data-backup=backup_schedule]');
  await click('#confirm');
  await wait('[data-backup=backup_schedule]:disabled');
  assert.equal(posts.at(-1).frequency,'daily');
  await checkSchedule('daily');
  await click('[data-backup=backup_now]');
  await shot('backup-confirm');
  await click('dialog [value=cancel]');
  assert(!posts.some(p => p.action === 'backup_now'));
  await click('[data-backup=backup_now]');
  await click('#confirm');
  await checkState('busy');
  assert.equal(await read('document.querySelector("#waiting").textContent'), 'Сохраняем базу…');
  await wait('#backupHistory button');
  await click('#backupHistory button');
  await wait('#backupHistory [data-valid=true]');
  assert.deepEqual(posts.at(-1), {action:'backup_verify',id:example.id});
  await click('[data-backup=backup_export]');
  await until('key exported', () => read('document.querySelector("#exportNote").textContent.includes("сохранён")'));
  await shot('backup-complete');
  await click('[data-backup=backup_refresh]');
  await wait('#backupResult.failed');
  assert.equal(await read('document.querySelector("#backupHistory li:first-child button").textContent'), 'Проверить снова');
  await wait('#backupHistory [data-valid=false]');
  assert(!await read('document.querySelector("#backupHistory").textContent.includes("1970")'));
  await click('#moreCopies');
  assert.equal(await read('document.querySelectorAll("#backupHistory li").length'),6);
  await shot('backup-damaged');
  await click('#backupBack');
  await wait('#backupSummary.failed');
  await click('#backupOpen');
  await click('#backupHistory li:first-child button');
  await wait('#backupHistory [data-valid=true]');
  assert.deepEqual(posts.at(-1), {action:'backup_verify',id:'c'.repeat(32)});
  assert(!await visible('#backupResult.failed'));
  await set('#frequency','off');
  await click('[data-backup=backup_schedule]');
  await wait('[data-backup=backup_schedule]:disabled');
  assert.equal(posts.at(-1).frequency,'off');
  await click('[data-backup=backup_default]');
  await click('#confirm');
  await wait('#emptyHistory');
  await click('#backupBack');
  await wait('#updates');
  state = {...recovery, actions:['choose','verify'], error:'Проверка подписи не пройдена.'};
  await click('#refresh');
  await checkState('fresh');
  assert(!await visible('#backupOpen'));
  state = recovery;
  await click('#refresh');
  await wait('#backupOpen');
  await click('#backupOpen');
  await click('[data-backup=restore_pick]');
  await wait('#restorePreview');
  await click('[data-backup=restore_cancel]');
  await wait('[data-backup=restore_pick]');
  state = {...recovery, actions:['restore_pick'], port:8811};
  await click('#refresh');
  await until('interrupted restore', () => read('document.querySelector("#heading").textContent.includes("Завершить")'));
  await click('[data-backup=restore_pick]');
  await wait('#restorePreview');
  assert.equal(await read('document.querySelector("#restorePort").value'),'8811');
  await set('#restorePort','90000');
  await click('[data-backup=restore_confirm]');
  await wait('#restoreInvalid');
  assert(!await visible('dialog'));
  await set('#restorePort','8811');
  await shot('restore');
  assert(!await read('document.body.innerText.includes(' + JSON.stringify(preview.token) + ')'));
  assert(!await read('JSON.stringify(sessionStorage).includes(' + JSON.stringify(preview.token) + ')'));
  await click('[data-backup=restore_confirm]');
  await click('dialog [value=cancel]');
  assert(!posts.some(p => p.action === 'restore_confirm'));
  await click('[data-backup=restore_confirm]');
  await click('#confirm');
  await checkState('busy');
  await checkState('stopped');
  await wait('#restoredNote');
  await shot('restored');
  assert.deepEqual(posts.at(-1), {action:'restore_confirm',token:preview.token,port:8811});
  assert(!await visible('[data-action=start]'));
  await click('[data-action=start_restored]');
  await click('#confirm');
  await wait('[data-action=updates_on]');
  assert.deepEqual(posts.at(-1), {action:'start_restored'});
  assert(!JSON.stringify(posts).includes(externalLocation));
  assert(!JSON.stringify(posts).includes(unsafeLocation));
  await click('[data-action=updates_on]');
  await wait('[data-action=updates_off]');
  assert(!await visible('[data-action=stop]'));
  await click('[data-action=updates_off]');
  await wait('[data-action=stop]');
  await click('[data-action=restart]');
  await click('dialog [value=cancel]');
  assert.equal(posts.filter(p => p.action === 'restart').length, 0);
  await click('[data-action=restart]');
  await click('#confirm');
  await checkState('busy');
  await checkState('running');
  dropped = true;
  await click('[data-action=stop]');
  await shot('stop');
  await click('#confirm');
  await checkState('lost');
  await click('#refresh');
  await checkState('stopped');
  assert.equal(posts.filter(p => p.action === 'stop').length, 1);
  assert(!await visible('#open'));
  await click('[data-action=start]');
  await checkState('busy');
  await checkState('running');
  state = {state:'partial', folder:'<b>server</b>' + 'x'.repeat(40),
    actions:['start','stop'], error:'Запуск прервался. Повторите запуск.'};
  await click('#refresh');
  await checkState('partial');
  assert.equal(await read('document.querySelector("#folder").textContent'), state.folder);
  assert(!await visible('#folder b'));
  await shot('partial');
  state = {state:'blocked', folder:fresh.folder, actions:['updates_on'],
    message:'Обновление не завершено. Запустите компонент обновлений для восстановления.'};
  await click('#refresh');
  await checkState('blocked');
  await click('[data-action=updates_on]');
  await click('#confirm');
  await wait('[data-action=updates_off]');
  await click('[data-action=updates_off]');
  await checkState('busy');
  await checkState('running');
  state = {state:'offline', actions:['choose'], message:'Docker недоступен.'};
  await click('#refresh');
  await checkState('offline');
  assert(!await visible('#install'));
  await click('[data-action=choose]');
  await wait('[data-action=updates_on]');
  assert.deepEqual(posts.at(-1), {action:'choose'});
  await read('document.documentElement.dataset.fixtureBefore = "old"');
  await page.command('Page.reload');
  await until('new document', () => read('!document.documentElement.dataset.fixtureBefore'));
  await until('reload', () => read('document.querySelector("#version")?.textContent === "v0.11.0"'));
  if (width === 390) {
    deny = true;
    await click('#refresh');
  } else {
    await click('#close');
    await click('#confirm');
  }
  await checkState('closed');
  assert(!await visible('#open'));
  assert(!await read('sessionStorage.length'));
  assert.deepEqual(unexpected, []);
  assert.deepEqual(page.counts, {runtimeExceptions:0, blockedHttpDestinations:0});
  console.log('PASS ' + width + 'px manager, signature, install, setup, restart, dropped response, recovery, update helper, folder picker, backup, schedule, integrity, restore, close');
}

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width:1440, height:844}, 7000);
  for (const width of [1440,390,320]) {
    const page = await browser.page();
    try { await exercise(page, 'http://127.0.0.1:' + port + '/', width); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
