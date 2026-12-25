// node scripts/smoke_workspace_unread.mjs [chromium-path] (Node 22+).
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/google-chrome', '/usr/bin/chromium',
].find(path => path && existsSync(path));
assert(chrome, 'Pass the Chromium executable path');
const streams = new Set();
let unread, writes, failFirst, servedNext;
let holdWrites = false, races = new Map(), listReads = 0, bulkWrites = 0;
let idleInbox;

function message(id, uid, sender, folder = 'INBOX') {
  return {id, archive_id:id, uid, folder, sender, subject:sender, unread:unread.has(id),
    body_text:'Письмо ' + sender, received_at:'2026-01-02T08:00:00Z', attachments:[],
    observed_location:uid && {folder, uid_validity:41, uid}, read_binding:uid && 'bound-' + id};
}
function idleRevision() {
  return String(idleInbox.latest) + (idleInbox.reply ? '-reply' : '');
}
function idleMessages(id) {
  const original = {...message(id,id,'Письмо '+id),body_text:('Строка для чтения.\n').repeat(150)};
  return id === 300 && idleInbox.reply ? [{...message(303,303,'Автор нового ответа'),unread:true},original] : [original];
}

const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (object, status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(object));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'}); res.write(': fixture\n\n');
    if (idleInbox) res.write('event: sync\ndata: '+JSON.stringify({revision:idleRevision()})+'\n\n');
    streams.add(res); res.on('close', () => streams.delete(res)); return;
  }
  if (pathname.endsWith('/events/revision')) {
    if (idleInbox) idleInbox.probes++;
    return json({revision:idleInbox ? idleRevision() : '1'});
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  const retained = message(101,null,'Сохранённая копия');
  const older = message(102,12,'Раннее непрочитанное'), newer = message(103,13,'Следующее непрочитанное');
  const elsewhere = message(104,12,'Письмо в другой папке','Projects');
  const read = message(105,15,'Прочитанная строка');
  const incomplete = {messages:[read,{...message(106,16,'Начало ветки'),received_at:'2026-01-01T08:00:00Z'}],partial:true};
  const liveCard = m => ({...m,id:undefined,archive_id:null,mailbox_locations:[m.observed_location],body_context:'ctx-'+m.uid});
  if (pathname.startsWith('/api/workspace/folder-read/')) {
    const chunks=[]; for await (const chunk of req) chunks.push(chunk);
    const data=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    assert.equal(data.path,'INBOX');
    assert.equal(data.source,'archive');
    if (pathname.endsWith('/preview')) return json({count:1,token:'preview-103'});
    assert.equal(data.token,'preview-103');
    bulkWrites++; unread.delete(103);
    return json({count:1,pending:0});
  }
  if (pathname.endsWith('/folders') && idleInbox?.starting) return json({
    enabled:true, reader_account_context:'fixture-reader', archive_provisional:true,
    archive:{state:'starting',messages_archived:61}, folders:[{path:'INBOX',kind:'folder',
      selectable:true,delimiter:null,archive_ready:true,archive_only:true,unread_count:0}]});
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'fixture-reader',
    archive:{state:'ready',messages_archived:61}, folders:[{path:'INBOX',kind:'inbox',selectable:true,delimiter:'/',archive_ready:true,
      unread_count:idleInbox ? idleInbox.latest-300 : Number(retained.unread)+Number(older.unread)+Number(newer.unread),
      imap_unread_count:idleInbox ? idleInbox.latest-300 : Number(older.unread)+Number(newer.unread)}, {path:'INBOX/Local',kind:'folder',selectable:true,
      delimiter:'/',archive_ready:true,archive_only:true,unread_count:1,imap_unread_count:null}]});
  if (pathname.endsWith('/folders/threads')) {
    listReads++;
    const live = searchParams.has('live_only'), filtered = searchParams.has('unread_only');
    if (idleInbox) {
      const threads = Array.from({length:idleInbox.latest-299}, (_, i) => {
        const id = idleInbox.latest-i;
        const includesReply = id === 300 && idleInbox.reply;
        const anchor = includesReply ? 303 : id;
        return {...message(anchor,anchor,'Письмо '+anchor), archive_id:live ? null : anchor,
          // Archive rows expose only the anchor UID. Live rows expose the whole UID group.
          uids:live && includesReply ? [300,303] : [anchor],
          ...(live ? {representative_uid:anchor,body_binding:'body-'+anchor,body_context:'ctx-'+anchor}
            : {archive_ids:includesReply ? [300,303] : [id]}),
          archive_revision:live ? null : 'r'+anchor, unread:includesReply || id>300, message_count:includesReply ? 2 : 1};
      });
      if (idleInbox.paged && idleInbox.latest <= 301) {
        // Keep the selected letter beyond page one across the cold-start refresh.
        const first = !Number(searchParams.get('offset'));
        const page = first ? [{...message(299,299,'Письмо 299'),uids:[299],archive_ids:[299],message_count:1}] : threads;
        return json({archived:true,uid_validity:idleInbox.starting ? 0 : 41,scanned:page.length,
          total:threads.length+1,has_more:first,threads:page});
      }
      return json({archived:!live, uid_validity:idleInbox.starting ? 0 : 41, scanned:threads.length, total:threads.length, has_more:false, threads});
    }
    const row = (m, group, extras={}) => ({...m, archive_id:live ? null : m.id,
      uids:(live ? group : [m]).map(x=>x.uid).filter(Boolean), archive_ids:group.map(x=>x.id),
      unread_archive_ids:live ? null : group.filter(x=>x.unread).map(x=>x.id), message_count:group.length, ...extras});
    const target = [older,newer].find(m => m.unread);
    if (filtered && target?.id===newer.id) servedNext = true;
    const offset = Number(searchParams.get('offset'));
    // Keep both matches beyond a full first viewport, with real unique rows
    // for the automatic continuation if the user scrolls.
    const rows = holdWrites ? [
      ...(!live ? [row(retained,[retained])] : []),row(older,[older]),row(newer,[newer])
    ].map(item=>({...item,subject:item.subject+' #'+listReads})) : filtered ? [
      ...(!live && retained.unread ? [row(retained,[retained])] : []),
      ...(target ? [row(target,[older,newer],{unread_uid:live ? target.uid : null,group_anchor_id:newer.id})] : []),
    ] : offset ? [row(older,[older,newer]),...(!live ? [row(retained,[retained])] : [])] : [
      row(read,incomplete.messages,live ? {representative_uid:15,body_binding:'body-15',body_context:'ctx-15'} : {}),
      ...Array.from({length:19},(_,i)=>{
        const other=message(107+i,17+i,'Прочитанное '+i);
        return row(other,[other]);
      })];
    return json({archived:!live, uid_validity:41, scanned:rows.length, total:filtered || holdWrites ? rows.length : live ? 21 : 22,
      has_more:!filtered && !holdWrites && !offset, threads:rows});
  }
  if (pathname.endsWith('/archive/thread')) {
    const id = Number(searchParams.get('email_id'));
    if (idleInbox) {
      const messages = idleMessages(id === 303 ? 300 : id).reverse();
      if (id === 300 && idleInbox.hold) await new Promise(resolve=>{ idleInbox.release=resolve; });
      return json({messages,archive_revision:'r'+id,partial:false});
    }
    if (id===read.id) return json(incomplete);
    return json({messages:holdWrites ? [({101:retained,102:older,103:newer})[id]] :
      id === retained.id ? [elsewhere,retained] : [newer,older],partial:false});
  }
  if (idleInbox && pathname.endsWith('/folders/message-body')) {
    const uid = Number(req.headers['x-mail-body-binding'].split('-')[1]);
    return json(liveCard(idleMessages(uid === 303 ? 300 : uid).find(m=>m.uid===uid)));
  }
  if (pathname.endsWith('/folders/message-body') && req.headers['x-mail-body-binding']==='body-15') return json(liveCard(read));
  if (pathname.endsWith('/folders/messages')) {
    if (holdWrites) {
      const target = ({12:older,13:newer})[searchParams.get('uids')];
      return json({messages:[liveCard(target)],partial:false});
    }
    if (idleInbox) return json({messages:idleMessages(Number(searchParams.get('uids').split(',')[0])).map(liveCard),partial:false});
    if (searchParams.get('uids').split(',').includes(String(read.uid))) return json({partial:true,messages:incomplete.messages.map(liveCard)});
    return json({messages:[elsewhere,newer,older],partial:false});
  }
  if (pathname.endsWith('/message-read')) {
    const chunks=[]; for await (const chunk of req) chunks.push(chunk);
    const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    writes.push(payload);
    if (holdWrites) await new Promise(resolve=>races.set(payload.archive_id ?? payload.read_binding,resolve));
    if (failFirst) { failFirst=false; return json({},502); }
    if ([101,102,103].includes(payload.archive_id)) unread.delete(payload.archive_id);
    if (payload.read_binding==='bound-102') unread.delete(102);
    if (payload.read_binding==='bound-103') unread.delete(103);
    return json({is_read:true, imap:payload.archive_id===101 ? 'archive_only' : 'synced'});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  return json({},404);
});

