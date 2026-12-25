// node scripts/smoke_workspace_thread_drag.mjs /path/to/chromium
// Real pointer events against a local fixture. No mail account or panel needed.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const streams = new Set();
const api = '/api/workspace';
const preview = api+'/archive/move/preview', confirm = api+'/archive/move/confirm';
const livePreview = api+'/folders/move/preview', account = 'e'.repeat(64);
const inbox = 'INBOX', filed = 'Filed';
const anchor = 42;
const time = '2026-04-04T10:00:00Z';
const cases = [
  [41, inbox, 'Первое письмо', 'eligible', 'archive'],
  [42, inbox, 'Доставка', 'eligible', 'archive_and_imap'],
  [43, 'Sent', 'Отправленная копия', 'sent_opt_in', 'archive_and_imap'],
  [44, 'Orders', 'Заказ', 'eligible', 'archive_and_imap'],
  [45, 'Trash', 'Защищённое', 'protected', 'archive'],
];
const rowId = id => ('row-'+id).padEnd(32, '_');
let moved, writes, reads, protectedAnchor;
// Archive previews identify their anchor explicitly. IMAP previews put it first.
const rowsFor = live => live ? [cases[1],cases[0],...cases.slice(2)] : cases;
const revision = () => 'revision-'+moved.size;
function messages() {
  return cases.map(([id,path,subject,,scope]) => {
    const folder = moved.has(id) ? filed : path;
    const location = scope === 'archive' ? {} : {uid:id, mailbox_locations:[{folder, uid:id, uid_validity:7}]};
    return {archive_id:id, ...location, folder, subject, received_at:time, sender:'Author '+id,
      unread:false, has_attachments:id === 41};
  });
}
function folderPage(path) {
  const all = messages();
  const local = all.filter(item => item.folder === path);
  const latest = local.at(-1);
  const threads = local.length ? [{...latest, archive_revision:revision(),
    uids:local.flatMap(item => item.uid ? [item.uid] : []), archive_ids:local.map(item => item.archive_id),
    message_count:all.length, attachment_messages:all.filter(item => item.has_attachments)}] : [];
  return {archived:true, uid_validity:7, scanned:local.length, total:local.length, has_more:false, threads};
}
const server = createServer(async (req,res) => {
  const {pathname,searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (body,status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    const raw = await readFile(new URL('..'+file,import.meta.url));
    return res.end(pathname === '/' ? raw.toString().replace('</head>',
      '<meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>') : raw);
  }
  if (pathname===api+'/selection') return json({messages:messages(),partial:false});
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    res.write(': synthetic stream\n\n');
    streams.add(res);
    res.on('close', () => streams.delete(res));
    return;
  }
  if (req.method !== 'GET') {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = raw && JSON.parse(raw);
    if (pathname === api+'/compose/lookup') {
      reads.push({pathname});
      return json({drafts:[]});
    }
    writes.push({pathname, method:req.method, body});
    if (pathname === preview || pathname === livePreview) {
      const rows = rowsFor(pathname === livePreview).map(([id,folder,subject,state,scope]) => ({
        row_id:rowId(id), subject, date:time, sender:'Author '+id,
        ...(pathname === preview ? {scope,is_anchor:id === anchor} : {}),
        folder:moved.has(id) ? filed : folder,
        state:protectedAnchor && id === anchor ? 'protected' : moved.has(id) ? 'already_at_destination' : state,
      }));
      return json({preview_id:'preview-'+writes.length, destination_folder:filed, rows, complete:true,
        expires_at:new Date(Date.now()+120000).toISOString()});
    }
    if (pathname === confirm) {
      for (const [id] of cases) if (body.selected_row_ids.includes(rowId(id))) moved.add(id);
      return json({results:body.selected_row_ids.map(row_id => ({
        row_id,status:'moved',scope:cases.find(([id]) => rowId(id) === row_id)?.[4],
      }))});
    }
    if (pathname === api+'/archive/42/move') {
      moved.add(anchor);
      return json({scope:'archive_and_imap'});
    }
    return json({},400);
  }
  if (pathname.startsWith('/api/')) reads.push({pathname,live:searchParams.has('live_only')});
  if (pathname === api+'/folders') return json({
    enabled:true, move_enabled:true, archive:{state:'ready',messages_archived:5},
    folders:[inbox,filed,'Orders','Sent','Trash'].map(path => ({
      path,kind:({INBOX:'inbox',Sent:'sent',Trash:'trash'})[path] || 'folder',
      selectable:true, delimiter:'/', archive_ready:true, archive_move_target:!['Sent','Trash'].includes(path),
      move_target:!['Sent','Trash'].includes(path), unread_count:0, imap_unread_count:0,
    })),
  });
  if (pathname === api+'/folders/threads') {
    // The displayed representative differs from the last UID in IMAP order.
    if (searchParams.has('live_only')) return json({
      archived:false, uid_validity:7, account_key:account, scanned:2, total:2, has_more:false,
      threads:[{uids:[42,99], representative_uid:42, subject:'Доставка', sender:'Author 42',
        received_at:time, unread:false, message_count:cases.length}],
    });
    return json(folderPage(searchParams.get('path')));
  }
  if (pathname === api+'/archive/thread') return json({messages:messages().map(item => ({...item,
    body_text:'Message '+item.archive_id, attachments:[]})), archive_revision:revision(), partial:false});
  if (pathname.endsWith('/agent-folders') || pathname === '/api/tasks/') return json([]);
  return json({},404);
});

