// node scripts/smoke_workspace_marks.mjs [path-to-chromium] (Node 22+).
// Real workspace and compose UI; synthetic API state persists across page loads.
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
const folder = {path:'INBOX', kind:'inbox', selectable:true, archive_ready:true, delimiter:'/'};
const subject = id => id <= 3 ? 'Three flagged letters' : 'Other conversation';
const received = id => '2026-01-0' + id + 'T09:00:00Z';
const fixture = {follow: new Map(), stars: new Set(), drafts: new Map(), queries: [], globalQueries: [], unexpected: []};
function reset() {
  fixture.follow = new Map([[1, 'todo'], [2, 'in_progress'], [3, 'done']]);
  fixture.stars.clear();
  fixture.queries.length = fixture.globalQueries.length = fixture.unexpected.length = 0;
  fixture.legacy = false;
  fixture.important = false;
  fixture.legacyReads = 0;
  fixture.drafts.clear();
}
function fixtureThread(ids) {
  const anchor = ids.at(-1), counts = {};
  for (const id of ids) {
    const state = fixture.follow.get(id);
    if (state) counts[state] = (counts[state] || 0) + 1;
  }
  const stars = ids.filter(id => fixture.stars.has(id)).length;
  return {archive_id: anchor, uids: ids, subject: subject(anchor), sender: 'Synthetic author ' + anchor,
    search_text: subject(anchor), received_at: received(anchor), message_count: ids.length, unread: false,
    follow_up_counts: counts, favorite_count: stars, has_draft: [...fixture.drafts.values()].some(d => ids.includes(d.anchor)),
    archive_revision: JSON.stringify([counts, stars])};
}
function fixtureMessage(id) {
  return {id, archive_id: id, folder: id === 1 ? 'Filed' : 'INBOX', uid: id, subject: subject(id),
    sender: 'Synthetic author ' + id, received_at: received(id), body_text: 'Message ' + id,
    attachments: [], unread: false, follow_up: fixture.follow.get(id) || null, is_favorite: fixture.stars.has(id)};
}
async function body(req) {
  let raw = '';
  for await (const chunk of req) raw += chunk;
  return JSON.parse(raw);
}
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (object, status=200) => { res.writeHead(status, {'Content-Type':'application/json'}); res.end(JSON.stringify(object)); };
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
  if (pathname.endsWith('/agent-folders')) return json([]);
  if (pathname.endsWith('/important/count')) return json({important_count:4});
  if (pathname.endsWith('/search/message')) {
    const id = Number(searchParams.get('email_id'));
    return json({messages:[fixtureMessage(id)]});
  }
  if (pathname === '/api/workspace/important') {
    fixture.important = true;
    const threads = [2,1,8,7].map(id => ({
      ...fixtureThread([id]), anchor_id:id, important_count:1,
      ...(id < 7 ? {folder:id===1?'Filed':'INBOX',uid:id,uid_validity:41} :
        {legacy_key:'thread-70', legacy_archived:false, subject:'Older imported correspondence'}),
    }));
    return json({threads, total:threads.length, has_more:false});
  }
  if (pathname.endsWith('/folders')) return json({enabled:true, archive:{state:'ready', messages_archived:4}, folders:[folder]});
  if (pathname === '/api/workspace/favorites') {
    fixture.globalQueries.push(req.url);
    const threads = [[1,2,3],[4]].map(fixtureThread).filter(row => row.favorite_count).map(row => ({
      ...row, anchor_id:row.archive_id, folder:'INBOX', uid_validity:41, uid:row.archive_id,
    }));
    if (fixture.legacy && searchParams.get('live_only') !== 'true') threads.push({
      anchor_id:8, legacy_key:'thread-70', legacy_archived:false, folder:null, uid_validity:null, uid:null,
      sender:'Legacy author', subject:'Older imported correspondence', received_at:received(8),
      message_count:2, favorite_count:1, unread:false,
    });
    return json({threads, total:threads.length, has_more:false});
  }
  if (fixture.legacy && pathname.startsWith('/api/workspace/') &&
      (/\/threads\//.test(pathname) || !fixture.important && /\/archive\/(?:linked-thread|thread)$/.test(pathname))) {
    if (pathname !== '/api/workspace/threads/thread-70' || searchParams.get('archived') !== 'false') {
      fixture.unexpected.push(req.url); return json({},404);
    }
    fixture.legacyReads++;
    return json([7,8].map(id => ({id, sender:'Legacy author', received_at:received(id), unread:false,
      thread_subject:'Older imported correspondence', body_text:'Old archived body '+id, is_favorite:id===7, attachments:[]})));
  }
  if (pathname.endsWith('/folders/threads')) {
    const onlyStars = searchParams.get('favorites_only') === 'true';
    fixture.queries.push(onlyStars);
    const threads = [[1,2,3], [4]].map(fixtureThread).filter(row => !onlyStars || row.favorite_count);
    return json({archived:true, uid_validity:41, scanned:4, total:4, has_more:false, threads});
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/folders/messages')) {
    const live = pathname.endsWith('/folders/messages');
    const ids = Number(searchParams.get('email_id')) === 4 ? [4] : [1,2,3];
    return json({messages:ids.map(id => {
      const m = fixtureMessage(id);
      if (live) { delete m.id; delete m.archive_id; m.read_binding = 'live-'+id; }
      return m;
    }), partial:false});
  }
  if (pathname.endsWith('/message-marks') && req.method === 'PATCH') {
    const data = await body(req), id = Number(data.read_binding?.replace('live-', ''));
    assert([1,2,3,4].includes(id), 'Live edit carries signed source');
    if ('is_favorite' in data) {
      if (data.is_favorite) fixture.stars.add(id); else fixture.stars.delete(id);
    }
    if ('follow_up' in data) fixture.follow.set(id, data.follow_up);
    return json({id:null, is_favorite:fixture.stars.has(id), follow_up:fixture.follow.get(id)});
  }
  const edit = pathname.match(/^\/api\/emails\/(\d+)\/(favorite|follow-up)$/);
  if (edit && req.method === 'PATCH') {
    const id = Number(edit[1]), data = await body(req);
    if (edit[2] === 'favorite') {
      if (data.is_favorite) fixture.stars.add(id); else fixture.stars.delete(id);
      return json({id, is_favorite:fixture.stars.has(id)});
    }
    fixture.follow.set(id, data.follow_up);
    return json({id, follow_up:data.follow_up});
  }
  if (pathname.endsWith('/compose/lookup')) {
    const {sources} = await body(req);
    const drafts = [...fixture.drafts.values()].map(d => ({...d, source_index:sources.findIndex(s=>s.archive_id===d.anchor)}));
    return json({drafts:drafts.filter(d=>d.source_index>=0)});
  }
  if (pathname.endsWith('/compose/open')) {
    const {mode,source} = await body(req);
    const draft = {anchor:source.archive_id, mode, id:'draft-'+mode, status:'draft', version:1,
      to:['author@example.test'], cc:[], bcc:[], subject:'Re: ' + subject(source.archive_id), body:''};
    fixture.drafts.set(draft.id,draft);
    return json(draft);
  }
  if (pathname.includes('/compose/draft-') && req.method === 'DELETE') {
    fixture.drafts.delete(pathname.split('/').at(-1)); res.writeHead(204); return res.end();
  }
  if (req.method !== 'GET') fixture.unexpected.push(req.method+' '+pathname);
  return json({},404);
});

