// node scripts/smoke_workspace_clips.mjs /path/to/chromium
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const streams = new Set();
const contentRequests = [];
const addresses = (prefix, count) => Array.from({length:count}, (_, index) => prefix+(index+1)+'@example.test');
const group = [3, 2, 1].map(uid => ({
  uid, folder:'INBOX', subject:'Срок поставки', sender:['', 'Автор запроса', 'Автор отчёта', 'Автор ответа'][uid],
  received_at:'2026-01-0'+uid+'T10:00:00Z', unread:false, has_attachments:uid === 2,
}));
const logo = {...group[0], uid:4, subject:'Только подпись', sender:'Фирменная подпись'};
// Same UID, different folder. Only the complete live history knows this sibling.
const related = {...logo, folder:'Reports', sender:'Автор из другой папки', has_attachments:true,
  received_at:'2026-01-02T10:00:00Z'};

function row(items, live) {
  const identity = item => live ? {uid:item.uid} : {archive_id:item.uid};
  const latest = items[0];
  return {...latest, ...identity(latest), uids:items.map(item => item.uid).reverse(), message_count:items.length,
    attachment_messages:items.filter(item => item.has_attachments).map(item => ({
      ...identity(item), folder:item.folder, sender:item.sender, received_at:item.received_at,
    }))};
}

function detail(item, live) {
  const identity = live ? {mailbox_locations:[{uid:item.uid, folder:item.folder, uid_validity:7}],
    body_context:item.folder+'-'+item.uid}
    : {id:item.uid, archive_id:item.uid};
  // A signature logo can appear in the file list without setting the attachment indicator.
  const attachments = item.has_attachments ? ['report.pdf','image.jpg'] : ['logo.png'];
  return {...item, ...identity, body_text:'Ответ '+item.uid,
    attachments, attachment_downloads:!live && item.has_attachments ?
      attachments.map((filename,part_id)=>({part_id,filename,original_sha256:'a'.repeat(64)})) : [],
    to:addresses('to', item.uid === 2 ? 8 : 1), cc:addresses('cc', item.uid === 2 ? 6 : 0)};
}

const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (body, status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file, import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    res.write(': fixture\n\n');
    streams.add(res);
    res.on('close', () => streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'clip-fixture',
    archive:{state:'ready',messages_archived:4}, folders:[{path:'INBOX',kind:'inbox',selectable:true,
      delimiter:'/',archive_ready:true,unread_count:0,imap_unread_count:0}]});
  if (pathname.endsWith('/folders/threads')) {
    const live = searchParams.has('live_only');
    const second = row([logo],live);
    if (live) Object.assign(second, {representative_uid:logo.uid, body_binding:'selected-logo', body_context:'INBOX-4'});
    return json({archived:!live, uid_validity:7, scanned:2, total:2, has_more:false,
      threads:[row(group,live),second]});
  }
  if (pathname.endsWith('/folders/message-body')) {
    contentRequests.push(pathname);
    if (req.headers['x-mail-body-binding']==='selected-logo') return json(detail(logo,true));
    return json({},404);
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/folders/messages')) {
    contentRequests.push(pathname);
    const live = pathname.endsWith('/folders/messages');
    const single = searchParams.get(live ? 'uids' : 'email_id') === '4';
    if (single && live && searchParams.get('layout')==='history') {
      return json({messages:[logo,related].map(item => ({...detail(item,true), body_text:'',
        body_binding:'history-'+item.folder, attachments:[]})), partial:false});
    }
    return json({messages:(single ? [logo] : group).map(item => detail(item,live)), partial:false});
  }
  if (/attachment|\/body|original/.test(pathname)) contentRequests.push(pathname);
  return json({},404);
});

