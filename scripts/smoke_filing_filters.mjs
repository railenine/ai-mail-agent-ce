// node scripts/smoke_filing_filters.mjs [path-to-chromium] (Node 22+).
// Real panel and browser interactions backed by a disposable loopback HTTP fixture.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [process.env.ProgramFiles && join(process.env.ProgramFiles,'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/chromium','/usr/bin/google-chrome'].find(path => path && existsSync(path));
assert(chrome);
const base = '/api/workspace/filing-filters';
const destination = 'Заказы & счета';
const destinations = ['INBOX',destination,'Склад'];
const folders = [...destinations,'Только архив'].map(path => ({
  path, delimiter:'/', selectable:true, kind:path==='INBOX' ? 'inbox' : 'folder',
  archive_ready:true, archive_only:!destinations.includes(path), move_target:destinations.includes(path),
}));
let state;
async function payload(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}
const server = createServer(async (req,res) => {
  const {pathname} = new URL(req.url,'http://fixture.invalid');
  const json = (body,status=200) => { res.writeHead(status,{'Content-Type':'application/json'}); res.end(JSON.stringify(body)); };
  if (pathname === '/') return res.end(await readFile(new URL('../design/mail-workspace.html',import.meta.url)));
  if (/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    res.setHeader('Content-Type',{css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[pathname.split('.').at(-1)]);
    return res.end(await readFile(new URL('..'+pathname,import.meta.url)));
  }
  if (pathname.endsWith('/events')) { res.writeHead(200,{'Content-Type':'text/event-stream'}); res.write(': fixture\n\n'); return; }
  if (pathname.endsWith('/agent-folders')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true,move_enabled:true,archive:{state:'ready',messages_archived:100},folders});
  if (pathname.endsWith('/folders/threads')) return json({archived:true,uid_validity:1,scanned:0,total:0,threads:[]});
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (pathname === base+'/destinations') return state.offline ? json({},503) : json({destinations});
  if (pathname === base+'/preview') {
    state.previews.push(await payload(req));
    return json({scope:'recent_server_mail',examined:100,truncated:true,unreadable:1,already_in_destination:8,
      groups:[{name:'Доставка',destination:'Склад',messages:3}]});
  }
  if (pathname === base) {
    if (req.method === 'GET') state.loads++;
    if (req.method === 'PUT') {
      const body = await payload(req);
      if (body.revision !== state.revision) return json({detail:{code:'filing_changed'}},409);
      state.saves.push(body);
      if (body.retry_skipped) {
        assert.deepEqual(body.rules,state.rules);
        assert(state.error);
        state.error=null;
      } else if (JSON.stringify(body.rules)!==JSON.stringify(state.rules)) {
        state.rules=body.rules; state.revision++; state.error=null;
      }
    }
    return json({source:'all',revision:state.revision,rules:state.rules,last_error:state.error || null,
      last_error_folder:'INBOX',last_error_uid:91});
  }
  if (req.method !== 'GET') state.unexpected.push(req.method+' '+pathname);
  return json({},404);
});

