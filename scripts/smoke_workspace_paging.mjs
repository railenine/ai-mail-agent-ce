// node scripts/smoke_workspace_paging.mjs /path/to/chromium
// Exercise the real scrolling container with filtered and overlapping pages.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const streams = new Set();
let requests, unexpected;
function group(uid,live) {
  return {
    ...(live ? {} : {archive_id:uid,archive_revision:'fixture-'+uid}), uids:[uid],
    sender:'Author '+uid, subject:'Тестовая переписка '+uid, message_count:1,
    received_at:'2026-04-04T10:00:00Z', unread:false,
  };
}
const server = createServer(async (req,res) => {
  const {pathname,searchParams} = new URL(req.url,'http://fixture.invalid');
  const json = (body,status=200) => {
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(body));
  };
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    res.writeHead(200,{'Content-Type':type+'; charset=utf-8'});
    return res.end(await readFile(new URL('..'+file,import.meta.url)));
  }
  if (pathname.endsWith('/events')) {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.write(': synthetic stream\n\n');
    streams.add(res);
    res.on('close',()=>streams.delete(res));
    return;
  }
  if (pathname.endsWith('/agent-folders') || pathname.endsWith('/tasks/')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true,archive:{state:'ready',messages_archived:74},
    folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if (pathname.endsWith('/folders/threads')) {
    const live = searchParams.has('live_only'), offset = Number(searchParams.get('offset'));
    const log = live ? requests.imap : requests.archive;
    log.push(offset);
    const page = (scanned,start,length=0) => json({archived:!live,uid_validity:7,total:74,
      scanned,has_more:offset+scanned<74,order_mode:'received',
      threads:Array.from({length},(_,i)=>group(start+i,live))});
    if (requests.draftRace) {
      if (offset === 0) return log.length === 1 ? page(30,1,30) : json({},503);
      if (offset === 30) {
        requests.finishAppend = () => page(30,31,30);
        return;
      }
      if (offset === 60) return page(14,61,14);
    }
    // Filtering may consume source records without returning any threads.
    if (offset === 0) return page(6);
    if (offset === 6) return page(30,1,30);
    if (offset === 36) return page(4);
    if (offset === 40) return page(30,30,30); // Repeats the last visible thread.
    if (offset === 70) {
      if (log.filter(x=>x===70).length===1) return json({},503);
      return page(4,60,4);
    }
  }
  if (pathname==='/api/workspace/important/count' && req.method==='GET') return json({important_count:0});
  if (pathname.startsWith('/api/')) unexpected.push(req.method+' '+req.url);
  return json({},404);
});

async function exercise(page,width,port) {
  const mobile = width === 390;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {visible,until,click,set} = browserFormControls(page,mobile);
  const ids = () => page.inspect('[...document.querySelectorAll("#rows [data-thread]")].map(b=>b.dataset.thread)');
  const retry = '#rows [data-more]';
  const bottom = () => page.inspect('document.querySelector("#rows").scrollTop=document.querySelector("#rows").scrollHeight');
  const top = () => page.inspect('document.querySelectorAll("#rows [data-thread]")[26].getBoundingClientRect().top');
  requests = {archive:[],imap:[]};
  unexpected = [];
  await page.navigate('http://127.0.0.1:'+port+'/');
  for (const source of ['archive','imap']) {
    if (source==='imap') {
      if (mobile) await set('#sourcePicker','server');
      else await click('[data-read-source="server"]');
    }
    const offsets = requests[source];
    await until(source+' automatically skips the empty first page', () => visible('[data-thread="'+source+'-30"]'));
    await delay(250);
    assert.deepEqual(offsets,[0,6],'A full screen pauses paging');
    assert.equal((await ids()).length,30);
    assert(!await visible(retry),'No manual paging button');
    const before = await page.inspect(`(() => {
      const list=document.querySelector('#rows');
      list.scrollTop=list.scrollHeight-list.clientHeight-60;
      const item=list.querySelectorAll('[data-thread]')[26];
      item.focus({preventScroll:true});
      return item.getBoundingClientRect().top;
    })()`);
    await until('Past an empty intermediate page',()=>visible('[data-thread="'+source+'-59"]'));
    assert.deepEqual(offsets,[0,6,36,40]);
    assert(Math.abs(await top()-before)<2,'Appending to '+source+' keeps the same visible thread in place');
    assert(await page.inspect('document.activeElement===document.querySelectorAll("#rows [data-thread]")[26]'),
      'Keyboard focus stays on the same thread');
    assert.equal((await ids()).length,59,'Overlapping pages do not duplicate threads');
    assert(!await visible(retry));
    await bottom();
    await until('A failed append keeps the old list and offers retry',()=>visible(retry+':enabled'));
    assert.match(await page.inspect('document.querySelector("#rows [data-more]").innerText'),/повтор/i);
    assert.equal((await ids()).length,59);
    await bottom();
    await delay(250);
    assert.deepEqual(offsets,[0,6,36,40,70],'No automatic retries after errors');
    await click(retry);
    await until('Retry loads the final page',async () => (await ids()).length===63);
    await bottom();
    await delay(250);
    assert.deepEqual(await ids(),Array.from({length:63},(_,i)=>source+'-'+(i+1)));
    assert.deepEqual(offsets,[0,6,36,40,70,70],'No requests after reaching the end');
    assert(!await visible(retry));
    assert.deepEqual(unexpected,[],'Paging must not open or modify letters');
    console.log('PASS '+width+'px '+source+': empty pages, overlap, position, retry and exhaustion');
  }
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
}

async function draftDuringAppend(page,width,port) {
  const mobile = width === 390;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {visible,until} = browserFormControls(page,mobile);
  const bottom = () => page.inspect('document.querySelector("#rows").scrollTop=document.querySelector("#rows").scrollHeight');
  requests = {archive:[],imap:[],draftRace:true};
  unexpected = [];
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('First page ready',()=>visible('[data-thread="archive-30"]'));
  await bottom();
  await until('Append in flight',()=>Boolean(requests.finishAppend));
  await page.inspect('Array.from({length:3},()=>window.dispatchEvent(new Event("mail-draft-changed")))');
  await delay(200);
  assert.deepEqual(requests.archive,[0,30],'Draft events cannot cancel the pending page');
  requests.finishAppend();
  await until('The deferred refresh failed',()=>page.inspect('document.querySelector("#catalogNote").textContent.includes("Не удалось обновить список веток")'));
  assert.deepEqual(requests.archive,[0,30,0],'Coalesce draft events into one deferred refresh');
  assert(await visible('[data-thread="archive-60"]'),'Keep the appended page after a failed refresh');
  assert(!await visible('#rows .list-more'),'No stuck spinner or retry after a failed background refresh');
  await bottom();
  await until('Auto-paging continues without manual retry',()=>visible('[data-thread="archive-74"]'));
  assert.deepEqual(requests.archive,[0,30,0,60]);
  assert.deepEqual(await page.inspect('[...document.querySelectorAll("#rows [data-thread]")].map(b=>b.dataset.thread)'),
    Array.from({length:74},(_,i)=>'archive-'+(i+1)));
  assert.deepEqual(unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px: draft changes during append, failed deferred refresh and continued paging');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const width of [1440,390]) {
    for (const test of [exercise,draftDuringAppend]) {
      const page = await browser.page();
      try { await test(page,width,port); }
      finally { await page.close(); }
    }
  }
} finally {
  for (const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