async function exercise(browser, port, width) {
  const mobile = width < 600, page = await browser.page();
  const mainRow = '[data-thread="archive-3"]', otherRow = '[data-thread="archive-4"]';
  const card = '#reader details.message[open]';
  const star = card + ' [data-action="favorite"]';
  const mark = (selector, name) => selector + ' [data-mark="' + name + '"]';
  const query = selector => 'document.querySelector('+JSON.stringify(selector)+')';
  const visible = selector => page.inspect(query(selector)+'?.checkVisibility()');
  async function until(description, condition) {
    for (let i=0; i<130; i++) { if (await condition()) return; await delay(50); }
    throw Error(description+'\n'+await page.inspect('document.body.innerText.slice(-1600)'));
  }
  async function click(selector) {
    await until(selector, () => visible(selector));
    const {x,y,hit} = await page.inspect(`(async () => {const e=${query(selector)}; e.scrollIntoView({block:'center',behavior:'instant'});
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
      return {x,y,hit:e.contains(document.elementFromPoint(x,y))};})()`);
    assert(hit,'Control is reachable: '+selector);
    if (mobile) {
      await page.command('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
      await page.command('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    } else {
      for (const type of ['mousePressed','mouseReleased']) await page.command('Input.dispatchMouseEvent',{type,x,y,button:'left',clickCount:1});
    }
  }
  async function list() {
    if (mobile) {
      await until('List navigation ready', async () => await visible('.list-menu > summary') || await visible('[data-pane-target=list]'));
      if (!await visible('.list-menu > summary')) await click('[data-pane-target=list]');
    }
    await until('Thread list', () => visible('.list-menu > summary'));
  }
  async function openReader() {
    await list(); await click(mainRow);
    await until('Open message', () => visible(card+' .letter'));
  }
  async function showTools() {
    if (!await visible(star)) await click(card+' [data-compose-more]');
  }
  async function filter(value) {
    await list();
    await click('.list-menu > summary');
    await click('#listShowFilters');
    await click('[data-filter="'+value+'"]');
    assert(!await visible('#listShowFilters'));
  }
  async function badge(selector,name) {
    await until('Visible badge '+selector+' '+name, () => visible(mark(selector,name)));
  }
  const url = 'http://127.0.0.1:'+port+'/';
  try {
    reset();
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:mobile ? 844 : 900,deviceScaleFactor:1,mobile});
    await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
    await page.navigate(url); await list();
    for (const state of ['todo','in_progress','done']) await badge(mainRow,state);
    assert.equal(await page.inspect(`new Set([...document.querySelectorAll('${mainRow} [data-mark]')].map(e=>getComputedStyle(e).color)).size`),3,'Distinct task badge colors');
    assert(!await visible(mark(otherRow,'done')));
    await openReader();
    for (const state of ['todo','in_progress','done']) await badge('.reader-title-line',state);
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth+1'),'No horizontal overflow in reader header');
    await showTools(); await click(star);
    await until('Favorite stored by server', () => fixture.stars.size === 1);
    const [active] = fixture.stars;
    await badge(card,'favorite'); await badge('.reader-title-line','favorite');
    const nextState = fixture.follow.get(active) === 'done' ? 'in_progress' : 'done';
    await showTools();
    const select = card+' [data-mail-follow-up] select';
    await page.inspect(`(() => {const s=${query(select)}; s.value=${JSON.stringify(nextState)}; s.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    await until('Flag written', () => fixture.follow.get(active) === nextState);
    await badge(card,nextState);
    await list(); await badge(mainRow,'favorite');
    await page.navigate(url); await list(); await badge(mainRow,'favorite'); await badge(mainRow,nextState);
    assert(!await visible(mark(otherRow,'favorite')));
    await filter('favorite');
    await until('Server-side filter', () => fixture.queries.at(-1) === true);
    await until('Only starred thread remains', async () => await visible(mainRow) && !await visible(otherRow));
    await openReader(); await badge(card,'favorite'); await showTools();
    assert.equal(await page.inspect(query(star)+'.getAttribute("aria-pressed")'),'true');
    await click(star);
    await until('Favorite cleared on server', () => !fixture.stars.size);
    await list();
    await until('Removing last star removes thread', async () => !await visible(mainRow));
    await filter('all'); await openReader();
    await click(card+' [data-compose-mode="reply"]');
    await until('Server draft created', () => fixture.drafts.size === 1);
    await until('First draft rendered', () => visible('[data-draft-id="draft-reply"]'));
    await click(card+' [data-compose-mode="reply_all"]');
    await until('Second server draft created', () => fixture.drafts.size === 2);
    await list(); await badge(mainRow,'draft');
    await page.navigate(url); await list(); await badge(mainRow,'draft');
    await openReader();
    await click('[data-draft-id="draft-reply_all"] [aria-label="Удалить черновик"]');
    await click('dialog[open]:has(#composeConfirmTitle) .danger');
    await until('First draft discarded', () => fixture.drafts.size === 1);
    await list(); await badge(mainRow,'draft'); await openReader();
    await click('[data-draft-id="draft-reply"] [aria-label="Удалить черновик"]');
    await click('dialog[open]:has(#composeConfirmTitle) .danger');
    await until('Last server draft discarded', () => !fixture.drafts.size);
    await list();
    await until('Draft marker cleared', async () => await visible(mainRow) && !await visible(mark(mainRow,'draft')));
    await openReader(); await showTools(); await click(star);
    await until('Starred before opening global favorites', () => fixture.stars.size === 1);
    if (mobile) {
      await list();
      await click('[data-pane-target=folders]');
    }
    await click('[data-folder=favorites]');
    await until('Global favorites request', () => fixture.globalQueries.length > 0);
    await list();
    await until('One global favorite conversation', () => page.inspect("document.querySelectorAll('#rows [data-thread]').length === 1 && document.querySelector('#rows').textContent.includes('Three flagged letters')"));
    await badge('#rows [data-thread]','favorite');
    if (mobile) {
      await page.inspect("(() => {const e=document.querySelector('#sourcePicker'); e.value='server'; e.dispatchEvent(new Event('change', {bubbles:true}));})()");
    } else await click('[data-read-source=server]');
    await until('Global IMAP favorites', () => fixture.globalQueries.at(-1)?.includes('live_only=true'));
    await click('[data-thread^="favorite-"]');
    await until('IMAP letter open', () => visible(card+' .letter'));
    await badge(card,'favorite');
    const starredCard = '#reader details.message:has(> summary [data-mark="favorite"])';
    if (!await page.inspect(query(starredCard)+'.open')) await click(starredCard+' > summary');
    const liveStar = starredCard+' [data-action="favorite"][aria-pressed="true"]';
    if (!await visible(liveStar)) await click(starredCard+' [data-compose-more]');
    await click(liveStar);
    await until('Live-only star cleared via signed binding', () => !fixture.stars.size);
    await list(); await until('Live global list updates', async () => !await visible('#rows [data-thread]'));
    fixture.legacy = true;
    if (mobile) {
      await page.inspect("(() => {const e=document.querySelector('#sourcePicker'); e.value='archive'; e.dispatchEvent(new Event('change', {bubbles:true}));})()");
    } else await click('[data-read-source=archive]');
    await until('Legacy favorite from archive', () => page.inspect("document.querySelector('#rows').textContent.includes('Older imported correspondence')"));
    await click('#rows [data-thread]');
    await until('Legacy thread route returns both original letters', () => page.inspect(
      "document.querySelectorAll('#reader details.message').length === 2 && document.querySelector('#reader').textContent.includes('Old archived body')"));
    assert(fixture.legacyReads > 0,'Fetched stored thread using its original key and archive flag');
    await list();
    if (mobile) await click('[data-pane-target=folders]');
    await click('[data-folder=important]');
    await until('Each important message has its own row', () => page.inspect(
      "document.querySelectorAll('#rows [data-thread^=important-]').length === 4"));
    for (const id of [1,2,7,8]) {
      await list();
      if (!mobile && id >= 7) {
        await page.inspect(query('[data-thread="important-'+id+'"]')+'.focus()');
        for (const type of ['keyDown','keyUp']) {
          await page.command('Input.dispatchKeyEvent',{type,key:' ',code:'Space',windowsVirtualKeyCode:32});
        }
        await until('Preview exact imported letter '+id, () => page.inspect(
          query('.mc-preview')+'?.innerText.includes("Old archived body '+id+'")'));
        await click('#mailCommandsDialog .dialog-close');
      }
      await click('[data-thread="important-'+id+'"]');
      const expected = (id < 7 ? 'Message ' : 'Old archived body ') + id;
      await until('Open exact important letter '+id, () => page.inspect(
        'document.querySelectorAll("#reader details.message").length === '+(id < 7 ? 3 : 2)+' && '+
        query(card+' .letter')+'?.innerText.includes('+JSON.stringify(expected)+')'));
    }
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth+1'),'No horizontal overflow');
    assert.deepEqual(fixture.unexpected,[]);
    assert.deepEqual(page.counts,{runtimeExceptions:0, blockedHttpDestinations:0});
    console.log(`PASS ${width}px: marks, favorites, same-subject important letters, archive and live, two server drafts`);
  } finally { await page.close(); }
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
