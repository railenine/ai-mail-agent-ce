// node scripts/smoke_workspace_images_inline.mjs /path/to/chromium
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {crc32, deflateSync} from 'node:zlib';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

// Two real raster decodes, including a ~2.47 MB PNG, with no fixture binaries.
function raster(width, height) {
  const u32 = number => { const bytes = Buffer.alloc(4); bytes.writeUInt32BE(number); return bytes; };
  const chunk = (tag, data) => {
    const body = Buffer.concat([Buffer.from(tag), data]);
    return Buffer.concat([u32(data.length), body, u32(crc32(body))]);
  };
  const header = Buffer.concat([u32(width), u32(height), Buffer.from([8,2,0,0,0])]);
  const stride = 3 * width + 1;
  const lines = Buffer.alloc(stride * height, Buffer.from([84,138,238]));
  for (let i=0; i<height; i++) lines[i*stride] = 0;
  const png = Buffer.concat([Buffer.from('89504e470d0a1a0a','hex'), chunk('IHDR',header),
    chunk('IDAT',deflateSync(lines,{level:0})), chunk('IEND',Buffer.alloc(0))]);
  return 'data:image/png;base64,'+png.toString('base64');
}

const row = {uid:1, folder:'INBOX', subject:'Схема поставки', sender:'Тест',
  received_at:'2026-01-03T10:00:00Z', unread:false};
const formatted = {html:'<p>Схема</p>', html_with_media:
  '<p>Начало</p><a href="https://example.test/link" target="_blank" rel="noopener noreferrer">'+
    '<img src="'+raster(85,42)+'" alt="Логотип" srcset="https://blocked.invalid/probe"></a>'+
  '<p>После логотипа</p><img alt="Эскиз &lt;b&gt; https://example.test/no-link">'+
  '<img alt="Повреждено" src="data:image/png;base64,AAAA">'+
  '<details class="mail-quote"><summary>Цитата</summary><table><tr><td>Фото'+
    '<img src="'+raster(1024,804)+'" alt="Большая схема"></td></tr></table></details>'+
  '<p>Конец</p><img src="https://blocked.invalid/photo" alt="Снаружи">'+
  '<img src="https://blocked.invalid/pixel" width="0" height="0" alt="Пиксель">'};
const streams = new Set();
const probes = [];
const layout = body => '<table width="100%" border="0"><tr><td>'+body+'</td></tr></table>';
const column = n => '<div style="max-width:320px">'+layout('<img width="350" src="https://catalog.invalid/'+n+'">')+'</div>';
const newsletter = {html:'',html_with_media:
  '<div style="max-width:0;font-size:1px">Hidden preview</div>'+
  layout(layout('<h1>Каталог</h1><div style="font-size:0">'+column(1)+column(2)+'</div>'+
    '<a href="https://example.test/items" target="_blank" rel="noopener noreferrer"><span style="background-color:#fff;padding:56px">Каталог</span></a>'))+
  '<img src="https://catalog.invalid/3" style="height:0;width:0">'+
  '<table><tr><th>Товар</th><th>Цена</th></tr><tr><td>А</td><td>100</td></tr></table>'+
  '<details class="mail-quote"><summary>Цитата</summary><p>История</p></details>'};
const server = createServer(async (req,res) => {
  const {pathname,searchParams} = new URL(req.url,'http://fixture.invalid');
  const json = (data,status=200) => {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html', css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200, {'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname === '/static/mail-image.html') {
    // Simulate the size report from a sandboxed renderer without external I/O.
    probes.push(pathname);
    res.writeHead(200, {'Content-Type':'text/html'});
    return res.end(`<script>
      if (decodeURIComponent(location.hash).startsWith('#https://catalog.invalid/')) {
        parent.postMessage({type:'mail-image-settled',ok:true,width:800,height:400},location.origin);
      }
    </script>`);
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200, {'Content-Type':'text/event-stream'});
    res.write(': fixture\n\n');
    streams.add(res);
    res.on('close',()=>streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true, reader_account_context:'image-fixture',
    archive:{state:'ready',messages_archived:1}, folders:[{path:'INBOX',kind:'inbox',selectable:true,
      delimiter:'/',archive_ready:true,unread_count:0,imap_unread_count:0}]});
  if (pathname.endsWith('/folders/threads')) {
    const live = searchParams.has('live_only');
    return json({archived:!live, uid_validity:7, scanned:2, total:2, has_more:false,
      threads:[1,2].map(uid=>({...row, uid, archive_id:live?null:uid, uids:[uid], message_count:1}))});
  }
  if (pathname.endsWith('/archive/thread') || pathname.endsWith('/folders/messages')) {
    const live = pathname.endsWith('/folders/messages');
    const uid = Number(searchParams.get(live ? 'uids' : 'email_id'));
    const identity = live ? {mailbox_locations:[{uid,folder:'INBOX',uid_validity:7}]} : {id:uid,archive_id:uid};
    return json({messages:[{...row,uid,...identity,body_text:'Схема',formatted:uid===2 ? newsletter : formatted}],partial:false});
  }
  if (/attachment|original|mail-image|proxy/.test(pathname)) probes.push(pathname);
  return json({},404);
});

