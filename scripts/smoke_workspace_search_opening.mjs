// node scripts/smoke_workspace_search_opening.mjs /path/to/chromium
// Browser-local settings and search result identity. All mail is synthetic.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome,'Pass the Chromium executable path');
const api = '/api/workspace';
const single = api+'/search/message';
const linked = api+'/archive/linked-thread';
const imap = api+'/folders/messages';
const lazy = api+'/folders/message-body';
const streams = new Set();
const subject = 'Поставка';
const timestamp = '2026-04-04T10:00:00Z';
const folder = 'Заказы';
const filename = 'Поставка.pdf';
const body = id => 'Проверочный текст №'+id;
let state;

function message(id,path,live) {
  const location = {folder:path,uid_validity:path==='INBOX' ? 41 : 52,uid:id-600};
  return {
    ...(live ? {observed_location:location,read_binding:'read-'+id} : {id,archive_id:id}),
    folder:path,uid:location.uid,mailbox_locations:[location],subject,sender:'Author '+id,
    received_at:timestamp,body_text:body(id),unread:id!==711,attachments:[],to:[],cc:[],
  };
}
function withAttachment(target,binding) {
  const now=Math.floor(Date.now()/1000);
  return {...target,body_context:'a'.repeat(64),body_binding:null,has_attachments:true,
    attachments:[filename],attachment_context:'b'.repeat(64),attachment_location:target.observed_location,
    attachment_server_time:now,attachment_expires_at:now+300,
    live_attachments:[{display_index:0,part_id:0,filename,binding,original_sha256:'c'.repeat(64)}]};
}
async function payload(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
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
  if (pathname.endsWith('/events')) {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.write(': synthetic stream\n\n');
    streams.add(res);
    res.on('close',()=>streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname === api+'/folders') return json({enabled:true,archive:{state:'ready',messages_archived:30},
    folders:['INBOX',folder].map(path=>({path,kind:path==='INBOX'?'inbox':'folder',selectable:true,archive_ready:true,delimiter:'/'}))});
  if (pathname === api+'/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,has_more:false,
    threads:[{archive_id:700,uids:[100],message_count:1,sender:'Author 700',subject,received_at:timestamp,unread:false}]});
  if (pathname === api+'/search' && req.method==='POST') {
    const query = await payload(req);
    const live = query.scope==='imap' || query.source==='imap';
    const path = query.scope==='folder' ? query.path : folder;
    const results = Array.from({length:30},(_,index)=>{
      const m = message(700+index,path,live);
      return {subject,sender:m.sender,folder:path,received_at:timestamp,unread:m.unread,
        ...(live ? {uid:m.uid,uid_validity:m.observed_location.uid_validity} : {archive_id:m.archive_id})};
    });
    return json({results,next_cursor:null,partial:false});
  }
  if (pathname === api+'/compose/lookup') return json({drafts:[]});
  if (pathname === api+'/message-read' && req.method==='POST') {
    state.reads.push(await payload(req));
    return json({is_read:true,imap:'synced'});
  }
  if (pathname===lazy && req.method==='GET') {
    const binding=req.headers['x-mail-body-binding'];
    state.fetches.push({pathname,params:Object.fromEntries(searchParams),binding});
    if (!state.liveBody || binding!=='target-713') return json({},404);
    return json(state.liveBody);
  }
  if ([single,linked,imap,api+'/archive/thread'].includes(pathname) && req.method==='GET') {
    const live = searchParams.has('uid_validity');
    const path = searchParams.get('path') || folder;
    const id = live ? 600+Number(searchParams.get('uid') ?? searchParams.get('uids')) : Number(searchParams.get('email_id'));
    state.fetches.push({pathname,params:Object.fromEntries(searchParams)});
    const target = message(id,path,live);
    if (pathname===single) {
      if (id===715) {
        await new Promise(resolve=>{state.release=resolve;});
        if (res.destroyed) return;
      }
      if (id===717 && !live) return json({messages:[message(799,path,false)],partial:false});
      if (id===717 && live) {
        // An alias still matches. The actual observed UID epoch does not.
        target.observed_location={...target.observed_location,uid_validity:37};
        target.body_text=body(799);
      }
      if (id===718) return json({messages:[message(id,folder,false)],partial:false});
      if (id===719) return json({detail:'Search result changed'},409);
      if (id===720) return json({messages:[target,message(799,path,live)],partial:false});
      if (id===721) return json({detail:'Access denied'},403);
      if (live && id===713) return json({messages:[withAttachment(target,'single-file')],partial:false});
      return json({messages:[target],partial:false});
    }
    // Same subject and same UID in another folder. Return the target as
    // unread even if its standalone view already acknowledged the read.
    const sibling = message(798,'INBOX',live);
    if (live) {
      sibling.uid=target.uid;
      sibling.observed_location.uid=target.uid;
      sibling.mailbox_locations.push(target.observed_location);
      // The first message is hydrated. The actual hit is a lazy second
      // card whose attachment URL must come from its own body response.
      sibling.body_context='d'.repeat(64);
      state.liveBody=withAttachment(target,'thread-file');
      Object.assign(target,{body_binding:'target-'+id,body_context:state.liveBody.body_context,
        body_text:'',formatted:null,truncated:false,has_attachments:true});
    }
    return json({messages:[sibling,target],partial:false});
  }
  if (pathname.startsWith('/api/')) state.unexpected.push(req.method+' '+req.url);
  return json({},404);
});

