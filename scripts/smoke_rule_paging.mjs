// node scripts/smoke_rule_paging.mjs /path/to/chromium (Node 22+)
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {setTimeout as delay} from 'node:timers/promises';
import {startBrowser} from './bench_navigation_browser.mjs';

const anchor = 17;
const ids = Array.from({length:35}, (_, i) => i + 1);
const members = ids.map(id => ({
  archive_id:id, uid:id, folder:'INBOX', subject:'Синтетическая ветка', sender:'Автор '+id,
  body_text:'Письмо №'+id, received_at:new Date(Date.UTC(2026,0,id)).toISOString(),
  unread:false, attachments:[], mailbox_locations:[{folder:'INBOX',uid:id,uid_validity:83}],
}));
const calls = [];
let unblock, startHistory;
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  const json = (body, status=200) => { res.writeHead(status, {'Content-Type':'application/json'}); res.end(JSON.stringify(body)); };
  if (pathname === '/') return res.end(await readFile(new URL('../design/mail-workspace.html', import.meta.url)));
  if (/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    res.setHeader('Content-Type', {css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[pathname.split('.').at(-1)]);
    return res.end(await readFile(new URL('..'+pathname,import.meta.url)));
  }
  if (pathname.endsWith('/events')) { res.writeHead(200,{'Content-Type':'text/event-stream'}); res.write(': fixture\n\n'); return; }
  if (pathname.endsWith('/agent-folders')) return json([]);
  if (pathname.endsWith('/folders')) return json({enabled:true,archive:{state:'ready',messages_archived:35},folders:[
    {path:'INBOX',selectable:true,kind:'inbox',delimiter:'/',archive_ready:true}]});
  if (pathname.endsWith('/folders/threads')) return json({archived:true,uid_validity:83,total:1,scanned:1,has_more:false,
    threads:[{...members[anchor-1],archive_revision:'v1',uids:[anchor],message_count:35,search_text:'Синтетическая ветка'}]});
  if (pathname.endsWith('/search/message')) {
    assert.equal(searchParams.get('path'),'INBOX');
    assert.equal(Number(searchParams.get('email_id')),anchor);
    return json({messages:[members[anchor-1]],partial:false});
  }
  if (pathname.endsWith('/archive/thread')) {
    const order = searchParams.get('order'), cursor = searchParams.get('cursor');
    assert(['newest','oldest'].includes(order) && Number(searchParams.get('email_id')) === anchor);
    if (cursor && !cursor.startsWith(order + '.')) return json({},409);
    const offset = Number(cursor?.split('.')[1] || 0);
    calls.push([order, offset]);
    if (order === 'newest' && !offset && !startHistory) await new Promise(resolve => { startHistory = resolve; });
    if (order === 'newest' && offset === 12 && !unblock) await new Promise(resolve => { unblock = resolve; });
    const sorted = order === 'newest' ? [...ids].reverse() : [...ids];
    sorted.splice(sorted.indexOf(anchor),1);
    sorted.splice(11,0,anchor);
    return json({messages:sorted.slice(offset,offset+12).map(i=>members[i-1]),thread_subject:'Синтетическая ветка',
      page_order:order,archive_revision:'v1',message_count:35,next_cursor:offset+12<35 ? order+'.'+(offset+12) : null});
  }
  if (pathname.endsWith('/compose/lookup')) return json({drafts:[]});
  if (pathname.endsWith('/message-read')) return json({is_read:true,imap:'synced'});
  return json({},404);
});

async function exercise(browser, port, width) {
  const page = await browser.page();
  async function until(description, check) {
    for (let i=0;i<130;i++) { if (await check()) return; await delay(50); }
    throw Error(description+' '+await page.inspect('document.body.innerText.slice(-800)'));
  }
  async function click(selector) {
    await until(selector,()=>page.inspect('Boolean(document.querySelector('+JSON.stringify(selector)+'))'));
    await page.inspect('document.querySelector('+JSON.stringify(selector)+').click()');
  }
  async function checkIds(expected) {
    const expr = '[...document.querySelectorAll("#reader details.message > summary")].map(e=>Number(e.textContent.match(/Автор (\\d+)/)?.[1]))';
    await until('Visible order '+expected.join(','),async()=>JSON.stringify(await page.inspect(expr))===JSON.stringify(expected));
  }
  async function change(order, selector) {
    await page.inspect(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});e.value=${JSON.stringify(order)};e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
  }
  try {
    calls.length = 0; unblock = startHistory = undefined;
    await page.command('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:width<600});
    await page.navigate('http://127.0.0.1:'+port+'/');
    await page.inspect("localStorage.setItem('mailReaderOrder','newest')");
    await page.navigate('http://127.0.0.1:'+port+'/');
    await click('#rows [data-thread]');
    await checkIds([anchor]);
    await until('Selected letter before group resolution',()=>page.inspect('document.querySelector("#reader details[open] .letter")?.innerText.includes("Письмо №17")'));
    await until('Concurrent grouping',()=>Boolean(startHistory));
    startHistory();
    await checkIds([...ids.slice(24).reverse(),anchor]);
    assert(await page.inspect('document.querySelector("#reader details[open] .letter")?.innerText.includes("Письмо №17")'));
    await until('Pending newest request',()=>Boolean(unblock));
    await change('oldest','.reader-order');
    unblock();
    await checkIds(ids);
    const before = calls.length;
    await click('#mailSettingsButton');
    await click('[data-settings-nav="reading"]');
    assert(await page.inspect('document.querySelector("#mailSettingsDialog[open] #menuReaderOrder")?.checkVisibility()'));
    await change('newest','#menuReaderOrder');
    await click('#mailSettingsClose');
    await checkIds([...ids].reverse());
    assert.equal(calls.length,before,'A complete thread reorders locally');
    assert(calls.some(([order,n])=>order==='oldest' && n===24));
    assert.equal(page.counts.runtimeExceptions,0);
    console.log('PASS '+width+'px: newest and oldest, delayed stale continuation, complete 35-message thread');
  } finally { startHistory?.(); unblock?.(); await page.close(); }
}

let browser;
try {
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const port = server.address().port;
  browser = await startBrowser(process.argv[2],port,{width:1440,height:900},8000);
  for (const width of [1440,390]) await exercise(browser,port,width);
} finally {
  unblock?.(); await browser?.close(); server.closeAllConnections(); server.close();
}