async function exercise(page, width, live, port) {
  const mobile = width === 390;
  const {until, click, visible, set} = browserFormControls(page, mobile);
  const row = id => '[data-thread="'+(live ? 'imap' : 'archive')+'-'+id+'"]';
  const activate = async selector => {
    if (mobile) return click(selector);
    await until(selector, () => visible(selector));
    await page.inspect('document.querySelector('+JSON.stringify(selector)+').focus()');
    const key = {key:'Enter', code:'Enter', windowsVirtualKeyCode:13};
    await page.command('Input.dispatchKeyEvent', {type:'keyDown', text:'\r', ...key});
    await page.command('Input.dispatchKeyEvent', {type:'keyUp', ...key});
  };
  await page.command('Emulation.setDeviceMetricsOverride', {width, height:844, mobile, deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  contentRequests.length = 0;
  await page.navigate('http://127.0.0.1:'+port+'/');
  if (live) {
    if (mobile) await set('#sourcePicker','server');
    else await click('[data-read-source="server"]');
  }
  await until('Thread visible', () => visible(row(3)));
  assert(!await visible(row(4)+' .mail-clip'), 'Inline signature alone gets no clip');
  const toggle = '#rows [data-clip-toggle]';
  const files = '#rows [data-clip-list]';
  await activate(toggle);
  await until('Group discloses only messages containing files', () => visible(files));
  const listText = await page.inspect('document.querySelector('+JSON.stringify(files)+').innerText');
  assert.match(listText, /Автор отчёта/);
  assert.doesNotMatch(listText, /Автор ответа|Автор запроса/);
  await activate(toggle);
  await until('Group details close', async () => !await visible(files));
  assert.deepEqual(contentRequests, [], 'Showing file metadata must not open a message or download content');
  await click(row(3));
  const middle = '#reader details.message:has(> summary .mail-clip)';
  await until('Middle message marked', () => visible(middle+' > summary .mail-clip'));
  assert.deepEqual(await page.inspect('[...document.querySelectorAll("#reader details.message > summary")].map(s=>[s.querySelector("strong").textContent, Boolean(s.querySelector(".mail-clip"))])'),
    [['Автор ответа',false],['Автор отчёта',true],['Автор запроса',false]]);
  if (!await visible(middle+'[open] .letter')) await click(middle+' > summary');
  const header = middle+' [data-message-headers]';
  const to = header+' [data-recipient-toggle=to]';
  const cc = header+' [data-recipient-toggle=cc]';
  const headerText = () => page.inspect('document.querySelector('+JSON.stringify(header)+').innerText');
  async function checkRecipients(toOpen, ccOpen) {
    await until('Recipient lists update independently', async () =>
      await visible(to+'[aria-expanded="'+toOpen+'"]') && await visible(cc+'[aria-expanded="'+ccOpen+'"]'));
    const text = await headerText();
    assert.deepEqual(text.match(/to\d+@example\.test/g), addresses('to', toOpen ? 8 : 3));
    assert.deepEqual(text.match(/cc\d+@example\.test/g), addresses('cc', ccOpen ? 6 : 3));
    if (!toOpen) assert.match(text, /Ещё\s*5/);
    if (!ccOpen) assert.match(text, /Ещё\s*3/);
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth'));
  }
  await checkRecipients(false,false);
  if (!live) {
    // Hover backgrounds meet at a straight divider. Single downloads keep their own corners.
    await until('Split attachment control present', () => visible(middle+' .file-preview-tile'));
    const corners = await page.inspect(`(() => {
      const tile = document.querySelector('.file-preview-tile');
      const download = getComputedStyle(tile.querySelector('a'));
      const preview = getComputedStyle(tile.querySelector('button'));
      const single = getComputedStyle(document.querySelector('a.attachment[href*="/attachments/0"]'));
      return [download.borderTopRightRadius, download.borderBottomRightRadius,
        preview.borderTopLeftRadius, preview.borderBottomLeftRadius,
        download.borderTopLeftRadius, preview.borderTopRightRadius, single.borderTopRightRadius].map(parseFloat);
    })()`);
    assert.deepEqual(corners.slice(0,4), [0,0,0,0]);
    assert(corners.slice(4).every(radius => radius > 0));
  }
  await activate(to);
  await checkRecipients(true,false);
  await activate(cc);
  await checkRecipients(true,true);
  await activate(to);
  await checkRecipients(false,true);
  await activate(cc);
  await checkRecipients(false,false);
  assert.equal(contentRequests.length, 1, 'Recipient controls should not re-fetch mail');
  if (live) {
    if (mobile) await click('[data-pane-target=list]');
    const extra = '#rows [data-clip-toggle="imap-4"]';
    assert(!await visible(extra), 'No files known in this folder');
    await click(row(4));
    await until('Related letter in another folder marked', () => page.inspect(
      'document.querySelector("#reader summary:has(.mail-clip) strong")?.textContent === "Автор из другой папки"'));
    if (mobile) await click('[data-pane-target=list]');
    await activate(extra);
    const revealed = extra+' + [data-clip-list]';
    await until('Complete IMAP history enriches the row', () => visible(revealed));
    const names = await page.inspect('document.querySelector('+JSON.stringify(revealed)+').innerText');
    assert.match(names, /Автор из другой папки/);
    assert.doesNotMatch(names, /Фирменная подпись/);
    assert.deepEqual(contentRequests.slice(1).map(path => path.split('/').pop()).sort(), ['message-body','messages'],
      'Only the representative body and history headers may load');
  }
  assert.deepEqual(page.counts, {runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px '+(live ? 'IMAP' : 'archive')+': exact attachment markers and independent recipient controls');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:844},6000);
  for (const width of [1440,390]) {
    for (const live of [false,true]) {
      const page = await browser.page();
      try { await exercise(page, width, live, port); }
      finally { await page.close(); }
    }
  }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections();
  server.close();
}
