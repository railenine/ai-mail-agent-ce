// node scripts/smoke_mail_commands.mjs /path/to/chromium
// Real workspace styles. No mail, system clipboard writes or print jobs.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const workspace = await readFile(new URL('../design/mail-workspace.html', import.meta.url), 'utf8');
const header = workspace.slice(0, workspace.indexOf('</header>') + 9)
  .replace('<html lang="ru">','<html lang="ru" data-theme="dark" data-design="next">')
  .replace(/<script[^>]*><\/script>/g, '')
  .replace('<!-- session-controls -->','<form class="session-logout"><button class="tab">Выйти</button></form>');
const buttons = ['data-compose-mode="reply"', 'data-compose-mode="reply_all"', 'data-compose-mode="forward"',
  'data-mail-commands', 'data-compose-more class="message-tool compose-more"', 'data-action="important"',
  'data-action="favorite"', 'data-mail-follow-up', 'data-planner-action="snooze"', 'data-planner-action="mute"',
  'data-note-action', 'data-action="archive-move"', 'data-action="archive-trash"'];
const html = header + `
<section id="rows"><button data-thread="42">Тест</button><div class="search-hit-wrap"><button class="thread search-hit" data-thread="43">Результат поиска</button><button data-quick-preview>◎</button></div></section>
<section id="reader">
  <details open class="message"><summary>Документы</summary>
    <div class="letter"><div class="mail-content">
      <p>Письмо с таблицей</p><table><tr><td>Артикул</td><td>Цена</td></tr><tr><td>=1+1</td><td>-12</td></tr></table>
      <details id="history"><summary>Цитата</summary>История</details>
      <button>Управление</button>
    </div></div>
    <div class="message-actions" data-message-actions data-compose-enabled>
      ${buttons.map((attr,i) => '<button ' + attr + (attr.includes('class=') ? '' : ' class="message-tool"') + '>' + i + '</button>').join('')}
    </div>
  </details>
  <div contenteditable>Черновик</div>
</section>
<script src="/static/mail-commands.js"></script>
<script>
  document.querySelectorAll('.mast [hidden]').forEach(n => n.hidden = false);
  const out = document.body.dataset;
  const messages = [
    {sender:'Пётр', date:'18 июня', body:'<b>Первое</b>'},
    {sender:'Мария', date:'19 июня', body:document.querySelector('.letter'), to:'Пётр', cc:'Отдел'}
  ];
  const ctx = {subject:'Договор <script>', messages, selected:messages[1], partial:true};
  const commands = createMailCommands({
    current: card => { out.card = String(!!card); return ctx; },
    preview: async (row, signal) => {
      out.preview = row.dataset.thread;
      if (out.wait) await new Promise(resolve => signal.addEventListener('abort', () => {out.aborted='yes'; resolve();}));
      return ctx;
    },
    open: (c,m) => {out.opened=m.sender;},
    printable: async (c,m) => ({...ctx, partial:!!out.partial, selected:m || messages[0]}),
    unread: (c,m) => {out.unread=m.sender;},
    link: () => 'https://example.test/mail/42',
    canManage: () => true, canSave: () => true,
    items: () => [{id:7,name:'Заказы'}], openSaved: id => {out.saved=id;},
    search: () => {out.action='search';}, manage: () => {out.action='manage';}, save: () => {out.action='save';},
    toast: text => {out.toast=text;},
  });
  document.querySelector('#rows').addEventListener('click',()=>out.row='clicked');
  Object.defineProperty(navigator,'clipboard',{value:{writeText:async text => {out.copy=text;}}});
  window.print = () => {
    const root = document.querySelector('#mc-print');
    out.print = root.textContent;
    out.articles = root.querySelectorAll('article').length;
    out.history = !!root.querySelector('details[open]');
    window.dispatchEvent(new Event('afterprint'));
  };
</script></body></html>`;

const server = createServer(async (req,res) => {
  const file = new URL(req.url,'http://fixture.invalid').pathname;
  if (file === '/') return res.writeHead(200,{'Content-Type':'text/html; charset=utf-8'}).end(html);
  if (!/^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(file)) return res.writeHead(404).end();
  const content = await readFile(new URL('..' + file, import.meta.url)).catch(() => null);
  const type = {css:'text/css', js:'text/javascript', svg:'image/svg+xml'}[file.split('.').at(-1)];
  res.writeHead(content ? 200 : 404,{'Content-Type':type + '; charset=utf-8'}).end(content);
});

