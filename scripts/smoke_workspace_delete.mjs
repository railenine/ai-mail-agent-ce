// node scripts/smoke_workspace_delete.mjs [path-to-chromium] (Node 22+).
// Browser and fixture communicate exclusively over loopback.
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
const received = '2026-01-02T08:00:00Z';
const folder = {path: 'INBOX', kind: 'inbox', selectable: true, archive_ready: true, delimiter: '/'};
const folderFor = id => id === 1 ? 'Filed' : 'INBOX';
const subject = id => 'Synthetic letter ' + id;
const archiveIds = new Set(), imapIds = new Set(), attempts = [], previews = [], unexpected = [], trace = [];
let failOnce, holdApply, releaseApply, neighbour, ambiguous, rowMark, unread, previewCount, holdMark, releaseMark;
const markRequests = [];
function reset() {
  markRequests.length = 0;
  holdMark = releaseMark = undefined;
  rowMark = unread = false;
  previewCount = 1;
  archiveIds.clear(); imapIds.clear();
  for (const id of [1, 2, 3]) archiveIds.add(id);
  for (const id of [2, 3, 4]) imapIds.add(id);
  attempts.length = previews.length = unexpected.length = 0;
  failOnce = neighbour = ambiguous = false;
}
function fixtureMessage(id, live) {
  return {folder: folderFor(id), uid: id, subject: subject(id), sender: 'Fixture ' + id,
    received_at: received, body_text: 'Body for letter ' + id, attachments: [], unread: false,
    ...(live ? {read_binding: 'signed-' + id} : {id, archive_id: id}),
    mailbox_locations: imapIds.has(id) ? [{folder: folderFor(id), uid: id, uid_validity: 41}] : []};
}
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  if (pathname.startsWith('/api/')) trace.push(req.url);
  const json = (body, status = 200) => { res.writeHead(status, {'Content-Type': 'application/json'}); res.end(JSON.stringify(body)); };
  if (pathname === '/') {
    res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); return res.end(html);
  }
  if (/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const type = {css: 'text/css', js: 'text/javascript', svg: 'image/svg+xml'}[pathname.split('.').at(-1)];
    res.writeHead(200, {'Content-Type': type}); return res.end(await readFile(new URL('..' + pathname, import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type': 'text/event-stream'}); res.write(': fixture\n\n'); return;
  }
  const live = searchParams.get('live_only') === 'true';
  if (pathname.endsWith('/agent-folders')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled: true, archive: {state: 'ready', messages_archived: archiveIds.size},
    folders: [{...folder,unread_count:Number(unread),imap_unread_count:Number(unread)}]});
  if (pathname.endsWith('/folders/threads')) {
    const ids = [...(live ? imapIds : archiveIds)];
    const threads = ids.length ? [{uids: ids,
      ...(rowMark && live && !ambiguous ? {representative_uid:2,body_binding:'body-2',body_context:'ctx',read_binding:'signed-2'} : {}),
      ...(live ? {shown_uid:ambiguous ? undefined : ids[0]} :
        {archive_id:rowMark ? 2 : ids.at(-1), group_anchor_id:rowMark ? 3 : undefined,
          unread_archive_ids:rowMark ? (unread ? [2] : []) : undefined,
          archive_ids:ids.filter(id => folderFor(id)==='INBOX'), archive_revision:'v'+ids}),
      subject: rowMark ? 'Displayed letter' : 'Synthetic thread', search_text: 'synthetic thread', sender: 'Fixture', received_at: received, message_count: ids.length, unread}] : [];
    if (neighbour && !live) threads.push({uids:[54], archive_id:54, archive_revision:'other',
      subject:'Other synthetic thread', sender:'Fixture', received_at:received, message_count:1, unread:false});
    return json({archived: !live, uid_validity: 41, scanned: ids.length, total: ids.length, has_more: false, threads});
  }
  if (pathname.endsWith('/selection')) {
    return json({messages:[...archiveIds].map(id=>fixtureMessage(id,false)),partial:false});
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/folders/messages')) {
    if (searchParams.get('email_id')==='54') return json({messages:[fixtureMessage(54,false)],partial:false});
    const fromImap = pathname.endsWith('/folders/messages');
    return json({messages: [...(fromImap ? imapIds : archiveIds)].map(id => fixtureMessage(id, fromImap)), partial: false});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts: []});
  if (req.method === 'POST' && pathname.startsWith('/api/workspace/unread-from/')) {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    markRequests.push(JSON.parse(raw));
    if (holdMark && pathname.endsWith('/preview')) await new Promise(resolve=>{ releaseMark = resolve; });
    if (pathname.endsWith('/preview')) return json({count:previewCount,partial:false,token:'one-letter'});
    unread = true;
    return json({count:1,imap_failed:0,archive_ids:[2],archive_copies:[{archive_id:2,folder:'INBOX'}],
      locations:[{folder:'INBOX',uid_validity:41,uid:2}]});
  }
  if (req.method === 'POST' && pathname.startsWith('/api/workspace/message-trash/')) {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    if (pathname.endsWith('/preview')) {
      previews.push(body);
      const items = body.messages.map(source => {
        const id = source.archive_id || Number(source.read_binding?.replace('signed-', ''));
        return {token: 'letter-' + id, archive: archiveIds.has(id), imap: imapIds.has(id)};
      });
      return json({archive_count: items.filter(item => item.archive).length, imap_count: items.filter(item => item.imap).length, items});
    }
    if (pathname.endsWith('/apply')) {
      attempts.push(body);
      if (holdApply) await new Promise(resolve => { releaseApply = resolve; });
      return json({results: body.items.map(item => {
        const id = Number(item.token.replace('letter-', ''));
        const result = {token: item.token, imap: 'skipped', archive: 'skipped'};
        if (item.archive && body.scope !== 'imap') result.archive = archiveIds.delete(id) ? 'done' : 'failed';
        if (item.imap && body.scope !== 'archive') {
          if (failOnce && id === 2) { result.imap = 'failed'; failOnce = false; }
          else result.imap = imapIds.delete(id) ? 'done' : 'failed';
        }
        return result;
      })});
    }
  }
  if (req.method !== 'GET') unexpected.push([req.method, pathname]);
  return json({}, 404);
});

