// node scripts/smoke_selection.mjs /path/to/chrome [screenshots directory]
// Loopback-only fixture. All messages and all state changes are synthetic.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome=process.argv[2], screenshots=process.argv[3], api='/api/workspace';
const streams=new Set();
let state;
function fixture() {
  const subjects=['Новый тираж каталога','Согласование цен'];
  return {
    trash:[],moves:[],messages:Array.from({length:10},(_,i)=>({
      archive_id:i+1, folder:i===3?'Sent':i===7?'Work':'INBOX', subject:subjects[Number(i>=4)],
      sender:['Ирина Волкова','Илья Смирнов','Мария Иванова'][i%3],
      received_at:'2026-04-'+String(i+1).padStart(2,'0')+'T09:30:00Z',
      preview:'Согласован вариант '+(i+1), unread:false, is_favorite:i===1,
      is_important:false, follow_up:i===1?'todo':null
    })), writes:[], arrival:false, unexpected:[], reject:2
  };
}
const server=createServer(async(req,res)=>{
  const {pathname:p,searchParams:q}=new URL(req.url,'http://fixture.invalid');
  function json(data,status=200) {
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  }
  if (p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)) {
    const file=p==='/'?'/design/mail-workspace.html':p;
    const type={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8'});
    return res.end(p==='/' ? raw.toString().replace('</head>',
      '<meta name="mail-personal" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
  }
  if (p===api+'/events/revision') return json({revision:'initial'});
  if (p===api+'/events') {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if (p===api+'/agent-folders') return json([]);
  if (p===api+'/compose/lookup') return json({drafts:[]});
  if (p===api+'/personal') return json({items:[],revision:'1'});
  if (p===api+'/important/count') return json({important_count:state.messages.filter(m=>m.is_important).length});
  if (p===api+'/flag-tasks/count') return json({active:1});
  if (p===api+'/folders') return json({enabled:true,move_enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:9},folders:['INBOX','Work','Sent'].map((path,i)=>({
      path,kind:['inbox','folder','sent'][i],selectable:true,move_target:i!==2,archive_ready:true,delimiter:'/'}))});
  const groups=[state.messages.slice(0,4),state.messages.slice(4,state.arrival?10:9)];
  if (p===api+'/folders/threads') {
    const threads=groups.map(group=>{
      const local=group.filter(m=>m.folder==='INBOX');
      const archive_ids=local.map(m=>m.archive_id);
      return {...local.at(-1),archive_ids,archive_revision:'test',uids:archive_ids,message_count:group.length,
        important_count:local.filter(m=>m.is_important).length, favorite_count:local.filter(m=>m.is_favorite).length,
        follow_up_counts:local.some(m=>m.follow_up)?{todo:1}:{},body_preview:local.at(-1).preview};
    });
    return json({archived:true,uid_validity:41,total:7,scanned:7,threads});
  }
  if (p===api+'/selection') {
    const group=groups.find(items=>items.some(m=>m.archive_id===Number(q.get('email_id'))));
    if (!group || q.get('path')!=='INBOX') return json({},400);
    return json({messages:[...group].reverse(),partial:false});
  }
  if (req.method==='POST' && (p.startsWith(api+'/message-trash/') || p.startsWith(api+'/archive/move/'))) {
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const data=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (p.endsWith('/message-trash/preview')) return json({imap_available:true,items:data.messages.map(m=>({
      token:'t'+m.archive_id,archive:true,imap:true}))});
    if (p.endsWith('/message-trash/apply')) {
      state.trash.push(data);
      if (state.trash.length===1) await new Promise(resolve=>{state.finishTrash=resolve;});
      return json({results:data.items.map(m=>({token:m.token,archive:'done',imap:state.trash.length===1?'failed':'done'}))});
    }
    if (p.endsWith('/move/preview')) {
      const row_id='r'+data.anchor.email_id;
      return json({preview_id:'p'+row_id,destination_folder:data.destination_folder,
        rows:[{row_id,folder:data.anchor.folder,state:data.anchor.folder==='Sent'?'sent_opt_in':'eligible',is_anchor:true},
          {row_id:'ignore',folder:'INBOX',state:'eligible',is_anchor:false}]});
    }
    state.moves.push(data);
    return json({results:data.selected_row_ids.map(row_id=>({row_id,status:'moved'}))});
  }
  const match=p.match(/^\/api\/emails\/(\d+)\/(important|favorite|follow-up)$/);
  if (req.method==='PATCH' && match) {
    const id=Number(match[1]);
    const chunks=[];
    for await(const part of req) chunks.push(part);
    const data=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.writes.push({id,data});
    if (state.reject===id) {state.reject=null;return json({},409);}
    Object.assign(state.messages[id-1],data);
    return json({id,...data});
  }
  if (p.startsWith('/api/')) state.unexpected.push(req.method+' '+req.url);
  json({},404);
});

async function exercise(page,port,width) {
  state=fixture();
  // The card represents message 3 even when another member has a later Date header.
  state.messages[0].received_at='2026-04-15T10:00:00Z';
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const el=s=>'document.querySelector('+JSON.stringify(s)+')';
  const text=s=>page.inspect(el(s)+'?.textContent');
  const count=s=>page.inspect('document.querySelectorAll('+JSON.stringify(s)+').length');
  const bulk=name=>'[data-bulk="'+name+'"]';
  const row=id=>'.bulk-entry:has([data-thread="archive-'+id+'"])';
  const key=id=>'[data-bulk-key="a:'+id+'"]';
  const shot=async label=>{
    if (screenshots) await writeFile(screenshots+'/selection-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  const fit=async()=>assert(await page.inspect(`[document.documentElement,...document.querySelectorAll('.bulk-bar,.bulk-entry,.bulk-dialog[open]')]
    .every(e=>e.scrollWidth<=e.clientWidth+1)`),'horizontal overflow '+width);
  const selected=n=>until('Chosen '+n,async()=>await count('[data-bulk-key]:checked')===n && (await text('.bulk-bar strong')).includes(String(n)));
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('First group',()=>visible(row(3)));
  if (mobile) {
    const {x,y}=await page.inspect(`(()=>{const b=document.querySelector('[data-thread="archive-3"]').getBoundingClientRect();return {x:b.x+b.width/2,y:b.y+b.height/2};})()`);
    await page.command('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
    await delay(630);
    await page.command('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  } else {
    await page.inspect(el('[data-thread="archive-3"]')+'.dispatchEvent(new MouseEvent("click",{bubbles:true,ctrlKey:true}))');
  }
  await selected(1);
  assert.equal(await count('[data-bulk-key]:checked'+key(3)),1);
  if (!mobile) {
    await page.inspect(el(key(2))+'.dispatchEvent(new MouseEvent("click",{bubbles:true,shiftKey:true}))');
    await selected(2);
  } else await click(key(2));
  await click(row(9)+' '+bulk('expand'));
  await click(key(5));
  await selected(3);
  assert.equal(await count('[data-bulk-group]:indeterminate'),2);
  assert.equal(await count(key(4)+','+key(8)),0);
  await shot('chosen');
  await fit();
  await click(bulk('delete'));
  await until('Deletion sources',()=>visible('#bulk-value'));
  assert.equal(await count('#bulk-value option:not(:disabled)'),3);
  assert(await page.inspect(el('#bulk-commit')+'.disabled'));
  await set('#bulk-value','both');
  assert(!await page.inspect(el('#bulk-commit')+'.disabled'));
  await fit();
  await click('.bulk-dialog [data-bulk=cancel]');
  assert.equal(state.writes.length,0);
  const settings=async()=>{
    await click('#mailSettingsButton');
    await click('[data-settings-nav=reading]');
    await click('#settingsAskScope');
    await click('#mailSettingsClose');
  };
  await settings();
  await click(bulk('move'));
  await until('Scope',()=>visible('#bulk-all'));
  assert((await text('.bulk-dialog')).includes('2 ветки, 9 писем'));
  assert.equal(await count('.bulk-detail'),6);
  await click('.bulk-dialog summary');
  await shot('scope');
  await click('#bulk-all');
  await click('#bulk-commit');
  await set('#bulk-value','Work');
  assert(await page.inspect(el('#bulk-commit')+'.disabled'));
  await click('#bulk-sent');
  assert(!await page.inspect(el('#bulk-commit')+'.disabled'));
  await click('.bulk-dialog [data-bulk=cancel]');
  await settings();
  state.arrival=true;
  await click('.list-menu summary');
  await click('#menuRefresh');
  await until('New mail',()=>visible(key(10)));
  await selected(3);
  assert.equal(await count(key(10)+':checked'),0);
  await click(bulk('important'));
  await until('Partial success',()=>visible(bulk('retry')));
  assert.deepEqual(state.writes.map(w=>w.id).sort(),[2,3,5]);
  assert(state.writes.every(w=>w.data.is_important===true));
  await click(bulk('retry'));
  await until('Only failed message retried',async()=>state.writes.length===4 && !await visible(bulk('retry')));
  assert.equal(state.writes[3].id,2);
  await until('Important badges',async()=>await count('#rows [data-mark=important]')===2);
  assert.equal(state.messages[1].follow_up,'todo');
  assert.equal(state.messages[1].is_favorite,true);
  await shot('result');
  await fit();
  await click(row(3)+' [data-bulk-group]');
  await selected(3);
  await click(bulk('move'));
  await set('#bulk-value','Work');
  await click('#bulk-commit');
  await until('Moved',async()=>state.moves.length===3 && !await visible('.bulk-bar'));
  assert.deepEqual(state.moves.flatMap(m=>m.selected_row_ids).sort(),['r1','r2','r3']);
  await click(row(3)+' '+bulk('expand'));
  await click(key(1));
  await selected(1);
  await click(bulk('delete'));
  await set('#bulk-value','both');
  await click('#bulk-commit');
  await until('Released selection',async()=>state.finishTrash && !await visible('.bulk-bar'));
  await click(key(2));
  await selected(1);
  state.finishTrash();
  await until('Partial deletion',()=>visible('[data-trash-retry]'));
  await click('[data-trash-retry]');
  await until('Only failed side',async()=>state.trash.length===2 && !await visible('[data-trash-retry]'));
  await selected(1);
  assert.equal(await count('[data-bulk-key]:checked'+key(2)),1);
  await click(key(2));
  assert.deepEqual(state.trash,[{scope:'both',items:[{token:'t1',archive:true,imap:true}]},
    {scope:'both',items:[{token:'t1',archive:false,imap:true}]}]);
  await click(row(3)+' [data-bulk-group]');
  await selected(3);
  await click(bulk('exit'));
  assert.equal(await count('[data-bulk-key]:checked'),0);
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px browser selection, arrival, source confirmation, importance and partial retry');
}
let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of [1440,390,320,768]) {
    const page=await browser.page();
    try {await exercise(page,port,width);} finally {await page.close();}
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
