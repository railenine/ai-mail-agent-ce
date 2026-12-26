// node scripts/smoke_saved_search.mjs [path-to-chromium] (Node 22+).
// Synthetic mail and owner settings only. All traffic stays on loopback.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles,'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/chromium','/usr/bin/google-chrome',
].find(path=>path && existsSync(path));
assert(chrome,'Pass the Chromium executable path');
const owner = 'a'.repeat(64);
const html = (await readFile(new URL('../design/mail-workspace.html',import.meta.url),'utf8'))
  .replace('</head>','<meta name="mail-draft-scope" content="'+owner+'"><meta name="mail-saved-searches"></head>');
const folders = ['INBOX','Контракты'].map((path,i)=>({
  path,kind:i ? 'other':'inbox',selectable:true,archive_ready:true,delimiter:'/',
}));
const message = {id:123,archive_id:123,folder:'INBOX',sender:'Тестовый автор',subject:'Поставка',
  unread:true, archive_ids:[123],unread_archive_ids:[123], preview:'Счёт на оплату',uids:[31],received_at:'2026-02-01T10:00:00Z',message_count:1};
let store, reads, conflict, queries, unexpected, receipts, applied;
const exact = {...message,body_text:'Только выбранное письмо',attachments:[],to:[],cc:[]};
const server = createServer(async (req,res)=>{
  const {pathname} = new URL(req.url,'http://fixture.invalid');
  function send(data,type) {
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8','Cache-Control':'no-store'});
    res.end(data);
  }
  function json(data) { send(JSON.stringify(data),'application/json'); }
  async function body() {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  }
  if (pathname === '/' || pathname === '/mail/thread/123') return send(html,'text/html');
  if (/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const type = {css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[pathname.split('.').at(-1)];
    return send(await readFile(new URL('..'+pathname,import.meta.url)),type);
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200,{'Content-Type':'text/event-stream'}); res.write(': fixture\n\n'); return;
  }
  if (pathname === '/api/workspace/settings/saved-searches') {
    if (req.method === 'GET') { reads++; return json(store); }
    assert.equal(req.method,'PUT');
    const data = await body();
    if (data.revision !== store.revision) {
      conflict++;
      res.writeHead(409,{'Content-Type':'application/json'}); return res.end('{}');
    }
    store = {revision:String(Number(store.revision)+1),items:data.items};
    return json(store);
  }
  if (pathname.endsWith('/folders')) return json({enabled:true,reader_account_context:owner,
    archive:{state:'ready',messages_archived:1},folders});
  if (pathname.endsWith('/agent-folders')) return json([]);
  if (pathname.endsWith('/folders/threads')) return json({uid_validity:41,archived:true,
    total:1,scanned:1,threads:[message],has_more:false});
  if (pathname.endsWith('/search') && req.method === 'POST') {
    queries.push(await body());
    return json({results:[message],next_cursor:null,partial:false});
  }
  if (pathname.endsWith('/archive/linked-thread')) {
    return json({messages:[{...exact,id:124,archive_id:124,body_text:'Соседнее письмо'},exact],partial:false});
  }
  if (pathname.endsWith('/search/message') || pathname.endsWith('/archive/thread')) {
    return json({messages:[exact],partial:false});
  }
  if (pathname.endsWith('/message-read')) {
    receipts.push(await body());
    return json({is_read:true,imap:'synced'});
  }
  if (pathname.endsWith('/unread-from/preview')) {
    assert.deepEqual(await body(),{archive_id:123,thread_anchor:123,folder_path:'INBOX'});
    return json({count:1,partial:false,token:'range'});
  }
  if (pathname.endsWith('/unread-from/apply')) {
    applied.push(await body());
    return json({count:1,archive_ids:[123],archive_copies:[{archive_id:123,folder:'INBOX'}],locations:[],imap_failed:0});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (req.method === 'POST' && pathname.endsWith('/mail-chat/history')) return json({items:[],before:null});
  if (req.method !== 'GET') unexpected.push(req.method+' '+pathname);
  res.writeHead(404,{'Content-Type':'application/json'}); res.end('{}');
});

async function exercise(browser,port,width) {
  store = {revision:'1',items:[]};
  reads = conflict = 0;
  queries = []; receipts = []; applied = [];
  unexpected = [];
  const page = await browser.page();
  const mobile = width < 600;
  const {until,visible,set,click} = browserFormControls(page,mobile);
  const tool = key=>click('#savedSearchTools [data-saved-action="'+key+'"]');
  const dialog = key=>click('#savedSearchDialog [data-saved-action="'+key+'"]');
  const input = '#savedSearchDialog input';
  const link = '#savedSearchTree [data-saved-id]';
  const menu = '#savedSearchTree [data-saved-action=menu]';
  const name = 'Счета <ABC> за декабрь';
  const text = sel=>page.inspect('document.querySelector('+JSON.stringify(sel)+')?.innerText');
  const closed = ()=>until('Saved searches dialog closed',async()=>!await visible('#savedSearchDialog'));
  async function load() {
    const count = reads;
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Saved searches loaded',()=>reads>count && visible('#rows [data-thread]'));
  }
  async function shot(tag) {
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth+1'),'Overflow '+tag);
    if (!process.env.MAIL_SAVED_SHOTS) return;
    await new Promise(resolve=>setTimeout(resolve,240));
    const {data} = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(join(process.env.MAIL_SAVED_SHOTS,width+'-'+tag+'.png'),Buffer.from(data,'base64'));
  }
  async function edit(q) {
    if (mobile && !await visible('#search')) await click('#toggleFolderSearch');
    await set('#search',q);
    await until('Search '+q,()=>queries.at(-1)?.q === q && visible('[data-search-hit]'));
  }
  try {
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await load();
    if (mobile && !await visible('#search')) await click('#toggleFolderSearch');
    await set('#searchScope','folder');
    await edit('счёт');
    await tool('save');
    await set(input,name);
    await shot('create');
    await dialog('submit');
    await closed();
    assert.equal(store.items.length,1);
    const [saved] = store.items;
    assert.equal(saved.name,name);
    assert.deepEqual(saved.params,{q:'счёт',scope:'folder',source:'archive',path:'INBOX',filter:'all'});

    await load();
    if (mobile) await click('[data-pane-target=folders]');
    await click('[data-server-folder="1"]');
    await until('Switched folders',async()=>await text('#listTitle') === 'Контракты');
    if (mobile) await click('[data-pane-target=folders]');
    await until('Reloaded saved folder',async()=>await text(link) === name);
    const previous = queries.length;
    await click(link);
    await until('Fresh search from folder',()=>queries.length > previous && visible('[data-search-hit]'));
    assert.equal(queries.at(-1).q,'счёт');
    assert.equal(queries.at(-1).path,'INBOX');
    await until('Active saved folder',async()=>await text('.list-header .list-title') === name);
    await shot('results');

    await edit('новые условия');
    await tool('conditions');
    await until('Original query restored',()=>queries.at(-1)?.q === 'счёт');
    await edit('поставки');
    await tool('save');
    await dialog('submit');
    await closed();
    assert.equal(store.items.length,1);
    assert.equal(store.items[0].id,saved.id);
    assert.deepEqual(store.items[0].params,{...saved.params,q:'поставки'});
    await tool('manage');
    await shot('manage');
    await dialog('menu');
    await dialog('rename');
    await set(input,'Поставки');
    await dialog('submit');
    await closed();
    assert.equal(store.items[0].name,'Поставки');
    await click('#searchClose');
    if (mobile) await click('[data-pane-target=folders]');
    await click(menu);
    await dialog('delete');
    await dialog('cancel');
    assert.equal(store.items.length,1);

    // A rename in another tab must survive a stale delete.
    store = {revision:'12',items:[{...store.items[0],name:'Обновлено в другой вкладке'}]};
    await click(menu);
    await dialog('delete');
    await dialog('confirm-delete');
    await until('Conflict refreshed',async()=>conflict === 1 && await text(link) === store.items[0].name);
    await click(menu);
    await dialog('delete');
    await dialog('confirm-delete');
    await closed();
    assert.deepEqual(store.items,[]);
    assert(!await visible(link));
    await edit('проверка просмотра');
    await click('[data-quick-preview]');
    await until('Preview exact letter',async()=> (await text('.mc-preview'))?.includes(exact.body_text));
    await click('#mailCommandsDialog .dialog-close');
    assert.deepEqual(receipts,[]);
    await load();
    if (!mobile) {
      await page.inspect('document.querySelector("#rows [data-thread]").focus()');
      await page.command('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',windowsVirtualKeyCode:32});
      await page.command('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space',windowsVirtualKeyCode:32});
      await until('Space without receipt',()=>visible('.mc-preview'));
      await click('#mailCommandsDialog .dialog-close');
      assert.deepEqual(receipts,[]);
    }
    await click('#rows [data-thread]');
    const commands='#reader details[open] [data-mail-commands]';
    await until('Only opening sends receipt',()=>receipts.length===1 && visible(commands));
    for (const confirm of [false,true]) {
      await click(commands);
      await click('[data-mc=unread]');
      await until('Confirmed range ready',()=>visible('#unreadFromApply:enabled'));
      await shot('unread');
      if (mobile) assert(await page.inspect('document.querySelector("#unreadFromDialog").offsetHeight < innerHeight*0.65'));
      await click(confirm ? '#unreadFromApply' : '#unreadFromDialog footer [value=cancel]');
      if (!confirm) assert.deepEqual(applied,[]);
    }
    await until('Unread in card and row',()=>page.inspect('!!document.querySelector("#rows [data-thread].unread") && !!document.querySelector("#reader details.message.unread")'));
    assert.equal(applied.length,1);
    assert.equal(applied[0].token,'range');
    assert.equal(receipts.length,1);
    await page.navigate('http://127.0.0.1:'+port+'/mail/thread/123');
    await until('Link opens the selected letter',async()=> (await text('#reader details[open][data-active-mail] .letter'))?.includes(exact.body_text));
    await until('Original is read after navigation',()=>receipts.length===2);
    assert.deepEqual(receipts.map(r=>r.archive_id),[123,123]);
    // Restoring a dynamic folder must use the exact criteria without asking
    // Hermes again or storing the free-form question, even with no text.
    await load();
    await click('#mailboxHermes');
    await click('#mailContextMenu');
    await click('[data-hd=search]');
    await set('#mailContextPage [name=sender]','Анна');
    await set('#mailContextPage [name=period]','week');
    await click('#mailContextPage [name=clip]');
    await click('[data-hd=results]');
    await until('No query string required',()=>queries.at(-1)?.conditions?.clip && visible('[data-search-hit]'));
    await tool('save');
    await set(input,'Почта от Анны');
    await dialog('submit');
    await closed();
    const [filtered]=store.items;
    assert.equal(filtered.params.q,'');
    assert.equal(filtered.params.conditions.sender,'Анна');
    assert.equal(filtered.params.conditions.period,'week');
    assert.equal(filtered.params.conditions.clip,true);
    await load();
    if (mobile) await click('[data-pane-target=folders]');
    const before=queries.length;
    await click(link);
    await until('Hermes criteria restored',()=>queries.length>before && visible('#hermesSearchFilters'));
    assert.deepEqual(queries.at(-1).conditions,filtered.params.conditions);
    await shot('criteria');
    assert.deepEqual(unexpected,[]);
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
    console.log('PASS '+width+'px saved searches: save, reload, open, restore, update, rename, cancel, conflict, delete, receipt-free peek, unread and exact link');
  } finally { await page.close(); }
}

let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:900},12000);
  for (const width of [1440,390,320]) await exercise(browser,port,width);
} finally {
  await browser?.close();
  server.closeAllConnections(); server.close();
}