const modal = '#messageTrashDialog', opened = modal + '[open]', apply = '#messageTrashApply';
const scope = value => modal + ' [name=trash-scope][value=' + value + ']';
const boxes = modal + ' [name=trash-message]';
const card = '#reader details.message[open]';
const del = card + ' [data-action="archive-trash"]';
async function exercise(browser, port, width) {
  const page = await browser.page();
  try {
    const mobile = width < 600;
    await page.command('Emulation.setDeviceMetricsOverride', {width, height: mobile ? 844 : 900, deviceScaleFactor: 1, mobile});
    await page.command('Emulation.setTouchEmulationEnabled', {enabled: mobile});
    const query = selector => 'document.querySelector(' + JSON.stringify(selector) + ')';
    const prop = (selector, expression) => page.inspect(query(selector) + '?.' + expression);
    async function until(description, check) {
      for (let i = 0; i < 150; i++) { if (await check()) return; await delay(40); }
      throw Error(description + '\n' + await page.inspect('document.body.innerText.slice(-1300)') + '\n' + trace.slice(-8).join('\n'));
    }
    const visible = selector => prop(selector, 'checkVisibility()');
    async function click(selector) {
      await until(selector, () => visible(selector));
      const p = await page.inspect(`(() => {const e=${query(selector)}; e.scrollIntoView({block:'center'});
        const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
        return {x,y,hit:e.contains(document.elementFromPoint(x,y))};})()`);
      assert(p.hit, 'Reachable control: ' + selector);
      const {x, y} = p;
      if (mobile) {
        await page.command('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x, y}]});
        await page.command('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
      } else {
        for (const type of ['mousePressed', 'mouseReleased']) await page.command('Input.dispatchMouseEvent', {type, x, y, button: 'left', clickCount: 1});
      }
    }
    async function openFolder(live = false) {
      const previous = await page.inspect('performance.timeOrigin');
      await page.navigate('http://127.0.0.1:' + port + '/');
      await until('folder', () => page.inspect(`performance.timeOrigin !== ${previous} &&
        document.readyState==='complete' && document.querySelector('#folderSource')?.isConnected &&
        document.querySelector('#rows [data-thread]')?.isConnected`));
      if (live && mobile) {
        await page.inspect(`(() => {const e=${query('#sourcePicker')};e.value='server'; e.dispatchEvent(new Event('change', {bubbles:true}));})()`);
      } else if (live) await click('[data-read-source=server]');
      if (mobile && !await visible('#rows [data-thread]') && await visible('[data-pane-target=list]')) await click('[data-pane-target=list]');
      await until('right source', () => visible(live ? '[data-thread^=imap-]' : '[data-thread^=archive-]'));
    }
    async function openReader(live = false) {
      await openFolder(live);
      await click(live ? '[data-thread]:not([data-thread^=archive-])' : '[data-thread^=archive-]');
      await until('body', () => prop(card + ' .letter', 'textContent.includes("Body for letter")'));
    }
    async function rowDelete() {
      await click('#rows [data-bulk=menu]');
      await click('[data-thread-command=delete]');
    }
    async function letterDelete() {
      if (!await visible(del)) await click(card + ' [data-compose-more]');
      await click(del);
    }
    async function confirmation(message, list) {
      await click('#mailSettingsButton');
      await click('[data-settings-nav=reading]');
      for (const [selector, expected] of [['#settingsConfirmDeleteMessage',message],['#settingsConfirmDeleteList',list]]) {
        await until(selector,()=>visible(selector));
        if (await prop(selector,'checked') !== expected) await click(selector);
        assert.equal(await prop(selector,'checked'),expected);
      }
      await click('#mailSettingsClose');
    }
    async function direct(source, expectedId) {
      await until('confirmed without dialog',()=>visible('#toast [data-type=success]'));
      assert(!await visible(opened));
      assert.deepEqual(attempts,[{scope:source,items:[{token:'letter-'+expectedId,archive:source==='archive',imap:source==='imap'}]}]);
      assert(archiveIds.has(expectedId)===(source==='imap') && imapIds.has(expectedId)===(source==='archive'));
    }
    async function dialog(keyboard = false) {
      if (keyboard) {
        await page.inspect(query(card + ' > summary') + '.focus()');
        for (const type of ['keyDown', 'keyUp']) await page.command('Input.dispatchKeyEvent', {type, key: 'Delete', code: 'Delete', windowsVirtualKeyCode: 46});
      } else await letterDelete();
      await until('opened dialog', () => visible(opened));
      await until('choices', () => visible(scope('imap')));
      assert(await page.inspect(`(() => {const e=${query(opened)}, r=e.getBoundingClientRect();
        return r.left>=0 && r.right<=innerWidth && e.scrollWidth<=e.clientWidth+1;})()`), 'No horizontal clipping in the dialog');
      assert(await prop(apply, 'disabled'), 'A source must be chosen first');
      assert.equal(await page.inspect('document.querySelectorAll(' + JSON.stringify(boxes + ':checked') + ').length'), 1);
    }
    async function choose(value) {
      await click(scope(value));
      await until('apply enabled', async () => !(await prop(apply, 'disabled')));
      await click(apply);
    }
    reset();
    await openReader();
    await dialog(!mobile);
    await click('#messageTrashClose');
    assert.equal(attempts.length, 0, 'Cancel makes no destructive request');
    await dialog();
    holdApply = true;
    await choose('imap');
    await until('dialog closes before delayed result', async () => releaseApply && !await visible(opened));
    assert(!await page.inspect('Boolean(document.querySelector("dialog[open]"))'));
    holdApply = false;
    releaseApply();
    releaseApply = null;
    await until('IMAP confirmation', () => visible('#toast [data-type=success]'));
    const id = Number(attempts[0].items[0].token.replace('letter-', ''));
    assert.equal(attempts[0].scope, 'imap');
    assert(archiveIds.has(id) && !imapIds.has(id), 'Archive copy remains');

    reset();
    await openReader();
    await dialog();
    await choose('archive');
    await until('closed after archive deletion', async () => !await visible(opened) && await visible('#toast [data-type=success]'));
    const archived = Number(attempts[0].items[0].token.replace('letter-', ''));
    assert(!archiveIds.has(archived) && imapIds.has(archived), 'IMAP copy remains');

    reset(); failOnce = true;
    await openReader();
    await dialog();
    while (await visible(boxes + ':not(:checked)')) await click(boxes + ':not(:checked)');
    await until('selection preview', () => previews.at(-1)?.messages.length === 3);
    await until('source counts', async () => {
      const status = await prop('#messageTrashStatus', 'textContent');
      return /[Сс]ервере[^.]*2/.test(status) && /[Аа]рхиве[^.]*3/.test(status);
    });
    await choose('both');
    await until('retry in notice', async () => attempts.length === 1 && !await visible(opened) && await visible('[data-trash-retry]'));
    await click('[data-trash-retry]');
    await until('closed after retry', async () => attempts.length === 2 && !await visible(opened));
    assert.equal(attempts[0].scope, 'both');
    assert.deepEqual(attempts[1].items, [{token:'letter-2', archive:false, imap:true}], 'Repeat only the failed source of one letter');
    assert.deepEqual([...archiveIds], []);
    assert.deepEqual([...imapIds], [4]);

    reset();
    neighbour = true;
    await openReader();
    await dialog();
    holdApply = true;
    await choose('archive');
    await until('delayed archive', async () => releaseApply && !await visible(opened));
    if (mobile) await click('[data-pane-target=list]');
    await click('[data-thread="archive-54"]');
    const otherLetter = () => prop(card + ' .letter', 'textContent.includes("Body for letter 54")');
    await until('read a different thread while pending', otherLetter);
    holdApply = false;
    releaseApply();
    releaseApply = null;
    await until('archive success in new thread', () => visible('#toast [data-type=success]'));
    await delay(120);
    assert(await otherLetter(), 'A late deletion cannot switch the reader back');
    assert.equal(attempts.length, 1);

    reset();
    await openReader(true);
    await dialog();
    assert(previews.at(-1).messages.every(source => typeof source.read_binding === 'string'), 'Uses the signed live selection');
    await choose('imap');
    await until('closed after live deletion', async () => !await visible(opened) && await visible('#toast [data-type=success]'));
    assert.deepEqual(unexpected, []);

    reset();
    await openFolder();
    const before = trace.length;
    // On desktop, non-modal side panels stay open while browsing the list.
    if (!mobile) await page.inspect(`(() => {
      const panel = document.createElement('dialog');
      panel.id = 'fixtureSidePanel';
      panel.style.cssText = 'position:fixed;inset:0 0 auto auto;width:70px';
      document.body.append(panel);
      panel.show();
    })()`);
    await rowDelete();
    await until('archive row choices',()=>visible(scope('both')));
    if (!mobile) await page.inspect("document.querySelector('#fixtureSidePanel').remove()");
    assert.equal(await page.inspect('document.querySelectorAll('+JSON.stringify(boxes)+').length'),3);
    assert.deepEqual(previews.at(-1).messages,[{archive_id:3,folder:'INBOX'}]);
    assert(!trace.slice(before).some(url=>url.includes('/archive/thread') || url.includes('message-read')));
    await click(boxes+':not(:checked)');
    await until('selected two from row',()=>previews.at(-1)?.messages.length===2);
    await choose('archive');
    await until('two in archive trash',()=>visible('#toast [data-type=success]'));
    assert.equal(archiveIds.size,1);
    assert.deepEqual([...imapIds],[2,3,4]);

    reset();
    await openFolder();
    assert(await prop('#settingsConfirmDeleteMessage','checked') && await prop('#settingsConfirmDeleteList','checked'));
    await confirmation(true,false);
    await openFolder();
    await rowDelete();
    await direct('archive',3);

    reset();
    await openReader();
    await dialog();
    await click('#messageTrashClose');
    await openFolder(true);
    await rowDelete();
    await direct('imap',2);
    assert.deepEqual(previews.at(-1).messages,[{read_binding:'signed-2'}],'Displayed letter, not the last UID');

    reset();
    ambiguous=true;
    await openFolder(true);
    await rowDelete();
    await until('manual choice for ambiguous representative',()=>visible(opened));
    assert(await page.inspect('!'+query(boxes+':checked')));
    assert.deepEqual(attempts,[]);
    await click('#messageTrashClose');
    await confirmation(false,true);
    await openFolder();
    await rowDelete();
    await until('independent list confirmation',()=>visible(scope('both')));
    await click('#messageTrashClose');
    await openReader();
    if (!mobile) {
      await dialog(true);
      await click('#messageTrashClose');
    }
    await letterDelete();
    await direct('archive',3);

    reset();
    await openReader(true);
    const liveId = Number((await prop(card + ' .letter','textContent')).match(/Body for letter (\d+)/)[1]);
    await letterDelete();
    await direct('imap',liveId);
    reset();
    await openReader(true);
    imapIds.delete(liveId);
    archiveIds.add(liveId);
    await letterDelete();
    await until('missing IMAP copy requires explicit choice',()=>visible(scope('archive')));
    assert(!await visible(scope('imap')));
    assert.deepEqual(attempts,[]);
    await click('#messageTrashClose');
    await openFolder();
    await confirmation(true,true);
    assert.deepEqual(unexpected,[]);
    for (const live of [false,true]) {
      reset();
      rowMark = true;
      await openFolder(live);
      const start = trace.length;
      await click('#rows [data-bulk=menu]');
      assert.equal(await prop('[data-thread-command=unread]', 'textContent'), 'Отметить непрочитанным');
      await click('[data-thread-command=unread]');
      await until('Only the displayed letter marked',()=>visible('#rows [data-thread].unread .dot'));
      await until('Inbox count refreshed',async()=>await prop('[data-server-folder] .counter','textContent')==='1');
      const target = live ? {single:true,read_bindings:['signed-2']} : {single:true,archive_id:2,folder_path:'INBOX'};
      assert.deepEqual(markRequests,[target,{...target,token:'one-letter'}]);
      assert(!trace.slice(start).some(url=>/archive\/thread|folders\/messages|message-read/.test(url)));
      assert(!await visible(card));
      assert.deepEqual(unexpected,[]);
      await openFolder(live);
      assert(await visible('#rows [data-thread].unread .dot'));
    }
    reset();
    rowMark = true;
    previewCount = 2;
    await openFolder();
    await click('#rows [data-bulk=menu]');
    await click('[data-thread-command=unread]');
    await until('Range rejected',()=>visible('#toast [data-type=warning]'));
    assert.equal(markRequests.length,1);
    assert(!unread);
    reset();
    rowMark = holdMark = true;
    await openFolder();
    await click('#rows [data-bulk=menu]');
    await click('[data-thread-command=unread]');
    await until('Single preview pending',()=>!!releaseMark);
    // Same stable thread id, different displayed archive letter.
    rowMark = false;
    await page.inspect('document.querySelector("#menuRefresh").click()');
    await until('Representative changed',()=>prop('[data-thread="archive-3"]','textContent.includes("Synthetic thread")'));
    releaseMark();
    await until('Stale action rejected',()=>visible('#toast [data-type=warning]'));
    assert.equal(markRequests.length,1);
    assert(!unread);
    ambiguous = true;
    await openFolder(true);
    await click('#rows [data-bulk=menu]');
    assert(!await visible('[data-thread-command=unread]'));
    assert.deepEqual(unexpected,[]);
    assert.deepEqual(page.counts, {runtimeExceptions: 0, blockedHttpDestinations: 0});
    console.log(`PASS ${width}px, ${mobile ? 'touch' : 'mouse and keyboard'}: delete, exact row unread, counters, range rejection, ambiguous row`);
  } finally { await page.close(); }
}

let browser;
try {
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome, port, {width: 1440, height: 900}, 6000);
  for (const width of [1440, 390, 320]) await exercise(browser, port, width);
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
