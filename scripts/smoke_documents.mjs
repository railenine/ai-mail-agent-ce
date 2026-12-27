// node scripts/smoke_documents.mjs /path/to/chromium [screenshots directory]
// Local, synthetic archive and model only. Test both privacy boundaries in one session.
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFile, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {startBrowser} from './bench_navigation_browser.mjs';
import {browserFormControls} from './browser_form_controls.mjs';

const chrome=process.argv[2], screenshots=process.argv[3], api='/api/workspace';
const streams=new Set();
const thread={archive_id:701,uids:[2],archive_revision:'demo',message_count:1,
  subject:'Срок поставки',sender:'Тестовый поставщик',received_at:'2026-03-01T10:00:00Z'};
const names=['Заказ-97.xlsx','Сроки.pdf','Схема.png','Уточнение.txt','Ещё.csv','Архив.zip'];
const files=names.map((filename,i)=>({id:700+i,filename,part_id:i,size:i===4?9*1024*1024:123,
  source_ref:String(i+1).repeat(64),folder:'INBOX',date:thread.received_at,
  sender:thread.sender,subject:i===0?'Заказ 97':thread.subject}));
const picture='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
const privatePrompt='Сравни документы по заказу';
const searchPrompt='Когда прибудет заказ 97?';
const normal='Обычный вопрос';
const sources=[{id:700,subject:'Заказ'},{id:701,subject:thread.subject}];
let state;
const server=createServer(async(req,res)=>{
  const {pathname:p}=new URL(req.url,'http://fixture.invalid');
  const json=(data,status=200)=>{
    res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});
    res.end(JSON.stringify(data));
  };
  if(p==='/' || /^\/static\/[\w.-]+\.(?:css|js|svg)$/.test(p)) {
    const file=p==='/'?'/design/mail-workspace.html':p;
    const mime={html:'text/html',css:'text/css',js:'text/javascript',svg:'image/svg+xml'}[file.split('.').at(-1)];
    const raw=await readFile(new URL('..'+file,import.meta.url));
    res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',
      'Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"});
    return res.end(p==='/'?raw.toString().replace('</head>',
      '<meta name="mail-personal" content="enabled"><meta name="mail-draft-scope" content="'+'a'.repeat(64)+'"></head>'):raw);
  }
  if(p===api+'/events') {
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    streams.add(res);res.on('close',()=>streams.delete(res));
    return res.write(': stream\n\n');
  }
  if(p===api+'/events/revision') return json({revision:'initial'});
  if(p===api+'/agent-folders') return json([]);
  if(p===api+'/personal') return json({revision:'1',items:[]});
  if(p===api+'/personal/resolve') return json({ids:[]});
  if(p===api+'/important/count') return json({important_count:0});
  if(p===api+'/flag-tasks/count') return json({active:0});
  if(p===api+'/compose/lookup') return json({drafts:[]});
  if(p===api+'/folders') return json({enabled:true,reader_account_context:'d'.repeat(64),
    archive:{state:'ready',messages_archived:5},folders:[{path:'INBOX',kind:'inbox',selectable:true,archive_ready:true,delimiter:'/'}]});
  if(p===api+'/folders/threads') return json({archived:true,uid_validity:41,total:1,scanned:1,threads:[thread]});
  if(p===api+'/file-library') return json({items:files,more:false});
  const chunks=[];
  for await(const part of req) chunks.push(part);
  const body=chunks.length?JSON.parse(Buffer.concat(chunks)):null;
  if(p===api+'/mail-chat/history') return json({items:[],before:null});
  if(p===api+'/mail-chat/documents/preview') {
    state.previews.push(body);
    return json({preview_id:state.failure?null:'a'.repeat(32),files:body.files.map(ref=>{
      const file=files.find(f=>f.id===ref.id);
      if(state.failure && ref.id===701) return {...file,error:'Документ защищён паролем'};
      return {...file,text:ref.id===702?'':'<b>Содержимое файла</b> '+ref.id,
        partial:ref.id===700,image:ref.id===702?picture:null};
    })});
  }
  if(p===api+'/mail-chat/jobs') {
    state.jobs.push(body);
    const id='job-'+state.jobs.length;
    if(state.block) {
      await new Promise(resolve=>setTimeout(resolve,300));
      return json({id,status:'running',progress:'Поиск…'});
    }
    return json({id,status:'done',saved:body.preset?null:true,result:{kind:'chat',
      text:body.preset?'Заказ [#700] прибудет в апреле [#701]. [#999]':'Обычный ответ',sources:body.preset?sources:[],
      partial:!!body.preset,warnings:body.preset?['Пропущен один документ.']:[]}});
  }
  if(p.startsWith(api+'/mail-chat/jobs/')) {
    if(req.method==='DELETE') {
      state.stops.push(p.split('/').at(-1));
      return json({status:'cancelled'});
    }
    return json({status:'running',progress:'Поиск…'});
  }
  if(p.startsWith(api+'/mail-chat/')) state.unexpected.push(req.method+' '+p);
  json({},404);
});

