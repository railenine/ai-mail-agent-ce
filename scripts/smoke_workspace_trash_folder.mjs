// node scripts/smoke_workspace_trash_folder.mjs /path/to/chromium (Node 22+).
import assert from 'node:assert/strict';
import {crc32,deflateRawSync} from 'node:zlib';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const streams = new Set();
const trashId = '#archiveTrashOpen';
const inbox = 'button[data-server-folder="0"]';
const row = id => '[data-trash-message="'+id+'"]';
const select = id => '[data-trash-select="'+id+'"]';
const purgeDialog = '#trashPurgeDialog[open]';
const detailTimestamp = id => id===213 ? '2026-01-04T08:00:00.123456Z' : message(id).trashed_at;
const recipient = 'testing@example.test';
function message(id) {
  return {id, archive_id:id, uid:id+5, folder:'INBOX', folders:['INBOX'], sender:recipient, to:[recipient], cc:[],
    subject:'Тестовая тема '+id, body_text:'Текст синтетического письма '+id, received_at:'2026-01-02T08:00:00Z',
    trashed_at:'2026-01-03T08:00:00.'+id+'456Z', unread:false, attachments:[]};
}

// Produce a small, compressed first sheet without a spreadsheet dependency.
function sampleWorkbook() {
  const local = [], central = [];
  let offset = 0, index = 0;
  for (const [file,xml] of Object.entries({
    'xl/workbook.xml':'<workbook xmlns:r="urn:rel"><sheets><sheet name="Заказы" r:id="r1"/></sheets></workbook>',
    'xl/_rels/workbook.xml.rels':'<Relationships><Relationship Id="r1" Target="worksheets/sheet2.xml"/></Relationships>',
    'xl/sharedStrings.xml':'<sst><si><t>&lt;img src=x&gt;</t></si></sst>',
    'xl/worksheets/sheet2.xml':'<worksheet><sheetData><row r="7"><c r="A7" t="s"><v>0</v></c><c r="C7"><f>1+2</f><v>3</v></c></row></sheetData></worksheet>',
  })) {
    const name=Buffer.from(file), raw=Buffer.from(xml), packed=deflateRawSync(raw);
    const header=Buffer.alloc(30), entry=Buffer.alloc(46);
    header.writeUInt32LE(0x04034b50);
    header.writeUInt16LE(20,4);
    header.writeUInt16LE(8,8);
    header.writeUInt32LE(crc32(raw),14);
    header.writeUInt32LE(packed.length,18);
    header.writeUInt32LE(raw.length,22);
    header.writeUInt16LE(name.length,26);
    entry.writeUInt32LE(0x02014b50);
    header.copy(entry,6,4);
    entry.writeUInt32LE(offset,42);
    local.push(header,name,packed);
    central.push(entry,name);
    offset+=header.length+name.length+packed.length;
    index++;
  }
  const end=Buffer.alloc(22), directory=Buffer.concat(central);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(index,8);
  end.writeUInt16LE(index,10);
  end.writeUInt32LE(directory.length,12);
  end.writeUInt32LE(offset,16);
  return Buffer.concat([...local,directory,end]);
}

