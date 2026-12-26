// node scripts/smoke_mail_context.mjs /path/to/chromium
// Real workspace styles. Synthetic mail, local fixtures, no provider calls.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome = process.argv[2];
assert(chrome, 'Pass the Chromium executable path');
const workspace = await readFile(new URL('../design/mail-workspace.html', import.meta.url), 'utf8');
const head = workspace.slice(0,workspace.indexOf('</head>'))
  .replace('<html lang="ru">','<html lang="ru" data-theme="dark" data-design="next">')
  .replace(/<script[^>]*><\/script>/g,'');
const dialog = workspace.slice(workspace.indexOf('<dialog id="mailAssistant"')).split('</dialog>')[0]+'</dialog>';
const html = head + '</head><body>' + dialog + `
<script src="/static/mail-context.js"></script>
<script>
  const out = document.body.dataset;
  out.assistantLayout = innerWidth<=700 ? 'single' : 'side';
  const base = {key:'one',subject:'Поставка N-24',id:101,mailbox:false,
    selection:{id:101,text:'N-24',subject:'Поставка N-24'}};
  const source = {id:101,sender:'Мария',date:'2026-03-03T11:30:00Z',quote:'Поставка до 11:30.'};
  const second = {id:102,sender:'Пётр',date:'2026-03-03T13:00:00Z',quote:'В заявке указано 14:00.'};
  let saved={revision:'0',items:[]};
  out.visits='0';
  const api = createMailContext({
    overview:async () => {
      const first=out.visits==='0';
      out.visits=String(Number(out.visits)+1);
      return {previous:first?null:source.date,total:2,fresh:first?[source,second]:[second],partial:false};
    },
    analyze:async (preset,selection,signal,progress,visit)=>{
      progress('Проверяю договорённости…');
      out.preset=preset;
      if (out.wait) await new Promise(resolve=>signal.addEventListener('abort',()=>{out.stopped='yes'; resolve();}));
      if (preset==='overview') return {kind:preset,total:2,analysed:2,partial:true,unverified:1,
        changes:visit.previous?[{text:'Предложено новое время',sources:[second]}]:[],
        agreements:[{text:'Предварительное время · 11:30', sources:[source]}],
        conflicts:[{text:'В заявке и подтверждении разное время.', sources:[source,second]}],
        questions:[{text:'Когда ждут поставку?',sources:[second]}]};
      return {kind:preset,text:selection.text+' <b>текст</b>'};
    },
    source:(id,text)=>{
      const link=document.createElement('a');
      link.textContent=text;
      link.href='/mail/thread/'+id;
      return link;
    },
    glossary:async data=>{
      if (data) {
        if (out.conflict) throw Object.assign(Error(),{status:409});
        saved={...data,revision:String(Number(saved.revision)+1)};
        out.saved=JSON.stringify(saved.items);
      }
      return saved;
    },
    toast:m=>out.toast=m,chat:()=>document.querySelector('#assistantInstruction').focus()
  });
  document.getElementById('mailAssistant').show();
  api.sync(base);
  document.addEventListener('changeId',()=>api.sync({...base,id:102}));
  document.addEventListener('reopen',()=>{api.sync(null);api.sync(base);api.show('overview');});
  document.addEventListener('selectText',()=>api.show('selection'));
  document.addEventListener('switchThread',()=>api.sync({key:'next',subject:'Другая ветка',id:2}));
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
  const menu='#mailContextMenu', section='#mailContextPage';
  const action=name=>click('[data-hd="'+name+'"]');
  async function pick(name) {
    await click(menu);
    await action(name);
  }
  async function shot(label) {
    assert(await inspect('document.documentElement.scrollWidth <= innerWidth && document.querySelector("#mailContextPage").scrollWidth <= document.querySelector("#mailContextPage").clientWidth+1'));
    if (!process.env.MAIL_CONTEXT_SHOTS) return;
    const {data} = await page.command('Page.captureScreenshot',{format:'png'});
    await writeFile(process.env.MAIL_CONTEXT_SHOTS+'/'+width+'-'+label+'.png',Buffer.from(data,'base64'));
  }
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Menu ready',()=>visible(menu));
  if (width===320) await inspect('document.documentElement.dataset.theme="light"');
  assert.equal(await get('visits'),'0');
  await set('#assistantInstruction','Проверить поставку');
  await click(menu);
  await shot('menu');
  if (!mobile) {
    await key('ArrowDown','ArrowDown');
    assert.equal(await inspect('document.activeElement.dataset.hd'),'chat');
    await key('Escape','Escape');
    assert(!await visible('[data-hd=chat]'));
    await click(menu);
  }
  await action('overview');
  await until('Findings',()=>visible('#mailContextPage article'));
  assert(!await visible('#assistantForm'));
  assert(await inspect('document.querySelector("#mailContextPage").innerText.includes("Первый обзор")'));
  assert.equal(await inspect('document.querySelectorAll("#mailContextPage article").length'),3);
  assert.equal(await inspect('document.querySelectorAll("#mailContextPage article [data-context-source]").length'),4);
  assert.equal(await inspect('document.querySelector("#mailContextPage article [data-context-source]").pathname'),'/mail/thread/101');
  assert(await inspect('document.querySelector("#mailContextPage").innerText.includes("Часть переписки")'));
  await click(section+' summary');
  await shot('overview');
  await pick('selection');
  await action('explain');
  assert.equal(await get('preset'),'explain_selection');
  assert.equal(await inspect('document.querySelector(".hd-answer").textContent'),'N-24 <b>текст</b>');
  await inspect('document.body.dataset.wait="1"');
  await action('translate');
  await action('stop');
  await until('Job aborted',async()=>await get('stopped')==='yes');
  await inspect('delete document.body.dataset.wait');
  await action('retry');
  assert.equal(await get('preset'),'translate_selection');
  await shot('selection');
  await action('addTerm');
  const term=section+' input', meaning=section+' textarea';
  await until('Term',()=>visible(term));
  assert.equal(await inspect('document.querySelector("#mailContextPage input").value'),'N-24');
  assert.equal(await get('saved'),undefined);
  await set(meaning,'Модель стойки по спецификации.');
  await shot('term');
  await action('saveTerm');
  assert.deepEqual(JSON.parse(await get('saved')),[{term:'N-24',meaning:'Модель стойки по спецификации.'}]);
  await action('editTerm');
  await set(meaning,'Серия стоек');
  await action('saveTerm');
  assert.deepEqual(JSON.parse(await get('saved')),[{term:'N-24',meaning:'Серия стоек'}]);
  await action('newTerm');
  await set(term,' n-24 ');
  await set(meaning,'Другое');
  await action('saveTerm');
  assert(await inspect('document.querySelector("#mailContextPage .hd-warning").innerText.includes("уже есть")'));
  await action('cancel');
  await action('editTerm');
  await action('deleteTerm');
  await action('cancelDelete');
  assert.equal(JSON.parse(await get('saved')).length,1);
  await inspect('document.body.dataset.conflict="yes"');
  await action('deleteTerm');
  await action('confirmDelete');
  await action('reload');
  await inspect('delete document.body.dataset.conflict');
  await action('editTerm');
  await action('deleteTerm');
  await action('confirmDelete');
  assert.deepEqual(JSON.parse(await get('saved')),[]);
  await inspect('document.dispatchEvent(new Event("changeId"))');
  await pick('overview');
  assert.equal(await get('visits'),'1');
  await pick('chat');
  assert.equal(await inspect('document.querySelector("#assistantInstruction").value'),'Проверить поставку');
  await inspect('document.dispatchEvent(new Event("reopen"))');
  await until('Next visit',()=>inspect('document.querySelector("#mailContextPage").innerText.includes("После последнего визита")'));
  assert.equal(await inspect('document.querySelectorAll("#mailContextPage details").length'),1);
  assert(await inspect('document.querySelector("#mailContextPage article").innerText.includes("Предложено новое время")'));
  await inspect('document.body.dataset.wait="1";delete document.body.dataset.stopped;document.dispatchEvent(new Event("selectText"))');
  await action('explain');
  await inspect('document.dispatchEvent(new Event("switchThread"))');
  await until('New thread stops old job',async()=>await get('stopped')==='yes');
  assert.equal(await inspect('document.querySelector("#mailContextPage").textContent'),'');
  assert(await visible('#assistantForm'));
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px Hermes context, visits, verified sources, selection, cancel, glossary and stale edit');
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