async function drag(page, source, destination) {
  const point = selector => page.inspect(`(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    node.scrollIntoView({block:'center',behavior:'instant'});
    const rect=node.getBoundingClientRect(), x=rect.x+rect.width/2, y=rect.y+rect.height/2;
    if (!node.contains(document.elementFromPoint(x,y))) throw Error('Drop target obscured');
    return {x,y};
  })()`);
  const start = await point(source), end = await point(destination);
  const mouse = (type,x,y,options) => page.command('Input.dispatchMouseEvent',{type,x,y,...options});
  await mouse('mouseMoved',start.x,start.y);
  await mouse('mousePressed',start.x,start.y,{button:'left',buttons:1,clickCount:1});
  for (let i=1;i<=12;i++) {
    await mouse('mouseMoved',start.x+(end.x-start.x)*i/12,start.y+(end.y-start.y)*i/12,{button:'left',buttons:1});
  }
  await mouse('mouseMoved',end.x+1,end.y,{button:'left',buttons:1});
  await mouse('mouseReleased',end.x,end.y,{button:'left',clickCount:1});
}

const row = '[data-thread="archive-42"]';
const target = '[data-server-folder][title="Filed"]';
const lists = () => reads.filter(item => item.pathname.endsWith('/folders/threads')).length;
const bodies = () => reads.filter(item => /archive\/thread|folders\/messages|attachment|body|original|compose\/lookup/.test(item.pathname));
async function threadMove(page,live) {
  const {until,click,visible} = browserFormControls(page,false);
  const source = live ? '[data-thread="imap-99"]' : row;
  const ids = rowsFor(live).map(([id]) => id);
  const box = id => '#moveRows label:nth-child('+(ids.indexOf(id)+1)+') input';
  const selection = async () => {
    const checked = await page.inspect('[...document.querySelectorAll("#moveRows input")].map(node=>node.checked)');
    return ids.filter((id,i)=>checked[i]).sort((a,b)=>a-b);
  };
  const posts = [];
  async function drop() {
    const anchorInfo = live ? {folder:inbox,uid_validity:7,uid:42,account_key:account} :
      {email_id:anchor,folder:inbox,archive_revision:revision()};
    await until('Draggable row', () => visible(source+'[draggable=true]'));
    const previous = lists();
    await drag(page,source,target);
    await until('Move preview', () => visible('#moveDialog[open] #moveOne'));
    posts.push({pathname:live ? livePreview : preview,method:'POST',body:{anchor:anchorInfo,destination_folder:filed}});
    assert.deepEqual(writes,posts);
    assert.equal(lists(),previous);
    assert.deepEqual(await selection(),[]);
    assert(await visible('#confirmMove:disabled'));
    assert(await visible(box(43)+':disabled'));
    assert(await visible(box(45)+':disabled'));
    if (!live) {
      const labels = await page.inspect('[...document.querySelectorAll("#moveRows label")].map(node=>node.innerText)');
      assert.match(labels[0],/Только архив/);
      assert.match(labels[1],/Архив и IMAP/);
    }
    assert.deepEqual(bodies(),[],'Preview never opens a letter or downloads the sibling file');
  }
  async function submit(ids) {
    assert.deepEqual(writes,posts,'Confirmation must be explicit');
    const previous = lists();
    const body = {preview_id:'preview-'+posts.length,selected_row_ids:ids.map(rowId),include_sent:false};
    await click('#confirmMove');
    posts.push({pathname:confirm,method:'POST',body});
    await until('Archive refresh after confirmation',async () => lists()>previous && !await visible('#moveDialog[open]'));
    assert.deepEqual(writes,posts);
    assert.deepEqual(bodies(),[]);
    assert(!reads.some(item => item.live),'Archive drag stays in the archive');
  }
  if (live) await click('[data-read-source="server"]');
  else {
    await click('[data-clip-toggle="archive-42"]');
    assert.match(await page.inspect('document.querySelector("[data-clip-list]").innerText'),/Author 41/);
  }
  assert.deepEqual(bodies(),[]);
  await drop();
  await click('#moveOne');
  assert.deepEqual(await selection(),[42]);
  await click(box(42));
  assert.deepEqual(await selection(),[42], 'Clicking a single choice twice must keep it selected');
  await click(box(41));
  assert.deepEqual(await selection(),[41]);
  await click('#moveWholeThread');
  assert.deepEqual(await selection(),[41,42,44]);
  await click('#includeSentMove');
  assert.deepEqual(await selection(),[41,42,44]);
  await click(box(43));
  assert.deepEqual(await selection(),[41,42,43,44]);
  await click('#includeSentMove');
  assert.deepEqual(await selection(),[41,42,44]);
  await click('#cancelMove');
  await until('Cancellation closes checklist',async () => !await visible('#moveDialog[open]'));
  assert.deepEqual(writes,posts);
  protectedAnchor = true;
  await drop();
  assert(await visible(box(anchor)+':disabled'));
  await click('#moveOne');
  assert.deepEqual(await selection(),[],'Never silently substitute a neighbour for a protected anchor');
  assert(await visible('#confirmMove:disabled'));
  await click('#cancelMove');
  await until('Protected anchor cancellation',async () => !await visible('#moveDialog[open]'));
  assert.deepEqual(writes,posts);
  protectedAnchor = false;
  if (live) return;
  await drop();
  await click('#moveOne');
  assert.deepEqual(await selection(),[42],'The anchor is not the first row');
  await click(box(41));
  assert.deepEqual(await selection(),[41]);
  await submit([41]);
  await drop();
  assert(await visible(box(41)+':disabled'),'Already filed mail stays put');
  await click('#moveWholeThread');
  await submit([42,44]);
  await until('The source no longer contains this thread',async () => !await visible(row) && await visible('#rows .empty'));
}