async function exercise(page,port,width) {
  state={jobs:[],previews:[],stops:[],unexpected:[]};
  const mobile=width<=700;
  await page.command('Emulation.setDeviceMetricsOverride',{width,height:844,mobile,deviceScaleFactor:1});
  await page.command('Emulation.setTouchEmulationEnabled',{enabled:mobile});
  const {until,visible,click,set}=browserFormControls(page,mobile);
  const inspect=expression=>page.inspect(expression);
  const text=s=>inspect('document.querySelector('+JSON.stringify(s)+')?.textContent');
  const shot=async label=>{
    const spill=await inspect('[...document.querySelectorAll("#mailLibrary,.lib-content,.lib-bar,.lib-doc-form,#mailAssistant,#assistantForm,.assistant-scroll,.assistant-turn")].filter(e=>e.checkVisibility() && e.scrollWidth>e.clientWidth+1).map(e=>e.id||e.className)');
    assert.deepEqual(spill,[],label+' fits '+width);
    if(screenshots) await writeFile(screenshots+'/documents-'+width+'-'+label+'.png',
      Buffer.from((await page.command('Page.captureScreenshot',{format:'png'})).data,'base64'));
  };
  await page.navigate('http://127.0.0.1:'+port+'/');
  await until('Thread visible',()=>visible('[data-thread="archive-701"]'));
  if(width===390) await inspect('document.documentElement.dataset.theme="light"');
  if(mobile && !await visible('#mailLibraryOpen')) await click('[data-pane-target="folders"]');
  await click('#mailLibraryOpen');
  const choose=i=>click('.lib-list article:nth-child('+i+') input');
  await choose(5);
  assert(await inspect('document.querySelector(".lib-ask").disabled'));
  assert.match(await text('.lib-bar .lib-status'),/8 МиБ/);
  await choose(5);
  for(const n of [1,2,3,4]) await choose(n);
  assert(await inspect('document.querySelector(".lib-list article:nth-child(5) input").disabled'));
  assert(!await visible('.lib-list article:nth-child(6) input'));
  await shot('selected');
  state.failure=true;
  await click('.lib-ask');
  await until('Failed preview',async()=>/защищён/.test(await text('.lib-content')));
  assert(!await visible('.lib-doc-send'));
  await click('.lib-doc-back');
  state.failure=false;
  await click('.lib-ask');
  await until('Preview visible',()=>visible('#libDocumentQuestion'));
  const refs=files.slice(0,4).map(({id,part_id,source_ref})=>({id,part_id,source_ref}));
  assert.deepEqual(state.previews,[{files:refs},{files:refs}]);
  assert.equal(state.jobs.length,0);
  assert(await inspect('document.querySelector(".lib-doc-send").disabled'));
  assert.match(await text('.lib-doc-warning'),/Провайдер Hermes/);
  assert.match(await text('.lib-content'),/только часть/);
  assert.equal(await inspect('document.querySelectorAll(".lib-doc-preview").length'),4);
  await click('.lib-doc-preview summary');
  assert.equal(await text('.lib-doc-preview pre'),'<b>Содержимое файла</b> 700');
  assert(!await visible('.lib-doc-preview b'));
  await click('.lib-doc-preview:nth-child(3) summary');
  await until('Image',()=>inspect('document.querySelector(".lib-doc-preview img").naturalWidth===1'));
  await shot('preview');
  await set('#libDocumentQuestion',privatePrompt);
  state.block=true;
  await click('.lib-doc-send');
  await click('.lib-doc-stop');
  await until('Server stopped cancelled receipt',()=>state.stops.includes('job-1'));
  state.block=false;
  await click('.lib-doc-send');
  await until('Documents answer',()=>visible('.lib-doc-answer'));
  assert.deepEqual(state.jobs[1],{scope:'mailbox',preset:'documents',consent:true,files:refs,instruction:privatePrompt,preview_id:'a'.repeat(32)});
  assert.match(await text('.lib-doc-answer'),/Пропущен/);
  assert.equal(await inspect('document.querySelectorAll(".lib-doc-answer .lib-source").length'),2);
  await shot('answer');
  await click('#mailLibrary .dialog-close');
  assert(!await visible('.lib-doc-answer'));
  await click('#mailboxHermes');
  const ask=async prompt=>{
    await set('#assistantInstruction',prompt);
    await until('Send active',()=>inspect('!document.querySelector("#assistantRun").disabled'));
    await click('#assistantRun');
  };
  const selectSearch=async()=>{
    await click('#assistantPresetLabel');
    await click('[data-assistant-action=research]');
    await until('Provider notice',()=>visible('#assistantResearchNotice'));
    assert.match(await text('#assistantResearchNotice'),/провайдер Hermes/);
    assert(await inspect('document.querySelector("#assistantRun").disabled'));
  };
  await ask(normal);
  await until('First ordinary answer',async()=>/Обычный ответ/.test(await text('#assistantMessages')));
  await selectSearch();
  await shot('notice');
  state.block=true;
  await ask(searchPrompt);
  await click('#assistantStop');
  await until('Research cancelled',()=>state.stops.includes('job-4'));
  state.block=false;
  await selectSearch();
  await ask(searchPrompt);
  await until('Research response',()=>visible('#assistantMessages [data-assistant-source="701"]'));
  await until('Research complete',async()=>/Пропущен/.test(await text('#assistantMessages')));
  assert.deepEqual(state.jobs[4],{scope:'mailbox',preset:'research',instruction:searchPrompt,consent:true});
  assert(!await visible('#assistantResearchNotice'));
  assert(!await visible('[data-assistant-source="999"]'));
  assert.equal(await inspect('document.querySelector("[data-assistant-source=\\"701\\"]").pathname'),'/mail/thread/701');
  await shot('research');
  await ask('Ещё вопрос');
  await until('Ordinary follow-up',()=>state.jobs.length===6);
  assert.deepEqual(state.jobs[5],{scope:'mailbox',instruction:'Ещё вопрос',
    history:[{role:'user',content:normal},{role:'assistant',content:'Обычный ответ'}]});
  await click('#assistantClose');
  await click('#mailboxHermes');
  assert(!(await text('#assistantMessages')).includes(searchPrompt));
  state.block=true;
  await selectSearch();
  await ask(searchPrompt);
  await click('#assistantClose');
  await until('Closing chat cancels one-shot research',()=>state.stops.includes('job-7'));
  await click('#mailboxHermes');
  assert(!(await text('#assistantMessages')).includes(searchPrompt));
  assert(!await visible('#assistantResearchNotice'));
  const storage=await inspect('JSON.stringify([localStorage,sessionStorage])');
  for(const secret of [privatePrompt,searchPrompt,'Содержимое файла','в апреле']) assert(!storage.includes(secret));
  assert.deepEqual(state.unexpected,[]);
  assert.deepEqual(page.counts,{runtimeExceptions:0,blockedHttpDestinations:0});
  console.log('PASS '+width+'px H4 previews and limits, cancellation, H6 one-shot consent, citations and chat isolation');
}

let browser;
try {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const {port}=server.address();
  browser=await startBrowser(chrome,port,{width:1440,height:844},7000);
  for(const width of [1440,390,320]) {
    const page=await browser.page();
    try { await exercise(page,port,width); } finally { await page.close(); }
  }
} finally {
  for(const stream of streams) stream.end();
  await browser?.close();
  server.closeAllConnections();
  server.close();
}