async function exercise(page, width, live, port) {
  const mobile = width === 390;
  const {until,click,visible,set} = browserFormControls(page,mobile);
  const content = '#reader [data-mail-content]';
  const quote = content+' details.mail-quote';
  const view = content+' [role="dialog"]';
  const key = async (name,code) => {
    const k = {key:name, code:name, windowsVirtualKeyCode:code};
    await page.command('Input.dispatchKeyEvent',{type:'keyDown', ...k, ...(code===13 ? {text:'\r'} : {})});
    await page.command('Input.dispatchKeyEvent',{type:'keyUp', ...k});
  };
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  await page.navigate('http://127.0.0.1:'+port+'/');
  if (live) await page.inspect('document.documentElement.dataset.theme="light"');
  if (live) {
    if (mobile) await set('#sourcePicker','server');
    else await click('[data-read-source="server"]');
  }
  await click('[data-thread="'+(live?'imap':'archive')+'-1"]');
  await until('Both local images decode and the broken one falls back',()=>page.inspect(
    'document.querySelectorAll(".mail-photo-open:enabled").length===2 && document.querySelectorAll(".mail-image-unavailable").length===2'));
  const verify = async () => {
    assert.deepEqual(await page.inspect('[...document.querySelectorAll(".mail-content img")].map(i=>[i.alt,i.naturalWidth,i.naturalHeight])'),
      [['Логотип',85,42],['Большая схема',1024,804]]);
    assert(await page.inspect('!!document.querySelector(".mail-content p + a:has(img) + p") && !!document.querySelector("details.mail-quote td img")'));
    assert(await page.inspect('document.documentElement.scrollWidth <= innerWidth'));
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
    assert.deepEqual(probes,[]);
  };
  await verify();
  assert(!await visible(quote+' img'));
  assert(!await page.inspect('!!document.querySelector(".mail-content :is(iframe, [srcset], .mail-image-unavailable a, .mail-image-unavailable b)")'));
  const labels = await page.inspect('document.querySelector(".mail-content").innerText');
  assert.match(labels,/Изображение недоступно · Эскиз <b> https:\/\/example.test\/no-link/);
  assert.match(labels,/Изображение недоступно · Повреждено/);
  assert.doesNotMatch(labels,/Пиксель/);
  const openPhoto = async selector => {
    if (mobile) await click(selector);
    else {
      await page.inspect('document.querySelector('+JSON.stringify(selector)+').focus()');
      await key('Enter',13);
    }
    await until('Viewer opens over the reader',()=>visible(view));
    assert(await page.inspect('document.querySelector(".mail-photo-view.enlarged").clientWidth >= innerWidth-24'));
    assert(await page.inspect('getComputedStyle(document.querySelector(".mail-photo-view.enlarged")).backgroundColor !== "rgba(0, 0, 0, 0)"'));
    assert(await page.inspect(`(() => {
      const viewer = document.querySelector('.mail-photo-view.enlarged.photo-plus');
      const inside = el => {
        const r = el.getBoundingClientRect();
        return r.left >= -1 && r.top >= -1 && r.right <= innerWidth+1 && r.bottom <= innerHeight+1 && r.height > 0;
      };
      return viewer && viewer.querySelector('img').clientHeight >= innerHeight/2
        && [...viewer.querySelectorAll('button,output')].every(inside);
    })()`), 'Full-height picture and toolbar controls fit even inside links and quoted tables');
    await key('Delete',46);
    assert(!await page.inspect('!!document.querySelector("dialog[open]")'));
    await click(view+' [aria-pressed=false]');
    await until('Zoom enabled',()=>visible(view+' [aria-pressed=true]'));
    if (mobile) await click(view+' [aria-label="Закрыть просмотр"]');
    else await key('Escape',27);
    await until('Focus restored after zoom',()=>page.inspect('document.activeElement.matches(".mail-photo-open")'));
    await verify();
  };
  await openPhoto(content+' a .mail-photo-open');
  await click(quote+' > summary');
  await openPhoto(quote+' .mail-photo-open');
  assert(await visible(quote+'[open] img'));
  await click('#reader [data-mail-action=media]');
  await click('#mediaDialog button[value=cancel]');
  assert(await visible(quote+'[open] img'));
  await verify();
  // Authorize one external slot. This fixture intentionally never serves
  // the viewer script, so no remote bytes can be fetched during the test.
  await click('#reader [data-mail-action=media]');
  await click('#mediaDialog button[value=load]');
  await until('Only one isolated external frame starts',()=>probes.length);
  assert.deepEqual(probes.splice(0),['/static/mail-image.html']);
  assert(await page.inspect('!!document.querySelector(".mail-content iframe[sandbox=allow-scripts][referrerpolicy=no-referrer]")'));
  await click('#reader [data-mail-action=media]');
  assert(await visible(quote+'[open] img'));
  assert(!await page.inspect('!!document.querySelector(".mail-content iframe")'));
  await verify();
  console.log('PASS '+width+'px '+(live?'IMAP':'archive')+' inline display, zoom, missing images, quotes and no external fetch');

  if (mobile) await click('[data-pane-target=list]');
  await click('[data-thread="'+(live?'imap':'archive')+'-2"]');
  await until('Newsletter visible',()=>visible('.mail-newsletter'));
  await click(quote+' > summary');
  const checkLayout = async loaded => {
    const measured = await page.inspect(`(() => {
      const root=document.querySelector('.mail-content');
      const cols=[...root.querySelectorAll('.mail-columns > div')];
      const link=root.querySelector('a.mail-newsletter-action');
      return {
        fits:[root,...root.querySelectorAll('.mail-table-scroll,.mail-layout')].every(e=>e.scrollWidth<=e.clientWidth+1),
        stacked:cols[0].offsetTop!==cols[1].offsetTop,
        visible:root.innerText.includes('История') && !root.innerText.includes('Hidden preview'),
        normal:getComputedStyle(root.querySelector('th')).borderTopWidth,
        layout:getComputedStyle(root.querySelector('.mail-layout td')).borderTopWidth,
        link:link.href, text:getComputedStyle(link.firstElementChild).color,
        placeholders:root.querySelectorAll('.mail-image-blocked').length,
        frames:[...root.querySelectorAll('iframe')].map(f=>[f.offsetWidth,f.offsetHeight])
      };
    })()`);
    assert(measured.fits && measured.visible);
    assert.equal(measured.stacked,mobile);
    assert.equal(measured.normal,'1px');
    assert.equal(measured.layout,'0px');
    assert.equal(measured.link,'https://example.test/items');
    assert.equal(measured.text,'rgb(255, 255, 255)');
    assert.equal(measured.placeholders,loaded?0:2);
    assert.equal(measured.frames.length,loaded?2:0);
    for (const [w,h] of measured.frames) assert(w>0 && Math.abs(w-2*h)<=1);
    assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  };
  await checkLayout(false);
  assert.deepEqual(probes,[]);
  await click('#reader [data-mail-action=media]');
  await click('#mediaDialog button[value=load]');
  await until('Newsletter images settled',()=>page.inspect('document.querySelectorAll(".mail-photo-open:enabled").length===2'));
  assert.deepEqual(probes.splice(0),['/static/mail-image.html','/static/mail-image.html']);
  await checkLayout(true);
  console.log('PASS '+width+'px '+(live?'light':'dark')+' newsletter, aspect ratio, action, working table and quote');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  browser = await startBrowser(process.argv[2],server.address().port,{width:1440,height:844},6000);
  for (const width of [1440,390]) for (const live of [false,true]) {
    const page = await browser.page();
    try { await exercise(page,width,live,server.address().port); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  for (const stream of streams) stream.end();
  server.closeAllConnections();
  server.close();
}