async function checkReadHint(page, mobile, row, state) {
  const {until, click, visible}=browserFormControls(page,mobile);
  const dot=row+'[data-read-state="'+state+'"] .dot';
  const hint='#readHint[role="tooltip"]';
  const pending=state==='pending';
  await until(state+' read dot',()=>visible(dot));
  assert.equal(await page.inspect(`document.querySelector(${JSON.stringify(row)}).classList.contains('unread')`),!pending,
    row+' should only regain its unread styling on failure');
  if(pending) {
    assert(await page.inspect(`document.querySelector(${JSON.stringify(dot)}).getAnimations({subtree:true})
      .some(a=>a.effect.getTiming().iterations===Infinity)`),'Pending read pulses until its receipt');
  }
  const checkHint=()=>until(state+' hint on screen',()=>page.inspect(`(()=>{
    const tip=document.querySelector('${hint}');
    if(!tip?.checkVisibility()) return false;
    const r=tip.getBoundingClientRect();
    return r.left>=0 && r.right<=innerWidth && r.top>=0 && r.bottom<=innerHeight &&
      ${pending ? "tip.innerText.includes('Сохраняем отметку прочтения…')" : "/не удалось|ошибка/i.test(tip.innerText)"};
  })()`));
  const before=writes.length;
  if(mobile) {
    await click(dot);
    await checkHint();
  } else {
    const {x,y}=await page.inspect(`(()=>{
      const box=document.querySelector(${JSON.stringify(dot)}).getBoundingClientRect();
      return {x:box.x+box.width/2,y:box.y+box.height/2};
    })()`);
    await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x,y});
    await checkHint();
    await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',x:0,y:0});
    if(pending) {
      // Check real keyboard order. A row can now be inside a group with
      // checkboxes, an expand control, and an independent actions menu.
      await page.inspect(`document.querySelector(${JSON.stringify(row)}).focus()`);
      for(const type of ['keyDown','keyUp']) {
        await page.command('Input.dispatchKeyEvent',{type,key:'Tab',code:'Tab',windowsVirtualKeyCode:9});
      }
      assert(!await page.inspect(`document.activeElement.matches(${JSON.stringify(row)})`),'Tab leaves the pending row');
      for(const type of ['keyDown','keyUp']) {
        await page.command('Input.dispatchKeyEvent',{type,key:'Tab',code:'Tab',windowsVirtualKeyCode:9,modifiers:8});
      }
      assert(await page.inspect(`document.activeElement.matches(${JSON.stringify(row)})`),'Shift+Tab reaches the pending row');
      await checkHint();
    }
  }
  assert(await visible(row),'A hint does not navigate away from the list');
  assert.equal(writes.length,before,'Inspecting the read status cannot trigger another write');
}

