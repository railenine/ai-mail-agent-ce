// node scripts/smoke_workspace_search.mjs [path-to-chromium] (Node 22+).
// The real workspace runs on loopback with synthetic search, folder and reader responses.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';

const chrome = process.argv[2] || [
  process.env.ProgramFiles && join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe'),
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(path => path && existsSync(path));
assert(chrome, 'Pass the Chromium executable path');
const html = (await readFile(new URL('../design/mail-workspace.html', import.meta.url), 'utf8'))
  .replace('</head>', '<meta name="mail-draft-scope" content="' + 'a'.repeat(64) + '"></head>');
const folders = ['INBOX', 'Отгрузки'].map((path, i) => ({
  path, kind:i ? 'other' : 'inbox', selectable:true, archive_ready:true, delimiter:'/',
}));
const subject = 'Одинаковая тема';
const rareQuery = 'лунных';
const rarePages = 12;
const messages = [
  {id:700, folder:'INBOX', uid:7, sender:'Первый автор', subject:'Обычная ветка', body_text:'Первая страница папки'},
  {id:701, folder:'INBOX', uid:17, sender:'Другой автор', subject, body_text:'Другая переписка'},
  {id:702, folder:'Отгрузки', uid:8, sender:'Искомый автор', subject, body_text:'Целевое письмо из другой папки'},
  {id:703, folder:'INBOX', uid:8, sender:'Участник ветки', subject, body_text:'Соседнее письмо с тем же UID'},
].map((message, i) => ({...message, archive_id:message.id, unread:i>0, attachments:i===2 ? ['report.pdf'] : [], has_attachments:i===2,
  received_at:'2026-01-0'+(i+1)+'T09:00:00Z', mailbox_locations:[{folder:message.folder, uid_validity:i===2 ? 52 : 41, uid:message.uid}]}));
function hit(message, live) {
  const {subject, sender, received_at, folder, archive_id, uid, mailbox_locations} = message;
  return {subject, sender, received_at, folder, preview:live ? '' : 'Фрагмент '+sender, archive_id,
    has_attachments:message.has_attachments,
    uid_validity:live ? mailbox_locations[0].uid_validity : null, uid:live ? uid : null,
    legacy_key:null, legacy_archived:null, unread:message.unread};
}
const ruleMembers = [
  {...messages[0], id:704, archive_id:704, subject:'Краны для склада', body_text:'Письмо из другой темы'},
  {...messages[1], id:705, archive_id:705, subject:'Условия оплаты', body_text:'Найденное письмо по правилу'},
];
let state;
async function payload(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (object, status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(object));
  };
  if (pathname === '/') {
    res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'}); return res.end(html);
  }
  if (/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const type = {css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[pathname.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type}); return res.end(await readFile(new URL('..'+pathname,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'}); res.write(': fixture\n\n'); return;
  }
  if (pathname.endsWith('/agent-folders')) return json([{id:33,name:'Поставки по фильтру',parent_id:null,unread:0}]);
  if (pathname.endsWith('/agent-folders/33/threads')) return json({threads:[],has_more:false,total:0});
  if (pathname.endsWith('/folders')) return json({enabled:true, archive:{state:'ready',messages_archived:4}, folders});
  if (pathname.endsWith('/folders/threads')) {
    const [item] = messages;
    const live = searchParams.has('live_only');
    if (live) return json({archived:false,uid_validity:41,scanned:1,total:1,has_more:false,threads:[{
      subject:item.subject,sender:item.sender,uids:[item.uid],message_count:1,received_at:item.received_at,
    }]});
    return json({archived:true, uid_validity:41, scanned:1, total:1, has_more:false, threads:[{
      ...item, uids:[item.uid], message_count:1, search_text:item.subject,
    }]});
  }
  if (pathname.endsWith('/search') && req.method === 'POST') {
    const data = await payload(req);
    state.queries.push(data);
    if (data.q === 'письмо по правилу' && data.scope === 'folder' && data.source === 'archive' &&
        (data.path === 'INBOX' || data.agent_folder_id === 33)) {
      return json({results:[{...hit(ruleMembers[1],false), legacy_key:data.agent_folder_id ? 'thread-85' : null}],next_cursor:null,partial:false});
    }
    if (data.scope === 'archive' && (data.q === rareQuery || data.q === 'прервать')) {
      const current = state;
      const n = data.cursor ? Number(data.cursor.slice(1)) : 0;
      if (data.cursor && !/^p[1-9]\d*$/.test(data.cursor)) return json({},400);
      if (n >= rarePages) return json({},400);
      if (data.q === 'прервать' && n === 1) {
        res.on('close', () => { if (!res.writableEnded) current.cancelled++; });
        await new Promise(resolve => {
          current.finishPending = resolve;
          res.once('close', resolve);
        });
        if (res.destroyed) return;
      }
      await delay(20);
      const match = n===3 ? messages[1] : n===10 ? messages[2] : null;
      return json({results:match ? [hit(match,false)] : [], next_cursor:n+1<rarePages ? 'p'+(n+1) : null, partial:false});
    }
    if (data.q.startsWith('полная страница')) {
      const live = data.scope === 'imap' || data.source === 'imap';
      if (data.cursor === 'empty') return json({results:[],next_cursor:'tail',partial:false});
      const results = Array.from({length:30}, (_,i) => {
        const id = 2000+i+(data.cursor ? 29 : 0); // Last hit intentionally repeats across pages.
        return hit({...messages[1],archive_id:id,uid:id,sender:'Тестовый автор '+id},live);
      });
      return json({results,next_cursor:data.cursor ? null : 'empty',partial:false});
    }
    if (data.q === 'сбой порции') {
      if (!data.cursor) return json({results:[hit(messages[1],false)],next_cursor:'retry',partial:false});
      if (state.queries.filter(q=>q.q===data.q && q.cursor===data.cursor).length===1) return json({},503);
      return json({results:[hit(messages[2],false)],next_cursor:null,partial:false});
    }
    if (data.q === 'сбой') return json({detail:'IMAP временно недоступен'},503);
    if (data.q === 'старый') return json({results:[{...hit(messages[2],false),legacy_key:'thread-84',legacy_archived:false}],next_cursor:null,partial:false});
    if (data.q === 'переиндексация') return json({results:[{...hit(messages[2],true),uid_validity:51}],next_cursor:null,partial:false});
    if (data.q === 'пусто' || data.q === 'раньше' || data.filter === 'favorite') {
      if (data.q === 'раньше') await delay(800);
      return json({results:[],next_cursor:null,partial:false});
    }
    if (data.scope === 'folder' && data.path !== 'INBOX') return json({detail:'Wrong folder path'},422);
    const live = data.scope === 'imap' || data.source === 'imap';
    return json({results:[hit(messages[data.scope === 'folder' ? 1 : 2],live)],next_cursor:null,partial:false});
  }
  if (pathname.endsWith('/agent-folders/33/threads/705/messages') || (pathname.endsWith('/archive/thread') &&
      searchParams.get('path') === 'INBOX' && searchParams.get('email_id') === '705')) {
    state.readers.push(req.url);
    return json({thread_subject:'Договор № 15',messages:ruleMembers,partial:false});
  }
  if (pathname.endsWith('/mail-chat/jobs')) {
    state.assist.push(await payload(req));
    return json({id:'job-705',status:'done',result:{kind:'chat',text:'В группе два письма.',sources:[]}});
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/archive/linked-thread') || pathname.endsWith('/folders/messages')) {
    state.readers.push(req.url);
    const live = pathname.endsWith('/folders/messages');
    let rows = live || searchParams.get('email_id') === '702' ? messages.slice(2) :
      messages.filter(m => String(m.id) === searchParams.get('email_id'));
    if (live) {
      if (searchParams.get('path') !== 'Отгрузки' || searchParams.get('uid_validity') !== '52' || searchParams.get('uids') !== '8') {
        return json({detail:'Mailbox identity does not match'},409);
      }
      // Copies from other mailboxes can list the target UID as an alias. Only
      // the observed location identifies the live card opened by this result.
      rows = rows.slice().reverse().map(m => ({...m, archive_id:null, id:null, read_binding:'binding-'+m.id,
        observed_location:m.mailbox_locations[0], mailbox_locations:m.id===703
          ? [...m.mailbox_locations, ...messages[2].mailbox_locations] : m.mailbox_locations}));
    }
    return json({messages:rows,partial:false});
  }
  if (pathname.endsWith('/message-read')) {
    state.reads.push(await payload(req)); return json({is_read:true, imap:'synced'});
  }
  if (pathname.endsWith('/threads/thread-84') && searchParams.get('archived')==='false') {
    state.readers.push(req.url);
    return json(messages.slice(2).reverse().map(({archive_id,...message}) => ({...message,thread_subject:subject})));
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (req.method === 'POST' && pathname.endsWith('/mail-chat/history')) return json({items:[],before:null});
  if (req.method !== 'GET') state.unexpected.push(req.method+' '+pathname);
  return json({},404);
});

async function exercise(browser, port, width) {
  const mobile = width < 600, page = await browser.page();
  const element = s => 'document.querySelector('+JSON.stringify(s)+')';
  const visible = s => page.inspect(element(s)+'?.checkVisibility()');
  const text = s => page.inspect(element(s)+'?.innerText');
  async function until(description, check) {
    for (let i=0; i<120; i++) { if (await check()) return; await delay(50); }
    throw Error(description+'\n'+await page.inspect('document.body.innerText.slice(-1800)'));
  }
  async function click(s) {
    await until(s, () => visible(s));
    const point = await page.inspect(`(async () => {
      const e=${element(s)}; e.scrollIntoView({block:'nearest',behavior:'instant'});
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
      return {x,y,reached:e.contains(document.elementFromPoint(x,y))};
    })()`);
    assert(point.reached, 'Reachable control: '+s);
    const {x,y} = point;
    if (mobile) {
      await page.command('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
      await page.command('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    } else {
      for (const type of ['mousePressed','mouseReleased']) await page.command('Input.dispatchMouseEvent',{type,x,y,button:'left',clickCount:1});
    }
  }
  async function key(key, code, windowsVirtualKeyCode, modifiers=0) {
    for (const type of ['keyDown','keyUp']) await page.command('Input.dispatchKeyEvent',{type,key,code,windowsVirtualKeyCode,modifiers});
  }
  async function enter(value) {
    await click('#search');
    await key('a','KeyA',65,2);
    await page.command('Input.insertText',{text:value});
  }
  async function scope(value) {
    await until('Visible scope picker', () => visible('#searchScope'));
    await page.inspect(`(() => {const e=${element('#searchScope')}; e.value=${JSON.stringify(value)}; e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  }
  const hits = '[data-search-hit]';
  const hitCount = () => page.inspect('document.querySelectorAll("[data-search-hit]").length');
  const targetOpen = () => page.inspect(`[...document.querySelectorAll('#reader details.message[open] .letter')].some(e=>e.innerText.includes(${JSON.stringify(messages[2].body_text)}))`);
  async function searchReady() {
    if (mobile && !await visible('#search')) await click('#toggleFolderSearch');
    if (!mobile) await key('А','KeyF',70,10); // Ctrl+Shift+F on a Russian keyboard layout.
    await until('Search accessible', () => visible('#search'));
    if (!mobile) assert(await page.inspect('document.activeElement.id === "search"'),'Ctrl+Shift+F focuses app search');
  }
  async function denseSearch(where,source='') {
    const query = ['полная страница',where,source].filter(Boolean).join(' ');
    const requests = () => state.queries.filter(q=>q.q===query);
    await enter(query);
    await until('First full page visible in '+where, async () => await hitCount()===30);
    assert.equal(requests()[0].scope,where);
    if (source) {
      assert.equal(requests()[0].source,source);
      assert.equal(requests()[0].path,'INBOX');
    }
    assert(!await visible('#searchMore'));
    await delay(200);
    assert.equal(requests().length,1,'Dense search pauses beyond viewport');
    const before = await page.inspect(`(() => {
      const rows = document.querySelector('#rows');
      rows.scrollTop = rows.scrollHeight;
      const items = rows.querySelectorAll('[data-search-hit]');
      items[26].focus({preventScroll:true});
      return items[26].getBoundingClientRect().top;
    })()`);
    await until('Appended a deduplicated page in '+where, async () => await hitCount()===59);
    const after = await page.inspect('document.querySelectorAll("[data-search-hit]")[26].getBoundingClientRect().top');
    assert(Math.abs(before-after)<2,'Appending results keeps the same visible hit in place');
    assert(await page.inspect('document.activeElement===document.querySelectorAll("[data-search-hit]")[26]'));
    await page.inspect('document.querySelector("#rows").scrollTop = document.querySelector("#rows").scrollHeight');
    await delay(200);
    assert.deepEqual(requests().map(q=>q.cursor ?? null),[null,'empty','tail']);
    assert(!await visible('#searchMore'));
  }
  async function filter(value) {
    const selector = '[data-filter="'+value+'"]';
    await click('.list-menu > summary');
    assert(!await visible(selector));
    await click('#listShowFilters');
    assert(await page.inspect('document.activeElement.matches("#listFilters [aria-pressed=true]")'));
    await noOverflow('Filter menu');
    assert(await page.inspect(`(() => {
      const r = document.querySelector('#listFilters').getBoundingClientRect();
      return r.width > 0 && r.left >= 0 && r.right <= innerWidth + 1 && r.top >= 0 && r.bottom <= innerHeight + 1;
    })()`),'Filter menu fits the viewport');
    if (mobile) {
      assert(!await visible('#listShowFilters'));
      await click('#listFiltersBack');
    } else {
      assert(await visible('#listShowFilters'));
      await key('Escape','Escape',27);
    }
    assert(await visible('#listShowFilters[aria-expanded=false]'));
    assert(!await visible(selector));
    await click('#listShowFilters');
    await click(selector);
    assert(await page.inspect('!document.querySelector(".list-menu").open'));
  }
  async function noOverflow(where) {
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth+1'),'No horizontal overflow in '+where);
  }
  try {
    state = {queries:[],readers:[],reads:[],assist:[],unexpected:[],cancelled:0};
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await until('Folder list loaded', () => page.inspect('!!document.querySelector("#rows [data-thread]")'));
    if (!mobile) {
      assert(await page.inspect(`(() => {
        const target = document.querySelector('#rows [data-thread]');
        target.focus();
        return target.dispatchEvent(new KeyboardEvent('keydown',{ctrlKey:true,key:'f',code:'KeyF',bubbles:true,cancelable:true})) &&
          document.activeElement===target;
      })()`),'Ctrl+F is left to the browser');
      await key('F','KeyF',70,10);
      assert(await page.inspect('document.activeElement.id === "search"'),'Ctrl+Shift+F on the Latin layout');
      await page.inspect('document.querySelector("#rows [data-thread]").focus()');
    }
    await searchReady(); await scope('folder'); await enter('поставка');
    await until('Folder-scoped Cyrillic query', () => state.queries.some(q=>q.q==='поставка' && q.scope==='folder' && q.path==='INBOX' && q.source==='archive'));
    await until('Current folder match', async () => (await text(hits))?.includes(messages[1].sender));
    await noOverflow('search');
    await filter('favorite');
    await until('Favorite filter sent to server', async () => state.queries.at(-1)?.filter==='favorite' && await hitCount()===0);
    await filter('unread');
    await until('Unread filter sent to server', async () => state.queries.at(-1)?.filter==='unread' && await hitCount()===1);
    await filter('all');
    await until('Unfiltered search restored', () => state.queries.at(-1)?.filter==='all');
    await denseSearch('folder','archive');
    await scope('archive');
    const searchStart = performance.now();
    await enter(rareQuery);
    await until('First sparse hit painted without clicking or scrolling', async () => (await text(hits))?.includes(messages[1].sender));
    const firstHitMs = Math.round(performance.now()-searchStart);
    await page.inspect('document.querySelector("[data-search-hit]").focus({preventScroll:true})');
    await until('Both equal-subject sparse hits appear automatically', async () => await hitCount()===2);
    await until('Sparse archive exhausted', () => state.queries.some(q=>q.q===rareQuery && q.cursor==='p11'));
    assert.deepEqual(state.queries.filter(q=>q.q===rareQuery).map(q=>q.cursor ?? null),[null,...Array.from({length:rarePages-1},(_,i)=>'p'+(i+1))]);
    assert(await page.inspect('document.activeElement===document.querySelector("[data-search-hit]")'),'Keyboard focus survives appended pages');
    assert(!await visible('#searchMore'),'No manual pagination button for archive results');
    assert.equal(state.reads.length,0,'Searching did not mark either letter read');
    const targetSelector = await page.inspect(`(() => {
      const e=[...document.querySelectorAll('${hits}')].find(e=>e.innerText.includes(${JSON.stringify(messages[2].sender)}));
      return e && '[data-search-hit="'+CSS.escape(e.dataset.searchHit)+'"]';
    })()`);
    assert(targetSelector,'Target result is distinguishable by its sender');
    assert(await visible(targetSelector+' .mail-clip'));
    assert.equal(await page.inspect('document.querySelectorAll("[data-search-hit] .mail-clip").length'),1);
    await click(targetSelector);
    await until('Exact archive message expanded', targetOpen);
    assert(await visible('#reader details.message[open] > summary .mail-clip'));
    assert(state.readers.some(path=>path==='/api/workspace/archive/linked-thread?email_id=702'));
    await until('Only target archive letter marked read', () => state.reads.some(r=>r.archive_id===702));
    assert(!state.reads.some(r=>r.archive_id===701 || r.archive_id===703));
    assert(await page.inspect('document.querySelectorAll("#reader details.message").length === 2'),'Cross-folder history rendered');
    if (mobile) await click('[data-pane-target=list]');
    await until('Both paginated results retained', async () => await hitCount()===2 && await visible(hits));
    await searchReady(); await enter('прервать');
    await until('Empty first page automatically loads the next cursor', () => state.queries.some(q=>q.q==='прервать' && q.cursor==='p1'));
    await searchReady(); await denseSearch('archive');
    await until('A superseded page request is aborted', () => state.cancelled);
    assert.equal(state.queries.filter(q=>q.q==='прервать').length,2,'Aborted search did not continue');
    await enter('сбой порции');
    await until('Failed page can be retried while keeping its first hit', async () => await visible('#searchMore') && /повтор/i.test(await text('#searchMore')) && await hitCount()===1);
    await delay(300);
    assert.equal(state.queries.filter(q=>q.q==='сбой порции').length,2,'A failed page does not trigger an automatic retry loop');
    await click('#searchMore');
    await until('Manual retry fills in the failed page', async () => await hitCount()===2 && !await visible('#searchMore'));
    await enter(rareQuery);
    await until('Original rare hits restored', async () => await hitCount()===2);
    await searchReady(); await scope('imap');
    await until('IMAP match', async () => await hitCount()===1 && (await text(hits))?.includes(messages[2].sender));
    await click(hits);
    await until('Exact live target expanded', targetOpen);
    await until('Correct remote mailbox identity used', () => state.reads.some(r=>r.read_binding==='binding-702'));
    assert(!state.reads.some(r=>r.read_binding==='binding-703'));
    await noOverflow('reader');
    if (mobile) await click('[data-pane-target=list]');
    await searchReady(); await denseSearch('imap');
    await enter('переиндексация');
    await until('Old UIDVALIDITY search hit returned', async () => state.queries.at(-1)?.q==='переиндексация' && await hitCount()===1);
    const readsBeforeChange = state.reads.length;
    await click(hits);
    await until('A recycled UID is not opened after a mailbox epoch change', async () => /недоступно|обнови поиск/i.test(await text('#reader')));
    assert.equal(state.reads.length,readsBeforeChange);
    assert(!await targetOpen(),'The old message body is not reused');
    if (mobile) await click('[data-pane-target=list]');
    await searchReady(); await enter('сбой');
    await until('IMAP failure shown', async () => /недоступ|ошиб|не удалось/i.test(await text('#searchStatus')) && await hitCount()===0);
    await enter('пусто');
    await until('Empty search state', async () => /нет|не найден|ничего/i.test(await text('#searchStatus')) && await hitCount()===0);
    await enter('раньше');
    await until('Old search started', () => state.queries.some(q=>q.q==='раньше'));
    await enter('позже');
    await until('Replacement search rendered', async () => state.queries.some(q=>q.q==='позже') && await hitCount()===1);
    await delay(850);
    assert.equal(await hitCount(),1,'Late response must not replace the newer query');
    await scope('archive'); await enter('старый');
    await until('Older archived result without raw original', async () => state.queries.at(-1)?.q==='старый' && await hitCount()===1);
    await click(hits);
    await until('Target letter from old stored thread expanded', targetOpen);
    assert(state.readers.some(path=>path.includes('/threads/thread-84?archived=false')));
    if (mobile) await click('[data-pane-target=list]');
    await searchReady(); await enter('прервать');
    await until('Second ongoing pagination', () => state.queries.filter(q=>q.q==='прервать' && q.cursor==='p1').length===2);
    await click('#searchClose');
    await until('Closing results cancels the outstanding request', () => state.cancelled===2);
    await until('Original folder restored', () => visible('#rows [data-thread="archive-700"]'));
    for (const virtual of [false,true]) {
      if (virtual) {
        if (mobile) await click('[data-pane-target=folders]');
        await click('[data-agent-folder="33"]');
      }
      await searchReady(); await scope('folder'); await enter('письмо по правилу');
      await until('Scoped result found', async () => (await text(hits))?.includes(ruleMembers[1].subject));
      await click(hits);
      await until('Scoped rule group and exact message opened', () => page.inspect(
        'document.querySelector("#reader h1")?.textContent==="Договор № 15" && ' +
        'document.querySelectorAll("#reader [data-mail-index]").length===2 && ' +
        'document.querySelector("#reader [data-active-mail][open] .letter-body")?.innerText.includes("Найденное письмо")'));
      assert(state.readers.some(path => {
        const url = new URL(path,'http://fixture.invalid');
        return virtual ? url.pathname === '/api/workspace/agent-folders/33/threads/705/messages' :
          url.pathname === '/api/workspace/archive/thread' && url.searchParams.get('path') === 'INBOX' && url.searchParams.get('email_id') === '705';
      }));
      assert(!state.reads.some(read => read.archive_id === 704));
      await click('[data-action="hermes"]');
      await click('#assistantInstruction');
      await page.command('Input.insertText',{text:'Сколько писем в этой ветке?'});
      await click('#assistantRun');
      await until('Assistant receives the scoped group and exact member', () => state.assist.some(call =>
        call.thread_anchor === 705 && (virtual ? call.agent_folder_id === 33 : call.folder_path === 'INBOX')));
      await click('#assistantClose');
      if (mobile) await click('[data-pane-target=list]');
      await click('#searchClose');
    }
    if (mobile) await click('[data-pane-target=folders]');
    await click('[data-server-folder="0"]');
    await until('Physical archive folder',()=>visible('[data-thread="archive-700"]'));
    if (mobile) {
      await page.inspect('const picker=document.querySelector("#sourcePicker");picker.value="server";picker.dispatchEvent(new Event("change"))');
    } else await click('[data-read-source="server"]');
    await until('Current live folder selected',()=>visible('[data-thread="imap-7"]'));
    await searchReady(); await scope('folder'); await denseSearch('folder','imap');
    assert.deepEqual(state.unexpected,[]);
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
    console.log(`PASS ${width}px: pagination, cancellation, exact letter, filters, physical/virtual rule groups and Hermes context; first hit ${firstHitMs} ms (loopback fixture)`);
  } finally { state.finishPending?.(); await page.close(); }
}
let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:900},6000);
  for (const width of [1440,390,320]) await exercise(browser,port,width);
} finally {
  await browser?.close();
  server.closeAllConnections(); server.close();
}
