// node scripts/smoke_devices.mjs /path/to/chrome [screenshots directory]
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile,writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome=process.argv[2], screenshots=process.argv[3], api='/api/workspace';
const streams=new Set(), calls=[];
const web={id:'a'.repeat(32),current:true,client:'browser',
  created_at:'2026-03-15T11:10:23Z',expires_at:'2026-04-14T11:10:23Z'};
const native={...web,id:'b'.repeat(32),current:false,client:'aima'};
let revoked, fail;
const server=createServer(async(req,res)=>{
  const {pathname:p}=new URL(req.url,'http://127.0.0.1');
  function json(data,code=200){
    res.writeHead(code,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  }
  if(p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)){
    const file=p==='/'?'/design/mail-workspace.html':p;
    const mime={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':mime+'; charset=utf-8'});
    return res.end(p==='/'?raw.toString().replace('</head>','<meta name="mail-devices" content="enabled"></head>'):raw);
  }
  if(p===api+'/events'){
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if(p===api+'/events/revision') return json({revision:'fresh'});
  if(p===api+'/agent-folders') return json([]);
  if(p===api+'/important/count') return json({important_count:0});
  if(p===api+'/compose/lookup') return json({drafts:[]});
  if(p===api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:1},folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if(p===api+'/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,threads:[
    {archive_id:701,uids:[2],archive_revision:'demo',message_count:1,subject:'Срок поставки',
      sender:'Тестовый поставщик',received_at:'2026-03-01T10:00:00Z'}]});
  if(p===api+'/devices' && req.method==='GET'){
    if(fail) return json({},401);
    return json({items:revoked?[web]:[native,web]});
  }
  if(req.method!=='GET') calls.push([req.method,p]);
  if(p===api+'/devices/'+native.id && req.method==='DELETE'){
    revoked=true;
    res.writeHead(204); return res.end();
  }
  json({},404);
});

async function exercise(page,port,width){
  calls.length=0; revoked=fail=false;
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click}=browserFormControls(page,mobile);
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Mail loaded',()=>visible('[data-thread="archive-701"]'));
  await until('Settings',()=>visible('#mailSettingsButton'));
  if(width===390) await page.inspect('document.documentElement.dataset.theme="light"');
  await click('#mailSettingsButton');
  await click('[data-settings-nav=devices]');
  const ask='#deviceList button[aria-label]';
  await until('Devices',()=>visible(ask));
  assert.equal(await page.inspect('document.querySelectorAll("#deviceList button").length'),1);
  assert.match(await page.inspect('document.getElementById("deviceList").textContent'),/Этот сеанс.*aima/);
  const check=async label=>{
    assert.deepEqual(await page.inspect('[...document.querySelectorAll("#settingsPanel-devices,#deviceList,#deviceList *")].filter(e=>e.scrollWidth>e.clientWidth+1&&e.clientWidth).map(e=>e.className)'),[]);
    if(screenshots) await writeFile(screenshots+'/devices-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  await check('list');
  await click(ask);
  await check('confirm');
  await click('.device-actions button:first-of-type');
  assert.equal(calls.length,0);
  await click(ask);
  await click('.device-actions button:last-of-type');
  await until('Revoked',async()=>await page.inspect('document.querySelectorAll("#deviceList .settings-row").length===1 && document.getElementById("deviceNotice").textContent.includes("завершён")'));
  assert.deepEqual(calls,[['DELETE',api+'/devices/'+native.id]]);
  fail=true;
  await click('#deviceRefresh');
  await until('Expired',async()=>await page.inspect('!document.getElementById("deviceList").childElementCount && document.getElementById("deviceNotice").textContent.includes("снова")'));
  await click('#mailSettingsClose');
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px sessions, cancel, revoke, expired session and layout');
}
let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for(const width of [1440,390,320]){
    const page=await browser.page();
    try { await exercise(page,port,width); } finally { await page.close(); }
  }
} finally {
  for(const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