async function exercise(browser,port,width) {
  const page=await browser.page(), mobile=width<600;
  const {until,click,set,visible}=browserFormControls(page,mobile);
  const card=i=>'#filingRules .thread-rule:nth-child('+i+') ';
  const row=(i,s)=>card(i)+s;
  const form='#mailSettingsDialog[open] [data-settings-section=filing] #filingForm';
  const nav='[data-settings-nav=filing]';
  const value=s=>page.inspect('document.querySelector('+JSON.stringify(s)+').value');
  async function reload(action,notice='') {
    const before=state.loads;
    await click(action);
    await until('Rules loaded after '+action,async()=>state.loads>before && await visible(form+' #filingSave:enabled'));
    if (notice) await until(notice,()=>page.inspect('document.querySelector("#filingStatus").textContent.includes('+JSON.stringify(notice)+')'));
  }
  async function open() {
    await click('#mailSettingsButton');
    await reload(nav);
  }
  async function close() {
    await click('#mailSettingsClose');
    await until('Settings closed',async()=>!await visible('#mailSettingsDialog'));
  }
  const save=()=>reload('#filingSave','Фильтры сохранены');
  try {
    state={revision:0,rules:[],loads:0,saves:[],previews:[],unexpected:[],offline:false};
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await open();
    assert(await page.inspect('!document.querySelector("#treeFilingFilters, #filingSettings, #filingDialog")'));
    assert.equal(await page.inspect('document.querySelector("[data-settings-nav=filing]").textContent.trim()'),'Автоперенос писем');
    await until('Destinations loaded',()=>page.inspect('!document.querySelector("#filingAdd").disabled'));
    await click('#filingAdd');
    assert.equal(await value(row(1,'[data-filing-destination]')),'');
    assert(!await page.inspect('[...document.querySelector("[data-filing-destination]").options].some(o=>o.value==="Только архив")'));
    await set(row(1,'[data-rule-name]'),'Счета');
    await set(row(1,'[data-condition-value]'),'invoice');
    await click('#filingSave');
    await until('Destination required',()=>page.inspect('document.querySelector("#filingStatus").textContent.includes("папку")'));
    assert.equal(state.saves.length,0);
    await set(row(1,'[data-filing-destination]'),destination);
    const loaded=state.loads;
    await click('[data-settings-nav=reading]');
    assert(!await visible(form));
    await click(nav);
    await until('Unsaved rules restored',()=>visible(row(1,'[data-rule-name]')));
    assert.equal(state.loads,loaded);
    assert.equal(await value(row(1,'[data-rule-name]')),'Счета');
    assert.equal(await value(row(1,'[data-filing-destination]')),destination);
    await click(row(1,'[data-rule-action=add-condition]'));
    await set(row(1,'.thread-condition:last-child [data-condition-field]'),'sender');
    await set(row(1,'.thread-condition:last-child [data-condition-value]'),'@example.test');
    await set(row(1,'[data-rule-match]'),'any');
    await click('#filingAdd');
    await set(row(2,'[data-rule-name]'),'Доставка');
    await set(row(2,'[data-filing-destination]'),'Склад');
    await set(row(2,'[data-condition-value]'),'доставка');
    await click(row(2,'[data-rule-action=up]'));
    await click('#filingPreview');
    await until('Preview reports a bounded sample',()=>page.inspect('document.querySelector("#filingPreviewResult").textContent.includes("выборка")'));
    assert.equal(state.saves.length,0);
    assert.deepEqual(state.previews[0].rules.map(rule=>rule.name),['Доставка','Счета']);
    assert(await page.inspect('[...document.querySelectorAll("[data-settings-section=filing], #filingForm, .filing-scroll")].every(e=>e.scrollWidth<=e.clientWidth+1)'));
    await save();
    assert.equal(state.saves.length,1);
    assert.equal(state.rules[1].match,'any');
    assert.equal(state.rules[1].filters[1].field,'sender');
    await set(row(1,'[data-rule-name]'),'Не сохранять');
    await close();
    state.error='destination_copy_exists';
    await open();
    assert.equal(await value(row(1,'[data-rule-name]')),'Доставка','Closing settings discards pending edits');
    assert(await page.inspect('document.querySelector("#filingRecovery").textContent.includes("уже есть копия")'));
    await click(row(1,'[data-filing-enabled]'));
    assert(await page.inspect('document.querySelector("#filingRetry").disabled'));
    await reload('#filingCancel');
    assert.equal(state.saves.length,1);
    assert(await page.inspect('document.querySelector("[data-filing-enabled]").checked'));
    await save();
    assert.equal(state.saves.length,2);
    assert.equal(state.saves[1].retry_skipped,undefined); assert.equal(state.error,'destination_copy_exists');
    await reload('#filingRetry','Повторная проверка пропущенных писем запущена');
    assert.equal(state.saves.length,3);
    assert.equal(state.saves[2].retry_skipped,true);
    state.offline=true; state.error='move_busy';
    await reload('#filingCancel');
    assert(await page.inspect('document.querySelector("#filingRecovery").textContent.includes("Автоматический повтор")'));
    await until('Offline catalog notice',()=>visible('#filingCatalogStatus'));
    await click(row(1,'[data-rule-action=remove]'));
    await click(row(1,'[data-filing-enabled]'));
    await reload('#filingSave','Автоперенос выключен');
    assert.equal(state.saves.length,4);
    assert.equal(state.rules.length,1); assert.equal(state.rules[0].enabled,false);
    state.revision++;
    await click('#filingSave');
    await until('Stale save rejected',()=>page.inspect('document.querySelector("#filingStatus").textContent.includes("другом окне")'));
    assert.equal(state.saves.length,4);
    state.offline=false;
    state.rules=Array.from({length:64},(_,i)=>({...state.rules[0],name:'Фильтр '+(i+1)}));
    const existingRules=structuredClone(state.rules);
    await reload('#filingCancel');
    await until('Can extend a long list',()=>page.inspect('!document.querySelector("#filingAdd").disabled'));
    await click('#filingAdd');
    await set(row(65,'[data-rule-name]'),'Новый фильтр');
    await set(row(65,'[data-filing-destination]'),destination);
    await set(row(65,'[data-condition-value]'),'invoice');
    await save();
    assert.equal(state.saves.length,5);
    assert.deepEqual(state.rules.slice(0,64),existingRules);
    assert.equal(await value(row(65,'[data-rule-name]')),'Новый фильтр');
    await close();
    assert.deepEqual(state.unexpected,[]);
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
    console.log('PASS '+width+'px: inline settings, tab edits, priority, preview, retry, offline disable, stale revision, 65 filters');
  } finally {await page.close();}
}
let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:900},8000);
  for (const width of [1440,390,320]) await exercise(browser,port,width);
} finally {await browser?.close(); server.closeAllConnections(); server.close();}