async function exercise(page,port,width) {
  const mobile = width <= 700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {click,visible,set,until} = browserFormControls(page,mobile);
  const inspect = expr => page.inspect(expr);
  const get = name => inspect('document.body.dataset.' + name);
  const key = (key,code,ctrlKey=false) => inspect('document.activeElement.dispatchEvent(new KeyboardEvent("keydown",' +
    JSON.stringify({bubbles:true,cancelable:true,key,code,ctrlKey}) + '))');
  const dialog = '#mailCommandsDialog';
  const confirm = dialog+' .button.primary';
  const pick = action => click('[data-mc="'+action+'"]');
  async function shot(label) {
    if (!process.env.MAIL_COMMAND_SHOTS) return;
    const {data} = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(process.env.MAIL_COMMAND_SHOTS + '/' + width + '-' + label + '.png',Buffer.from(data,'base64'));
  }
  await page.navigate('http://127.0.0.1:' + port + '/');
  await until('Commands ready',()=>inspect('!!document.querySelector("#mailCommandsDialog")'));
  if (width===320) await inspect('document.documentElement.dataset.theme="light"');
  await inspect(`document.querySelectorAll('.mast [data-icon]').forEach(n => {
    n.innerHTML='<svg class="icon"><use href="#i-'+n.dataset.icon+'"></use></svg>';
  })`);
  if (width === 390) await inspect('document.querySelector("#sourcePicker").value="server"');
  if (width === 320) await new Promise(resolve => setTimeout(resolve,300));
  await shot('tools');
  for (const selector of ['.mast','.message-actions']) {
    const dims = await inspect(`(()=>{const e=document.querySelector('${selector}');return [e.clientWidth,e.scrollWidth]})()`);
    assert(dims[0] && dims[1]<=dims[0]+1,selector+' overflow at '+width+'px '+dims);
  }
  if(mobile) {
    assert(await visible('[data-mail-commands]'));
    await inspect('document.querySelector(".message-actions").dataset.showMore=""');
    const rows = await inspect('[...document.querySelectorAll(".message-tool")].map(b=>b.getBoundingClientRect().top)');
    assert.deepEqual(rows.slice(0,5),Array(5).fill(rows[0]));
    assert.deepEqual(rows.slice(5),Array(8).fill(rows[5]));
    assert(rows[5]>rows[0]);
    assert(await inspect('[...document.querySelectorAll(".message-tool")].every(b=>b.getBoundingClientRect().width>=30)'));
  }
  await inspect('document.querySelector("[contenteditable]").focus()');
  assert(await key('k','KeyK',true));
  assert(!await visible(dialog));
  await inspect('document.querySelector("#rows button").focus()');
  assert(!await key('л','KeyK',true));
  await shot('palette');
  assert.equal(await get('card'),'false');
  await set(dialog+' input','РАЗМЕР');
  await key('Enter','Enter');
  await set(dialog+' select','20');
  await click(confirm);
  assert.equal(await inspect('getComputedStyle(document.querySelector(".letter>.mail-content")).fontSize'),'20px');
  await click('[data-mail-commands]');
  assert.equal(await get('card'),'true');
  await pick('table');
  assert.equal(await get('copy'),"Артикул\tЦена\n'=1+1\t-12");
  await click('#mailCommandsOpen');
  await pick('link');
  assert.equal(await get('copy'),'https://example.test/mail/42');
  await inspect('document.querySelector("#rows button").focus()');
  assert(!await key(' ','Space'));
  assert.equal(await get('preview'),'42');
  assert(!await get('opened'));
  await shot('peek');
  await set(dialog+' select','0');
  assert(!await visible(dialog+' .mc-preview b'));
  await click(confirm);
  assert.equal(await get('opened'),'Пётр');
  await inspect('document.body.dataset.wait="1"');
  await click('[data-quick-preview]');
  await click(dialog+' .dialog-close');
  assert.equal(await get('preview'),'43');
  assert.equal(await get('aborted'),'yes');
  assert(!await get('row'));
  assert(!await visible(dialog));
  await click('[data-mail-commands]');
  await pick('pdf');
  assert.match(await inspect('document.querySelector("#mailCommandsDialog").textContent'),/Сохранить как PDF/);
  await set(dialog+' select','all');
  await click(confirm);
  assert.equal(await get('articles'),'2');
  assert.equal(await get('history'),'true');
  assert.doesNotMatch(await get('print'),/Черновик|Управление/);
  assert.match(await get('print'),/Копия · Отдел/);
  assert(await inspect('!document.querySelector("#mc-print") && !document.body.classList.contains("mc-printing")'));
  await click('[data-mail-commands]');
  await pick('print');
  await click(confirm);
  assert.equal(await get('articles'),'1');
  await click('[data-mail-commands]');
  await pick('pdf');
  await inspect('document.body.dataset.partial="yes"');
  await set(dialog+' select','all');
  await click(confirm);
  assert.equal(await get('articles'),'1','Partial export needs renewed confirmation');
  assert.match(await inspect('document.querySelector("#mailCommandsDialog").textContent'),/Не удалось получить всю историю/);
  await click(confirm);
  assert.equal(await get('articles'),'2');
  await click('[data-mail-commands]');
  await pick('unread');
  assert.equal(await get('unread'),'Мария');
  await click('#mailCommandsOpen');
  await pick('saved');
  assert.equal(await get('saved'),'7');
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px: commands, shortcuts, preview, table, print & PDF, unread');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port} = server.address();
  browser = await startBrowser(chrome,port,{width:1440,height:844},12000);
  for (const width of [1440,768,390,320]) {
    const page = await browser.page();
    try { await exercise(page,port,width); }
    finally { await page.close(); }
  }
} finally {
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
