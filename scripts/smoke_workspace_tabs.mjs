// node scripts/smoke_workspace_tabs.mjs /path/to/chromium
// Real controls, isolated browser contexts and a loopback-only synthetic archive.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const perf = process.argv.includes('--large') ? await import('./bench_workspace_tabs.mjs') : null;
const api = '/api/workspace';
const streams = new Set();
const body = id => 'Synthetic body '+id;
const subject = id => 'Case '+id+(id===715 ? ' / '+'LongSubject'.repeat(14) : '');
let state;

function thread(id) {
  if (id===715 && state.arrived) return {...thread(718),group_anchor_id:715,subject:subject(id),
    archive_ids:[718,715],uids:[118,115],message_count:2};
  return {archive_id:id,archive_ids:[id],archive_revision:'revision-'+id+(id===711 && state.updated ? '-new':''),uids:[id-600],message_count:1,sender:'Author '+id,
    subject:subject(id),received_at:'2026-04-04T10:00:00Z',unread:id!==715 && !state.reads.includes(id)};
}
const server = createServer(async (req,res) => {
  const {pathname,searchParams} = new URL(req.url,'http://fixture.invalid');
  const json = (object,status=200) => {
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(object));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8'});
    const raw = await readFile(new URL('..'+file,import.meta.url));
    return res.end(pathname === '/' ? raw.toString().replace('</head>',
      '<meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
  }
  if (pathname === api+'/events/revision') return json({revision:state.arrived ? 'updated' : 'initial'});
  if (pathname.endsWith('/events')) {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.write(': synthetic stream\n\n');
    streams.add(res);
    state.connections++;
    res.on('close',()=>streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname === api+'/compose/lookup') return json({drafts:[]});
  if (pathname === api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:18},
    folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'},
      {path:'Work',selectable:true,archive_ready:true,delimiter:'/'}]});
  if (pathname === api+'/folders/threads') {
    if (state.holdList) await new Promise(resolve=>{state.releaseList=resolve;});
    const threads = searchParams.get('path')==='Work' ? [thread(800)] : Array.from({length:17},(_,i)=>thread(700+i));
    if (state.swapped && threads.length>5) threads[5]=thread(719);
    return json({archived:true,uid_validity:41,total:threads.length,scanned:threads.length,has_more:false,threads});
  }
  if (pathname === api+'/message-read' && req.method==='POST') {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    state.reads.push(JSON.parse(Buffer.concat(chunks).toString('utf8')).archive_id);
    return json({is_read:true,imap:'synced'});
  }
  if ([api+'/archive/thread',api+'/archive/linked-thread',api+'/search/message'].includes(pathname) && req.method==='GET') {
    const id = Number(searchParams.get('email_id'));
    state.fetches.push(id);
    const folder = id===800 ? 'Work' : 'INBOX';
    return json({archive_revision:thread(id).archive_revision,messages:[{...thread(id),folder,id,uid:id-600,
      mailbox_locations:[{folder,uid_validity:41,uid:id-600}],to:[],cc:[],attachments:[],
      body_text:body(id)+(id===711 && state.updated ? ' Updated version' : '')+'\n'+(perf?.large ?? 'Long text for scroll restoration.\n'.repeat(90))}],partial:false});
  }
  if (perf && await perf.mockJob(req,pathname.slice(api.length),json,state)) return;
  if (pathname==='/api/workspace/important/count' && req.method==='GET') return json({important_count:0});
  if (pathname.startsWith('/api/')) state.unexpected.push(req.method+' '+req.url);
  json({},404);
});