const files = ['plan.txt','orders.xlsx','sample.png','broken.xlsx'];
let state;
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
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200,{'Content-Type':'text/event-stream'}); res.write(': fixture\n\n');
    streams.add(res); res.on('close',()=>streams.delete(res)); return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'fixture-reader',
    archive:{state:'ready',messages_archived:4}, folders:[{path:'INBOX',kind:'inbox',selectable:true,
    delimiter:'/',archive_ready:true,unread_count:0,imap_unread_count:0},
    {path:'Архив агента',kind:'folder',selectable:true,delimiter:'/',archive_ready:true}]});
  if (pathname.endsWith('/folders/threads')) {
    const live=searchParams.has('live_only'), mail=message(100);
    return json({archived:!live,uid_validity:41,scanned:1,total:1,has_more:false,
      threads:[{...mail,archive_id:live ? null : mail.id,uids:[mail.uid],archive_ids:[mail.id],message_count:1}]});
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/folders/messages')) return json({messages:[message(100)],partial:false});
  if (pathname.endsWith('/archive/trash')) {
    if (state.failList) { state.failList=false; return json({},503); }
    const offset=Number(searchParams.get('offset')) || 0;
    state.offsets.push(offset);
    return json({emails:state.ids.slice(offset,offset+2).map(id => {
      const {id:emailId,sender,subject,received_at,folders,trashed_at}=message(id);
      return {id:emailId,sender,subject,received_at,folders,trashed_at,has_attachments:id===113};
    }),total:state.ids.length});
  }
  const download=pathname.match(/\/archive\/trash\/113\/attachments\/(\d+)$/);
  if (download) {
    state.requests = (state.requests || 0)+1;
    if (state.requests===1) return json({},503);
    res.writeHead(200,{'Content-Type':'application/octet-stream','Content-Disposition':'attachment'});
    return res.end([Buffer.from('<b>текст</b>'), sampleWorkbook(),
      Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64'),
      Buffer.from('invalid')][Number(download[1])]);
  }
  const detail = pathname.match(/\/archive\/trash\/(\d+)$/);
  if (detail) {
    const id=Number(detail[1]);
    if (state.failDetail) { state.failDetail=false; return json({},503); }
    if (!state.ids.includes(id)) return json({},404);
    const html='<p>'+message(id).body_text+'</p>';
    const formatted=id===113 ? {html,html_with_media:html+'<img src="https://images.fixture.invalid/hidden.png" alt="Fixture">'} : null;
    return json({message:{...message(id),formatted,uid:null,unread:true,original_available:true,has_attachments:id===113,attachments:files,
      attachment_downloads:files.map((filename,part_id)=>({part_id,filename,original_sha256:'a'.repeat(64)}))},
      folders:['INBOX'],trashed_at:detailTimestamp(id)});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (pathname.endsWith('/message-trash/preview')) {
    state.previews++;
    return json({items:[{token:'demo-delete'}],archive_count:1,imap_count:1});
  }
  if (pathname.endsWith('/archive-restore') && req.method==='POST') {
    const chunks=[]; for await (const chunk of req) chunks.push(chunk);
    const {email_ids:ids}=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.restores.push([...ids].sort((a,b)=>a-b));
    if (state.failRestore) { state.failRestore=false; return json({},503); }
    if (ids.some(id=>!state.ids.includes(id))) return json({},409);
    state.ids=state.ids.filter(id=>!ids.includes(id));
    return json({updated:ids.length});
  }
  if (pathname==='/api/workspace/archive/trash/purge' && req.method==='POST') {
    const chunks=[]; for await (const chunk of req) chunks.push(chunk);
    const body=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    state.purges.push(body);
    if (state.pausePurge) await new Promise(resolve=>{state.resumePurge=resolve;});
    if (!Array.isArray(body.items) || !body.items.length) return json({},422);
    if (body.items.some(item=>!state.ids.includes(item.id) || item.trashed_at!==detailTimestamp(item.id))) {
      return json({},409);
    }
    state.ids=state.ids.filter(id=>!body.items.some(item=>item.id===id));
    return json({deleted:body.items.length});
  }
  if (!['GET','HEAD'].includes(req.method)) state.unexpectedWrites.push(req.method+' '+pathname);
  return json({},404);
});