let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:900},6000);
  for (const [width, mode] of [[1440,'archive'],[1440,'server'],[390,'archive'],[390,'server']]) {
    unread = new Set([101,102,103,104]); writes=[]; failFirst=true; servedNext=false;
    let activeSource = 'archive';
    const page = await browser.page(), mobile = width < 600;
    const {until,click,set} = browserFormControls(page,mobile);
    const has = (expr) => () => page.inspect(expr);
    const badge = n => until('Folder count '+n+' with children from the selected source', has(
      'document.querySelector("[data-server-folder]") && !document.querySelector("#listTitle .counter")'+
      ' && Number(document.querySelector("[data-server-folder]")?.querySelector(".counter")?.textContent||0)==='+(n+Number(activeSource==='archive'))));
    const source = async name => {
      if (mobile) await set('#sourcePicker',name); else await click('[data-read-source="'+name+'"]');
      activeSource=name;
    };
    try {
      await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      await badge(3);
      await source('server'); await badge(2);
      await source('archive'); await badge(3);
      await click('.list-menu > summary'); await click('#listShowFilters'); await click('[data-filter=unread]');
      await until('Both archive matches found on first filtered page',has('document.querySelectorAll("#rows .thread.unread").length === 2'));
      const retainedRow = '[data-thread="archive-101"]';
      await click(retainedRow);
      await until('Failed write restores unread row',() => writes.length===1 && page.inspect('!!document.querySelector(\'[data-thread="archive-101"].unread[data-read-state="error"]\')'));
      await badge(3);
      if (mobile) await click('[data-pane-target=list]');
      await checkReadHint(page,mobile,retainedRow,'error');
      await click(retainedRow);
      await until('Only the detached local member was read',() => writes.length===2 && !unread.has(101));
      await badge(2);
      for (const stream of streams) stream.write('event: sync\ndata: {}\n\n');
      await until('Reader stays open with a filtered-out row',has('document.querySelector("#reader details[open] .letter")?.innerText.includes("Сохранённая копия") && !document.querySelector(\'[data-thread="archive-101"]\')'));
      failFirst=true;
      await click('#reader details.message.unread:not([open]) > summary');
      await until('A cross-folder failure with no local row is still visible',has(
        'document.querySelector("#toast").innerText.includes("Не удалось сохранить отметку прочтения") && !!document.querySelector("#reader details.unread[open]")'));
      assert(!await page.inspect('!!document.querySelector(\'[data-thread="archive-101"]\')'),'No phantom unread row in INBOX');
      await badge(2);
      if (mobile) await click('[data-pane-target=list]');
      if (mode==='server') await source('server');
      await badge(2);
      const matchingRow = mode==='server' ? '[data-thread="imap-13"]' : '[data-thread="archive-103"]';
      await click(matchingRow);
      await until('Server has selected the next unread member',() => servedNext && !unread.has(102));
      await badge(1);
      await until('The unread sibling keeps its own dot after the first receipt',has(
        `!!document.querySelector('${matchingRow}.unread:not([data-read-state="pending"]) .dot')`));
      await page.inspect('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))');
      await until('Only the first unread opens automatically',has('document.querySelector("#reader details[open] .letter")?.innerText.includes("Раннее непрочитанное")'));
      assert(unread.has(103));
      if (mobile) await click('[data-pane-target=list]');
      await click(matchingRow);
      await until('Another explicit click opens the next unread member',() => !unread.has(103));
      await badge(0);
      if (mobile) await click('[data-pane-target=list]');
      await click('.list-menu > summary'); await click('#listShowFilters'); await click('[data-filter=all]');
      await click(mode==='server' ? '[data-thread="imap-16"]' : '[data-thread="archive-105"]');
      for(const order of ['newest','oldest']) {
        await set('#reader .reader-order',order);
        await until('Partial history warning below both cards in '+order+' order',has(`(()=>{
          const warning=document.querySelector('#reader ${mode==='server'?'[data-history-progress]':'[data-history-incomplete]'}');
          const cards=[...document.querySelectorAll('#reader [data-mail-index]')];
          return warning?.checkVisibility() && warning.innerText.includes('История может быть неполной.') &&
            cards.length===2 && cards.every(c=>c.getBoundingClientRect().bottom<=warning.getBoundingClientRect().top) &&
            cards[0].querySelector('summary').innerText.includes('${order==='newest'?'Прочитанная строка':'Начало ветки'}');
        })()`));
      }
      assert.deepEqual(writes,[{archive_id:101,folder:'INBOX'},{archive_id:101,folder:'INBOX'},
        {archive_id:104,folder:'Projects'},
        ...(mode==='server' ? [{read_binding:'bound-102'},{read_binding:'bound-103'}] :
          [{archive_id:102,folder:'INBOX'},{archive_id:103,folder:'INBOX'}])]);
      assert(unread.has(104),'Cross-folder message sharing the unread UID stays unread');
      assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
      console.log('PASS '+width+'px '+mode+': counters, filtered pages, unread siblings, failed read hint, retry, retained reader and partial history order');
    } finally { await page.close(); }
  }
  for (const [width,mode] of [[1440,'archive'],[390,'archive'],[1440,'server'],[390,'server']]) {
    unread=new Set([101,102,103,104]); writes=[]; failFirst=false; holdWrites=true;
    races=new Map(); listReads=bulkWrites=0;
    const page=await browser.page(), mobile=width<600;
    const {until,click,visible,set}=browserFormControls(page,mobile);
    const live=mode==='server';
    const [first,second]=live ? [102,103] : [101,102];
    const uid={102:12,103:13};
    const row=id=>live ? `[data-thread="imap-${uid[id]}"]` : `[data-thread="archive-${id}"]`;
    const key=id=>live ? 'bound-'+id : id;
    // The parent includes one archive-only unread child.
    const counter=async()=>Number(await page.inspect('document.querySelector("[data-server-folder]")?.querySelector(".counter")?.textContent||0'))-Number(!live);
    try {
      await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      if(live) {
        if(mobile) await set('#sourcePicker','server'); else await click('[data-read-source="server"]');
      }
      await click(row(first)); await until('First pending read',()=>races.has(key(first)));
      if (mobile) await click('[data-pane-target=list]');
      await click(row(second)); await until('Second independent pending read',()=>races.has(key(second)));
      if (mobile) await click('[data-pane-target=list]');
      const before=listReads;
      for (const stream of streams) stream.write('event: sync\ndata: {}\n\n');
      await until('Stale folder page rendered',()=>listReads>before &&
        page.inspect(`document.querySelector('${row(first)} .subject')?.textContent.endsWith('#${listReads}')`));
      await until('Stale page preserves both pending read indicators and count',async()=>
        await visible(row(first)+'[data-read-state="pending"] .dot') && await visible(row(second)+'[data-read-state="pending"] .dot') && await counter()===Number(!live));
      await checkReadHint(page,mobile,row(first),'pending');
      assert(!await page.inspect('document.querySelector("#reader").textContent.includes("Сохраняем отметку прочтения")'));
      const settled=async id=>!unread.has(id) && await visible(row(id)+':not(.unread):not([data-read-state])') && !await visible(row(id)+' .dot');
      races.get(key(second))();
      await until('Second ack first',async()=>await settled(second) && await visible(row(first)+'[data-read-state="pending"] .dot'));
      assert(unread.has(first));
      races.get(key(first))();
      await until('First ack last',async()=>await settled(first) && await settled(second) && !await visible('#readHint'));
      assert.deepEqual(writes,[first,second].map(id=>live ? {read_binding:key(id)} : {archive_id:id,folder:'INBOX'}));
      if(live) {
        assert.equal(await counter(),0);
        assert.deepEqual([...unread],[101,104]);
        assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
        console.log('PASS '+width+'px IMAP: two independent bindings, replaced rows, stale sync and reverse receipts');
        continue;
      }
      await click('.list-menu > summary'); await click('#markFolderRead');
      await until('Scoped confirmation',()=>page.inspect('document.querySelector("#folderReadSummary").textContent.includes("INBOX · 1 письмо")'));
      await click('#folderReadCancel'); assert.equal(bulkWrites,0);
      await click('.list-menu > summary'); await click('#markFolderRead');
      await click('#folderReadApply');
      await until('Bulk action refresh',async()=>bulkWrites===1 && await counter()===0);
      assert.deepEqual([...unread],[104]);
      assert.equal(page.counts.runtimeExceptions,0);
      console.log('PASS '+width+'px: two delayed reads, stale list, reverse receipts, folder confirmation and cancellation');
    } finally {
      for (const resume of races.values()) resume();
      holdWrites=false; await page.close();
    }
  }
  for (const [width,mode] of [[1440,'archive'],[390,'archive'],[1440,'server'],[390,'server']]) {
    const mobile = width === 390;
    unread = new Set();
    writes = [];
    const cold = mobile && mode === 'archive';
    idleInbox = {latest:300, probes:0, starting:cold, paged:cold};
    const page = await browser.page();
    const {until, click, set} = browserFormControls(page,mobile);
    const row = id => `[data-thread="${mode === 'server' ? 'imap' : 'archive'}-${id}"]`;
    const hasRow = id => page.inspect('Boolean(document.querySelector('+JSON.stringify(row(id))+'))');
    try {
      await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,deviceScaleFactor:1,mobile});
      await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
      await page.navigate('http://127.0.0.1:'+port+'/');
      if (mode === 'server') {
        if (mobile) await set('#sourcePicker','server'); else await click('[data-read-source="server"]');
      }
      await click(row(300));
      await until('Original letter open',()=>page.inspect('document.querySelector("#reader .letter")?.innerText.includes("Строка для чтения")'));
      if (mobile) await click('[data-pane-target=list]');
      const scroll = mobile ? 0 : await page.inspect('(()=>{const reader=document.querySelector("#reader");reader.scrollTop=180;return reader.scrollTop})()');
      if (!mobile) assert(scroll > 0);

      const glyph = () => page.inspect('document.querySelector("[data-server-folder] use")?.getAttribute("href")');
      assert.equal(await glyph(),'#i-inbox');
      if (!idleInbox.starting) {
        idleInbox.starting = true;
        for (const stream of streams) stream.write('event: sync\ndata: {}\n\n');
        await until('Temporary catalog retained',()=>page.inspect('document.querySelector("#catalogNote").textContent.includes("Сверяем")'));
        assert.equal(await glyph(),'#i-inbox');
        assert(await page.inspect('document.querySelector("#reader .letter")?.innerText.includes("Строка для чтения")'));
      }
      idleInbox.starting = false;
      // Observe the two unrelated arrivals without interacting with the tab.
      idleInbox.latest = 301;
      for (const stream of streams) stream.write('event: sync\ndata: {"revision":"301"}\n\n');
      await until('New incoming letter appears on SSE',()=>hasRow(301));
      if (cold) assert(await page.inspect(`document.querySelector('${row(300)}')?.getAttribute('aria-pressed')==='true'`));
      // Allow the post-IDLE/SSE burst reconciliation to finish before the
      // next arrival, which deliberately gets no notification on this stream.
      await delay(2600);
      idleInbox.latest = 302;
      const deadline = Date.now()+42000;
      while (!await hasRow(302) && Date.now()<deadline) await delay(160);
      assert(await hasRow(302), 'Idle inbox missed new mail when the open SSE connection lost its notification');
      assert(idleInbox.probes > 0, 'Inbox checked its current revision');
      assert(!await page.inspect('document.querySelector("#listTitle .counter")'));
      assert.equal(Number(await page.inspect('document.querySelector("[data-server-folder]")?.querySelector(".counter")?.textContent')),2+Number(mode==='archive'));
      assert(await page.inspect('document.querySelector("#listTitle").textContent.includes("Входящие")'));
      assert(await page.inspect('document.querySelector("#reader .letter")?.innerText.includes("Строка для чтения")'));
      if (!mobile) assert.equal(await page.inspect('document.querySelector("#reader").scrollTop'),scroll);
      if (mobile) await click(row(300));
      const position = await page.inspect(`(()=>{
        const reader=document.querySelector('#reader');
        reader.scrollTop=180;
        return reader.querySelector('[open] > .letter').getBoundingClientRect().top;
      })()`);
      idleInbox.reply = true;
      for (const stream of streams) stream.write('event: sync\ndata: '+JSON.stringify({revision:idleRevision()})+'\n\n');
      await until('Reply arrives inside the current conversation',()=>page.inspect('document.querySelector("#reader")?.textContent.includes("Автор нового ответа")'));
      assert(await page.inspect(`document.querySelector('${row(303)}')?.getAttribute('aria-pressed')==='true'`));
      assert(await page.inspect(`document.querySelector('#reader [open] > .letter')?.innerText.includes('Строка для чтения')`));
      assert(Math.abs(await page.inspect(`document.querySelector('#reader [open] > .letter').getBoundingClientRect().top`)-position)<2,
        'Incoming reply should not move the text being read');
      assert.deepEqual(writes, [], 'New incoming letters stay unread');
      if (mobile) await click('[data-pane-target=list]');
      await click(row(303));
      await until('Clicking the updated row reads the reply',()=>writes.length>0);
      assert.deepEqual(writes.map(item=>item.archive_id ?? item.read_binding),[mode==='server' ? 'bound-303' : 303]);
      assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
      console.log('PASS '+width+'px '+mode+': untouched Inbox, missed SSE, preserved reader and new reply in the current thread');
    } finally { idleInbox = undefined; await page.close(); }
  }
  // A reply can arrive between the original click and the first body response.
  idleInbox = {latest:300, probes:0, hold:true};
  unread = new Set([300]);
  writes = [];
  const pending = await browser.page();
  try {
    const {until,click}=browserFormControls(pending,false);
    await pending.navigate('http://127.0.0.1:'+port+'/');
    await click('[data-thread="archive-300"]');
    await until('First request held',()=>Boolean(idleInbox.release));
    idleInbox.reply=true;
    for (const stream of streams) stream.write('event: sync\ndata: '+JSON.stringify({revision:idleRevision()})+'\n\n');
    await until('Original click processed',()=>writes.length>0);
    assert.deepEqual(writes.map(item=>item.archive_id),[300]);
    assert(await pending.inspect(`document.querySelector('#reader [open] > .letter')?.innerText.includes('Строка для чтения')`));
    console.log('PASS delayed archive body: the original click cannot mark the incoming reply as read');
  } finally { idleInbox.release?.(); await pending.close(); idleInbox=undefined; }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections(); server.close();
}