async function exercise(page,port,width) {
  state={fetches:[],reads:[],unexpected:[],connections:0};
  const mobile = width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set} = browserFormControls(page,mobile);
  const row = id => '[data-thread="archive-'+id+'"]';
  const manager = 'dialog.tab-manager[open]';
  const query = manager+' input[type=search]';
  const result = manager+' .tab-result';
  const text = s => page.inspect('document.querySelector('+JSON.stringify(s)+')?.textContent');
  const count = s => page.inspect('document.querySelectorAll('+JSON.stringify(s)+').length');
  const current = async id => until('Body '+id,async () =>
    (await text('#reader details.message[open][data-active-mail] .letter'))?.includes(body(id)));
  const list = async () => { if (mobile && !await visible(row(700))) await click('[data-pane-target=list]'); };
  const newReply = () => page.inspect(`Array.from(document.querySelectorAll('.mail-tab'))
    .some(t=>t.textContent.includes('Case 715') && t.querySelector('.thread-arrival'))`);
  async function gesture(id,button,duringHold) {
    await until('Thread visible '+id,()=>visible(row(id)));
    const {x,y} = await page.inspect(`(()=>{
      const e=document.querySelector(${JSON.stringify(row(id))});
      e.scrollIntoView({block:'center',behavior:'instant'});
      const r=e.getBoundingClientRect();
      return {x:r.x+r.width/2,y:r.y+r.height/2};
    })()`);
    if (button==='hold') {
      await page.command('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
      if (duringHold) await duringHold();
      await delay(700);
      await page.command('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
      return;
    }
    for (const clickCount of button==='left' ? [1,2] : [1]) {
      for (const type of ['mousePressed','mouseReleased']) {
        await page.command('Input.dispatchMouseEvent',{type,x,y,button,clickCount});
      }
    }
  }
  async function show() {
    if (await visible(manager)) return;
    if (mobile && await visible('.tab-counter')) await click('.tab-counter');
    else {
      await click('.list-menu > summary');
      await click('#openThreadTabs');
    }
    await until('Tabs open',()=>visible(query));
    await set(query,'');
  }
  async function dismiss() {
    if (await visible(manager)) await click(manager+' [data-tab-action=dismiss]');
    await until('Tabs closed',async()=>!await visible(manager));
  }
  async function size(expected) {
    await show();
    await until(expected+' open tabs at '+width,async()=>await count(result)===expected);
    assert(await page.inspect(`[document.documentElement,document.querySelector('dialog.tab-manager')]
      .every(e=>e.scrollWidth<=e.clientWidth+1)`),'Horizontal overflow at '+width+'px');
    await dismiss();
  }
  async function find(id) {
    await show();
    await set(query,'Case '+id);
    await until('Unique result '+id,async()=>await count(result)===1 && (await text(result)).includes('Case '+id));
  }
  async function choose(id) {
    await find(id);
    await click(result+' .tab-choice');
    await current(id);
  }
  async function option(id,action) {
    await find(id);
    await click(result+' [data-tab-action=options]');
    await click('.tab-popup:popover-open [data-tab-action='+action+']');
    await dismiss();
  }

  await page.navigate('http://127.0.0.1:'+port+'/');
  await click(row(700));
  await current(700);
  if (perf) return perf.benchmark({page,width,state,streams,until,visible,click,set,current,list,gesture,size});
  await list();
  await click(row(701));
  await current(701);
  await size(1);
  if (mobile) await option(701,'keep');
  else await gesture(701,'left');
  await list();
  await click(row(702));
  await current(702);
  await until('Visible messages marked read',()=>state.reads.includes(702));
  await list();

  // Force a real list update between touchstart and touchend. A hold must
  // follow the original conversation, never the replacement under the finger.
  async function swapRow(swapped) {
    state.swapped=swapped;
    const revision=swapped ? 'replaced' : 'initial';
    for (const stream of streams) stream.write('event: sync\ndata: '+JSON.stringify({revision})+'\n\n');
    await until('List changed during hold',()=>visible(row(swapped ? 719 : 705)));
  }
  if (width===390) {
    await gesture(705,'hold',()=>swapRow(true));
    assert(!await visible('[data-thread-command=background]'),'Menu opened for a vanished conversation');
    assert(await visible(row(719)),'A long press opened the replacement conversation');
    assert.deepEqual(state.reads,[700,701,702]);
    assert.deepEqual([...new Set(state.fetches)],[700,701,702]);
  }

  // An inactive tab must not load a body, mark a message read or add a new sync stream.
  for (let id=703;id<=715;id++) {
    const refresh=width===390 && id===703;
    if (refresh) await swapRow(false);
    if (mobile) await click('.bulk-entry:has('+row(id)+') [data-bulk=menu]');
    else await gesture(id,'middle');
    if (mobile) await click('[data-thread-command=background]');
    if (refresh) {
      assert.match(await text('.mail-tab-track'),/Case 703/);
      assert.match(await text('.mail-tab [role=tab][aria-selected=true]'),/Case 702/);
      assert.deepEqual(state.reads,[700,701,702]);
      assert.deepEqual([...new Set(state.fetches)],[700,701,702]);
    }
    if ([703,707,715].includes(id)) await size(id-700);
  }
  if (mobile) await click('.bulk-entry:has('+row(703)+') [data-bulk=menu]');
  else await gesture(703,'right');
  await click('[data-thread-command=pin]');
  await until('Pinned row first',()=>page.inspect('document.querySelector("#rows [data-thread]")?.dataset.thread==="archive-703"'));
  await option(701,'pin');
  await size(15);
  assert.match(await text('.mail-tab[data-pinned=true]'),/Case 701/);
  assert.equal(await count('.mail-tab[data-pinned=true]'),1,'Folder pin leaked to tab strip');
  await current(702);
  assert.deepEqual(state.reads,[700,701,702]);
  assert.deepEqual([...new Set(state.fetches)],[700,701,702]);
  assert.equal(state.connections,1,'Duplicate events connection');

  await choose(710);
  await page.inspect('document.querySelector("#reader").scrollTop=380');
  await delay(120);
  await choose(711);
  await show();
  await click(manager+' [data-step="-1"]');
  await current(710);
  await until('Reading position restored',()=>page.inspect('document.querySelector("#reader").scrollTop>280'));
  await show();
  await click(manager+' [data-step="1"]');
  await current(711);
  await show();
  await click(manager+' .visit-list[data-kind=history] > summary');
  assert.match(await text(manager+' .visit-list[data-kind=history]'),/Case 710/);
  await dismiss();
  await option(711,'close');
  await size(14);
  await show();
  await click(manager+' .visit-list[data-kind=closed] > summary');
  await click(manager+' [data-visit=closed][data-index]');
  await current(711);
  await size(15);
  assert.deepEqual(state.reads,[700,701,702,710,711],'Switching tabs repeated a read or marked background mail');
  assert.equal(state.connections,1);
  assert.equal(await page.inspect('JSON.stringify([localStorage,sessionStorage]).includes("Synthetic body")'),false);

  state.fetches.length=0;
  await page.command('Page.reload',{ignoreCache:true});
  await until('New session',()=>state.connections===2);
  await current(711);
  await size(15);
  assert.match(await text('.mail-tab[data-pinned=true]'),/Case 701/);
  assert.deepEqual([...new Set(state.fetches)],[711],'Only active tab should fetch after reload');
  assert.deepEqual(state.reads,[700,701,702,710,711]);
  assert.equal(state.connections,2);
  assert.equal(streams.size,1);
  // A new representative of a background conversation keeps its original anchor.
  assert.equal(await newReply(),false);
  state.arrived=true;
  for (const stream of streams) stream.write('event: sync\ndata: {"revision":"updated"}\n\n');
  await until('Inactive tab signals new reply',newReply);
  await size(15);
  await current(711);
  assert.deepEqual([...new Set(state.fetches)],[711],'A background sync fetched an inactive tab');
  assert.deepEqual(state.reads,[700,701,702,710,711]);
  assert.equal(state.connections,2);

  // Browsing another folder changes only the list. The reader keeps the same
  // card even on phones, where reaching the folders hides the reading pane.
  const card = "document.querySelector('#reader details.message[open][data-active-mail]')";
  const active = '.mail-tab [role=tab][aria-selected=true]';
  assert.match(await text(active),/Case 711/);
  const before = state.fetches.slice();
  await page.inspect('window.originalCard='+card+';true');
  await list();
  if (await visible('[data-pane-target=folders]')) await click('[data-pane-target=folders]');
  await click('[data-server-folder="1"]');
  await until('Work folder visible',()=>visible(row(800)));
  assert(await page.inspect('window.originalCard?.isConnected && window.originalCard==='+card),
    'Changing folders removed or rebuilt the active message');
  assert.match(await text(active),/Case 711/);
  await current(711);
  assert.deepEqual(state.fetches,before,'Changing folders refetched the active conversation');
  await click(row(800));
  await current(800);
  await until('Work message marked read',()=>state.reads.includes(800));
  // A verified tab should appear even while its folder is still loading.
  state.holdList=true;
  try {
    await choose(711);
    await until('Concurrent folder refresh',()=>Boolean(state.releaseList));
  } finally {
    state.holdList=false;
    state.releaseList?.();
  }
  await until('Refreshed Inbox',()=>count(row(711)).then(n=>n===1));
  await choose(800);
  assert.deepEqual(state.fetches,[...before,800],'Switching open tabs across folders refetched unchanged messages');
  state.updated=true;
  await choose(711);
  await until('Changed revision refreshes the cached tab',async()=>
    (await text('#reader details.message[open] .letter'))?.includes('Updated version'));
  assert.deepEqual(state.fetches,[...before,800,711]);
  assert.deepEqual(state.reads,[700,701,702,710,711,800]);
  assert.equal(state.connections,2);
  assert.equal(await page.inspect('JSON.stringify([localStorage,sessionStorage]).includes("Synthetic body")'),false);
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px: 1/3/7/15 tabs, preview, background, independent pins, search, history, close, lazy restore, SSE, folder navigation and tab reuse');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of perf ? [1440,390] : [1440,390,320,768]) {
    const page=await browser.page();
    try { await exercise(page,port,width); }
    finally { await page.close(); }
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