async function exercise(page,port,width) {
  state={fetches:[],reads:[],unexpected:[]};
  const mobile = width===390;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const dialog='#mailSettingsDialog[open]';
  const action='#reader [data-action="open-search-thread"]';
  const back=async()=>{if (mobile) await click('[data-pane-target=list]');};
  const count=()=>page.inspect('document.querySelectorAll("#reader details.message").length');
  const current=()=>page.inspect('document.querySelector("#reader details.message[open][data-active-mail] .letter")?.innerText');
  const position=()=>page.inspect('document.querySelector("#rows").scrollTop');
  async function load() {
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Original folder loaded',()=>visible('[data-thread="archive-700"]'));
  }
  async function settings(expected,next) {
    const option=value=>dialog+' input[name="searchOpening"][value="'+value+'"]';
    await click('#mailSettingsButton');
    await until('Settings open',()=>visible(dialog));
    assert(await page.inspect('document.querySelector('+JSON.stringify(option(expected))+').checked'));
    if (next) await click(option(next));
    await click('#mailSettingsClose');
    await until('Settings close',async()=>!await visible(dialog));
  }
  const row=id=>'#rows .search-items > [data-search-hit]:nth-child('+(id-699)+')';
  async function search(scope) {
    if (await visible('#searchClose')) await click('#searchClose');
    if (mobile && !await visible('#search')) await click('#toggleFolderSearch');
    await set('#searchScope',scope);
    await set('#search',subject);
    await until('Results in '+scope,()=>visible(row(729)));
  }
  async function open(id) {
    await page.inspect('document.querySelector('+JSON.stringify(row(id))+').scrollIntoView({block:"center",behavior:"instant"})');
    const scroll=await position();
    assert(scroll>0,'Exercise a scrolled result list');
    await click(row(id));
    return scroll;
  }
  async function shown(id,n) {
    await until('Selected result '+id+' in '+n+' card(s)',async()=>await count()===n && (await current())?.includes(body(id)));
  }
  async function checkFile(binding) {
    const selector='#reader details.message[open][data-active-mail] a.attachment[data-live-attachment="0"]';
    await until('Live attachment '+binding,()=>visible(selector));
    const link='document.querySelector('+JSON.stringify(selector)+')';
    assert.equal(await page.inspect(link+'.innerText.trim()'),filename);
    assert.equal(await page.inspect(link+'.getAttribute("href")'),api+'/folders/attachments/'+binding);
  }
  async function singleThenThread(id,live) {
    const before=state.fetches.length, writes=state.reads.length;
    const scroll=await open(id);
    await shown(id,1);
    await until('Selected result marked read',()=>state.reads.length>writes);
    const params=live ? {path:folder,uid_validity:'52',uid:String(id-600)} : {email_id:String(id)};
    assert.deepEqual(state.fetches.slice(before),[{pathname:single,params}],'Only one exact message is fetched');
    if (live) await checkFile('single-file');
    assert.match(await page.inspect('document.querySelector('+JSON.stringify(action)+').innerText'),/Открыть ветку/);
    await click(action);
    await shown(id,2);
    await until('Focus returns to the exact result',()=>page.inspect(
      'document.activeElement.matches("#reader details[open][data-active-mail] > summary")'));
    assert(await page.inspect('document.querySelector("#reader details.message[data-active-mail]").matches(":not(.unread)")'),
      'A stale unread flag must not reverse the standalone read receipt');
    assert(await page.inspect('!!document.querySelector("#reader details.message.unread:not([data-active-mail])")'),
      'The sibling must retain its own unread flag');
    assert(!await visible(action));
    const full=state.fetches[before+1];
    assert.equal(full.pathname,live ? imap : linked);
    if (live) {
      assert.equal(full.params.path,folder);
      assert.equal(full.params.uid_validity,'52');
      assert.equal(full.params.uids,String(id-600));
      assert.equal(full.params.layout,'lazy');
      await checkFile('thread-file');
    } else assert.equal(full.params.email_id,String(id));
    assert.deepEqual(state.fetches.slice(before+2),live ? [{pathname:lazy,params:{},binding:'target-'+id}] : []);
    await back();
    await until('Same list position after opening history',async()=>Math.abs(await position()-scroll)<2);
    assert.deepEqual(state.reads.slice(writes),[live ? {read_binding:'read-'+id} : {archive_id:id,folder}],
      'The transition never marks the same message twice or its sibling');
  }
  async function rejectWrongIdentity(id) {
    const before=state.fetches.length, writes=state.reads.length;
    await open(id);
    await until('Reject unrelated content '+id,()=>page.inspect('document.querySelector("#reader").innerText.includes("Письмо больше недоступно по этому адресу. Обнови поиск.")'));
    assert.equal(await count(),0);
    assert.equal(state.reads.length,writes);
    assert.deepEqual(state.fetches.slice(before).map(r=>r.pathname),[single]);
    await back();
  }
  await load();
  await settings('thread');
  await search('archive');
  await open(711);
  await shown(711,2);
  assert.deepEqual(state.fetches,[{pathname:linked,params:{email_id:'711'}}]);
  await settings('thread','message-thread');
  assert.equal(await count(),2,'Settings apply on the next open');
  assert.equal(state.fetches.length,1);
  await back();
  await open(711);
  await shown(711,1);
  assert(await visible(action));
  await load();
  await settings('message-thread');
  await search('archive');
  await singleThenThread(712,false);
  await rejectWrongIdentity(717);
  await rejectWrongIdentity(720);
  await search('imap');
  await singleThenThread(713,true);
  await rejectWrongIdentity(717);
  await rejectWrongIdentity(719);
  await settings('message-thread','message');
  await search('folder');
  await rejectWrongIdentity(718);
  const before=state.fetches.length;
  await open(714);
  await shown(714,1);
  assert(!await visible(action));
  assert.deepEqual(state.fetches.slice(before),[{pathname:single,params:{email_id:'714',path:'INBOX'}}]);
  await back();
  const writes=state.reads.length;
  await open(715);
  await until('Delayed request started',()=>state.release);
  await back();
  await open(716);
  await shown(716,1);
  state.release();
  await delay(200);
  assert((await current()).includes(body(716)),'A late message cannot replace the current one');
  assert.deepEqual(state.reads.slice(writes),[{archive_id:716,folder:'INBOX'}]);
  assert.deepEqual(state.fetches.slice(before).map(r=>r.pathname),[single,single,single]);
  await back();
  await open(721);
  await until('Access denied clears cached results',()=>page.inspect(
    '!document.querySelector("#rows [data-search-hit], #reader details.message") && document.querySelector("#catalogNote").textContent.includes("Нет доступа")'));
  await settings('message','thread');
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px: persisted opening modes, exact archive/IMAP selection, focus, back, stale and invalid responses');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of [1440,390]) {
    const page=await browser.page();
    try { await exercise(page,port,width); }
    finally { state?.release?.(); await page.close(); }
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
