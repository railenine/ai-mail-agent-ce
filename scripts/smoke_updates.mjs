// node scripts/smoke_updates.mjs /path/to/chromium [screenshots directory]
// Synthetic releases and mail. No downloads, installs, disk-backed server or external requests.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile,writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome=process.argv[2], screenshots=process.argv[3], api='/api/workspace';
const streams=new Set();
const stamp=()=>new Date().toISOString();
const release={version:'0.9.1',published_at:stamp(),
  notes:'Улучшен поиск по вложениям.\n<b>Черновики</b> сохраняются быстрее.'};
const notes='Поиск по вложениям стал быстрее. Черновики сохраняются даже при кратковременном разрыве связи.';
const thread={archive_id:701,uids:[2],archive_revision:'demo',message_count:1,
  subject:'Срок поставки',sender:'Тестовый поставщик',received_at:'2026-03-01T10:00:00Z'};
const ownerMeta='<meta name="mail-updates" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'">';
let state,posts,code,unexpected;
const server=createServer(async(req,res)=>{
  const {pathname:p}=new URL(req.url,'http://fixture.invalid');
  const json=(data,status=200)=>{
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  };
  if(p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)) {
    const file=p==='/'?'/design/mail-workspace.html':p;
    const mime={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',
      'Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"});
    return res.end(p==='/'?raw.toString().replace('</head>',ownerMeta+'</head>'):raw);
  }
  if(p===api+'/events') {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if(p===api+'/events/revision') return json({revision:'initial'});
  if(p===api+'/agent-folders') return json([]);
  if(p===api+'/important/count') return json({important_count:0});
  if(p===api+'/compose/lookup') return json({drafts:[]});
  if(p===api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:5},folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if(p===api+'/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,threads:[thread]});
  if(p===api+'/updates' && req.method==='GET') return code===200?json(state):json({},code);
  if(p.startsWith(api+'/updates/') && req.method==='POST') {
    let raw='';
    for await(const part of req) raw+=part;
    const body=JSON.parse(raw), action=p.split('/').at(-1);
    posts.push({action,body});
    if(code!==200) return json({},code);
    switch(action) {
      case 'defer':
        state.deferred_until=new Date(Date.now()+86400000).toISOString();
        break;
      case 'check':
        Object.assign(state,{available:{...(state.available || release),notes},checked_at:stamp()});
        break;
      case 'preferences':
        if(body.channel!==state.channel) Object.assign(state,{available:null,checked_at:null,deferred_until:null});
        Object.assign(state,body);
        break;
      case 'install': case 'rollback':
        state.job={phase:'queued',action,version:body.version,message:'Ожидаем сервер',updated_at:stamp()};
        break;
      default: unexpected.push(action);
    }
    return json(state);
  }
  if(p.startsWith('/api/')) unexpected.push(p);
  return json({},404);
});

async function exercise(page,port,width) {
  posts=[]; unexpected=[]; code=200;
  state={current:'0.9.0',channel:'stable',background:false,notify:true,
    checked_at:stamp(),deferred_until:null,available:release,error:null,worker:false,job:null,rollback:null,history:[]};
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const inspect=expression=>page.inspect(expression);
  const text=s=>inspect('document.querySelector('+JSON.stringify(s)+')?.textContent');
  const resume=()=>inspect('document.dispatchEvent(new Event("visibilitychange"))');
  const shot=async label=>{
    const spill=await inspect('[...document.querySelectorAll("#updatesNotice,#settingsPanel-updates,.updates-card,#updatesNotes,.updates-actions")].filter(e=>e.checkVisibility() && e.scrollWidth>e.clientWidth+1).map(e=>e.id||e.className)');
    assert.deepEqual(spill,[],label+' fits '+width);
    if(screenshots) await writeFile(screenshots+'/updates-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  const enabled=()=>until('Preferences usable',()=>visible('#updatesChannel:enabled'));
  const open=async()=>{
    await click('#mailSettingsButton');
    await click('[data-settings-nav=updates]');
    await until('Update panel',()=>visible('#settingsPanel-updates'));
  };
  const expectPost=(action,body)=>assert.deepEqual(posts.at(-1),{action,body});
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Mail loaded',()=>visible('[data-thread="archive-701"]'));
  if(width===390) await inspect('document.documentElement.dataset.theme="light"');
  await until('Update notice',()=>visible('#updatesNotice'));
  const start=await inspect('performance.timeOrigin');
  await shot('notice');
  assert.equal(posts.length,0);
  await click('#updatesLater');
  await until('Postponed',async()=>!await visible('#updatesNotice'));
  expectPost('defer',{version:release.version});
  await open();
  await enabled();
  assert(await visible('#updatesInstall:disabled'));
  assert(await visible('#updatesDeferred'));
  assert.equal(await text('#updatesNotes'),release.notes);
  assert(!await visible('#updatesNotes b'));
  assert.match(await text('#updatesWorker'),/python -I -B scripts\/community_updater\.py/);
  await shot('offline');
  await click('#updatesBackground');
  await enabled();
  expectPost('preferences',{channel:'stable',background:true,notify:true});
  await click('#updatesNotify');
  await enabled();
  expectPost('preferences',{channel:'stable',background:true,notify:false});
  await set('#updatesChannel','rc');
  await enabled();
  expectPost('preferences',{channel:'rc',background:true,notify:false});
  assert(!await visible('#updatesRelease'));
  await click('#updatesNotify');
  await enabled();
  state.worker=true;
  await click('#updatesCheck');
  await until('Install available',()=>visible('#updatesInstall:enabled'));
  expectPost('check',{});
  await click('#mailSettingsClose');
  await click('#updatesShow');
  await until('Direct link',()=>visible('#updatesInstall:enabled'));
  assert.equal(await text('#updatesNotes'),notes);
  await shot('ready');
  await click('#updatesInstall');
  await until('Install confirmation',()=>visible('#updatesConfirm'));
  assert.match(await text('#updatesExplanation'),/резервную копию/);
  await shot('confirm');
  await click('#updatesCancel');
  assert(!posts.some(p=>p.action==='install'));
  await click('#updatesInstall');
  await click('#updatesConfirm');
  await until('Accepted',()=>visible('#updatesProgress'));
  expectPost('install',{version:'0.9.1',confirm:true});
  assert(!await visible('#updatesInstall'));
  assert(await visible('#updatesCheck:disabled'));
  state.worker=false;
  Object.assign(state.job,{phase:'build',message:'Собираем новый образ. Почта пока доступна…'});
  await resume();
  await until('Stale heartbeat',()=>visible('#updatesWorker'));
  assert.match(await text('#updatesWorker'),/Только если он остановился/);
  assert(await visible('#updatesCheck:disabled'));
  assert(!await visible('#updatesInstall'));
  assert(!await visible('#updatesRollback'));
  await shot('heartbeat');
  state.worker=true;
  Object.assign(state.job,{phase:'switch',message:'Запускаем версию 0.9.1…'});
  await resume();
  await until('Switching',async()=>/Переключение/.test(await text('#updatesPhase')));
  assert(!await visible('#updatesWorker'));
  code=503;
  await resume();
  await until('Offline',async()=>/Восстанавливаем/.test(await text('#updatesStatus')));
  await shot('reconnect');
  code=200;
  state.job={...state.job,phase:'completed',message:'Почта доступна'};
  Object.assign(state,{current:'0.9.1',rollback:'0.9.0',available:null,history:[state.job]});
  await until('Reconnected automatically',()=>visible('#updatesRollback:enabled'));
  assert.match(await text('#updatesCurrent'),/0\.9\.1/);
  assert.equal(await inspect('performance.timeOrigin'),start);
  assert.equal(posts.filter(p=>p.action==='install').length,1);
  await click('#updatesLog summary');
  assert.match(await text('#updatesHistory'),/Завершено/);
  await click('#updatesRollback');
  assert.match(await text('#updatesExplanation'),/Новые письма сохранятся/);
  assert(!posts.some(p=>p.action==='rollback'));
  await click('#updatesConfirm');
  await until('Rollback pending',()=>visible('#updatesProgress'));
  expectPost('rollback',{version:'0.9.0',confirm:true});
  state.job={...state.job,phase:'recovered',message:'Восстановлена версия 0.9.1'};
  state.history.unshift(state.job);
  await resume();
  await until('Rollback recovery',()=>visible('#updatesJob[data-phase=recovered]'));
  assert.equal(await inspect('document.querySelectorAll("#updatesHistory li").length'),2);
  await shot('history');
  code=401;
  await resume();
  await until('Authentication required',()=>visible('#updatesLogin'));
  assert(!await visible('#updatesData'));
  assert(!await visible('#updatesNotice'));
  assert.equal(await inspect('performance.timeOrigin'),start);
  code=200;
  await click('#updatesRetry');
  await enabled();
  assert.equal(posts.filter(p=>p.action==='rollback').length,1);
  state.available={...release,version:'0.9.2'};
  state.checked_at=new Date(Date.now()-90000000).toISOString();
  await resume();
  await until('Old catalog',()=>visible('#updatesInstall:disabled'));
  assert.match(await text('#updatesStatus'),/суток/);
  await click('#updatesCheck');
  await until('Fresh catalog',()=>visible('#updatesInstall:enabled'));
  await click('#updatesInstall');
  code=409;
  await click('#updatesConfirm');
  await until('Stale confirmation rejected',()=>visible('#updatesRetry:enabled'));
  assert(!await visible('#updatesConfirm'));
  assert(await visible('#updatesInstall:disabled'));
  code=200;
  state.available=null;
  await click('#updatesRetry');
  await until('Changed availability',async()=>!await visible('#updatesRelease'));
  assert.equal(posts.filter(p=>p.action==='install').length,2);
  await click('#mailSettingsClose');
  assert(await visible('[data-thread="archive-701"]'));
  assert.deepEqual(unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px update notice, preferences, manual check, confirmation, reconnect, rollback, history and 401');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for(const width of [1440,390,320]) {
    const page=await browser.page();
    try { await exercise(page,port,width); } finally { await page.close(); }
  }
} finally {
  for(const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
