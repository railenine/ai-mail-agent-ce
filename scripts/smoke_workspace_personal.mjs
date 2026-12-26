// node scripts/smoke_workspace_personal.mjs /path/to/chromium
// Real controls, isolated browser contexts and a loopback-only synthetic archive.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const api = '/api/workspace';
const streams = new Set();
const body = id => 'Synthetic body '+id;
const subject = id => 'Case '+id+(id===715 ? ' / '+'LongSubject'.repeat(14) : '');
let state;

function thread(id) {
  if (id===715 && state.arrived) return {...thread(718),group_anchor_id:715,subject:subject(id),
    archive_ids:[718,715],uids:[118,115],message_count:2};
  return {archive_id:id,archive_ids:[id],archive_revision:'revision-'+id+(id===711 && state.updated ? '-new':''),uids:[id-600],message_count:1,sender:'Author '+id,
    subject:subject(id),body_preview:'Preview '+id,follow_up:'todo',follow_up_counts:{todo:1},received_at:'2026-04-04T10:00:00Z',unread:id!==715 && !state.reads.includes(id)};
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
      '<meta name="mail-personal" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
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
      body_text:body(id)+(id===711 && state.updated ? ' Updated version' : '')+'\n'+('Long text for scroll restoration.\n'.repeat(90))}],partial:false});
  }
  if (pathname===api+'/important/count') return json({important_count:0});
  if (pathname===api+'/flag-tasks/count') return json({active:0});
  if (pathname===api+'/personal' && state.expired) return json({},401);
  if (pathname===api+'/personal' && req.method==='GET') return json({items:state.items,revision:String(state.rev)});
  if (pathname.startsWith(api+'/personal/') && req.method==='DELETE') {
    state.items=state.items.filter(r=>r.id!==pathname.split('/').pop());
    state.rev++;
    return json({ok:true});
  }
  if (pathname===api+'/personal' || pathname===api+'/mail-chat/jobs') {
    const chunks=[];
    for await (const chunk of req) chunks.push(chunk);
    const data=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (pathname.endsWith('/jobs')) {
      state.jobs.push(data);
      return json({id:'job',status:'done',result:{text:'Proposed title',sources:[],kind:'chat',partial:false}});
    }
    const old=state.items.find(i=>i.id===data.id);
    if (old && old.version!==data.version) return json({},409);
    const id=data.id||'item'+(++state.seq);
    const saved={...data,id,created:old?.created||Date.now(),updated:Date.now(),version:(old?.version||0)+1,
      folders:['INBOX'],live_keys:[],subject:subject(data.ids[0])};
    state.items=[saved,...state.items.filter(i=>i.id!==id)];
    state.rev++;
    return json(saved);
  }
  if (pathname===api+'/search') {
    state.searches++;
    return json({results:[]});
  }
  if (pathname.startsWith('/api/')) state.unexpected.push(req.method+' '+req.url);
  json({},404);
});