let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:900},6000);
  for (const width of [1440,390]) {
    const mobile=width===390, page=await browser.page();
    const {click,set,until,visible}=browserFormControls(page,mobile);
    const includes=(selector,text)=>page.inspect('document.querySelector('+JSON.stringify(selector)+')?.innerText.includes('+JSON.stringify(text)+')');
    const source=async name=>mobile ? set('#sourcePicker',name) : click('[data-read-source="'+name+'"]');
    const folders=async()=>{if (mobile && !await visible(inbox)) await click('[data-pane-target=folders]');};
    const back=async()=>{if (mobile) await click('[data-pane-target=list]');};
    state={ids:[113,112,111],offsets:[],restores:[],purges:[],unexpectedWrites:[],previews:0,failList:true,failDetail:true,failRestore:true};
    try {
      await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      await folders();
      await until('Archive trash appears in the folder tree',()=>visible(trashId));
      assert(!await includes('#folders','Архив агента'));
      assert(await includes('#serverFolderList','Архив агента'),'A real folder with this name remains visible');
      await click(trashId);
      await click('#trashRetryList');
      await until('Two deleted messages in the regular list',()=>visible(row(113)));
      assert(!await page.inspect('!!document.querySelector(".list-header #refresh")'), 'No separate refresh action in the folder header');
      assert(await visible(row(113)+' .mail-clip'));
      assert(!await visible(row(112)+' .mail-clip'));
      assert(!await page.inspect('!!document.querySelector("dialog[open]")'));
      assert(!await visible('#trashLoadMore'));
      await until('Next trash page appended automatically',()=>visible(row(111)));
      assert.deepEqual(state.offsets,[0,2]);
      await click(row(113));
      await click('#trashRetryMessage');
      await until('Original body opens in reading pane',()=>includes('#reader',message(113).body_text));
      assert(await visible('#reader details.message > summary .mail-clip'));
      assert(await includes('#reader','Изображения в корзине скрыты.'));
      assert(await visible('#reader a[href="/api/workspace/archive/trash/113/original"]'));
      assert(await visible('#reader a[href^="/api/workspace/archive/trash/113/attachments/0?original_sha256="]'));
      assert(!state.requests,'No attachment is fetched until requested');
      assert(await page.inspect('[...document.querySelectorAll(".trash-letter dt")].every(dt=>dt.offsetHeight<=parseFloat(getComputedStyle(dt).lineHeight)+1)'));
      const modal = '#filePreviewDialog';
      const openPreview = filename => click('[data-preview-file="'+filename+'"]');
      const closePreview = async () => {
        assert(await page.inspect('document.querySelector("#filePreviewDialog").scrollWidth <= innerWidth'));
        await click(modal+' .close');
        await until('File preview closed',()=>page.inspect('!document.querySelector("#filePreviewDialog")'));
      };
      await openPreview('plan.txt');
      await click('[data-file-retry]');
      await until('File text shown literally',()=>includes(modal+' pre','<b>текст</b>'));
      assert(!await visible(modal+' pre b'));
      await closePreview();
      await openPreview('orders.xlsx');
      await until('First sheet with blank column and cached formula',()=>visible(modal+' td'));
      assert.deepEqual(await page.inspect('Array.from(document.querySelectorAll("#filePreviewDialog td"),c=>c.textContent)'),
        ['<img src=x>','','3']);
      assert(!await visible(modal+' img'));
      await closePreview();
      await openPreview('sample.png');
      await click('[data-file-zoom=in]');
      assert(await includes(modal+' output','200%'));
      await click('[data-file-zoom=fit]');
      assert(await includes(modal+' output','100%'));
      await closePreview();
      await openPreview('broken.xlsx');
      await until('Invalid workbook can be retried',()=>visible('[data-file-retry]'));
      await closePreview();
      assert.equal(state.requests,5);
      await openPreview('plan.txt');
      await until('Preview restored',()=>visible(modal+' pre'));
      // A synthetic form emits the logout signal without ever posting credentials.
      await page.inspect('(() => {const f=document.createElement("form");f.setAttribute("action","/logout");document.body.append(f);f.dispatchEvent(new Event("submit",{bubbles:true}));f.remove()})()');
      assert(!await page.inspect('!!document.querySelector("#filePreviewDialog")'));


      assert(!await page.inspect('!!document.querySelector("#reader [data-action=archive-trash], #reader [data-action=archive-move], #reader [data-compose-mode], #reader [data-mail-follow-up], #reader [data-action=favorite]")'));
      for (const type of ['keyDown','keyUp']) await page.command('Input.dispatchKeyEvent',{type,key:'Delete',code:'Delete',windowsVirtualKeyCode:46});
      assert(!await visible('#messageTrashDialog[open]'));
      assert(!await visible(purgeDialog));
      await back();
      await click(row(112));
      await until('Changing messages changes body',()=>includes('#reader',message(112).body_text));
      assert(!await includes('#reader',message(113).body_text));
      await click('#trashRestoreMessage');
      await until('First restore failed without removing the message',()=>state.restores.length===1 && visible('#trashRestoreMessage:enabled'));
      await click('#trashRestoreMessage');
      await until('Successful single restore removes only chosen message',()=>state.ids.join(',')==='113,111');
      await until('Returned list no longer contains restored message',async()=>await visible(row(113)) && !await visible(row(112)));
      for (const id of [113,111]) await click(select(id));
      assert(await includes('#trashSelectedCount','Выбрано 2'));
      if (mobile) assert(await page.inspect('document.querySelector("#trashRestoreSelected").offsetTop === document.querySelector("#trashPurgeSelected").offsetTop'));
      await click('#trashClearSelected');
      assert(!await visible('#trashRestoreSelected'));
      assert(!await page.inspect('!!document.querySelector("[data-trash-select]:checked")'));
      assert.deepEqual(state.ids,[113,111]);
      for (const id of [113,111]) await click(select(id));
      await click('#trashRestoreSelected');
      await until('Empty trash is shown',()=>includes('#rows','пуст'));
      assert.deepEqual(state.ids,[]);
      assert.deepEqual(state.restores,[[112],[112],[111,113]]);
      await folders();
      await click(inbox);
      await click('[data-thread="archive-100"]');
      const card = '#reader details.message[open]';
      const remove = card + ' [data-action="archive-trash"]';
      const more = card + ' [data-compose-more]';
      await until('Inbox message body is ready', () => includes(card + ' .letter', message(100).body_text));
      assert(!await visible('#trashPurgeMessage'));
      assert(!await visible('#trashPurgeSelected'));
      await until('Inbox message actions are ready', async () => await visible(remove) || await visible(more));
      if (mobile && !await visible(remove)) await click(more);
      await click(remove);
      await until('Inbox delete scope dialog visible',()=>visible('#messageTrashDialog[open] #messageTrashScopes'));
      assert.equal(state.previews,1);
      await click('#messageTrashClose');
      await back();
      await folders();
      await click(trashId);
      await until('Reopening trash after restoration shows empty list',()=>includes('#rows','пуст'));

      // Separate fixtures exercise permanent removal without any IMAP operation.
      state.ids=[213,212,211,210,209];
      await folders();
      await click(inbox);
      await folders();
      await click(trashId);
      await until('New trash rows loaded',()=>visible(row(209)));
      assert(!await visible('#trashPurgeSelected'));
      async function confirmDialog(button,count) {
        await click(button);
        await until('Archive purge dialog opened',()=>visible(purgeDialog));
        const prompt=await page.inspect('document.querySelector("#trashPurgeDialog").innerText');
        assert.match(prompt,/удалить навсегда/i);
        assert.match(prompt,/восстанов/i);
        assert.match(prompt,/невозмож|нельзя/i);
        assert.match(prompt,/IMAP/i);
        assert(prompt.includes(count===1 ? '1 письмо' : '2 письма'),prompt);
        assert(await page.inspect('document.activeElement.id==="trashPurgeClose"'),'Cancel must be the default action');
        assert(!await page.inspect('document.querySelector("#trashPurgeDialog").scrollWidth > document.querySelector("#trashPurgeDialog").clientWidth + 1'));
      }
      async function closeDialog() {
        await click('#trashPurgeClose');
        await until('Archive purge dialog closed',async()=>!await visible(purgeDialog));
      }
      const requestFor=(...ids)=>({items:ids.map(id=>({id,trashed_at:detailTimestamp(id)}))});

      // A checked neighbour is outside the scope of the open message's action.
      // The detail carries a newer trash timestamp than the original list.
      await click(select(212));
      await click(row(213));
      await confirmDialog('#trashPurgeMessage',1);
      await closeDialog();
      // The open attribute clears before the native close event. Wait for
      // cleanup and keep the next touch outside the previous tap sequence.
      await until('Cancelled purge cleared its target',()=>page.inspect(
        'document.querySelector("#trashPurgeSubject").textContent === ""'
      ));
      if (mobile) await delay(550);
      assert.deepEqual(state.purges,[]);
      assert(await includes('#reader',message(213).body_text));
      await confirmDialog('#trashPurgeMessage',1);
      assert.deepEqual(state.purges,[]);
      state.pausePurge=true;
      await click('#trashPurgeApply');
      await until('Purge does not block the reader',async()=>state.resumePurge && !await visible(purgeDialog));
      state.pausePurge=false;
      state.resumePurge();
      await until('Only the open message disappears',async()=>await visible(row(212)) && !await visible(row(213)) && !await visible(purgeDialog));
      assert.deepEqual(state.purges,[requestFor(213)]);
      assert.deepEqual(state.ids,[212,211,210,209]);
      assert(!await includes('#reader',message(213).body_text));

      assert(await visible(select(212)+':checked'),'Single-message action preserves neighbouring selection');
      await click(select(211));
      await confirmDialog('#trashPurgeSelected',2);
      await closeDialog();
      assert.equal(state.purges.length,1);
      assert(await visible(select(212)+':checked') && await visible(select(211)+':checked'));
      await confirmDialog('#trashPurgeSelected',2);
      await click('#trashPurgeApply');
      await until('Only selected rows disappear',async()=>await visible(row(209)) && !await visible(row(212)) && !await visible(row(211)) && !await visible(purgeDialog));
      assert.deepEqual(state.ids,[210,209]);
      assert(!await visible('#trashPurgeSelected'));

      // Restoring one of the selected messages elsewhere invalidates the batch.
      await click(select(210));
      await click(select(209));
      await confirmDialog('#trashPurgeSelected',2);
      state.ids=[209];
      await click('#trashPurgeApply');
      await until('Conflict explained to the user',()=>includes('#toast','изменил'));
      assert(!await visible(purgeDialog));
      await until('Refresh preserves the remaining message',async()=>await visible(row(209)) && !await visible(row(210)));
      await click(row(209));
      await until('Surviving neighbour can still be read',()=>includes('#reader',message(209).body_text));
      await back();
      assert.deepEqual(state.ids,[209]);
      const purges=state.purges.map(body=>({...body,items:body.items.toSorted((a,b)=>b.id-a.id)}));
      assert.deepEqual(purges,[requestFor(213),requestFor(212,211),requestFor(210,209)]);
      assert.deepEqual(state.restores,[[112],[112],[111,113]]);
      assert.equal(state.previews,1);
      await source('server');
      await folders();
      await until('IMAP folders displayed without archive trash',async()=>await visible(inbox) && !await visible(trashId));
      assert.deepEqual(state.unexpectedWrites,[]);
      assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
      console.log('PASS '+width+'px: trash navigation, reading, paging, retries, restore, purge (cancel, single, bulk, conflict), IMAP and ordinary deletion');
    } finally { await page.close(); }
  }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections(); server.close();
}