async function phoneHold(page) {
  const {until,click,set,visible} = browserFormControls(page,true);
  await until('Mobile thread', () => visible(row+'[draggable=true]'));
  const point = await page.inspect(`(() => {
    const rect = document.querySelector('${row}').getBoundingClientRect();
    return {x:rect.x + rect.width/2, y:rect.y + rect.height/2};
  })()`);
  const touch = (type,...touchPoints) => page.command('Input.dispatchTouchEvent',{type,touchPoints});
  await touch('touchStart',point);
  await touch('touchMove',{...point,y:point.y-32});
  await new Promise(resolve => setTimeout(resolve,560));
  await touch('touchEnd');
  assert(!await visible('#moveDialog[open]'),'Scrolling does not open the picker');
  await touch('touchStart',point);
  await until('Stationary hold selects a message', () => visible('[data-bulk=exit]'));
  await touch('touchEnd');
  await click('[data-bulk=exit]');
  await click('[data-bulk=menu]');
  await click('[data-thread-command=move]');
  await until('Row menu opens folder picker', () => visible('#moveDialog[open] #moveDestination'));
  assert.deepEqual(writes,[]);
  await set('#moveDestination',filed);
  await click('#chooseMoveDestination');
  await click('#moveWholeThread');
  assert.equal(await page.inspect('document.querySelectorAll("#moveRows input:checked").length'),3);
  await click('#cancelMove');
  assert.deepEqual(writes.map(r=>r.pathname),[preview]);
  assert.deepEqual(bodies(),[]);
}

async function cardMove(page,mobile) {
  const {until,click,set,visible} = browserFormControls(page,mobile);
  await click(row);
  const tools = '#reader details.message[open][data-active-mail] ';
  if (mobile) await click(tools+'[data-compose-more]');
  await click(tools+'[data-action="archive-move"]');
  await set('#archiveMoveDialog[open] #archiveMoveTarget',filed);
  assert.deepEqual(writes,[]);
  const previous = lists();
  await click('#archiveMoveApply');
  await until('Single archive card refreshed',async () => lists()>previous && !await visible('#archiveMoveDialog[open]'));
  assert.deepEqual(writes,[{pathname:api+'/archive/42/move',method:'POST',
    body:{source_folder:inbox,destination_folder:filed,include_sent:false}}]);
  assert(!reads.some(item => item.live));
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:900},7000);
  for (const scenario of ['archive desktop card','archive phone card','archive phone hold','archive drag','IMAP drag']) {
    moved = new Set(); reads = []; writes = []; protectedAnchor = false;
    const page = await browser.page();
    try {
      const mobile = scenario.includes('phone');
      await page.command('Emulation.setDeviceMetricsOverride',{width:mobile ? 390 : 1440,height:844,mobile,deviceScaleFactor:1});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      if (scenario.endsWith('drag')) await threadMove(page,scenario === 'IMAP drag');
      else if (scenario.endsWith('hold')) await phoneHold(page);
      else await cardMove(page,mobile);
      assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
      console.log('PASS '+scenario);
    } finally { await page.close(); }
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