async function exercise(page,port,width) {
  state={fetches:[],reads:[],unexpected:[],connections:0,seq:0,items:[],jobs:[],rev:0,searches:0};
  const mobile = width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set} = browserFormControls(page,mobile);
  const row = id => '[data-thread="archive-'+id+'"]';
  const text = s => page.inspect('document.querySelector('+JSON.stringify(s)+')?.textContent');
  const count = s => page.inspect('document.querySelectorAll('+JSON.stringify(s)+').length');
  const current = async id => until('Body '+id,async () =>
    (await text('#reader details.message[open][data-active-mail] .letter'))?.includes(body(id)));
  const go=async()=>{
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Archive or restored tab',async()=>await visible(row(700)) || await visible('[data-personal-title]'));
    if (await visible(row(700))) await click(row(700));
    await current(700);
  };
  const act=name=>'#note-panel [data-note-action="'+name+'"]';
  const write=async value=>{
    await set('#note-panel textarea',value);
    await click(act('save'));
    await until('Saved '+value,()=>state.items.some(r=>r.kind==='note' && r.text===value));
    await until('Saved editor closed',async()=>!await visible('#note-panel textarea'));
  };
  const fit=async s=>assert(await page.inspect('Array.from(document.querySelectorAll('+JSON.stringify(s)+')).every(e=>e.scrollWidth<=e.clientWidth+1)'),'Overflow '+s+' '+width);
  const quote=async()=>{
    await page.inspect(`(()=>{
      const body=document.querySelector('#reader details.message[open][data-active-mail] .letter-body');
      body.scrollIntoView({block:'start',behavior:'instant'});
      const text=document.createTreeWalker(body,NodeFilter.SHOW_TEXT).nextNode();
      const range=document.createRange(), start=text.data.indexOf('Synthetic body');
      range.setStart(text,start);
      range.setEnd(text,start+'Synthetic body'.length);
      const selection=getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    })()`);
    await until('Quote beside selection',async()=>await visible('#fragmentNote'));
    assert(await visible('#fragmentHermes'), 'Ask Hermes and add a private quote share the selection toolbar');
    await fit('#fragmentActions');
    assert(await page.inspect(`(()=>{
      const box=document.querySelector('#fragmentActions').getBoundingClientRect();
      return box.left>=0 && box.right<=innerWidth && box.top>=0 && box.bottom<=innerHeight;
    })()`));
    await click('#fragmentNote');
    await until('Private quoted draft',()=>page.inspect('document.querySelector(".note-inline-editor textarea")?.value.endsWith("> Synthetic body\\n\\n")'));
    assert.equal(state.jobs.length,1,'Quoting does not run Hermes');
  };
  await go();
  await click('[data-personal-title]');
  await fit('.personal-dialog');
  await click('.personal-suggest');
  await until('Suggestion',()=>page.inspect('!!document.querySelector("#personal-name").value'));
  assert.equal(state.jobs[0].preset,'title');
  assert.equal(state.items.length,0);
  await set('#personal-name','My private case');
  await click('.personal-primary');
  await until('Private title',async()=>await text('.reader-title-line h1')==='My private case');
  assert((await text('.personal-original')).includes('Case 700'));
  assert.equal(await text(row(700)+' .subject'),'My private case');
  await click('[data-personal-notes]');
  await click(act('thread'));
  await write('Private task');
  await fit('#note-panel');
  await click(act('pin'));
  await until('Pin',()=>state.items.some(r=>r.pinned));
  await click(act('close'));
  await quote();
  const inline='details.message[open] > .note-inline-editor';
  await until('Message editor under message actions',()=>visible(inline+' textarea'));
  assert.equal(await visible('#note-panel'),false);
  await fit(inline);
  const annotated='> Synthetic body\n\nPrivate reminder';
  await page.command('Input.insertText',{text:'Private reminder'});
  await until('Autosaved message draft',()=>state.items.some(r=>r.kind==='draft' && r.text===annotated && r.ids[0]===700));
  assert(!state.items.some(r=>r.kind==='note' && r.scope==='message'));
  await click('[data-personal-notes]');
  await click(act('close'));
  if (!await visible('[data-personal-message]')) await click('[data-compose-more]');
  await click('[data-personal-message]');
  await until('Restored local draft',async()=>await page.inspect('document.querySelector(".note-inline-editor textarea")?.value')===annotated);
  await click(inline+' [data-note-action="save"]');
  await until('Inline note',async()=>(await text('[data-personal-inline]'))?.includes('Private reminder'));
  await until('Saved inline',async()=>!await count(inline));
  assert.equal(await text('[data-personal-inline] .note-quote'),'Synthetic body');
  assert.deepEqual(state.items.find(r=>r.kind==='note' && r.text===annotated).ids,[700]);
  assert.equal(await text(row(700)+' .mark-preview .personal-mark'),'2');
  assert.equal(await count(row(700)+' .thread-title-line .personal-mark'),0);
  if (await visible(row(700))) {
    assert(await page.inspect(`(()=>{
      const pos=s=>document.querySelector('${row(700)} .mark-preview '+s).getBoundingClientRect();
      const f=pos('.mark-set'),n=pos('.personal-mark'),p=pos('.snippet');
      return f.right<=n.left && n.right<=p.left && Math.abs(f.top-n.top)<3;
    })()`),'Note follows flag and precedes preview');
  }
  await click('[data-personal-message]');
  await until('New note under same letter',()=>visible(inline+' textarea'));
  await set(inline+' textarea','Discard this');
  if (width===1440) {
    await click(row(701));
    await current(701);
    assert.equal(await count(inline),0);
    await click(row(700));
    await current(700);
    await click('[data-personal-message]');
    await until('Draft survives switching threads',()=>page.inspect('document.querySelector(".note-inline-editor textarea")?.value==="Discard this"'));
  }
  await quote();
  assert.equal(await page.inspect('document.querySelector(".note-inline-editor textarea")?.value'),'Discard this\n\n> Synthetic body\n\n');
  await click(inline+' [data-note-action="cancel"]');
  await until('No extra note',async()=>!await count(inline) && !state.items.some(r=>r.kind==='draft'));
  assert.equal(await text(row(700)+' .personal-mark'),'2');
  await fit('html,.reader-title-line');
  await go();
  await until('Title restored',async()=>await text('.reader-title-line h1')==='My private case');
  await click('[data-personal-notes]');
  await until('Restored',async()=>await count('#note-panel [data-note-id]')===2);
  assert.equal(state.jobs.length,1);
  await click(act('close'));
  await click('[data-personal-title]');
  await click('.personal-plain');
  await until('Restore original',async()=>await text('.reader-title-line h1')==='Case 700');
  // Simulate a regrouping on the other device. Require an explicit reattachment.
  const threadNote=state.items.find(i=>i.kind==='note' && i.scope==='thread');
  threadNote.ids=[700,701];
  threadNote.version++;
  state.rev++;
  await page.inspect('window.dispatchEvent(new Event("focus"))');
  await click('.personal-conflict');
  await click('.personal-choice .personal-plain');
  await until('Reattached',()=>state.items.find(i=>i.id===threadNote.id)?.ids.length===1);
  if (!await visible('#search')) await click('#toggleFolderSearch');
  await set('#searchScope','personal');
  await set('#search','Private');
  await until('Two private hits',async()=>await count('#rows [data-thread]')===2);
  await click('#rows [data-thread]');
  await until('Personal search navigation',()=>visible('#note-panel'));
  assert.equal(state.searches,0);
  assert.equal(await page.inspect('JSON.stringify([localStorage,sessionStorage]).includes("Private")'),false);
  const target=state.items.find(i=>i.text===annotated);
  await click('#note-panel [data-note-id="'+target.id+'"] [data-note-action="delete"]');
  await click('#note-confirm [data-note-action="remove"]');
  await until('Remove open private hit',async()=>await count('#rows [data-thread]')===1 &&
    !await count('[data-personal-inline]') && !await page.inspect('document.body.innerText.includes("Private reminder")'));
  await click(act('close'));
  await click('[data-personal-notes]');
  await until('Still attached to the original',async()=>await count('#note-panel [data-note-id]')===1);
  state.expired=true;
  await page.inspect('window.dispatchEvent(new Event("focus"))');
  await until('Session expired',async()=>!await visible('#note-panel') && !await count('.personal-tools'));
  assert.equal(await page.inspect('document.body.textContent.includes("Private") || !!document.querySelector("#search").value'),false);
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px: alias, explicit suggestion, quotes, private drafts, thread and message notes, pin, reload, reset, private search');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of [1440,390,320,768]) {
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
