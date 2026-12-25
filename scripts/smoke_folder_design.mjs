// node scripts/smoke_folder_design.mjs /path/to/chromium
// Loopback only. Changes made by the test only affect the in-memory fixture.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const api = '/api/workspace';
const unexpected = [];
const longName = 'Согласованные спецификации на следующий квартал по поставкам оборудования';
const physical = ['INBOX', 'Orders', 'Orders/Invoices', 'Orders/Invoices/' + longName].map(path => ({
  path, kind:path === 'INBOX' ? 'inbox' : 'folder', selectable:true, can_have_children:true,
  archive_ready:true, delimiter:'/', unread_count:path.endsWith(longName) ? 27 : 0,
}));
const views = [
  {id:33, parent_id:null, name:'Проекты', unread:0},
  {id:34, parent_id:33, name:longName, unread:5},
];
const sources = [];
const previews = [];
const server = createServer(async (req, res) => {
  const {pathname, searchParams} = new URL(req.url, 'http://fixture.invalid');
  function json(data, status = 200) {
    res.writeHead(status, {'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  }
  if (pathname === '/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(pathname)) {
    const file = pathname === '/' ? '/design/mail-workspace.html' : pathname;
    const type = {html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw = await readFile(new URL('..' + file, import.meta.url)).catch(() => null);
    if (!raw) { unexpected.push(file); return json({}, 404); }
    res.writeHead(200, {'Content-Type': type + '; charset=utf-8'});
    return res.end(pathname === '/' ? raw.toString().replace('</head>',
      '<meta name="mail-draft-scope" content="' + 'a'.repeat(64) + '"></head>') : raw);
  }
  if (req.method === 'POST' && pathname === api + '/compose/lookup') return json({drafts:[]});
  if (req.method === 'POST' && pathname === api + '/agent-folders/preview') {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    previews.push(JSON.parse(Buffer.concat(body)));
    return json({messages:7, threads:2});
  }
  if (req.method === 'POST' && pathname === api + '/agent-folders') {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    const saved = {...JSON.parse(Buffer.concat(body)), id:35};
    views.push(saved);
    return json(saved);
  }
  if (req.method === 'DELETE' && pathname === api + '/agent-folders/35' && views.at(-1).id === 35) {
    views.pop();
    return json({});
  }
  if (req.method === 'GET') {
    if (pathname === api + '/agent-folders/35/threads') return json({threads:[],total:0,has_more:false});
    if (pathname === api + '/events') {
      res.writeHead(200, {'Content-Type':'text/event-stream'});
      return res.write(': synthetic stream\n\n');
    }
    if (pathname === '/api/tasks/') return json([]);
    if (pathname === api + '/agent-folders') return json(views);
    if (pathname === api + '/folders') return json({enabled:true, archive:{state:'ready',messages_archived:1}, folders:physical});
    if (pathname === api + '/physical-folders') {
      const source = searchParams.get('source');
      sources.push(source);
      return json({source, folders:[...physical, {path:source === 'imap' ? 'ServerOnly' : 'LocalOnly',
        can_have_children:true, selectable:true, delimiter:'/'}]});
    }
    if (pathname === api + '/folders/threads' && searchParams.get('path') === 'INBOX') {
      return json({archived:true,uid_validity:41,total:1,scanned:1,has_more:false,
        threads:[{archive_id:700,uids:[100],message_count:1,sender:'Demo',subject:'Fixture',
          received_at:'2026-04-04T10:00:00Z',unread:false}]});
    }
  }
  if (pathname==='/api/workspace/important/count' && req.method==='GET') return json({important_count:0});
  if (pathname.startsWith('/api/')) unexpected.push(req.method + ' ' + req.url);
  json({}, 404);
});

async function exercise(page, port, width, theme) {
  const mobile = width <= 700;
  await page.command('Emulation.setDeviceMetricsOverride', {width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled', {enabled:mobile});
  await page.command('Page.addScriptToEvaluateOnNewDocument', {source:"localStorage.setItem('mail.theme'," + JSON.stringify(theme) + ")"});
  const {until,visible,click,set} = browserFormControls(page, mobile);
  const el = s => 'document.querySelector(' + JSON.stringify(s) + ')';
  const value = s => page.inspect(el(s) + '.value');
  const content = s => page.inspect(el(s) + '.textContent');
  async function shot(label) {
    if (!process.env.MAIL_FOLDER_SHOTS) return;
    const {data} = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(process.env.MAIL_FOLDER_SHOTS + '/folder-' + width + '-' + label + '.png',Buffer.from(data,'base64'));
  }
  async function fits(selector) {
    assert(await page.inspect(`(() => {
      const node = ${el(selector)}, rect = node.getBoundingClientRect();
      return rect.width > 0 && rect.left >= -1 && rect.right <= innerWidth+1 &&
        rect.top >= -1 && rect.bottom <= innerHeight+1 && node.scrollWidth <= node.clientWidth+1;
    })()`), selector + ' overflows at ' + width);
  }
  const orders = '[data-tree-path="Orders"]';
  const projects = '[data-tree-agent="33"]';
  const inbox = 'li:has(>[data-tree-path="INBOX"]) > [data-server-folder][aria-pressed=true]';
  await page.navigate('http://127.0.0.1:' + port + '/');
  await until('Selected inbox loaded', () => visible('[data-thread="archive-700"]'));
  if (!await visible('#newFolder')) await click('[data-pane-target=folders]');
  await until('Server and archive folders', async () => await visible(orders) && await visible(projects));
  assert.equal(await page.inspect('document.documentElement.dataset.theme'),theme);
  await fits('.tree-scroll');
  await shot('tree');
  if (!mobile) {
    const row = 'li:has(>' + orders + ')';
    for (const selector of ['.folder-toggle','.folder','.tree-more']) {
      const point = await page.inspect(`(() => {
        const rect = ${el(row+' > '+selector)}.getBoundingClientRect();
        return {x:rect.x+rect.width/2,y:rect.y+rect.height/2};
      })()`);
      await page.command('Input.dispatchMouseEvent',{type:'mouseMoved',...point});
      await until('Shared highlight on '+selector, () => page.inspect(`(() => {
        const li = ${el(row)};
        const transparent = e => getComputedStyle(e).backgroundColor === 'rgba(0, 0, 0, 0)';
        return li.matches(':hover') && !li.getAnimations().length && !transparent(li) && [...li.children].every(transparent);
      })()`));
    }
    await shot('hover');
  }
  // Rendering sample independent of the mailbox transport and unread state.
  assert(await page.inspect(`(() => {
    const block=document.createElement('div');
    block.className='letter';
    block.innerHTML='<div class="mail-content"><div class="mail-table-scroll"><table><tr><th>Товар</th><th>Цена</th></tr><tr><td>А</td><td>100</td></tr></table></div></div>';
    document.body.append(block);
    const style = selector => getComputedStyle(block.querySelector(selector));
    const header = style('th'), cell = style('td'), frame = style('.mail-table-scroll');
    const ok = frame.borderLeftWidth === '1px' && header.borderTopWidth === '1px' && frame.overflowX === 'auto' &&
      header.backgroundColor !== cell.backgroundColor && header.color !== cell.color &&
      cell.borderLeftWidth === '0px' && cell.borderTopWidth === '1px' &&
      style('td:last-child').textAlign === 'right';
    block.remove();
    return ok;
  })()`), 'Themed table header, separators and horizontal scrolling');
  for (const [trigger,child] of [[orders,'[data-tree-path="Orders/Invoices"]'],[projects,'[data-tree-agent="34"]']]) {
    const toggle = 'li:has(>' + trigger + ') > button.folder-toggle';
    assert(await visible(child));
    await click(toggle);
    await until('Collapse without selecting ' + trigger,async () => !await visible(child));
    assert(await visible(inbox));
    assert(await visible(toggle + '[aria-expanded=false]'));
    await click(toggle);
    await until('Expand without navigating ' + trigger,() => visible(child));
    assert(await visible(inbox));
    assert(await visible(toggle + '[aria-expanded=true]'));
  }
  await click(orders);
  await until('Folder menu', () => visible('#treeFolderMenu'));
  assert((await content('#treeMenuTitle')).includes('Orders'));
  assert(await visible(orders + '[aria-expanded=true]'));
  await fits('#treeFolderMenu');
  await shot('menu');
  for (const type of ['keyDown','keyUp']) {
    await page.command('Input.dispatchKeyEvent',{type,key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
  }
  await until('Escape returns focus to original menu trigger', () =>
    page.inspect(el(orders) + ' === document.activeElement && !document.querySelector("#treeFolderMenu").matches(":popover-open")'));
  assert(await visible(orders + '[aria-expanded=false]'));

  await click(orders);
  await click(orders);
  await until('Same button closes menu', async () => !await visible('#treeFolderMenu'));
  await click(orders);
  await click('#treeCreateChild');
  await until('Archive parent selected',async () => await value('#physicalFolderParent') === 'Orders');
  assert.equal(await value('#physicalFolderSource'),'archive');
  await set('#physicalFolderName','Invoices');
  await until('Duplicate flagged before submit', async () =>
    await visible('#physicalFolderSubmit:disabled') && (await content('#physicalFolderStatus')).includes('уже есть'));
  await set('#physicalFolderName',longName);
  await until('Ready for new name', () => visible('#physicalFolderSubmit:enabled'));
  assert((await content('#physicalFolderPath')).includes('Orders'));
  assert((await content('#physicalFolderPath')).includes(longName));
  await fits('#physicalFolderDialog');
  await shot('child');
  await set('#physicalFolderSource','imap');
  await until('Only server parents available', () =>
    page.inspect('document.querySelector("#physicalFolderParent option[value=ServerOnly]") !== null && !document.querySelector("#physicalFolderParent option[value=LocalOnly]")'));
  assert.equal(await value('#physicalFolderParent'),'Orders');
  assert.equal(await value('#physicalFolderName'),longName);
  assert.equal(sources.at(-1),'imap');
  await click('#physicalFolderDialog .dialog-close');
  assert(!await visible('#physicalFolderDialog'));

  await click('#newFolder');
  await set('#physicalFolderName','Отгрузки');
  await set('#folderKind','view');
  await until('Archive view editor', () => visible('#folderForm'));
  assert(!await visible('#physicalFolderForm'));
  await set('#folderParent','33');
  await set('#folderName','Счета');
  await set('#folderRules [data-rule=field]','subject');
  await set('#folderRules [data-rule=value]','invoice');
  await until('Archive preview', async () => /7.*2/.test(await content('#folderPreview')));
  assert.deepEqual(previews.at(-1).filters,[{field:'subject', operator:'contains', value:'invoice'}]);
  assert((await content('#virtualFolderPath')).includes('Проекты'));
  assert((await content('#virtualFolderPath')).includes('Счета'));
  await fits('#physicalFolderDialog');
  await shot('view');
  await set('#folderKind','folder');
  assert.equal(await value('#physicalFolderName'),'Отгрузки');
  await set('#folderKind','view');
  assert.equal(await value('#folderName'),'Счета');
  assert.equal(await value('#folderRules [data-rule=value]'),'invoice');
  await click('#cancelFolder');
  await until('Creation dialog closed', async () => !await visible('#physicalFolderDialog'));
  await click(projects);
  await click('#treeEditFilter');
  await click('#deleteFolder');
  await until('Confirm affected children', () => visible('#deleteVirtualDialog'));
  assert((await content('#deleteVirtualSummary')).includes(longName));
  await page.inspect('document.querySelector("#deleteVirtualCancel").disabled = true');
  await click('#deleteVirtualDialog .dialog-close');
  assert(await visible('#deleteVirtualDialog'), 'Disabled cancel blocks the header close as well');
  await page.inspect('document.querySelector("#deleteVirtualCancel").disabled = false');
  await click('#deleteVirtualDialog .dialog-close');
  assert(!await visible('#deleteVirtualDialog'));
  assert(await visible('#folderForm'));
  await click('#cancelFolder');
  assert(await visible('[data-tree-agent="34"]'));
  await click(projects);
  await click('#treeCreateChild');
  await set('#folderName','Сверка');
  await set('#folderRules [data-rule=value]','orders');
  await click('#saveVirtualFolder');
  await until('Saved in memory', () => views.at(-1).id === 35);
  assert.equal(views.at(-1).parent_id,33);
  assert.equal(views.at(-1).create_in_imap,false);
  assert.equal(views.at(-1).name,'Сверка');
  const selected = '[data-agent-folder="35"][aria-pressed=true]';
  await until('New view selected', () => page.inspect(el(selected) + ' !== null'));
  if (!await visible('#newFolder')) await click('[data-pane-target=folders]');
  await click('[data-tree-agent="35"]');
  await click('#treeEditFilter');
  await click('#deleteFolder');
  await click('#deleteVirtualApply');
  await until('Real inbox selected after deleting active view', async () =>
    views.length === 2 && await page.inspect(el(inbox) + ' !== null && ' + el('[data-thread="archive-700"]') + ' !== null'));
  assert.deepEqual(unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS ' + width + 'px ' + theme + ': folder tree, focus, parent, duplicate, source and archive view preview');
}

let browser;
try {
  server.listen(0, '127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:844},7000);
  for (const [width,theme] of [[1440,'dark'],[768,'light'],[390,'dark'],[320,'light']]) {
    const page = await browser.page();
    try { await exercise(page,port,width,theme); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
